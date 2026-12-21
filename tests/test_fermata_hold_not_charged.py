"""A job waiting for a composer's decision does not spend ``job_timeout_seconds``.

The budget is RUNNING time. A sheet at FERMATA closes the job's dispatch gate,
but the job's status stays RUNNING, so the ceiling's watchdog kept charging
while a person decided; its docstrings promised that "a PAUSED or FERMATA hold
never spends it" (GH #504). This is the second hold reason beside the rate
limit (GH #641): same sampling, same stopped charge, a different reason.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from marianne.core.checkpoint import CheckpointState, SheetState, SheetStatus
from marianne.core.sheet import Sheet
from marianne.daemon.baton.adapter import BatonAdapter
from marianne.daemon.baton.core import BatonCore
from marianne.daemon.baton.events import PauseJob
from marianne.daemon.baton.state import BatonSheetStatus, SheetExecutionState
from marianne.daemon.config import DaemonConfig
from marianne.daemon.manager import DaemonJobStatus, JobManager, JobMeta
from marianne.daemon.manager import _charged_running_seconds as manager_charge

HARNESS = "harness"


class MutableClock:
    def __init__(self, value: float = 1_000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


def _sheet(num: int, status: BatonSheetStatus = BatonSheetStatus.PENDING) -> SheetExecutionState:
    return SheetExecutionState(sheet_num=num, instrument_name=HARNESS, max_retries=1, status=status)


def _baton(sheets: dict[int, SheetExecutionState], deps: dict[int, list[int]] | None = None):
    baton = BatonCore()
    baton.register_instrument(HARNESS)
    baton.register_job("held", sheets, deps or {})
    return baton


def _hold(baton: BatonCore, sheet_num: int = 1) -> None:
    """Enter FERMATA the way the baton does when a sheet exhausts its retries."""
    job = baton._jobs["held"]
    job.sheets[sheet_num].status = BatonSheetStatus.FERMATA
    job.paused = True


# ---------------------------------------------------------------------------
# What "held for a composer's decision" means
# ---------------------------------------------------------------------------


def test_job_whose_only_runnable_work_waits_at_fermata_is_held() -> None:
    baton = _baton({1: _sheet(1), 2: _sheet(2)})
    assert baton.is_job_held_for_composer("held") is False
    _hold(baton)

    assert baton.is_job_held_for_composer("held") is True
    assert baton.is_job_held_by_rate_limit("held") is False


@pytest.mark.parametrize(
    "moving",
    [
        BatonSheetStatus.DISPATCHED,
        BatonSheetStatus.IN_PROGRESS,
        BatonSheetStatus.RETRY_SCHEDULED,
    ],
)
def test_job_with_a_sibling_in_flight_is_not_held(moving: BatonSheetStatus) -> None:
    baton = _baton({1: _sheet(1), 2: _sheet(2, moving)})
    _hold(baton)

    assert baton.is_job_held_for_composer("held") is False


def test_job_whose_musician_is_still_running_is_not_held() -> None:
    """Task authority, not the sheet's label, says whether something is in flight."""
    baton = _baton({1: _sheet(1), 2: _sheet(2, BatonSheetStatus.COMPLETED)})
    _hold(baton)
    live = {("held", 2)}
    baton.set_active_execution_probe(lambda job_id, num: (job_id, num) in live)
    assert baton.is_job_held_for_composer("held") is False

    live.clear()
    assert baton.is_job_held_for_composer("held") is True


def test_job_with_no_sheet_at_fermata_is_not_held() -> None:
    baton = _baton({1: _sheet(1), 2: _sheet(2)})
    baton._jobs["held"].paused = True  # paused for some other reason

    assert baton.is_job_held_for_composer("held") is False


def test_job_whose_gate_is_open_is_not_held() -> None:
    """A FERMATA sheet beside an open gate lets siblings run: that job is working."""
    baton = _baton({1: _sheet(1, BatonSheetStatus.FERMATA), 2: _sheet(2)})
    baton._jobs["held"].paused = False

    assert baton.is_job_held_for_composer("held") is False


def test_a_job_the_operator_paused_is_not_held_for_the_composer() -> None:
    """An operator pause is its own status (PAUSED) and is accounted for there."""
    baton = _baton({1: _sheet(1), 2: _sheet(2)})
    _hold(baton)
    baton._handle_pause_job(PauseJob(job_id="held"))

    assert baton.is_job_held_for_composer("held") is False


def test_a_job_whose_flow_is_busy_is_not_held() -> None:
    """A flow still deciding (facts awaited) can move the job: it is not waiting on a person."""
    from marianne.core.flow_state import FlowState, LoopRunState
    from marianne.daemon.baton.flow import FlowEngine, FlowPlan

    baton = _baton({1: _sheet(1), 2: _sheet(2)})
    _hold(baton)
    flow = FlowEngine("held", FlowPlan({}, {}, {}), FlowState())
    flow.state.loops["1-2"] = LoopRunState(span="1-2", index_name="i", phase="awaiting_facts")
    baton._jobs["held"].flow = flow
    assert flow.busy() is True

    assert baton.is_job_held_for_composer("held") is False

    flow.state.loops["1-2"].phase = "running"
    assert flow.busy() is False
    assert baton.is_job_held_for_composer("held") is True


def test_unknown_job_is_not_held() -> None:
    assert BatonCore().is_job_held_for_composer("no-such-job") is False


def test_hold_ends_when_the_composer_decides() -> None:
    from marianne.daemon.baton.events import EscalationResolved

    baton = _baton({1: _sheet(1), 2: _sheet(2)})
    _hold(baton)
    assert baton.is_job_held_for_composer("held") is True

    baton._handle_escalation_resolved(
        EscalationResolved(job_id="held", sheet_num=1, decision="retry")
    )

    assert baton.is_job_held_for_composer("held") is False


def test_a_recovered_job_with_a_sheet_at_fermata_is_held() -> None:
    """The door the reviewer used: through the real ``recover_job``."""
    statuses = {1: SheetStatus.FERMATA, 2: SheetStatus.PENDING}
    adapter = BatonAdapter()
    adapter.recover_job(
        "held",
        [
            Sheet(
                num=num,
                movement=1,
                voice=None,
                voice_count=1,
                workspace=Path("/tmp/fermata-hold-ws"),
                instrument_name="claude-code",
                prompt_template="p",
                timeout_seconds=60.0,
            )
            for num in statuses
        ],
        {num: [] for num in statuses},
        CheckpointState(
            job_id="held",
            job_name="held",
            total_sheets=2,
            sheets={
                num: SheetState(
                    sheet_num=num,
                    status=status,
                    fermata_reason="retry budget exhausted"
                    if status is SheetStatus.FERMATA
                    else None,
                )
                for num, status in statuses.items()
            },
        ),
        escalation_enabled=True,
    )

    assert adapter.is_job_held_for_composer("held") is True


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
    """The two questions the ceiling asks the baton, and a way to wait for them."""

    def __init__(self) -> None:
        self.rate_limited = False
        self.composer = False
        self._asked = asyncio.Event()

    def is_job_held_by_rate_limit(self, job_id: str) -> bool:
        self._asked.set()
        return self.rate_limited

    def is_job_held_for_composer(self, job_id: str) -> bool:
        self._asked.set()
        return self.composer

    async def sampled(self) -> None:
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
async def test_a_job_waiting_for_a_composer_outlives_the_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run 10 s, wait five ceilings for a person, run 10 s more: 20 s charged."""
    clock = MutableClock()
    released = asyncio.Event()
    manager, adapter, meta, task = await _start(tmp_path, clock, monkeypatch, released)
    try:
        clock.value += 10.0
        adapter.composer = True
        await adapter.sampled()
        clock.value += 500.0
        await adapter.sampled()
        await adapter.sampled()
        assert not task.done(), meta.error_message
        adapter.composer = False
        await adapter.sampled()
        clock.value += 10.0
        released.set()
        await asyncio.wait_for(task, timeout=5.0)

        assert meta.status is DaemonJobStatus.COMPLETED, meta.error_message
        assert meta.running_seconds == pytest.approx(20.0)
    finally:
        await manager._registry.close()


@pytest.mark.asyncio
async def test_time_run_before_and_after_the_wait_still_reaches_the_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = MutableClock()
    manager, adapter, meta, task = await _start(tmp_path, clock, monkeypatch, None)
    try:
        clock.value += 60.0
        adapter.composer = True
        await adapter.sampled()
        clock.value += 500.0
        await adapter.sampled()
        adapter.composer = False
        await adapter.sampled()
        assert not task.done(), "60 s charged of 100"
        clock.value += 60.0
        await asyncio.wait_for(task, timeout=5.0)

        assert meta.status is DaemonJobStatus.FAILED
        assert meta.terminal_reason == "timed_out"
    finally:
        await manager._registry.close()


@pytest.mark.asyncio
async def test_a_wait_for_the_composer_that_follows_a_rate_limit_hold_stays_uncharged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One unbroken stopped charge across two reasons: the reason changes, the charge stays off."""
    clock = MutableClock()
    manager, adapter, meta, task = await _start(tmp_path, clock, monkeypatch, None)
    try:
        clock.value += 10.0
        adapter.rate_limited = True
        await adapter.sampled()
        clock.value += 500.0
        adapter.rate_limited = False
        adapter.composer = True
        await adapter.sampled()
        clock.value += 500.0
        await adapter.sampled()

        assert not task.done(), meta.error_message
        held = await manager._merge_deadline_status("held", {})
        assert held["deadline"]["charge_held_by"] == "composer_decision"
        assert held["running_seconds"] == pytest.approx(10.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        await manager._registry.close()


@pytest.mark.asyncio
async def test_status_shows_the_charge_stopped_while_waiting_for_a_composer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = MutableClock()
    released = asyncio.Event()
    manager, adapter, _meta, task = await _start(tmp_path, clock, monkeypatch, released)
    try:
        clock.value += 10.0
        adapter.composer = True
        await adapter.sampled()
        clock.value += 500.0

        held = await manager._merge_deadline_status("held", {})
        assert held["running_seconds"] == pytest.approx(10.0)
        assert held["deadline"]["charge_held_by"] == "composer_decision"
        assert held["deadline"]["effective_remaining_seconds"] == pytest.approx(90.0)

        adapter.composer = False
        await adapter.sampled()
        charged = await manager._merge_deadline_status("held", {})
        assert "charge_held_by" not in charged["deadline"]
        released.set()
        await asyncio.wait_for(task, timeout=5.0)
    finally:
        await manager._registry.close()


@pytest.mark.asyncio
async def test_the_watchdog_asks_the_real_baton_adapter_about_a_recovered_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end through the manager's sampler and the production adapter."""
    clock = MutableClock()
    manager = _manager(tmp_path, clock, 100.0, monkeypatch)
    adapter = BatonAdapter()
    adapter._baton.register_instrument(HARNESS)
    adapter._baton.register_job(
        "held", {1: _sheet(1, BatonSheetStatus.FERMATA), 2: _sheet(2)}, {}
    )
    adapter._baton._jobs["held"].paused = True
    manager._baton_adapter = adapter
    meta = JobMeta(
        job_id="held",
        config_path=tmp_path / "s.yaml",
        workspace=tmp_path / "w",
        status=DaemonJobStatus.RUNNING,
        running_started_at=clock.value,
    )

    manager._sample_rate_limit_hold("held", meta, clock.value)
    clock.value += 500.0

    assert meta.held_since is not None
    assert manager_charge(meta, clock.value) == pytest.approx(0.0)


def test_a_scheduled_tick_is_charged_through_a_wait_for_the_composer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``wall_deadline_at`` keeps a strict wall-clock bound (GH #435): never held."""
    clock = MutableClock()
    manager = _manager(tmp_path, clock, 100.0, monkeypatch)
    adapter = _Adapter()
    adapter.composer = True
    manager._baton_adapter = adapter  # type: ignore[assignment]
    meta = JobMeta(
        job_id="held",
        config_path=tmp_path / "s.yaml",
        workspace=tmp_path / "w",
        submitted_at=clock.value,
        status=DaemonJobStatus.RUNNING,
        running_started_at=clock.value,
        max_wall_seconds=10_000.0,
        wall_deadline_at=clock.value + 10_000.0,
    )

    manager._sample_rate_limit_hold("held", meta, clock.value)
    clock.value += 40.0

    assert meta.held_since is None
    assert manager_charge(meta, clock.value) == pytest.approx(40.0)


def test_a_baton_that_cannot_answer_about_the_composer_leaves_the_job_charged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = MutableClock()
    manager = _manager(tmp_path, clock, 100.0, monkeypatch)
    adapter = _Adapter()

    def broken(job_id: str) -> bool:
        raise RuntimeError("baton state unreadable")

    adapter.is_job_held_for_composer = broken  # type: ignore[method-assign]
    manager._baton_adapter = adapter  # type: ignore[assignment]
    meta = JobMeta(
        job_id="held",
        config_path=tmp_path / "s.yaml",
        workspace=tmp_path / "w",
        status=DaemonJobStatus.RUNNING,
        running_started_at=clock.value,
    )

    manager._sample_rate_limit_hold("held", meta, clock.value)
    clock.value += 40.0

    assert meta.held_since is None
    assert manager_charge(meta, clock.value) == pytest.approx(40.0)


def test_an_answer_that_is_not_a_bool_is_not_a_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A test double that answers with a mock is not a hold: only ``True`` is."""
    from unittest.mock import MagicMock

    clock = MutableClock()
    manager = _manager(tmp_path, clock, 100.0, monkeypatch)
    manager._baton_adapter = MagicMock()
    meta = JobMeta(
        job_id="held",
        config_path=tmp_path / "s.yaml",
        workspace=tmp_path / "w",
        status=DaemonJobStatus.RUNNING,
        running_started_at=clock.value,
    )

    manager._sample_rate_limit_hold("held", meta, clock.value)
    clock.value += 40.0

    assert meta.held_since is None
    assert manager_charge(meta, clock.value) == pytest.approx(40.0)


def test_each_unreadable_hold_question_is_logged_once_per_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken composer question is logged even after the rate-limit question failed first."""
    from marianne.daemon import manager as manager_module

    clock = MutableClock()
    manager = _manager(tmp_path, clock, 100.0, monkeypatch)
    adapter = _Adapter()

    def broken(job_id: str) -> bool:
        raise RuntimeError("baton state unreadable")

    adapter.is_job_held_by_rate_limit = broken  # type: ignore[method-assign]
    adapter.is_job_held_for_composer = broken  # type: ignore[method-assign]
    manager._baton_adapter = adapter  # type: ignore[assignment]
    meta = JobMeta(
        job_id="held",
        config_path=tmp_path / "s.yaml",
        workspace=tmp_path / "w",
        status=DaemonJobStatus.RUNNING,
        running_started_at=clock.value,
    )
    warnings: list[str] = []
    monkeypatch.setattr(
        manager_module._logger, "warning", lambda event, **kw: warnings.append(event)
    )

    for _ in range(5):
        manager._sample_rate_limit_hold("held", meta, clock.value)

    assert warnings == ["job.rate_limit_hold_unreadable", "job.composer_hold_unreadable"]
    assert meta.held_since is None


# ---------------------------------------------------------------------------
# mzt status says so in words
# ---------------------------------------------------------------------------


def _status_result(charge_held_by: str) -> dict[str, object]:
    state = CheckpointState(
        job_id="held",
        job_name="held",
        total_sheets=1,
        sheets={1: SheetState(sheet_num=1)},
    )
    result: dict[str, object] = state.model_dump(mode="json")
    result["deadline"] = {
        "daemon_limit_seconds": 100.0,
        "effective_remaining_seconds": 90.0,
        "elapsed_seconds": 510.0,
        "charge_held_by": charge_held_by,
    }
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


def test_status_says_the_job_timeout_waits_for_the_composer() -> None:
    text = " ".join(_mzt_status(_status_result("composer_decision")).split())

    assert "Job timeout: not charged while waiting for a composer decision" in text


def test_status_without_a_checkpoint_says_the_job_timeout_waits_for_the_composer() -> None:
    meta: dict[str, object] = {
        "job_id": "held",
        "status": "running",
        "config_path": "s.yaml",
        "deadline": {
            "daemon_limit_seconds": 100.0,
            "effective_remaining_seconds": 90.0,
            "elapsed_seconds": 510.0,
            "charge_held_by": "composer_decision",
        },
    }

    text = " ".join(_mzt_status(meta).split())

    assert "Job timeout: not charged while waiting for a composer decision" in text


def test_status_says_what_to_do_about_a_wait_for_the_composer() -> None:
    """Nothing times the wait out: the line names the two ways it ends."""
    text = " ".join(_mzt_status(_status_result("composer_decision")).split())

    assert "`mzt resolve`" in text
    assert "`mzt cancel`" in text
    assert "nothing times" in text


def test_status_gives_no_instruction_for_a_rate_limit_wait() -> None:
    """A rate limit ends on its own; the instruction belongs to the composer wait only."""
    text = " ".join(_mzt_status(_status_result("rate_limit")).split())

    assert "mzt resolve" not in text
    assert "mzt cancel" not in text
