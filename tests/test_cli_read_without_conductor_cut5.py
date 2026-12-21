"""CUT5: ``status``, ``errors`` and ``history`` answer when the conductor is not running.

The owner's ruling: they read the conductor's own job registry (the one source
of truth), read-only, with no flag, and say plainly that the conductor is not
running and that what they show is the last recorded state. No second store,
no cache, no workspace file read.

Every test points the CLI at a temporary registry made through the project's
own ``JobRegistry`` and at a conductor that is absent (the route finds none and
the live-conductor evidence is patched away by the suite's autouse fixture), so
no live conductor and no host registry is touched.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import click
import pytest
from typer.testing import CliRunner

from marianne.cli import app
from marianne.core.checkpoint import (
    CheckpointState,
    ErrorRecord,
    JobStatus,
    SheetState,
    SheetStatus,
)
from marianne.daemon.registry import JobRegistry

runner = CliRunner()

NOT_RUNNING = "conductor not running"
LAST_RECORDED = "last recorded state"


@pytest.fixture
def registry_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty registry created by the project's own class, plus an absent conductor."""
    from marianne.cli import helpers

    db = tmp_path / "state" / "daemon-state.db"

    async def _create() -> None:
        async with JobRegistry(db):
            pass

    asyncio.run(_create())
    monkeypatch.setattr(helpers, "DAEMON_STATE_DB_PATH", db)

    async def _absent(method: str, params: dict, *, socket_path=None):  # noqa: ANN001
        return False, None

    monkeypatch.setattr("marianne.daemon.detect.try_daemon_route", _absent)
    return db


def _failed_state(job_id: str = "dead-run") -> CheckpointState:
    return CheckpointState(
        job_id=job_id,
        job_name="Recorded Score",
        total_sheets=2,
        status=JobStatus.FAILED,
        last_completed_sheet=1,
        sheets={
            1: SheetState(sheet_num=1, status=SheetStatus.COMPLETED, attempt_count=1),
            2: SheetState(
                sheet_num=2,
                status=SheetStatus.FAILED,
                attempt_count=2,
                error_message="Timeout on sheet 2",
                error_history=[
                    ErrorRecord(
                        error_type="transient",
                        error_code="E001",
                        error_message="Timeout on sheet 2",
                        attempt_number=1,
                    )
                ],
                attempt_history=[
                    {
                        "attempt_num": 1,
                        "success": False,
                        "exit_code": 1,
                        "duration_seconds": 3.0,
                        "executed_at": datetime(2026, 1, 2, tzinfo=UTC).isoformat(),
                        "instrument": "claude-code",
                        "error_code": "E001",
                        "error_message": "Timeout on sheet 2",
                    }
                ],
            ),
        },
    )


def _seed(db: Path, state: CheckpointState, tmp_path: Path, *, status: str = "failed") -> None:
    async def _go() -> None:
        async with JobRegistry(db) as reg:
            await reg.register_job(state.job_id, tmp_path / "cfg.yaml", tmp_path / "ws")
            await reg.save_checkpoint(state.job_id, state.model_dump_json())
            await reg.update_status(state.job_id, status)

    asyncio.run(_go())


def _plain(result) -> str:  # noqa: ANN001
    return click.unstyle(result.output)


class TestStatusWithoutConductor:
    def test_status_answers_from_the_registry_and_says_so(
        self, registry_db: Path, tmp_path: Path
    ) -> None:
        _seed(registry_db, _failed_state(), tmp_path)

        result = runner.invoke(app, ["status", "dead-run"], env={"COLUMNS": "200"})
        out = _plain(result)

        assert result.exit_code == 0, out
        assert "Recorded Score" in out
        assert "FAILED" in out
        assert NOT_RUNNING in out.lower()
        assert LAST_RECORDED in out.lower()
        assert "offline" not in out.lower()

    def test_status_json_names_the_missing_conductor(
        self, registry_db: Path, tmp_path: Path
    ) -> None:
        _seed(registry_db, _failed_state(), tmp_path)

        result = runner.invoke(app, ["status", "dead-run", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["job_id"] == "dead-run"
        assert data["status"] == "failed"
        assert data["conductor"] == "not_running"
        assert LAST_RECORDED in data["data"].lower()

    def test_registry_status_column_wins_over_a_stale_checkpoint(
        self, registry_db: Path, tmp_path: Path
    ) -> None:
        """The registry's status column is the authority, as it is for the conductor."""
        state = _failed_state()
        state.status = JobStatus.RUNNING
        _seed(registry_db, state, tmp_path, status="failed")

        result = runner.invoke(app, ["status", "dead-run", "--json"])

        assert json.loads(result.output)["status"] == "failed"

    def test_job_without_a_checkpoint_shows_its_registry_row(
        self, registry_db: Path, tmp_path: Path
    ) -> None:
        async def _go() -> None:
            async with JobRegistry(registry_db) as reg:
                await reg.register_job("never-ran", tmp_path / "cfg.yaml", tmp_path / "ws")

        asyncio.run(_go())

        result = runner.invoke(app, ["status", "never-ran", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["job_id"] == "never-ran"
        assert data["status"] == "queued"
        assert data["conductor"] == "not_running"

    def test_unknown_job_is_not_found_and_names_the_missing_conductor(
        self, registry_db: Path
    ) -> None:
        result = runner.invoke(app, ["status", "no-such-job"], env={"COLUMNS": "200"})
        out = _plain(result)

        assert result.exit_code == 1
        assert "Score not found: no-such-job" in out
        assert "conductor is not running" in out.lower()

    def test_missing_registry_file_is_not_created_by_a_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from marianne.cli import helpers

        db = tmp_path / "never" / "daemon-state.db"
        monkeypatch.setattr(helpers, "DAEMON_STATE_DB_PATH", db)

        async def _absent(method: str, params: dict, *, socket_path=None):  # noqa: ANN001
            return False, None

        monkeypatch.setattr("marianne.daemon.detect.try_daemon_route", _absent)

        result = runner.invoke(app, ["status", "x"], env={"COLUMNS": "200"})

        assert result.exit_code == 1
        assert not db.exists()
        assert not db.parent.exists()

    def test_overview_lists_recorded_scores_and_says_the_conductor_is_not_running(
        self, registry_db: Path, tmp_path: Path
    ) -> None:
        _seed(registry_db, _failed_state(), tmp_path)

        result = runner.invoke(app, ["status"], env={"COLUMNS": "200"})
        out = _plain(result)

        assert result.exit_code == 0, out
        assert "dead-run" in out
        assert NOT_RUNNING in out.lower()
        assert LAST_RECORDED in out.lower()

    def test_watch_still_needs_a_conductor(self, registry_db: Path, tmp_path: Path) -> None:
        """--watch follows live updates; a recorded state does not change."""
        _seed(registry_db, _failed_state(), tmp_path)

        result = runner.invoke(app, ["status", "dead-run", "--watch"], env={"COLUMNS": "200"})

        assert result.exit_code == 1
        assert "not running" in _plain(result).lower()


class TestErrorsWithoutConductor:
    def test_errors_read_the_registry(self, registry_db: Path, tmp_path: Path) -> None:
        _seed(registry_db, _failed_state(), tmp_path)

        result = runner.invoke(app, ["errors", "dead-run"], env={"COLUMNS": "200"})
        out = _plain(result)

        assert result.exit_code == 0, out
        assert "Timeout on sheet 2" in out
        assert NOT_RUNNING in out.lower()
        assert LAST_RECORDED in out.lower()

    def test_errors_json(self, registry_db: Path, tmp_path: Path) -> None:
        _seed(registry_db, _failed_state(), tmp_path)

        result = runner.invoke(app, ["errors", "dead-run", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["total_errors"] == 1
        assert data["conductor"] == "not_running"

    def test_errors_for_unknown_job(self, registry_db: Path) -> None:
        result = runner.invoke(app, ["errors", "ghost"], env={"COLUMNS": "200"})

        assert result.exit_code == 1
        assert "Score not found: ghost" in _plain(result)


class TestHistoryWithoutConductor:
    def test_history_reads_the_registry(self, registry_db: Path, tmp_path: Path) -> None:
        _seed(registry_db, _failed_state(), tmp_path)

        result = runner.invoke(app, ["history", "dead-run"], env={"COLUMNS": "200"})
        out = _plain(result)

        assert result.exit_code == 0, out
        assert "claude-code" in out
        assert NOT_RUNNING in out.lower()
        assert LAST_RECORDED in out.lower()

    def test_history_json(self, registry_db: Path, tmp_path: Path) -> None:
        _seed(registry_db, _failed_state(), tmp_path)

        result = runner.invoke(app, ["history", "dead-run", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["total_records"] == 1
        assert data["conductor"] == "not_running"


class TestTheReadIsReadOnly:
    def test_a_read_changes_no_row_and_adds_no_column(
        self, registry_db: Path, tmp_path: Path
    ) -> None:
        """An old registry is never migrated by a CLI read: the file keeps its schema."""
        _seed(registry_db, _failed_state(), tmp_path)
        before = _table_dump(registry_db)

        for argv in (["status", "dead-run"], ["errors", "dead-run"], ["history", "dead-run"]):
            assert runner.invoke(app, argv).exit_code == 0

        assert _table_dump(registry_db) == before

    def test_a_registry_missing_a_column_is_reported_not_migrated(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from marianne.cli import helpers

        db = tmp_path / "old.db"
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE jobs (job_id TEXT PRIMARY KEY, config_path TEXT NOT NULL, "
            "workspace TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued', pid INTEGER, "
            "submitted_at REAL NOT NULL, started_at REAL, completed_at REAL, "
            "error_message TEXT)"
        )
        conn.execute(
            "INSERT INTO jobs (job_id, config_path, workspace, submitted_at) "
            "VALUES ('old', 'c', 'w', 1.0)"
        )
        conn.commit()
        conn.close()
        monkeypatch.setattr(helpers, "DAEMON_STATE_DB_PATH", db)

        async def _absent(method: str, params: dict, *, socket_path=None):  # noqa: ANN001
            return False, None

        monkeypatch.setattr("marianne.daemon.detect.try_daemon_route", _absent)

        result = runner.invoke(app, ["status", "old"], env={"COLUMNS": "200"})

        assert result.exit_code == 1
        assert "registry" in _plain(result).lower()
        cols = {r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(jobs)")}
        assert "checkpoint_json" not in cols


class TestALiveConductorIsNotReadAround:
    def test_a_busy_conductor_is_not_reported_as_not_running(
        self, registry_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A live PID with an unanswering socket is busy (GH #455), never a read of the file."""
        import marianne.cli.helpers as helpers

        _seed(registry_db, _failed_state(), tmp_path)
        monkeypatch.setattr(helpers, "live_conductor_pid", lambda: 4242)
        monkeypatch.setattr(helpers, "conductor_socket_present", lambda: True)

        result = runner.invoke(app, ["status", "dead-run"], env={"COLUMNS": "200"})
        out = _plain(result)

        assert result.exit_code == 1
        assert "busy or unresponsive" in out
        assert "Recorded Score" not in out


def _table_dump(db: Path) -> tuple[list[tuple], list[tuple]]:
    conn = sqlite3.connect(db)
    try:
        schema = conn.execute("PRAGMA table_info(jobs)").fetchall()
        rows = conn.execute("SELECT * FROM jobs ORDER BY job_id").fetchall()
    finally:
        conn.close()
    return schema, rows
