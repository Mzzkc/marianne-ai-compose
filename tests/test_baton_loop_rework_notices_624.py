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
    running_rig: tuple[Any, Any, Any], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    r, task, meta = running_rig
    await r.crash_loop()
    await rig_mod._until_task_settled(task)
    before = await r.manager._registry.get_job('j1')
    assert before is not None and before.terminal_reason == 'conductor_fault'
    assert before.error_message == meta.error_message
    current = (await r.readiness())['not_ready_reason']
    assert 'restart the conductor' in current.casefold()
    config = r.manager._config
    await r.manager.shutdown(graceful=False)
    second = JobManager(config)
    monkeypatch.setattr(second, '_sweep_orphan_interactive_sessions', rig_mod._no_sweep)
    await asyncio.wait_for(second.start(), 30)
    try:
        rig_mod._forbid_dispatch(second._baton_adapter)
        ready = await rig_mod._ManagerRig(second).readiness()
        assert ready['status'] == 'ready' and ready['not_ready_reason'] is None
        record = await second._registry.get_job('j1')
        assert record is not None
        assert record.terminal_reason == before.terminal_reason
        assert record.error_message == before.error_message
        live = CheckpointState(job_id='j1', job_name='j1', total_sheets=1)
        live.status = JobStatus.CANCELLED
        live.error_message = record.error_message
        live.terminal_reason = record.terminal_reason
        capsys.readouterr()
        _output_status_rich(live)
        out = capsys.readouterr().out
        assert 'Conductor fault' in out
        assert 'watched-dir-vanished' in out
        assert 'restart' not in out.casefold(), out
        assert 'resume' in out.casefold()
    finally:
        await second.shutdown(graceful=False)
