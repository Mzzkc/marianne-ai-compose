"""
F-502: CLI Conductor-Only Enforcement Tests

Tests verify that pause/resume/recover commands:
1. Do NOT accept --workspace parameter (removed)
2. Require conductor to be running (no filesystem fallback)
3. Route through conductor IPC (daemon-only architecture)

These tests define the success criteria for F-502 implementation.
Expected to FAIL (RED) until implementation is complete.
"""

import click
from typer.testing import CliRunner

from marianne.cli import app


class TestPauseCommand:
    """Test pause command conductor-only enforcement."""

    def test_pause_no_workspace_parameter(self):
        """Pause command should not accept --workspace parameter."""
        runner = CliRunner()
        result = runner.invoke(app, ["pause", "test-job", "--workspace", "/tmp/test"])

        # Should fail with "no such option" error, not E502 job not found
        assert result.exit_code != 0
        assert (
            "no such option" in result.output.lower() or "unrecognized" in result.output.lower()
        ), f"Expected parameter rejection, got: {result.output}"

    def test_pause_requires_conductor(self, monkeypatch):
        """Pause should fail cleanly when conductor unavailable (no fallback)."""
        runner = CliRunner()

        # Mock try_daemon_route to raise connection error
        from marianne.daemon.exceptions import DaemonError

        async def _no_conductor(method: str, params: dict, *, socket_path=None):
            raise DaemonError("Conductor not running")

        monkeypatch.setattr(
            "marianne.daemon.detect.try_daemon_route",
            _no_conductor,
        )

        result = runner.invoke(app, ["pause", "test-job"])

        # Should fail with conductor error, not attempt filesystem fallback
        assert result.exit_code != 0
        assert "conductor" in result.output.lower() or "daemon" in result.output.lower(), (
            f"Expected conductor error, got: {result.output}"
        )


class TestResumeCommand:
    """Test resume command conductor-only enforcement."""

    def test_resume_no_workspace_parameter(self):
        """Resume command should not accept --workspace parameter."""
        runner = CliRunner()
        result = runner.invoke(app, ["resume", "test-job", "--workspace", "/tmp/test"])

        # Should fail with "no such option" error
        assert result.exit_code != 0
        assert (
            "no such option" in result.output.lower() or "unrecognized" in result.output.lower()
        ), f"Expected parameter rejection, got: {result.output}"

    def test_resume_requires_conductor(self, monkeypatch):
        """Resume should fail cleanly when conductor unavailable (no fallback)."""
        runner = CliRunner()

        # Mock try_daemon_route to raise connection error
        from marianne.daemon.exceptions import DaemonError

        async def _no_conductor(method: str, params: dict, *, socket_path=None):
            raise DaemonError("Conductor not running")

        monkeypatch.setattr(
            "marianne.daemon.detect.try_daemon_route",
            _no_conductor,
        )

        result = runner.invoke(app, ["resume", "test-job"])

        # Should fail with conductor error, not attempt filesystem fallback
        assert result.exit_code != 0
        assert "conductor" in result.output.lower() or "daemon" in result.output.lower(), (
            f"Expected conductor error, got: {result.output}"
        )


class TestRecoverCommand:
    """Test recover command conductor-only enforcement."""

    def test_recover_no_workspace_parameter(self):
        """Recover command should not accept --workspace parameter."""
        runner = CliRunner()
        result = runner.invoke(app, ["recover", "test-job", "--workspace", "/tmp/test"])

        # Should fail with "no such option" error
        assert result.exit_code != 0
        assert (
            "no such option" in result.output.lower() or "unrecognized" in result.output.lower()
        ), f"Expected parameter rejection, got: {result.output}"

    def test_recover_fails_cleanly_without_job(self, monkeypatch):
        """Recover fails cleanly when job not found in DB.

        Note: recover now reads the DB directly (GH#170), so it no longer
        requires the conductor to be running.
        """
        runner = CliRunner()

        result = runner.invoke(app, ["recover", "test-job"])

        # Should fail cleanly with "not found" error
        assert result.exit_code != 0
        assert "not found" in result.output.lower(), (
            f"Expected 'not found' error, got: {result.output}"
        )


class TestStatusCommand:
    """Test status command conductor-only enforcement.

    ``status --workspace`` was a hidden override that read around the
    conductor. It is removed, as on pause, resume and recover: with no
    conductor, status reads the conductor's own registry and nothing else.
    """

    def test_status_no_workspace_parameter(self):
        """Status command should not accept --workspace parameter."""
        runner = CliRunner()
        result = runner.invoke(app, ["status", "test-job", "--workspace", "/tmp/test"])

        assert result.exit_code != 0
        assert "--workspace was removed" in click.unstyle(result.output), (
            f"Expected parameter rejection, got: {result.output}"
        )
