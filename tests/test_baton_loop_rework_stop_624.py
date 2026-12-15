"""GH #624: manager stop intent distinguishes cancellation from a queued shutdown."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest
from tests import test_baton_loop_survives_624 as rig_mod
from marianne.daemon.baton import adapter as adapter_mod
from marianne.daemon.baton.events import FermataCheck

rendered_logs = rig_mod.rendered_logs
_reap = rig_mod._reap_loop_tasks
ws = rig_mod.ws
_LoopDriver = rig_mod._LoopDriver
_make_sheet = rig_mod._make_sheet
_stale = rig_mod._stale
_events = rig_mod._events
_until_task_settled = rig_mod._until_task_settled
_DRAIN_SECONDS = 10.0

@pytest.fixture
async def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The branch's rig, with the graceful-drain timeout set on the BUILT config.

    Why: a job held on a WAITING sheet is RUNNING to the drain, so the default
    300 s would be spent per stop. 10 s (the schema minimum) changes only how long
    the drain waits, not the ORDER the probe judges: the drain cancels the job ->
    the loop is still parked -> the manager's own 5 s wait -> loop_task.cancel().

    How: on the started manager's own config object. Two pydantic-internal routes
    were tried and did NOT work (setting FieldInfo.default, and default_factory:
    a built DaemonConfig still read 300.0), so none is used. DaemonConfig is not
    frozen, JobManager.__init__ keeps the same object as self._config, and
    shutdown() reads self._config.shutdown_timeout_seconds live. The value is
    asserted after it is set, so a probe cannot silently run with the default.
    """
    async for value in rig_mod.rig.__wrapped__(tmp_path, monkeypatch):  # type: ignore[attr-defined]
        value.manager._config.shutdown_timeout_seconds = _DRAIN_SECONDS
        assert value.manager._config.shutdown_timeout_seconds == _DRAIN_SECONDS, "fixture: drain pin did not take"
        yield value

@pytest.fixture
async def running_rig(rig: Any, tmp_path: Path):
    """The branch's running_rig unchanged: it takes (rig, tmp_path) and no patcher."""
    async for value in rig_mod.running_rig.__wrapped__(rig, tmp_path):  # type: ignore[attr-defined]
        yield value

async def _park_loop(adapter: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Park the real loop inside a handler that awaits 'slow I/O' until the gate opens."""
    gate, entered = asyncio.Event(), asyncio.Event()

    async def _slow_io(event: Any) -> None:
        entered.set()
        await gate.wait()

    monkeypatch.setattr(adapter, "_handle_fermata_check", _slow_io)
    adapter.baton.inbox.put_nowait(FermataCheck(job_id="none", sheet_num=1))
    await asyncio.wait_for(entered.wait(), 20.0)
    return gate, entered

async def _real_stop(manager: Any, gate: asyncio.Event, budget: float) -> float:
    """Run the unmodified manager.shutdown(graceful=True); returns wall-clock seconds."""
    t0 = time.monotonic()
    stop = asyncio.create_task(manager.shutdown(graceful=True))
    try:
        await asyncio.wait_for(asyncio.shield(stop), budget)
    finally:
        gate.set()
        if not stop.done():
            stop.cancel()
        await asyncio.gather(stop, return_exceptions=True)
    return time.monotonic() - t0

async def test_a_requested_stop_does_not_log_a_conductor_fault(
    running_rig: tuple[Any, Any, Any], monkeypatch: pytest.MonkeyPatch, rendered_logs: list[dict[str, Any]]
) -> None:
    """THE CLAIM (behaviour 2's inverse): an operator-requested stop is not logged
    as a loop that ended unexpectedly."""
    r, job_task, _ = running_rig
    config = r.manager._config
    gate, _ = await _park_loop(r.adapter, monkeypatch)
    rendered_logs.clear()
    await _real_stop(r.manager, gate, float(config.shutdown_timeout_seconds) + 60.0)
    await _until_task_settled(job_task)
    adapter_ev = _events(rendered_logs, "adapter.loop_ended_unexpectedly")
    mgr_ended = _events(rendered_logs, "manager.baton_loop_ended_unexpectedly")
    mgr_fault = _events(rendered_logs, "manager.baton_loop_fault")
    print("\nPROBE log  adapter.loop_ended_unexpectedly :", len(adapter_ev))
    print("PROBE log  manager.baton_loop_ended_unexpectedly:", len(mgr_ended))
    print("PROBE log  manager.baton_loop_fault        :", len(mgr_fault))
    print("PROBE log  manager.shutting_down           :", [e for e in _events(rendered_logs, "manager.shutting_down")][:1])
    assert not adapter_ev, (
        "an operator-requested stop logged adapter.loop_ended_unexpectedly:", adapter_ev[:1]
    )

class _Boom(BaseException):
    pass

async def test_a_crash_with_a_later_shutdown_event_queued_is_still_a_fault(
    ws: Path, rendered_logs: list[dict[str, Any]]
) -> None:
    """State (2): the loop dies in a handler while a ShutdownRequested it never reached is queued."""
    from marianne.daemon.baton.events import ShutdownRequested, StaleCheck

    adapter = adapter_mod.BatonAdapter()
    adapter.register_job("j1", [_make_sheet(ws)], dependencies={})

    async def blowing(event: StaleCheck) -> None:
        raise _Boom("crash before the queued shutdown was reached")

    adapter._handle_stale_check = blowing  # type: ignore[method-assign]
    driver = _LoopDriver(adapter)
    driver.enqueue(_stale(), ShutdownRequested(graceful=False))
    driver.start()
    await driver.until_done()
    held = await driver.finish()
    print("\nPROBE F held                      :", repr(held))
    print("PROBE F loop_fault                :", repr(adapter.loop_fault))
    print("PROBE F loop_ended_unexpectedly   :", len(_events(rendered_logs, "adapter.loop_ended_unexpectedly")))
    assert isinstance(held, _Boom), held
    assert adapter.loop_fault is not None, (
        "a genuine loop crash was recorded as NO fault because a shutdown event happened to be queued"
    )
