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
from marianne.daemon.manager import _charged_running_seconds as manager_charge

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


def test_job_whose_musician_is_still_running_is_not_held() -> None:
    """A limit relabels in-flight sheets WAITING while their musicians still run.

    Task authority, not the label, says whether something is in flight: a
    musician still working (and spending) must keep the job charged.
    """
    sheets = {
        1: _sheet(1, BatonSheetStatus.IN_PROGRESS),
        2: _sheet(2, BatonSheetStatus.IN_PROGRESS),
    }
    baton = _baton(sheets)
    live = {("held", 2)}
    baton.set_active_execution_probe(lambda job_id, num: (job_id, num) in live)
    _limit(baton)
    assert [s.status for s in sheets.values()] == [BatonSheetStatus.WAITING] * 2

    assert baton.is_job_held_by_rate_limit("held") is False

    live.clear()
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


# ---------------------------------------------------------------------------
# mzt status carries the deadline to the person reading it
# ---------------------------------------------------------------------------


def _status_result(charge_held_by: str | None) -> dict[str, object]:
    from marianne.core.checkpoint import CheckpointState, JobStatus, SheetState

    state = CheckpointState(
        job_id="held",
        job_name="held",
        total_sheets=1,
        status=JobStatus.RUNNING,
        sheets={1: SheetState(sheet_num=1)},
    )
    result: dict[str, object] = state.model_dump(mode="json")
    deadline: dict[str, object] = {
        "daemon_limit_seconds": 100.0,
        "effective_remaining_seconds": 90.0,
        "elapsed_seconds": 510.0,
    }
    if charge_held_by is not None:
        deadline["charge_held_by"] = charge_held_by
    result["deadline"] = deadline
    return result


def _mzt_status(result: dict[str, object], *args: str) -> str:
    from unittest.mock import AsyncMock, patch

    from typer.testing import CliRunner

    from marianne.cli import app

    with patch(
        "marianne.daemon.detect.try_daemon_route",
        new=AsyncMock(return_value=(True, result)),
    ):
        out = CliRunner().invoke(app, ["status", "held", *args])
    assert out.exit_code == 0, out.stdout
    return out.stdout


def test_status_json_carries_the_deadline() -> None:
    import json

    data = json.loads(_mzt_status(_status_result("rate_limit"), "--json"))

    assert data["deadline"]["charge_held_by"] == "rate_limit"
    assert data["deadline"]["effective_remaining_seconds"] == 90.0


def test_status_says_when_the_job_timeout_is_not_being_charged() -> None:
    text = " ".join(_mzt_status(_status_result("rate_limit")).split())

    assert "Job timeout: not charged while waiting for a rate limit" in text


def test_status_says_nothing_about_the_timeout_while_it_is_charged() -> None:
    text = _mzt_status(_status_result(None))

    assert "not charged" not in text


# ---------------------------------------------------------------------------
# A recurring tick's window is wall-clock: a hold does not stop it, and status
# must not say that it does
# ---------------------------------------------------------------------------


def _tick_meta(tmp_path: Path, clock: MutableClock) -> JobMeta:
    return JobMeta(
        job_id="held",
        config_path=tmp_path / "s.yaml",
        workspace=tmp_path / "w",
        submitted_at=clock.value,
        status=DaemonJobStatus.RUNNING,
        running_started_at=clock.value,
        max_wall_seconds=10_000.0,
        wall_deadline_at=clock.value + 10_000.0,
    )


def test_a_scheduled_tick_is_charged_through_a_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``wall_deadline_at`` keeps a strict wall-clock bound (GH #435).

    The outer bound of a tick ignores holds, so the charge must not stop
    either: a stopped charge beside a running wall clock would be two answers
    to one question.
    """
    clock = MutableClock()
    manager = _manager(tmp_path, clock, 100.0, monkeypatch)
    adapter = _Adapter()
    adapter.held = True
    manager._baton_adapter = adapter  # type: ignore[assignment]
    meta = _tick_meta(tmp_path, clock)

    manager._sample_rate_limit_hold("held", meta, clock.value)
    clock.value += 40.0
    manager._sample_rate_limit_hold("held", meta, clock.value)

    assert meta.held_since is None
    assert manager_charge(meta, clock.value) == pytest.approx(40.0)


@pytest.mark.asyncio
async def test_a_scheduled_tick_is_never_shown_as_not_charged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Status must not tell the operator a tick is safe when its window is running out."""
    clock = MutableClock()
    manager = _manager(tmp_path, clock, 100.0, monkeypatch)
    adapter = _Adapter()
    adapter.held = True
    manager._baton_adapter = adapter  # type: ignore[assignment]
    meta = _tick_meta(tmp_path, clock)
    manager._job_meta["held"] = meta
    manager._sample_rate_limit_hold("held", meta, clock.value)
    clock.value += 40.0

    status = await manager._merge_deadline_status("held", {})

    assert "charge_held_by" not in status["deadline"]
    assert status["running_seconds"] == pytest.approx(40.0)


def test_one_shot_control_the_same_samples_open_a_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control for the two tests above: without a tick deadline the hold opens."""
    clock = MutableClock()
    manager = _manager(tmp_path, clock, 100.0, monkeypatch)
    adapter = _Adapter()
    adapter.held = True
    manager._baton_adapter = adapter  # type: ignore[assignment]
    meta = _tick_meta(tmp_path, clock)
    meta.max_wall_seconds = None
    meta.wall_deadline_at = None

    manager._sample_rate_limit_hold("held", meta, clock.value)
    clock.value += 40.0

    assert meta.held_since is not None
    assert manager_charge(meta, clock.value) == pytest.approx(0.0)


def test_an_unreadable_hold_is_logged_once_per_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The watchdog samples every few seconds; one warning per job is enough."""
    from marianne.daemon import manager as manager_module

    clock = MutableClock()
    manager = _manager(tmp_path, clock, 100.0, monkeypatch)
    adapter = _Adapter()

    def broken(job_id: str) -> bool:
        raise RuntimeError("baton state unreadable")

    adapter.is_job_held_by_rate_limit = broken  # type: ignore[method-assign]
    manager._baton_adapter = adapter  # type: ignore[assignment]
    meta = _tick_meta(tmp_path, clock)
    meta.max_wall_seconds = None
    meta.wall_deadline_at = None
    warnings: list[str] = []
    monkeypatch.setattr(
        manager_module._logger, "warning", lambda event, **kw: warnings.append(event)
    )

    for _ in range(5):
        manager._sample_rate_limit_hold("held", meta, clock.value)

    assert warnings == ["job.rate_limit_hold_unreadable"]
    assert meta.held_since is None


# ---------------------------------------------------------------------------
# Found by the second-round review
# ---------------------------------------------------------------------------


def test_status_survives_a_hold_reason_it_does_not_know() -> None:
    """A newer conductor may name a reason this CLI has no words for; print it as written."""
    result = _status_result("some[/bold]reason")

    text = " ".join(_mzt_status(result).split())

    assert "Job timeout: not charged while some[/bold]reason" in text


def test_status_for_a_job_with_no_checkpoint_yet_shows_the_stopped_charge() -> None:
    """Before the first state write the conductor answers with job metadata only."""
    meta: dict[str, object] = {
        "job_id": "held",
        "status": "running",
        "config_path": "s.yaml",
        "deadline": {
            "daemon_limit_seconds": 100.0,
            "effective_remaining_seconds": 90.0,
            "elapsed_seconds": 510.0,
            "charge_held_by": "rate_limit",
        },
    }

    text = " ".join(_mzt_status(meta).split())

    assert "Job timeout: not charged while waiting for a rate limit" in text


def test_status_json_for_a_job_with_no_checkpoint_drops_a_malformed_deadline() -> None:
    import json

    meta: dict[str, object] = {
        "job_id": "held",
        "status": "running",
        "config_path": "s.yaml",
        "deadline": "not a deadline",
    }

    data = json.loads(_mzt_status(meta, "--json"))

    assert "deadline" not in data
    assert data["job_id"] == "held"
