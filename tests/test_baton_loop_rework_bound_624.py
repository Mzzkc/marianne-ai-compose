"""GH #624 rework: poison handlers each own their failure allowance."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from marianne.daemon.baton.events import FermataCheck, ShutdownRequested
from tests import test_baton_loop_survives_624 as rig_mod

# Imported fixtures keep the shared driver cleanup active even on RED.
from tests.test_baton_loop_survives_624 import (  # noqa: F401
    _events,
    _LoopDriver,
    _reap_loop_tasks,
    _stale,
    _threshold,
)

rendered_logs = rig_mod.rendered_logs
ws = rig_mod.ws


def _two_failing_handlers(ws: Path, *, stale_fails: int, fermata_fails: int):
    """A bare adapter whose StaleCheck AND FermataCheck handlers each raise
    for their first N invocations, then succeed. Records every invocation."""
    from marianne.daemon.baton.adapter import BatonAdapter
    from tests.test_baton_loop_survives_624 import _make_sheet

    adapter = BatonAdapter()
    adapter.register_job("j1", [_make_sheet(ws)], dependencies={})
    calls: list[str] = []

    async def stale(event: Any) -> None:
        calls.append("S")
        if len([c for c in calls if c == "S"]) <= stale_fails:
            raise OSError(5, "Input/output error", "watched-dir-vanished")

    async def fermata(event: Any) -> None:
        calls.append("F")
        if len([c for c in calls if c == "F"]) <= fermata_fails:
            raise PermissionError(13, "Permission denied", "/markers/x")

    # Inject deterministic failures into the real adapter's two handler seams.
    adapter._handle_stale_check = stale  # type: ignore[method-assign]
    adapter._handle_fermata_check = fermata  # type: ignore[method-assign]
    return adapter, calls


async def test_a_second_type_is_not_silenced_by_another_types_failures(
    ws: Path, rendered_logs: list[dict[str, Any]]
) -> None:
    """StaleCheck fails 9 times (its whole allowance). Then FermataCheck
    fails ONCE.

    The contract: FermataCheck is "a different event type" and is "still
    handled"; its own handler has failed once, so its OWN allowance of
    (threshold + 1) invocations is untouched. Every further FermataCheck
    must still reach its handler until IT has failed nine times.
    """
    threshold = _threshold()
    stale_allowance = threshold + 1
    adapter, calls = _two_failing_handlers(ws, stale_fails=stale_allowance, fermata_fails=10**6)
    driver = _LoopDriver(adapter)
    driver.enqueue(*[_stale() for _ in range(stale_allowance)])
    # FermataCheck has failed ZERO times so far. Give it its full allowance.
    driver.enqueue(*[FermataCheck(job_id="j1", sheet_num=1) for _ in range(stale_allowance)])
    driver.enqueue(ShutdownRequested(graceful=False))
    driver.start()
    await driver.drain()

    fermata_invoked = calls.count("F")
    fermata_skipped = _events(rendered_logs, "adapter.event_handler_skipped")
    assert fermata_invoked == stale_allowance, (
        f"a DIFFERENT event type (FermataCheck), failing for the FIRST time, was "
        f"invoked {fermata_invoked} times instead of its own allowance of "
        f"{stale_allowance}: the StaleCheck failures were charged to it. "
        f"skipped records: {fermata_skipped}"
    )
    assert not [e for e in fermata_skipped if e.get("event_type") == "FermataCheck"], (
        "FermataCheck was SKIPPED although it had never been invoked: it inherited "
        "another event type's failure count"
    )
    await driver.finish()


async def test_alternating_failures_of_two_types_are_each_bounded(
    ws: Path, rendered_logs: list[dict[str, Any]]
) -> None:
    """Two types, each failing EVERY time, alternating in the inbox.

    With one shared counter, each type is invoked once and then both are
    skipped — after ONE failure apiece — because the shared count passes
    the bound after 9 total failures. Each handler has failed at most 5
    times, but neither will ever be invoked again.

    The contract is per type, "a handler that fails the same way
    repeatedly ... invoked at most (threshold + 1) times in a row".
    Asserted: each type is invoked its own allowance before being skipped.
    """
    threshold = _threshold()
    allowance = threshold + 1
    adapter, calls = _two_failing_handlers(ws, stale_fails=10**6, fermata_fails=10**6)
    driver = _LoopDriver(adapter)
    for _ in range(40):
        driver.enqueue(_stale(), FermataCheck(job_id="j1", sheet_num=1))
    driver.enqueue(ShutdownRequested(graceful=False))
    driver.start()
    await driver.drain()

    s, f = calls.count("S"), calls.count("F")
    assert (s, f) == (allowance, allowance), (
        f"two handlers, each failing every time, were invoked StaleCheck={s} "
        f"FermataCheck={f} times; each is entitled to its own allowance of "
        f"{allowance} before it is skipped"
    )
    await driver.finish()
