"""Tests for registry expansion in marianne.daemon.registry.

Covers the new Phase 1 columns (current_sheet, total_sheets, last_event_at,
log_path, snapshot_path), the update_progress() method, schema migration
for older databases, and the expanded _row_to_record() mapping.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from marianne.daemon.registry import JobRegistry

# ─── Fixtures ──────────────────────────────────────────────────────────


@pytest.fixture
async def registry(tmp_path: Path) -> AsyncIterator[JobRegistry]:
    """Create and open a JobRegistry for testing."""
    reg = JobRegistry(tmp_path / "test-expansion.db")
    await reg.open()
    yield reg
    await reg.close()


async def _register_sample_job(registry: JobRegistry, job_id: str = "test-job") -> None:
    """Helper to register a job for subsequent operations."""
    await registry.register_job(
        job_id=job_id,
        config_path=Path("/tmp/test.yaml"),
        workspace=Path("/tmp/test-workspace"),
    )


# ─── New Columns ──────────────────────────────────────────────────────


class TestNewColumns:
    """Tests for the expanded JobRecord columns."""

    @pytest.mark.asyncio
    async def test_new_columns_default_to_none(self, registry: JobRegistry):
        """Newly registered jobs have None for all expansion columns."""
        await _register_sample_job(registry)
        record = await registry.get_job("test-job")
        assert record is not None
        assert record.current_sheet is None
        assert record.total_sheets is None
        assert record.last_event_at is None
        assert record.log_path is None
        assert record.snapshot_path is None

    @pytest.mark.asyncio
    async def test_to_dict_includes_new_fields(self, registry: JobRegistry):
        """to_dict() includes the expansion fields."""
        await _register_sample_job(registry)
        record = await registry.get_job("test-job")
        assert record is not None
        d = record.to_dict()
        assert "current_sheet" in d
        assert "total_sheets" in d

    @pytest.mark.asyncio
    async def test_to_dict_conditional_fields(self, registry: JobRegistry):
        """to_dict() only includes log_path and snapshot_path when set."""
        await _register_sample_job(registry)
        record = await registry.get_job("test-job")
        assert record is not None
        d = record.to_dict()
        # These are conditionally included only when truthy
        assert "log_path" not in d
        assert "snapshot_path" not in d

    @pytest.mark.asyncio
    async def test_register_job_persists_log_path(self, registry: JobRegistry):
        """register_job() stores the log path when file logging is available."""
        log_path = Path("/tmp/test-workspace/logs/marianne.log")
        await registry.register_job(
            job_id="logged-job",
            config_path=Path("/tmp/test.yaml"),
            workspace=Path("/tmp/test-workspace"),
            log_path=log_path,
        )

        record = await registry.get_job("logged-job")
        assert record is not None
        assert record.log_path == str(log_path)
        assert record.to_dict()["log_path"] == str(log_path)


# ─── update_progress ──────────────────────────────────────────────────


class TestUpdateProgress:
    """Tests for the update_progress() method."""

    @pytest.mark.asyncio
    async def test_update_progress_sets_fields(self, registry: JobRegistry):
        """update_progress() sets current_sheet and total_sheets."""
        await _register_sample_job(registry)
        await registry.update_progress("test-job", current_sheet=3, total_sheets=10)

        record = await registry.get_job("test-job")
        assert record is not None
        assert record.current_sheet == 3
        assert record.total_sheets == 10

    @pytest.mark.asyncio
    async def test_update_progress_sets_last_event_at(self, registry: JobRegistry):
        """update_progress() timestamps the update."""
        await _register_sample_job(registry)
        before = time.time()
        await registry.update_progress("test-job", current_sheet=1, total_sheets=5)
        after = time.time()

        record = await registry.get_job("test-job")
        assert record is not None
        assert record.last_event_at is not None
        assert before <= record.last_event_at <= after

    @pytest.mark.asyncio
    async def test_update_progress_multiple_times(self, registry: JobRegistry):
        """Calling update_progress() multiple times updates the values."""
        await _register_sample_job(registry)
        await registry.update_progress("test-job", current_sheet=1, total_sheets=10)
        await registry.update_progress("test-job", current_sheet=5, total_sheets=10)
        await registry.update_progress("test-job", current_sheet=10, total_sheets=10)

        record = await registry.get_job("test-job")
        assert record is not None
        assert record.current_sheet == 10
        assert record.total_sheets == 10


# ─── Schema Migration ────────────────────────────────────────────────


class TestSchemaMigration:
    """Tests for _migrate_schema() adding columns to older databases."""

    @pytest.mark.asyncio
    async def test_migration_on_old_schema(self, tmp_path: Path):
        """Opening a registry on a DB with old schema adds new columns."""
        import aiosqlite

        db_path = tmp_path / "old-schema.db"

        # Create a DB with the original minimal schema (no expansion columns)
        async with aiosqlite.connect(str(db_path)) as conn:
            await conn.execute("""
                CREATE TABLE jobs (
                    job_id TEXT PRIMARY KEY,
                    config_path TEXT NOT NULL,
                    workspace TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    pid INTEGER,
                    submitted_at REAL NOT NULL,
                    started_at REAL,
                    completed_at REAL,
                    error_message TEXT
                )
            """)
            # Insert a row with the old schema
            await conn.execute(
                "INSERT INTO jobs (job_id, config_path, workspace, submitted_at) "
                "VALUES (?, ?, ?, ?)",
                ("old-job", "/tmp/old.yaml", "/tmp/old-ws", time.time()),
            )
            await conn.commit()

        # Now open via JobRegistry — migration should add columns
        reg = JobRegistry(db_path)
        await reg.open()
        try:
            record = await reg.get_job("old-job")
            assert record is not None
            assert record.current_sheet is None
            assert record.total_sheets is None
            assert record.last_event_at is None
            assert record.log_path is None
            assert record.snapshot_path is None

            # update_progress should work on the migrated schema
            await reg.update_progress("old-job", current_sheet=2, total_sheets=8)
            record = await reg.get_job("old-job")
            assert record is not None
            assert record.current_sheet == 2
        finally:
            await reg.close()

    @pytest.mark.asyncio
    async def test_migration_idempotent(self, tmp_path: Path):
        """Running migration on an already-migrated DB does not fail."""
        db_path = tmp_path / "idempotent.db"

        # Open twice to trigger migration both times
        reg1 = JobRegistry(db_path)
        await reg1.open()
        await reg1.close()

        reg2 = JobRegistry(db_path)
        await reg2.open()  # Should not raise
        await reg2.close()


# ─── list_jobs with expansion fields ─────────────────────────────────


class TestListJobsExpanded:
    """Tests for list_jobs() returning expanded records."""

    @pytest.mark.asyncio
    async def test_list_jobs_returns_progress(self, registry: JobRegistry):
        """list_jobs() includes progress fields in returned records."""
        await _register_sample_job(registry)
        await registry.update_progress("test-job", current_sheet=7, total_sheets=12)

        jobs = await registry.list_jobs()
        assert len(jobs) == 1
        assert jobs[0].current_sheet == 7
        assert jobs[0].total_sheets == 12


# ─── Migration fails loudly (GH #630) ────────────────────────────────────────

_OLD_SCHEMA = """
    CREATE TABLE jobs (
        job_id TEXT PRIMARY KEY,
        config_path TEXT NOT NULL,
        workspace TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued',
        pid INTEGER,
        submitted_at REAL NOT NULL,
        started_at REAL,
        completed_at REAL,
        error_message TEXT
    )
"""


def _make_old_registry(db_path: Path, extra_columns: tuple[str, ...] = ()) -> None:
    """An old-schema registry in WAL mode, optionally part-migrated."""
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(_OLD_SCHEMA)
        # The indexes exist already, so on open only the migration's ALTERs
        # need the write lock: a failure there is the migration's alone.
        conn.execute("CREATE INDEX idx_jobs_status ON jobs (status)")
        conn.execute("CREATE INDEX idx_jobs_submitted ON jobs (submitted_at DESC)")
        for column in extra_columns:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {column}")
        conn.commit()
    finally:
        conn.close()


def _columns(db_path: Path) -> set[str]:
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    try:
        return {row[1] for row in conn.execute("PRAGMA table_info(jobs)")}
    finally:
        conn.close()


class TestMigrationFailsLoudly:
    """GH #630: the migration treated every ``OperationalError`` from
    ``ALTER TABLE`` as "the column already exists". SQLite raises the same
    type for a locked database, a read-only file and a rejected column, so a
    migration that failed for a real reason left a registry that opened
    "successfully" without the columns the code reads and writes.

    The fix keeps the migration loop as it was and adds one thing: the table
    is checked afterwards. So every database that opened whole before opens
    now, and one that is not whole is refused by name."""

    @pytest.mark.asyncio
    async def test_a_migration_that_cannot_write_raises(self, tmp_path: Path) -> None:
        """Another connection holds the write lock while an old database is
        opened: no column can be added. ``open()`` must raise, naming what is
        missing and carrying the reason, and leave no registry open."""
        import sqlite3

        from marianne.daemon.registry import RegistrySchemaError

        db_path = tmp_path / "locked.db"
        _make_old_registry(db_path)
        before = _columns(db_path)
        holder = sqlite3.connect(str(db_path), isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        reg = JobRegistry(db_path, busy_timeout_seconds=0.05)
        try:
            with pytest.raises(RegistrySchemaError, match="current_sheet") as raised:
                await reg.open()
            assert isinstance(raised.value.__cause__, sqlite3.OperationalError)
            assert "locked" in str(raised.value.__cause__)
            assert reg._conn is None
        finally:
            holder.execute("ROLLBACK")
            holder.close()
            if reg._conn is not None:
                await reg.close()
        assert _columns(db_path) == before

    @pytest.mark.asyncio
    async def test_a_part_migrated_database_ends_whole(self, tmp_path: Path) -> None:
        """Some of the later columns already exist: the missing ones are
        added and nothing is raised."""
        db_path = tmp_path / "partial.db"
        _make_old_registry(
            db_path, extra_columns=("current_sheet INTEGER", "checkpoint_json TEXT")
        )
        reg = JobRegistry(db_path)
        await reg.open()
        await reg.close()
        assert _columns(db_path) >= JobRegistry.REQUIRED_COLUMNS
        assert {"terminal_reason", "running_seconds", "wall_deadline_at"} <= (
            JobRegistry.REQUIRED_COLUMNS
        )

    @pytest.mark.asyncio
    async def test_a_registry_that_is_not_whole_does_not_open(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Whatever the migration did or did not do, ``open()`` checks the
        result: a table missing a required column is refused by name."""
        from marianne.daemon.registry import RegistrySchemaError

        db_path = tmp_path / "skipped.db"
        _make_old_registry(db_path)

        async def migrated_nothing(_conn: object) -> None:
            return None

        monkeypatch.setattr(JobRegistry, "_migrate_schema", staticmethod(migrated_nothing))
        reg = JobRegistry(db_path)
        try:
            with pytest.raises(RegistrySchemaError, match="terminal_reason"):
                await reg.open()
            assert reg._conn is None
        finally:
            if reg._conn is not None:
                await reg.close()

    @pytest.mark.asyncio
    async def test_a_column_added_by_another_process_meanwhile_is_not_an_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two processes open the same old database. One adds a column after
        the other has read the column list: the loser's ``ALTER`` reports a
        duplicate, the column is there, and that is success."""
        import sqlite3

        import aiosqlite

        db_path = tmp_path / "race.db"
        _make_old_registry(db_path)
        real_execute = aiosqlite.Connection.execute
        raced: list[str] = []

        async def racing_execute(self: aiosqlite.Connection, sql: str, *args: object) -> object:
            if not raced and sql.startswith("ALTER TABLE jobs ADD COLUMN current_sheet"):
                raced.append(sql)
                other = sqlite3.connect(str(db_path))
                try:
                    other.execute("ALTER TABLE jobs ADD COLUMN current_sheet INTEGER")
                    other.commit()
                finally:
                    other.close()
            return await real_execute(self, sql, *args)  # type: ignore[arg-type]

        monkeypatch.setattr(aiosqlite.Connection, "execute", racing_execute)
        reg = JobRegistry(db_path)
        await reg.open()
        await reg.close()
        assert raced, "the race did not happen"
        assert _columns(db_path) >= JobRegistry.REQUIRED_COLUMNS

    @pytest.mark.asyncio
    async def test_a_whole_database_opens_while_another_writer_holds_the_lock(
        self, tmp_path: Path
    ) -> None:
        """A CLI command opening the registry while the conductor is in the
        middle of a write: the table is whole, so nothing needs the lock and
        the open succeeds. (Passes before the fix too: it pins what must not
        be lost.)"""
        import sqlite3

        db_path = tmp_path / "busy-whole.db"
        first = JobRegistry(db_path)
        await first.open()
        await _register_sample_job(first, "seen-job")
        await first.close()

        holder = sqlite3.connect(str(db_path), isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        reg = JobRegistry(db_path, busy_timeout_seconds=0.05)
        try:
            await reg.open()
            assert await reg.get_job("seen-job") is not None
        finally:
            holder.execute("ROLLBACK")
            holder.close()
            if reg._conn is not None:
                await reg.close()

    @pytest.mark.asyncio
    async def test_a_failed_alter_is_forgiven_when_the_column_is_there_in_the_end(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Our ``ALTER`` fails as locked; the process that held the lock was
        adding that very column. What decides is the table afterwards."""
        import sqlite3

        import aiosqlite

        db_path = tmp_path / "peer.db"
        _make_old_registry(db_path)
        real_execute = aiosqlite.Connection.execute
        raced: list[str] = []

        async def losing_execute(self: aiosqlite.Connection, sql: str, *args: object) -> object:
            if not raced and sql.startswith("ALTER TABLE jobs ADD COLUMN current_sheet"):
                raced.append(sql)
                other = sqlite3.connect(str(db_path))
                try:
                    other.execute("ALTER TABLE jobs ADD COLUMN current_sheet INTEGER")
                    other.commit()
                finally:
                    other.close()
                raise sqlite3.OperationalError("database is locked")
            return await real_execute(self, sql, *args)  # type: ignore[arg-type]

        monkeypatch.setattr(aiosqlite.Connection, "execute", losing_execute)
        reg = JobRegistry(db_path)
        await reg.open()
        await reg.close()
        assert raced, "the race did not happen"
        assert _columns(db_path) >= JobRegistry.REQUIRED_COLUMNS

    @pytest.mark.asyncio
    async def test_a_generated_column_counts_as_present(self, tmp_path: Path) -> None:
        """``PRAGMA table_info`` hides generated columns; they are readable all
        the same. A table whose ``checkpoint_json`` is generated opens."""
        db_path = tmp_path / "generated.db"
        _make_old_registry(
            db_path, extra_columns=("checkpoint_json TEXT GENERATED ALWAYS AS ('{}') VIRTUAL",)
        )
        reg = JobRegistry(db_path)
        await reg.open()
        await reg.close()

    @pytest.mark.asyncio
    async def test_a_column_spelled_in_another_case_is_the_same_column(
        self, tmp_path: Path
    ) -> None:
        """SQLite column names ignore ASCII case. A table that has
        ``CURRENT_SHEET`` has ``current_sheet``: the registry opens and
        works."""
        db_path = tmp_path / "upper.db"
        _make_old_registry(db_path, extra_columns=("CURRENT_SHEET INTEGER",))
        reg = JobRegistry(db_path)
        await reg.open()
        try:
            await _register_sample_job(reg, "upper-job")
            await reg.update_progress("upper-job", current_sheet=3, total_sheets=9)
            record = await reg.get_job("upper-job")
            assert record is not None and record.current_sheet == 3
        finally:
            await reg.close()

    @pytest.mark.asyncio
    async def test_a_missing_original_column_is_named_too(self, tmp_path: Path) -> None:
        """A table without one of the first-schema columns is refused by
        name. (No ``ALTER`` exists for those, so there is no cause to chain.
        A missing INDEXED column, ``status`` or ``submitted_at``, fails
        earlier, at index creation, as it always did.)"""
        import sqlite3

        from marianne.daemon.registry import RegistrySchemaError

        db_path = tmp_path / "no-error-message.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "CREATE TABLE jobs (job_id TEXT PRIMARY KEY, config_path TEXT NOT NULL, "
                "workspace TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued', "
                "pid INTEGER, submitted_at REAL NOT NULL, started_at REAL, completed_at REAL)"
            )
            conn.commit()
        finally:
            conn.close()
        reg = JobRegistry(db_path)
        try:
            with pytest.raises(RegistrySchemaError, match="error_message") as raised:
                await reg.open()
            assert raised.value.__cause__ is None
            assert reg._conn is None
        finally:
            if reg._conn is not None:
                await reg.close()

    @pytest.mark.asyncio
    async def test_a_non_ascii_lookalike_is_a_different_column(self, tmp_path: Path) -> None:
        """Only ASCII case is ignored, as in SQLite. A column spelled with the
        Kelvin sign in place of ``k`` is not ``checkpoint_json``: the real one
        is still added."""
        db_path = tmp_path / "kelvin.db"
        _make_old_registry(db_path, extra_columns=("chec\u212apoint_json TEXT",))
        reg = JobRegistry(db_path)
        await reg.open()
        await reg.close()
        columns = _columns(db_path)
        assert "checkpoint_json" in columns and "chec\u212apoint_json" in columns

    @pytest.mark.asyncio
    async def test_a_non_ascii_lookalike_does_not_stand_in_for_a_missing_column(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The wholeness check folds ASCII case only. A table that has every
        column except ``checkpoint_json``, plus a Kelvin-sign lookalike of it,
        is not whole: the real column is named as missing."""
        import sqlite3

        from marianne.daemon.registry import RegistrySchemaError

        db_path = tmp_path / "lookalike.db"
        whole = JobRegistry(db_path)
        await whole.open()
        await whole.close()
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("ALTER TABLE jobs RENAME COLUMN checkpoint_json TO checKpoint_json")
            conn.commit()
        finally:
            conn.close()

        async def migrated_nothing(_conn: object) -> dict[str, sqlite3.DatabaseError]:
            return {}

        monkeypatch.setattr(JobRegistry, "_migrate_schema", staticmethod(migrated_nothing))
        reg = JobRegistry(db_path)
        try:
            with pytest.raises(RegistrySchemaError, match=r"column\(s\): checkpoint_json$"):
                await reg.open()
        finally:
            if reg._conn is not None:
                await reg.close()

    @pytest.mark.asyncio
    async def test_a_whole_table_missing_an_index_opens_as_it_always_did(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The statements run in their original order: table, indexes, then
        the column migration. A database that has every column but lacks an
        index gets the index BEFORE the migration's first ``ALTER``, so a
        peer that takes the write lock at that moment cannot block it. (An
        earlier draft moved the indexes after the migration; a review showed
        that refused a database main opens.)"""
        import sqlite3

        import aiosqlite

        db_path = tmp_path / "no-index.db"
        first = JobRegistry(db_path)
        await first.open()
        await first.close()
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("DROP INDEX idx_jobs_submitted")
            conn.commit()
        finally:
            conn.close()

        real_execute = aiosqlite.Connection.execute
        order: list[str] = []

        async def recording(self: aiosqlite.Connection, sql: str, *args: object) -> object:
            head = sql.lstrip().upper()
            if head.startswith("CREATE INDEX") or head.startswith("ALTER TABLE"):
                order.append(head.split()[0])
            return await real_execute(self, sql, *args)  # type: ignore[arg-type]

        monkeypatch.setattr(aiosqlite.Connection, "execute", recording)
        reg = JobRegistry(db_path)
        await reg.open()
        await reg.close()
        assert order.index("ALTER") > max(i for i, s in enumerate(order) if s == "CREATE")
