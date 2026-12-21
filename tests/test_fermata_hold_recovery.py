"""A composer-decision hold (FERMATA) holds the whole job, live and after recovery.

Live: a sheet that exhausts its retries with escalation on enters FERMATA and
the baton closes the job's dispatch gate (``job.paused``), so no sibling sheet
runs while the composer decides. The checkpoint keeps the sheet's FERMATA but
carries no job-level pause, so ``recover_job`` rebuilt the job with the gate
open and a sibling sheet dispatched while the decision was still owed.
"""

from __future__ import annotations

from pathlib import Path

from marianne.core.checkpoint import CheckpointState, SheetState, SheetStatus
from marianne.core.sheet import Sheet
from marianne.daemon.baton.adapter import BatonAdapter
from marianne.daemon.baton.core import BatonCore
from marianne.daemon.baton.events import EscalationResolved, SheetAttemptResult
from marianne.daemon.baton.state import BatonSheetStatus, SheetExecutionState

JOB = "held-job"


def _sheet(num: int) -> Sheet:
    return Sheet(
        num=num,
        movement=1,
        voice=None,
        voice_count=1,
        workspace=Path("/tmp/fermata-hold-ws"),
        instrument_name="claude-code",
        prompt_template="p",
        timeout_seconds=60.0,
    )


def _checkpoint(statuses: dict[int, SheetStatus]) -> CheckpointState:
    return CheckpointState(
        job_id=JOB,
        job_name=JOB,
        total_sheets=len(statuses),
        sheets={
            num: SheetState(
                sheet_num=num,
                status=status,
                fermata_reason="retry budget exhausted" if status is SheetStatus.FERMATA else None,
            )
            for num, status in statuses.items()
        },
    )


def _recovered(statuses: dict[int, SheetStatus]) -> BatonAdapter:
    adapter = BatonAdapter()
    adapter.recover_job(
        JOB,
        [_sheet(num) for num in statuses],
        {num: [] for num in statuses},
        _checkpoint(statuses),
        escalation_enabled=True,
    )
    return adapter


async def _live_fermata_job() -> BatonCore:
    baton = BatonCore()
    sheets = {
        1: SheetExecutionState(sheet_num=1, instrument_name="claude-code", max_retries=0),
        2: SheetExecutionState(sheet_num=2, instrument_name="claude-code", max_retries=0),
    }
    baton.register_job(JOB, sheets, {}, escalation_enabled=True)
    await baton.handle_event(
        SheetAttemptResult(
            job_id=JOB,
            sheet_num=1,
            instrument_name="claude-code",
            attempt=1,
            execution_success=False,
            error_classification="EXECUTION_ERROR",
        )
    )
    return baton


async def test_live_job_holds_its_siblings_while_a_sheet_waits_for_the_composer() -> None:
    """Characterisation: what the recovered job must match. Passes before the fix."""
    baton = await _live_fermata_job()

    assert baton.get_sheet_state(JOB, 1).status is BatonSheetStatus.FERMATA  # type: ignore[union-attr]
    assert baton.is_job_paused(JOB) is True
    assert baton.get_ready_sheets(JOB) == []


def test_recovered_job_holds_its_siblings_while_a_sheet_waits_for_the_composer() -> None:
    adapter = _recovered({1: SheetStatus.FERMATA, 2: SheetStatus.PENDING})
    baton = adapter._baton

    assert baton.get_sheet_state(JOB, 1).status is BatonSheetStatus.FERMATA  # type: ignore[union-attr]
    assert baton.get_ready_sheets(JOB) == [], "a sibling would dispatch under an owed decision"
    assert baton.is_job_paused(JOB) is True
    assert baton.get_job_pause_reason(JOB) == "escalation_needed"


async def test_a_composer_decision_releases_the_recovered_hold() -> None:
    adapter = _recovered({1: SheetStatus.FERMATA, 2: SheetStatus.PENDING})
    baton = adapter._baton

    await baton.handle_event(
        EscalationResolved(
            job_id=JOB,
            sheet_num=1,
            decision="retry",
            event_generation=baton.get_job_generation(JOB),
        )
    )

    assert baton.is_job_paused(JOB) is False
    assert {s.sheet_num for s in baton.get_ready_sheets(JOB)} == {1, 2}


def test_recovered_job_with_two_held_sheets_stays_held_until_both_are_decided() -> None:
    adapter = _recovered(
        {1: SheetStatus.FERMATA, 2: SheetStatus.FERMATA, 3: SheetStatus.PENDING}
    )

    assert adapter._baton.get_ready_sheets(JOB) == []


def test_control_recovered_job_with_no_held_sheet_dispatches_as_before() -> None:
    """The ordinary restart: an interrupted sheet and a pending one are both ready."""
    adapter = _recovered({1: SheetStatus.IN_PROGRESS, 2: SheetStatus.PENDING})
    baton = adapter._baton

    assert baton.is_job_paused(JOB) is False
    assert {s.sheet_num for s in baton.get_ready_sheets(JOB)} == {1, 2}


def test_recovered_job_whose_held_sheet_is_decided_dispatches() -> None:
    """A FERMATA sheet that was already resolved (now PENDING/COMPLETED) holds nothing."""
    adapter = _recovered({1: SheetStatus.COMPLETED, 2: SheetStatus.PENDING})

    assert adapter._baton.is_job_paused(JOB) is False
    assert [s.sheet_num for s in adapter._baton.get_ready_sheets(JOB)] == [2]
