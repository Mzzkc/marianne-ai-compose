"""Startup cleanup belongs to the daemon and its previous registry jobs (#629)."""

from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import structlog.testing

from marianne.daemon.config import DaemonConfig
from marianne.daemon.manager import JobManager
from marianne.daemon.process import DaemonProcess
from marianne.daemon.registry import DaemonJobStatus
from marianne.execution.instruments.interactive.backend import session_name
from marianne.execution.instruments.interactive.tmux import TmuxControl


@pytest.fixture
async def private_tmux(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[TmuxControl]:
    monkeypatch.setenv("MARIANNE_TMUX_SOCKET", f"mzt-629-{uuid4().hex}")
    control = TmuxControl()
    try:
        yield control
    finally:
        await control.kill_server()


def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DaemonConfig:
    monkeypatch.setenv("HOME", str(tmp_path))
    config = DaemonConfig(state_db_path=tmp_path / "registry.db", pid_file=tmp_path / "pid")
    config.socket.path = tmp_path / "ipc.sock"
    config.observer.enabled = False
    config.orchestra.enabled = False
    return config


async def create_session(control: TmuxControl, name: str, tmp_path: Path) -> None:
    # cat blocks on the pane PTY. Command completion, not a sleep, is the barrier.
    await control.new_session(name, ["cat"], cwd=tmp_path, width=80, height=24)
    assert await control.has_session(name)


async def test_bare_manager_start_preserves_real_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_tmux: TmuxControl,
) -> None:
    manager = JobManager(isolated_config(tmp_path, monkeypatch))
    name = session_name("another-manager", 1, 1)
    await create_session(private_tmux, name, tmp_path)
    try:
        await manager.start()
        assert await private_tmux.has_session(name), "bare manager killed another owner's session"
    finally:
        await manager.shutdown(graceful=False)


@pytest.mark.parametrize("status", [DaemonJobStatus.QUEUED, DaemonJobStatus.RUNNING])
async def test_daemon_sweep_preserves_unattributed_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_tmux: TmuxControl,
    status: DaemonJobStatus,
) -> None:
    manager = JobManager(isolated_config(tmp_path, monkeypatch))
    # Baseline accepts this attribute but ignores it. Avoid a new-keyword RED.
    manager._daemon_owned = True
    await manager._registry.open()
    for job, state in (("job", status), ("history", DaemonJobStatus.COMPLETED)):
        await manager._registry.register_job(job, tmp_path / "score.yaml", tmp_path)
        await manager._registry.update_status(job, state)
    await manager._registry.close()
    owned = session_name("job", 1, 1)
    foreign = [session_name(job, 1, 1) for job in ("job2", "job-s1", "history")]
    for name in [owned, *foreign]:
        await create_session(private_tmux, name, tmp_path)
    try:
        with structlog.testing.capture_logs() as logs:
            await manager.start()
        assert not await private_tmux.has_session(owned)
        recovered = await manager._registry.get_job("job")
        assert recovered is not None and recovered.status == DaemonJobStatus.FAILED
        for name in foreign:
            assert await private_tmux.has_session(name), f"unattributed session killed: {name}"
            assert any(row.get("log_level") == "warning" and row.get("session") == name
                       for row in logs), f"missing named warning: {name}"
    finally:
        await manager.shutdown(graceful=False)


async def test_empty_registry_preserves_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_tmux: TmuxControl,
) -> None:
    manager = JobManager(isolated_config(tmp_path, monkeypatch))
    manager._daemon_owned = True
    name = session_name("not-in-this-registry", 1, 1)
    await create_session(private_tmux, name, tmp_path)
    try:
        with structlog.testing.capture_logs() as logs:
            await manager.start()
        assert await private_tmux.has_session(name)
        assert any(row.get("log_level") == "warning" and row.get("session") == name
                   for row in logs)
    finally:
        await manager.shutdown(graceful=False)


@pytest.mark.parametrize("job,name", [
    ("job", "mzt-job-sx-a1"),
    ("job", "mzt-job-s1-a1-extra"),
    ("job", "mzt-job-s1-a"),
    ("job", "mzt-job-s1-a1\u00b2"),
    ("unsafe/job", session_name("unsafe/job", 1, 1)),
    ("x" * 100, session_name("x" * 100, 1, 1)),
])
async def test_unrecoverable_session_identity_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_tmux: TmuxControl,
    job: str, name: str,
) -> None:
    manager = JobManager(isolated_config(tmp_path, monkeypatch))
    manager._daemon_owned = True
    await manager._registry.open()
    await manager._registry.register_job(job, tmp_path / "score.yaml", tmp_path)
    await manager._registry.close()
    await create_session(private_tmux, name, tmp_path)
    try:
        with structlog.testing.capture_logs() as logs:
            await manager.start()
        assert await private_tmux.has_session(name)
        assert any(row.get("log_level") == "warning" and row.get("session") == name
                   for row in logs)
    finally:
        await manager.shutdown(graceful=False)


async def test_daemon_process_grants_sweep_authority_to_its_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StartupReached(Exception):
        pass

    daemon = DaemonProcess(isolated_config(tmp_path, monkeypatch))
    daemon._pgroup = MagicMock()
    daemon._pgroup.reap_orphaned_backends.return_value = []
    manager = MagicMock(start=AsyncMock(side_effect=StartupReached))
    factory = MagicMock(return_value=manager)
    monkeypatch.setattr("marianne.daemon.manager.JobManager", factory)
    monkeypatch.setattr("marianne.daemon.monitor.ResourceMonitor", MagicMock())
    with pytest.raises(StartupReached):
        await daemon.run()
    assert factory.call_args.kwargs.get("daemon_owned") is True
    manager.start.assert_awaited_once()
