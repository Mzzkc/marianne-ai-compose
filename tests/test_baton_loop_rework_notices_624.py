"""GH #624: current fault instructions and durable cancellation history differ."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from marianne.cli.commands.status import _output_status_rich
from marianne.core.checkpoint import CheckpointState, JobStatus
from marianne.daemon.manager import JobManager
from tests import test_baton_loop_survives_624 as rig_mod

rig = rig_mod.rig
running_rig = rig_mod.running_rig
_reap = rig_mod._reap_loop_tasks


async def test_recovered_conductor_status_preserves_cause_without_restart_advice(
    running_rig: tuple[Any, Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    r, task, meta = running_rig
    await r.crash_loop()
    await rig_mod._until_task_settled(task)
    before = await r.manager._registry.get_job("j1")
    assert before is not None and before.terminal_reason == "conductor_fault"
    assert before.error_message == meta.error_message
    current = (await r.readiness())["not_ready_reason"]
    assert "restart the conductor" in current.casefold()
    config = r.manager._config
    await r.manager.shutdown(graceful=False)
    second = JobManager(config)
    monkeypatch.setattr(second, "_sweep_orphan_interactive_sessions", rig_mod._no_sweep)
    await asyncio.wait_for(second.start(), 30)
    try:
        rig_mod._forbid_dispatch(second._baton_adapter)
        ready = await rig_mod._ManagerRig(second).readiness()
        assert ready["status"] == "ready" and ready["not_ready_reason"] is None
        record = await second._registry.get_job("j1")
        assert record is not None
        assert record.terminal_reason == before.terminal_reason
        assert record.error_message == before.error_message
        live = CheckpointState(job_id="j1", job_name="j1", total_sheets=1)
        live.status = JobStatus.CANCELLED
        live.error_message = record.error_message
        live.terminal_reason = record.terminal_reason
        capsys.readouterr()
        _output_status_rich(live)
        out = capsys.readouterr().out
        assert "Conductor fault" in out
        assert "watched-dir-vanished" in out
        assert "restart" not in out.casefold(), out
        assert "resume" in out.casefold()
    finally:
        await second.shutdown(graceful=False)


@pytest.mark.parametrize("restart", [False, True])
async def test_fault_cause_is_projected_when_checkpoint_predates_cancellation(
    running_rig: tuple[Any, Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    restart: bool,
) -> None:
    r, task, _ = running_rig
    await r.crash_loop()
    await rig_mod._until_task_settled(task)
    record = await r.manager._registry.get_job("j1")
    assert record is not None and record.error_message
    second = None
    reader = r.manager
    if restart:
        config = r.manager._config
        await r.manager.shutdown(graceful=False)
        second = JobManager(config)
        monkeypatch.setattr(second, "_sweep_orphan_interactive_sessions", rig_mod._no_sweep)
        await asyncio.wait_for(second.start(), 30)
        reader = second
    try:
        # Read exactly the document job.status returns, not a reconstruction
        # from a registry row that bypasses the stale-checkpoint projection.
        document = await reader.get_job_status("j1")
        assert document.get("error_message") == record.error_message, document
        assert document.get("terminal_reason") == "conductor_fault"
        live = CheckpointState.model_validate(document)
        capsys.readouterr()
        _output_status_rich(live)
        out = capsys.readouterr().out
        assert "Conductor fault" in out and "watched-dir-vanished" in out
        assert "restart" not in out.casefold()
    finally:
        if second is not None:
            await second.shutdown(graceful=False)


async def test_job_status_renders_the_faults_bracketed_path_literally(
    running_rig: tuple[Any, Any, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    from rich.errors import MarkupError

    r, task, meta = running_rig
    await r.crash_loop(fault=r.hostile_fault())
    await rig_mod._until_task_settled(task)
    live = CheckpointState(job_id="j1", job_name="j1", total_sheets=1)
    live.status = JobStatus.CANCELLED
    live.error_message = meta.error_message
    capsys.readouterr()
    try:
        _output_status_rich(live)
    except MarkupError as exc:
        pytest.fail(f"fault diagnostic was parsed as Rich markup: {exc}")
    out = capsys.readouterr().out
    assert "[/etc/passwd] gone [bold red]" in out
    assert "Conductor fault" in out


@pytest.mark.parametrize("consumer", ["resume", "submit"])
async def test_admission_refusal_renders_bracketed_fault_literally(
    running_rig: tuple[Any, Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    consumer: str,
) -> None:
    import importlib

    import typer
    from rich.errors import MarkupError

    from marianne.daemon import detect

    r, task, _ = running_rig
    await r.crash_loop(fault=r.hostile_fault())
    await rig_mod._until_task_settled(task)
    refusal = await r.manager.resume_job("j1")
    assert refusal.status == "rejected"

    async def transport(method: str, params: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        assert method == "job.resume"
        return True, refusal.model_dump()

    capsys.readouterr()
    try:
        with pytest.raises(typer.Exit) as result:
            if consumer == "resume":
                monkeypatch.setattr(detect, "try_daemon_route", transport)
                module = importlib.import_module("marianne.cli.commands.resume")
                await module._resume_job("j1", None, False, False, False, False, False)
            else:
                module = importlib.import_module("marianne.cli.commands.run")
                module.render_submit_result(
                    module.SubmitResult(
                        status=module.SubmitStatus.REJECTED, message=refusal.message
                    ),
                    json_output=False,
                )
        assert result.value.exit_code == 1
    except MarkupError as exc:
        pytest.fail(f"{consumer} fault refusal was parsed as markup: {exc}")
    out = capsys.readouterr().out
    assert "[/etc/passwd] gone [bold red]" in out
    assert "Conductor fault" in out and "mzt restart" in out
