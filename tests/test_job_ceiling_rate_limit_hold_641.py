"""GH #641: a job held by a rate limit does not spend its RUNNING budget.

``job_timeout_seconds`` is a RUNNING-time budget. A job whose ready sheets are
all held by a rate limit, with nothing in flight, stays RUNNING, so the ceiling
kept charging it. Twenty-two twelve-sheet jobs were failed "exceeded timeout"
twenty hours into a day-long hold, eighteen of them with no output at all.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from marianne.daemon.baton.core import BatonCore
from marianne.daemon.baton.events import RateLimitExpired, RateLimitHit
from marianne.daemon.baton.state import BatonSheetStatus, SheetExecutionState
from marianne.daemon.config import DaemonConfig
from marianne.daemon.manager import DaemonJobStatus, JobManager, JobMeta

HARNESS = "harness"
MODEL = "provider-a-large"


class MutableClock:
    def __init__(self, value: float = 1_000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


def _sheet(num: int, status: BatonSheetStatus = BatonSheetStatus.PENDING) -> SheetExecutionState:
    return SheetExecutionState(
        sheet_num=num, instrument_name=HARNESS, model=MODEL, max_retries=1, status=status
    )


def _baton(sheets: dict[int, SheetExecutionState], deps: dict[int, list[int]] | None = None):
    baton = BatonCore()
    baton.register_instrument(HARNESS)
    baton.register_job("held", sheets, deps or {})
    return baton


def _limit(baton: BatonCore, wait: float = 86_400.0) -> None:
    baton._handle_rate_limit_hit(
        RateLimitHit(instrument=HARNESS, model=MODEL, wait_seconds=wait, job_id="held", sheet_num=1)
    )


# ---------------------------------------------------------------------------
# What "held by a rate limit" means
# ---------------------------------------------------------------------------


def test_job_with_every_ready_sheet_limited_and_nothing_in_flight_is_held() -> None:
    baton = _baton({1: _sheet(1), 2: _sheet(2)}, {2: [1]})

    assert baton.is_job_held_by_rate_limit("held") is False
    _limit(baton)

    assert baton.is_job_held_by_rate_limit("held") is True


def test_job_with_a_sheet_in_flight_is_not_held() -> None:
    sheets = {1: _sheet(1), 2: _sheet(2, BatonSheetStatus.IN_PROGRESS)}
    sheets[2].instrument_name = "other"
    baton = _baton(sheets)
    baton.register_instrument("other")
    _limit(baton)

    assert baton.is_job_held_by_rate_limit("held") is False


def test_job_with_a_ready_sheet_on_a_free_route_is_not_held() -> None:
    sheets = {1: _sheet(1), 2: _sheet(2)}
    sheets[2].instrument_name = "other"
    baton = _baton(sheets)
    baton.register_instrument("other")
    _limit(baton)

    assert baton.is_job_held_by_rate_limit("held") is False


def test_job_waiting_on_a_retry_timer_is_not_held() -> None:
    baton = _baton({1: _sheet(1), 2: _sheet(2, BatonSheetStatus.RETRY_SCHEDULED)})
    _limit(baton)

    assert baton.is_job_held_by_rate_limit("held") is False


def test_finished_job_and_unknown_job_are_not_held() -> None:
    baton = _baton({1: _sheet(1, BatonSheetStatus.COMPLETED)})
    _limit(baton)

    assert baton.is_job_held_by_rate_limit("held") is False
    assert baton.is_job_held_by_rate_limit("no-such-job") is False


def test_hold_ends_when_the_limit_expires() -> None:
    baton = _baton({1: _sheet(1)})
    _limit(baton)
    assert baton.is_job_held_by_rate_limit("held") is True

    baton._handle_rate_limit_expired(RateLimitExpired(instrument=HARNESS, model=MODEL))

    assert baton.is_job_held_by_rate_limit("held") is False


def test_sheet_waiting_for_a_stated_reset_counts_as_held() -> None:
    """An in-flight sheet moved to WAITING by the limit is held, not running."""
    sheets = {1: _sheet(1, BatonSheetStatus.DISPATCHED)}
    baton = _baton(sheets)
    _limit(baton)
    assert sheets[1].status is BatonSheetStatus.WAITING

    assert baton.is_job_held_by_rate_limit("held") is True


# ---------------------------------------------------------------------------
# The ceiling
# ---------------------------------------------------------------------------


def _manager(
    tmp_path: Path, clock: MutableClock, ceiling: float, monkeypatch: pytest.MonkeyPatch
) -> JobManager:
    monkeypatch.setattr(JobManager, "_HOLD_AWARE_SAMPLE_SECONDS", 0.02)
    config = DaemonConfig(
        state_db_path=tmp_path / "jobs.db",
        observer={"enabled": False},
        learning={"enabled": False},
    ).model_copy(update={"job_timeout_seconds": ceiling})
    return JobManager(config, wall_clock=clock, monotonic_clock=clock)


class _Adapter:
    """The one question the ceiling asks the baton, and a way to wait for it to be asked."""

    def __init__(self) -> None:
        self.held = False
        self._asked = asyncio.Event()

    def is_job_held_by_rate_limit(self, job_id: str) -> bool:
        self._asked.set()
        return self.held

    async def sampled(self) -> None:
        """Return once the watchdog has asked again, so it has seen the current state."""
        self._asked.clear()
        await asyncio.wait_for(self._asked.wait(), timeout=5.0)


async def _start(
    tmp_path: Path,
    clock: MutableClock,
    monkeypatch: pytest.MonkeyPatch,
    execution: asyncio.Event | None,
) -> tuple[JobManager, _Adapter, JobMeta, asyncio.Task[None]]:
    manager = _manager(tmp_path, clock, 100.0, monkeypatch)
    adapter = _Adapter()
    manager._baton_adapter = adapter  # type: ignore[assignment]
    await manager._registry.open()
    meta = JobMeta(job_id="held", config_path=tmp_path / "s.yaml", workspace=tmp_path / "w")
    manager._job_meta["held"] = meta
    await manager._registry.register_job("held", tmp_path / "s.yaml", tmp_path / "w")

    async def run() -> None:
        await (execution or asyncio.Event()).wait()

    task = asyncio.create_task(manager._run_managed_task("held", run()))
    await adapter.sampled()
    return manager, adapter, meta, task


@pytest.mark.asyncio
async def test_a_job_held_by_a_rate_limit_outlives_the_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run 10 s, held for five ceilings, run 10 s more: 20 s charged, job completes."""
    clock = MutableClock()
    released = asyncio.Event()
    manager, adapter, meta, task = await _start(tmp_path, clock, monkeypatch, released)
    try:
        clock.value += 10.0
        adapter.held = True
        await adapter.sampled()
        clock.value += 500.0
        await adapter.sampled()
        await adapter.sampled()
        assert not task.done(), meta.error_message
        adapter.held = False
        await adapter.sampled()
        clock.value += 10.0
        released.set()
        await asyncio.wait_for(task, timeout=5.0)

        assert meta.status is DaemonJobStatus.COMPLETED, meta.error_message
        assert meta.running_seconds == pytest.approx(20.0)
    finally:
        await manager._registry.close()


@pytest.mark.asyncio
async def test_time_run_before_and_after_a_hold_still_reaches_the_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = MutableClock()
    manager, adapter, meta, task = await _start(tmp_path, clock, monkeypatch, None)
    try:
        clock.value += 60.0
        adapter.held = True
        await adapter.sampled()
        clock.value += 500.0
        await adapter.sampled()
        adapter.held = False
        await adapter.sampled()
        assert not task.done(), "60 s charged of 100"
        clock.value += 60.0
        await asyncio.wait_for(task, timeout=5.0)

        assert meta.status is DaemonJobStatus.FAILED
        assert meta.terminal_reason == "timed_out"
    finally:
        await manager._registry.close()


@pytest.mark.asyncio
async def test_status_shows_the_charge_stopped_while_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = MutableClock()
    released = asyncio.Event()
    manager, adapter, _meta, task = await _start(tmp_path, clock, monkeypatch, released)
    try:
        clock.value += 10.0
        adapter.held = True
        await adapter.sampled()
        clock.value += 500.0

        held = await manager._merge_deadline_status("held", {})
        assert held["running_seconds"] == pytest.approx(10.0)
        assert held["deadline"]["charge_held_by"] == "rate_limit"
        assert held["deadline"]["effective_remaining_seconds"] == pytest.approx(90.0)

        adapter.held = False
        await adapter.sampled()
        charged = await manager._merge_deadline_status("held", {})
        assert "charge_held_by" not in charged["deadline"]
        released.set()
        await asyncio.wait_for(task, timeout=5.0)
    finally:
        await manager._registry.close()


@pytest.mark.asyncio
async def test_a_baton_that_cannot_answer_leaves_the_job_charged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ceiling must keep working: an unreadable hold reads as not held."""
    clock = MutableClock()
    manager, adapter, meta, task = await _start(tmp_path, clock, monkeypatch, None)
    try:

        def broken(job_id: str) -> bool:
            raise RuntimeError("baton state unreadable")

        adapter.is_job_held_by_rate_limit = broken  # type: ignore[method-assign]
        clock.value += 150.0
        await asyncio.wait_for(task, timeout=5.0)

        assert meta.status is DaemonJobStatus.FAILED
        assert meta.terminal_reason == "timed_out"
    finally:
        await manager._registry.close()
