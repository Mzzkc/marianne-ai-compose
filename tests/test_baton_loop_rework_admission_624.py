"""GH #624: a dead dispatch loop refuses admission before publishing work."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from marianne.core.config import JobConfig
from marianne.core.config.fleet import FleetConfig, FleetScoreEntry
from marianne.daemon import fleet
from marianne.daemon.fleet import FleetRecord
from marianne.daemon.manager import DaemonJobStatus
from marianne.daemon.types import JobRequest, JobResponse
from tests import test_baton_loop_survives_624 as rig_mod

rig = rig_mod.rig
running_rig = rig_mod.running_rig
_reap = rig_mod._reap_loop_tasks


def _score(tmp_path: Path, *, scheduled: bool = False) -> Path:
    source = Path(__file__).parent / "fixtures/test-daemon-job.yaml"
    score = tmp_path / "admitted.yaml"
    text = source.read_text().replace("test-daemon-job", "admitted")
    score.write_text(text + ("\nschedule:\n  interval: 1h\n" if scheduled else ""))
    return score


def _assert_refused(response: JobResponse, fault: str) -> None:
    assert response.status == "rejected", response
    assert fault in response.message, response.message
    assert "mzt restart" in response.message, response.message


@pytest.mark.parametrize("kind", ["ordinary", "fleet", "scheduled"])
async def test_faulted_conductor_refuses_submission_before_registration(
    running_rig: tuple[Any, Any, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    r, task, _ = running_rig
    score = _score(tmp_path, scheduled=kind == "scheduled")
    if kind == "fleet":
        score.write_text("type: fleet\nname: batch\nscores:\n  - path: member.yaml\n")
    fleet_submit = AsyncMock(return_value=JobResponse(job_id="batch", status="accepted"))
    monkeypatch.setattr(fleet, "submit_fleet", fleet_submit)
    controller = r.manager._recurrence_controller
    register = AsyncMock(wraps=controller.register)
    monkeypatch.setattr(controller, "register", register)
    await r.crash_loop()
    await rig_mod._until_task_settled(task)
    fault = r.manager.baton_loop_fault
    assert isinstance(fault, str)
    before = await r.manager._registry.list_jobs()
    jobs = dict(r.manager._jobs)
    response = await r.manager.submit_job(JobRequest(config_path=score, workspace=tmp_path / "ws"))
    # Assert admission first: baseline's subsequent cancellation is not refusal.
    _assert_refused(response, fault)
    assert not (await r.readiness())["accepting_work"]
    assert await r.manager._registry.list_jobs() == before
    assert r.manager._jobs == jobs
    fleet_submit.assert_not_awaited()
    register.assert_not_awaited()


@pytest.mark.parametrize("kind", ["single", "fleet", "schedule"])
async def test_faulted_conductor_refuses_resume_before_side_effects(
    running_rig: tuple[Any, Any, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    r, task, _ = running_rig
    job_id = "j1"
    controller = r.manager._recurrence_controller
    if kind == "fleet":
        job_id = "batch"
        cfg = FleetConfig(name=job_id, scores=[FleetScoreEntry(path="member.yaml")])
        r.manager._fleet_records[job_id] = FleetRecord(job_id, cfg, tmp_path / "fleet.yaml", {}, [])
    elif kind == "schedule":
        score = _score(tmp_path, scheduled=True)
        cfg = JobConfig.from_yaml(score)
        record = await controller.register(score, cfg)
        assert record is not None
        await controller.pause(record.schedule_id)
        job_id = record.schedule_id
    resume_schedule = AsyncMock(wraps=controller.resume)
    resume_fleet = AsyncMock(return_value={"resumed": {}, "rearmed": []})
    monkeypatch.setattr(controller, "resume", resume_schedule)
    monkeypatch.setattr(fleet, "resume_fleet", resume_fleet)
    await r.crash_loop()
    await rig_mod._until_task_settled(task)
    fault = r.manager.baton_loop_fault
    assert isinstance(fault, str)
    before = await r.manager._registry.list_jobs()
    schedules = await controller.describe()
    jobs = dict(r.manager._jobs)
    response = await r.manager.resume_job(job_id, no_reload=True)
    _assert_refused(response, fault)
    assert await r.manager._registry.list_jobs() == before
    assert await controller.describe() == schedules
    assert r.manager._jobs == jobs
    resume_fleet.assert_not_awaited()
    resume_schedule.assert_not_awaited()


async def test_faulted_conductor_does_not_activate_pending_jobs(
    running_rig: tuple[Any, Any, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r, task, _ = running_rig
    await r.crash_loop()
    await rig_mod._until_task_settled(task)
    meta = r.manager._job_meta["j1"]
    await r.manager._set_job_status("j1", DaemonJobStatus.PENDING)
    request = JobRequest(config_path=_score(tmp_path), workspace=tmp_path / "ws")
    r.manager._pending_jobs["j1"] = request
    called: list[str] = []

    async def no_execution(job_id: str, request: JobRequest) -> None:
        called.append(job_id)

    monkeypatch.setattr(r.manager, "_run_job_task", no_execution)
    await r.manager._start_pending_jobs()
    new_task = r.manager._jobs.get("j1")
    if new_task is not None:
        await rig_mod._until_task_settled(new_task)
    assert not called, "faulted conductor activated a pending job"
    assert meta.status is DaemonJobStatus.PENDING
    assert r.manager._pending_jobs["j1"] == request


async def test_fault_during_admission_preparation_refuses_before_registration(
    rig: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    score = _score(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    original = rig.manager._registry.get_job
    register = AsyncMock(wraps=rig.manager._registry.register_job)
    monkeypatch.setattr(rig.manager._registry, "register_job", register)

    async def paused_read(job_id: str) -> Any:
        entered.set()
        await release.wait()
        return await original(job_id)

    monkeypatch.setattr(rig.manager._registry, "get_job", paused_read)
    submission = asyncio.create_task(
        rig.manager.submit_job(JobRequest(config_path=score, workspace=tmp_path / "ws"))
    )
    try:
        await asyncio.wait_for(entered.wait(), 20)
        await rig.crash_loop()
        release.set()
        response = await asyncio.wait_for(submission, 20)
        _assert_refused(response, rig.manager.baton_loop_fault)
        register.assert_not_awaited()
        assert not rig.manager._jobs
        assert not rig.manager._job_admission_reservations
    finally:
        release.set()
        if not submission.done():
            submission.cancel()
        await asyncio.gather(submission, return_exceptions=True)


async def test_fault_while_schedule_prepares_does_not_publish_a_timer(
    rig: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    score = _score(tmp_path, scheduled=True)
    controller = rig.manager._recurrence_controller
    original = controller._load_score
    entered, release = asyncio.Event(), asyncio.Event()

    async def paused_load(path: Path) -> Any:
        result = await original(path)
        entered.set()
        await release.wait()
        return result

    monkeypatch.setattr(controller, "_load_score", paused_load)
    submission = asyncio.create_task(
        rig.manager.submit_job(JobRequest(config_path=score, workspace=tmp_path / "ws"))
    )
    try:
        await asyncio.wait_for(entered.wait(), 20)
        await rig.crash_loop()
        release.set()
        response = await asyncio.wait_for(submission, 20)
        _assert_refused(response, rig.manager.baton_loop_fault)
        assert await controller.describe() == []
        assert await rig.manager._registry.list_jobs() == []
        assert not rig.manager._job_admission_reservations
        assert not rig.manager._schedule_admission_reservations
    finally:
        release.set()
        if not submission.done():
            submission.cancel()
        await asyncio.gather(submission, return_exceptions=True)


async def test_fault_during_resume_lookup_does_not_rearm_schedule(
    rig: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from marianne.daemon.manager import JobManager

    score = _score(tmp_path, scheduled=True)
    controller = rig.manager._recurrence_controller
    record = await controller.register(score, JobConfig.from_yaml(score))
    assert record is not None
    await controller.pause(record.schedule_id)
    original = JobManager._schedule_for_job
    entered, release = asyncio.Event(), asyncio.Event()

    async def paused_lookup(manager: Any, job_id: str) -> Any:
        result = await original(manager, job_id)
        entered.set()
        await release.wait()
        return result

    monkeypatch.setattr(JobManager, "_schedule_for_job", paused_lookup)
    resume = AsyncMock(wraps=controller.resume)
    monkeypatch.setattr(controller, "resume", resume)
    resumption = asyncio.create_task(rig.manager.resume_job(record.schedule_id))
    try:
        await asyncio.wait_for(entered.wait(), 20)
        await rig.crash_loop()
        release.set()
        response = await asyncio.wait_for(resumption, 20)
        _assert_refused(response, rig.manager.baton_loop_fault)
        resume.assert_not_awaited()
        current = await rig.manager._schedule_registry.get(record.schedule_id)
        assert current is not None and not current.enabled
    finally:
        release.set()
        if not resumption.done():
            resumption.cancel()
        await asyncio.gather(resumption, return_exceptions=True)


async def test_fault_after_schedule_rearm_restores_disabled_registration(
    rig: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    score = _score(tmp_path, scheduled=True)
    controller = rig.manager._recurrence_controller
    record = await controller.register(score, JobConfig.from_yaml(score))
    assert record is not None
    await controller.pause(record.schedule_id)
    original = controller.resume
    entered, release = asyncio.Event(), asyncio.Event()

    async def parked_resume(*args: Any, **kwargs: Any) -> Any:
        result = await original(*args, **kwargs)
        entered.set()
        await release.wait()
        return result

    monkeypatch.setattr(controller, "resume", parked_resume)
    resumption = asyncio.create_task(rig.manager.resume_job(record.schedule_id))
    try:
        await asyncio.wait_for(entered.wait(), 20)
        await rig.crash_loop()
        release.set()
        response = await asyncio.wait_for(resumption, 20)
        _assert_refused(response, rig.manager.baton_loop_fault)
        current = await rig.manager._schedule_registry.get(record.schedule_id)
        assert current is not None and not current.enabled
        assert not rig.manager._job_admission_reservations
        assert not rig.manager._schedule_admission_reservations
    finally:
        release.set()
        if not resumption.done():
            resumption.cancel()
        await asyncio.gather(resumption, return_exceptions=True)


async def test_fault_during_resume_publication_preserves_terminal_history(
    running_rig: tuple[Any, Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from marianne.daemon.manager import JobManager

    first, task, _ = running_rig
    await first.crash_loop()
    await rig_mod._until_task_settled(task)
    config = first.manager._config
    await first.manager.shutdown(graceful=False)
    second = JobManager(config)
    monkeypatch.setattr(second, "_sweep_orphan_interactive_sessions", rig_mod._no_sweep)
    await asyncio.wait_for(second.start(), 30)
    entered, release = asyncio.Event(), asyncio.Event()
    original = second._set_job_status
    before = await second._registry.get_job("j1")
    assert before is not None and before.terminal_reason == "conductor_fault"

    async def parked_write(job_id: str, status: DaemonJobStatus, **kwargs: Any) -> None:
        await original(job_id, status, **kwargs)
        if status is DaemonJobStatus.QUEUED:
            entered.set()
            await release.wait()

    async def parked_execution(*args: Any, **kwargs: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(second, "_set_job_status", parked_write)
    monkeypatch.setattr(second, "_resume_job_task", parked_execution)
    replacement_path = Path(before.config_path).parent / "replacement.yaml"
    resumption = asyncio.create_task(
        second.resume_job("j1", no_reload=True, config_path=replacement_path)
    )
    try:
        await asyncio.wait_for(entered.wait(), 20)
        await rig_mod._ManagerRig(second).crash_loop()
        release.set()
        response = await asyncio.wait_for(resumption, 20)
        _assert_refused(response, second.baton_loop_fault)
        after = await second._registry.get_job("j1")
        assert after is not None and after.status == before.status
        assert after.terminal_reason == before.terminal_reason
        assert after.error_message == before.error_message
        assert second._job_meta["j1"].terminal_reason == before.terminal_reason
        assert second._job_meta["j1"].config_path == Path(before.config_path)
        assert "j1" not in second._jobs
        assert not second._job_admission_reservations
    finally:
        release.set()
        if not resumption.done():
            resumption.cancel()
        await asyncio.gather(resumption, return_exceptions=True)
        await second.shutdown(graceful=False)
