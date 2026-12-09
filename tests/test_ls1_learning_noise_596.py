"""#596 / IDIOM-LS1: stop the learning store from injecting process telemetry.

Three changes, each specified by its own test class:

- ``TestAnalyzerIgnoresAnomalyEvents`` — ``monitor.anomaly`` events are no
  longer written to the learning store as ``resource_anomaly`` patterns.
- ``TestInjectablePatternTypes`` — the learned-pattern injection query admits
  only an allowlist of pattern types.
- ``TestLearnedPatternByteCap`` — the rendered learned-pattern block stays
  under a byte cap.
- ``TestResourceAnomalyArchive`` — a reversible migration archives existing
  ``resource_anomaly`` rows without deleting any.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from marianne.daemon.config import SemanticLearningConfig
from marianne.daemon.event_bus import EventBus
from marianne.daemon.types import ObserverEvent
from marianne.learning.patterns import PatternType
from marianne.learning.store import GlobalLearningStore


def _anomaly_event(*, pid: int = 4242, description: str) -> ObserverEvent:
    """A ``monitor.anomaly`` event shaped like the profiler's ``_publish_anomaly``."""
    return {
        "event": "monitor.anomaly",
        "job_id": "job-ls1",
        "sheet_num": 3,
        "data": {
            "anomaly_type": "memory_spike",
            "severity": "high",
            "description": description,
            "pid": pid,
        },
        "timestamp": time.time(),
    }


def _rows_of_type(store: GlobalLearningStore, pattern_type: str, *, active: bool) -> int:
    """Count pattern rows of one type, optionally restricted to active rows."""
    clause = " AND COALESCE(active, 1) = 1" if active else ""
    with store._get_connection() as conn:
        row = conn.execute(
            f"SELECT COUNT(*) AS n FROM patterns WHERE pattern_type = ?{clause}",
            (pattern_type,),
        ).fetchone()
    return int(row["n"])


class TestAnalyzerIgnoresAnomalyEvents:
    """C1: the profiler event stays; it stops becoming a learning pattern."""

    @pytest.mark.asyncio
    async def test_anomaly_event_writes_no_learning_pattern(self, tmp_path: Path) -> None:
        """A delivered monitor.anomaly event leaves the patterns table unchanged."""
        from marianne.daemon.semantic_analyzer import SemanticAnalyzer

        store = GlobalLearningStore(tmp_path / "learning.db")
        # A seed row proves the count comparison is against a non-empty table.
        seed_id = store.record_pattern(
            pattern_type=PatternType.SEMANTIC_INSIGHT.value,
            pattern_name="[root_cause] seed",
            description="Seed insight so the table is not empty.",
        )
        rows_before = store.get_patterns(min_priority=0.0, limit=1000)
        anomaly_before = _rows_of_type(store, PatternType.RESOURCE_ANOMALY.value, active=True)
        assert len(rows_before) >= 1

        learning_hub = MagicMock()
        learning_hub.is_running = True
        learning_hub.store = store
        backend = MagicMock(name="ls1-backend")
        backend.close = AsyncMock()

        bus = EventBus(max_queue_size=100)
        await bus.start()
        delivered = asyncio.Event()
        await_free: list[ObserverEvent] = []

        def witness(event: ObserverEvent) -> None:
            await_free.append(event)
            delivered.set()

        bus.subscribe(callback=witness, event_filter=lambda e: e["event"] == "monitor.anomaly")

        analyzer = SemanticAnalyzer(
            config=SemanticLearningConfig(enabled=True),
            backend=backend,
            learning_hub=learning_hub,
            live_states={},
        )
        await analyzer.start(bus)
        try:
            await bus.publish(
                _anomaly_event(description="PID 4242 RSS grew 90% (10→190 MB) in 30s")
            )
            await asyncio.wait_for(delivered.wait(), timeout=5.0)
            # The witness and any analyzer subscriber are drained by separate
            # worker tasks, so delivery to one does not prove the other ran.
            # A settled loop is the strongest available "nothing is pending".
            await asyncio.sleep(0)
            await asyncio.sleep(0)

            rows_after = store.get_patterns(min_priority=0.0, limit=1000)
            anomaly_after = _rows_of_type(
                store, PatternType.RESOURCE_ANOMALY.value, active=True
            )
            assert anomaly_after == anomaly_before
            assert len(rows_after) == len(rows_before)
            assert {r.id for r in rows_after} == {r.id for r in rows_before}
            assert seed_id in {r.id for r in rows_after}
        finally:
            await analyzer.stop(bus)
            await bus.shutdown()
            store.close()

    @pytest.mark.asyncio
    async def test_analyzer_subscribes_to_sheet_events_only(self) -> None:
        """start() creates exactly one subscription: the sheet-event one."""
        from marianne.daemon.semantic_analyzer import SemanticAnalyzer

        bus = EventBus()
        await bus.start()
        learning_hub = MagicMock()
        backend = MagicMock(name="ls1-backend")
        backend.close = AsyncMock()

        analyzer = SemanticAnalyzer(
            config=SemanticLearningConfig(enabled=True),
            backend=backend,
            learning_hub=learning_hub,
            live_states={},
        )
        await analyzer.start(bus)
        assert bus.subscriber_count == 1
        await analyzer.stop(bus)
        assert bus.subscriber_count == 0
        await bus.shutdown()


# ── C2: type allowlist at the injection query ──────────────────────────────


def _record(
    store: GlobalLearningStore,
    pattern_type: str,
    name: str,
    *,
    description: str = "A description long enough to be worth injecting.",
) -> str:
    """Write one pattern of ``pattern_type`` into a real store and return its id."""
    return store.record_pattern(
        pattern_type=pattern_type,
        pattern_name=name,
        description=description,
    )


class TestInjectablePatternTypes:
    """C2: only allowlisted pattern types may be injected into a prompt.

    ``resource_anomaly`` is profiler process telemetry (a PID's RSS growth).
    ``resource_correlation`` is the same kind of telemetry one step removed
    ("jobs with peak RSS 512MB-1GB have 0% failure rate") — neither is
    something a Musician can act on. An allowlist, not a denylist, so a type
    added later is excluded until someone decides it belongs in a prompt.
    """

    def _store_with_one_of_each(
        self, store: GlobalLearningStore, pattern_types: list[str]
    ) -> dict[str, str]:
        return {pt: _record(store, pt, f"{pt}:ls1") for pt in pattern_types}

    def test_allowlist_excludes_every_profiler_telemetry_type(self) -> None:
        """Both profiler products are out, and the allowlist is non-empty."""
        from marianne.daemon.baton.adapter import INJECTABLE_PATTERN_TYPES

        assert "resource_anomaly" not in INJECTABLE_PATTERN_TYPES
        assert "resource_correlation" not in INJECTABLE_PATTERN_TYPES
        assert len(INJECTABLE_PATTERN_TYPES) > 0

    def test_allowlist_members_are_real_pattern_types(self) -> None:
        """Every allowlisted name is a PatternType value (no typos, no drift)."""
        from marianne.daemon.baton.adapter import INJECTABLE_PATTERN_TYPES
        from marianne.learning.patterns import PatternType

        values = {m.value for m in PatternType}
        assert set(INJECTABLE_PATTERN_TYPES) <= values
        # The four types a Musician can act on are all present.
        assert {"validation_failure", "semantic_failure", "semantic_insight"} <= set(
            INJECTABLE_PATTERN_TYPES
        )

    @pytest.mark.asyncio
    async def test_builder_returns_no_anomaly_entry(self, tmp_path: Path) -> None:
        """With anomalies active in the store, the builder returns none of them."""
        from marianne.daemon.baton.adapter import BatonAdapter

        store = GlobalLearningStore(tmp_path / "learning.db")
        self._store_with_one_of_each(
            store,
            ["resource_anomaly", "resource_correlation", "semantic_insight", "validation_failure"],
        )
        adapter = BatonAdapter(learning_store=store)
        try:
            entries = await adapter._build_learned_patterns("claude-code")
            assert entries is not None
            names = [text.split(":", 1)[0] for _, text in entries]
            assert not any("resource_anomaly" in n for n in names), names
            assert not any("resource_correlation" in n for n in names), names
            assert len(entries) == 2
        finally:
            store.close()

    @pytest.mark.asyncio
    async def test_builder_passes_allowlist_to_query(self) -> None:
        """The allowlist reaches get_patterns; an unfiltered query is never made."""
        from marianne.daemon.baton.adapter import INJECTABLE_PATTERN_TYPES, BatonAdapter

        store = MagicMock()
        store.get_patterns.return_value = []
        adapter = BatonAdapter(learning_store=store)
        assert await adapter._build_learned_patterns("claude-code") is None
        kwargs = store.get_patterns.call_args.kwargs
        assert kwargs["pattern_types"] == INJECTABLE_PATTERN_TYPES


    @pytest.mark.parametrize(
        "allowed",
        [
            ["semantic_insight"],
            ["semantic_insight", "validation_failure"],
            ("semantic_insight",),  # any Collection, not just a list
        ],
    )
    def test_query_returns_only_allowlisted_types(
        self, tmp_path: Path, allowed: list[str]
    ) -> None:
        """get_patterns admits exactly the allowlisted types from a real store."""
        store = GlobalLearningStore(tmp_path / "learning.db")
        try:
            self._store_with_one_of_each(
                store,
                [
                    "resource_anomaly",
                    "resource_correlation",
                    "semantic_insight",
                    "validation_failure",
                ],
            )
            got = {
                r.pattern_type
                for r in store.get_patterns(min_priority=0.0, limit=100, pattern_types=allowed)
            }
            assert got == set(allowed)
        finally:
            store.close()

    def test_query_empty_allowlist_matches_nothing(self, tmp_path: Path) -> None:
        """An empty allowlist is a filter that matches nothing, never 'no filter'."""
        store = GlobalLearningStore(tmp_path / "learning.db")
        try:
            self._store_with_one_of_each(store, ["semantic_insight", "validation_failure"])
            unfiltered = store.get_patterns(min_priority=0.0, limit=100)
            assert len(unfiltered) == 2
            assert store.get_patterns(min_priority=0.0, limit=100, pattern_types=()) == []
            assert store.get_patterns(min_priority=0.0, limit=100, pattern_types=[]) == []
        finally:
            store.close()

    def test_query_allowlist_and_single_type_both_apply(self, tmp_path: Path) -> None:
        """pattern_types narrows; combined with pattern_type the row must satisfy both."""
        store = GlobalLearningStore(tmp_path / "learning.db")
        try:
            self._store_with_one_of_each(store, ["semantic_insight", "validation_failure"])
            both = store.get_patterns(
                min_priority=0.0,
                limit=100,
                pattern_type="validation_failure",
                pattern_types=["semantic_insight", "validation_failure"],
            )
            assert [r.pattern_type for r in both] == ["validation_failure"]
            conflict = store.get_patterns(
                min_priority=0.0,
                limit=100,
                pattern_type="semantic_insight",
                pattern_types=["validation_failure"],
            )
            assert conflict == []
        finally:
            store.close()

    def test_query_without_allowlist_is_unchanged(self, tmp_path: Path) -> None:
        """Omitting pattern_types keeps today's behaviour, telemetry included."""
        store = GlobalLearningStore(tmp_path / "learning.db")
        try:
            self._store_with_one_of_each(store, ["resource_anomaly", "semantic_insight"])
            got = {r.pattern_type for r in store.get_patterns(min_priority=0.0, limit=100)}
            assert got == {"resource_anomaly", "semantic_insight"}
        finally:
            store.close()


# ── C3: byte cap on the rendered learned-pattern block ─────────────────────


def _long_record(store: GlobalLearningStore, name: str, size: int) -> str:
    """A semantic_insight whose rendered line is about ``size`` bytes long."""
    # "[○] name: " + description  -> description carries nearly all the bytes.
    return _record(
        store,
        "semantic_insight",
        name,
        description="x" * size,
    )


def _rendered_section(entries: list[tuple[str, str]]) -> bytes:
    """The bytes the Musician actually receives, from the REAL renderer."""
    from marianne.prompts.templating import PromptBuilder

    texts = [text for _, text in entries]
    return PromptBuilder._format_patterns_section(PromptBuilder, texts).encode("utf-8")


class TestLearnedPatternByteCap:
    """C3: the learned-pattern block a Musician receives stays under its byte cap.

    The cap is stated on what is received, not on what the builder fetches.
    ``PromptBuilder._format_patterns_section`` shows the first 5 of the
    builder's lines inside 198 bytes of fixed boilerplate, adding ``"N. "`` and
    a newline to each. So the cap binds on the first 5 lines, with a text
    budget of 2048 - 198 - 5*4 = 1830 bytes. These tests assert against the
    real renderer, so a change to that boilerplate breaks them rather than
    silently moving the cap.
    """

    CAP = 2048

    @pytest.mark.asyncio
    async def test_section_stays_under_cap_when_first_line_alone_exceeds_it(
        self, tmp_path: Path
    ) -> None:
        """One enormous pattern is truncated, not skipped and not passed through."""
        from marianne.daemon.baton.adapter import BatonAdapter

        store = GlobalLearningStore(tmp_path / "learning.db")
        _long_record(store, "huge", size=5000)
        _record(store, "semantic_insight", "small", description="A short insight.")
        adapter = BatonAdapter(learning_store=store)
        try:
            entries = await adapter._build_learned_patterns("claude-code")
            assert entries is not None and len(entries) == 2
            assert len(_rendered_section(entries)) <= self.CAP
            # truncated, not dropped: the huge pattern still contributes text
            assert len(entries[0][1]) > len("x" * 200)
            assert "truncated" in entries[0][1]
        finally:
            store.close()

    @pytest.mark.asyncio
    async def test_section_stays_under_cap_when_lines_sum_over_it(
        self, tmp_path: Path
    ) -> None:
        """Five lines that are each under the cap but sum past it are trimmed."""
        from marianne.daemon.baton.adapter import BatonAdapter

        store = GlobalLearningStore(tmp_path / "learning.db")
        # each line ~450 bytes -> ~2250 bytes for five, over the 1830 budget
        for i in range(5):
            _long_record(store, f"line-{i}", size=430)
        adapter = BatonAdapter(learning_store=store)
        try:
            entries = await adapter._build_learned_patterns("claude-code")
            assert entries is not None and len(entries) == 5
            assert len(_rendered_section(entries)) <= self.CAP
            # no line was skipped to get there
            assert len(entries) == 5
        finally:
            store.close()

    @pytest.mark.asyncio
    async def test_small_patterns_are_untouched(self, tmp_path: Path) -> None:
        """A block that already fits is byte-for-byte what it was before the cap."""
        from marianne.daemon.baton.adapter import BatonAdapter

        store = GlobalLearningStore(tmp_path / "learning.db")
        _record(store, "semantic_insight", "a", description="First insight.")
        _record(store, "validation_failure", "b", description="Second insight.")
        adapter = BatonAdapter(learning_store=store)
        try:
            entries = await adapter._build_learned_patterns("claude-code")
            assert entries is not None
            assert [text for _, text in entries] == [
                "[○] a: First insight.",
                "[○] b: Second insight.",
            ]
        finally:
            store.close()

    @pytest.mark.parametrize(
        ("line", "max_bytes", "expected"),
        [
            # Each case's input is LONGER than its budget, so a cut really happens.
            # room = budget - 3 (marker "…"). The cut lands on a codepoint boundary.
            ("ééééé", 5, "é…"),  # room 2: one 2-byte 'é', not half of the second
            ("ééééé", 9, "ééé…"),  # room 6: exactly three
            ("中文字中", 6, "中…"),  # room 3: one 3-byte code point
            ("a\U0001D11Eba", 5, "a…"),  # room 2: 'a' fits, the 4-byte one does not
            # room 5: 'a' plus one whole 4-byte code point fits exactly
            ("a\U0001D11Eba\U0001D11Eb", 8, "a\U0001D11E…"),
            # room 4: a 4-byte code point would leave no room for the marker
            ("a\U0001D11Eba\U0001D11Eb", 7, "a…"),
            ("abcdefghijklmnopqrstuvwxyz", 8, "abcde…"),  # ASCII: room 5 is a plain byte count
            # A line that already fits is returned unchanged, with no marker.
            ("éé", 7, "éé"),
            ("abcdef", 6, "abcdef"),
            # A budget that cannot hold the marker yields what fits of it, never more.
            ("abcdef", 0, ""),
            ("abcdef", 2, ""),
            ("abcdef", 1, ""),
        ],
    )
    def test_truncation_respects_utf8_boundaries(
        self, line: str, max_bytes: int, expected: str
    ) -> None:
        """A line is cut on a codepoint boundary and never exceeds its budget."""
        from marianne.daemon.baton.adapter import _cap_line_bytes

        out = _cap_line_bytes(line, max_bytes=max_bytes, marker="…")
        assert out == expected
        assert len(out.encode("utf-8")) <= max_bytes
        out.encode("utf-8").decode("utf-8")  # strict: valid UTF-8


    @pytest.mark.asyncio
    async def test_one_huge_line_does_not_starve_the_others(self, tmp_path: Path) -> None:
        """A giant first line leaves the other shown lines a real share, not a bare marker."""
        from marianne.daemon.baton.adapter import (
            LEARNED_PATTERN_BLOCK_MAX_BYTES,
            BatonAdapter,
        )

        store = GlobalLearningStore(tmp_path / "learning.db")
        _long_record(store, "huge", size=5000)
        for i in range(4):
            _long_record(store, f"tail-{i}", size=200)
        adapter = BatonAdapter(learning_store=store)
        try:
            entries = await adapter._build_learned_patterns("claude-code")
            assert entries is not None and len(entries) == 5
            rendered = len(_rendered_section(entries))
            assert rendered <= LEARNED_PATTERN_BLOCK_MAX_BYTES
            # every shown line still carries text of its own pattern
            for _, text in entries[:5]:
                assert text.count("x") >= 100, text
            # only the line that had to give something up is marked
            marked = [text for _, text in entries if "truncated" in text]
            assert len(marked) == 1
            assert "truncated" in entries[0][1]
        finally:
            store.close()

    @pytest.mark.asyncio
    async def test_ids_stay_paired_with_what_was_injected(self, tmp_path: Path) -> None:
        """Every entry keeps its id and position, including the never-rendered tail."""
        from marianne.daemon.baton.adapter import BatonAdapter

        store = GlobalLearningStore(tmp_path / "learning.db")
        ids = [_long_record(store, f"p-{i}", size=400) for i in range(9)]
        adapter = BatonAdapter(learning_store=store)
        try:
            entries = await adapter._build_learned_patterns("claude-code")
            assert [pid for pid, _ in entries] == ids
            assert all(text for _, text in entries)
        finally:
            store.close()

    def test_renderer_constants_match_the_real_renderer(self) -> None:
        """The cap's assumptions about prompts/templating.py are still true.

        The cap is enforced in the adapter but the block is assembled in
        ``PromptBuilder._format_patterns_section``. If that renderer changes how
        many lines it shows or what boilerplate it adds, the cap's budget is
        wrong — so the assumptions are asserted against the real function here.
        """
        from marianne.daemon.baton.adapter import (
            _PATTERNS_RENDERED_LINES,
            _PATTERNS_SECTION_OVERHEAD_BYTES,
        )
        from marianne.prompts.templating import PromptBuilder

        section = PromptBuilder._format_patterns_section
        lines = [f"L{i}" for i in range(12)]
        shown = section(PromptBuilder, lines)
        # the 6th line (and beyond) never reaches the prompt
        assert "6. L5" not in shown
        assert "5. L4" in shown
        assert sum(1 for i in range(12) if f"{i + 1}. L{i}" in shown) == _PATTERNS_RENDERED_LINES

        # fixed cost = section(one one-byte line) - that line's own bytes
        one = section(PromptBuilder, ["X"])
        assert len(one.encode("utf-8")) - len("1. X\n") == _PATTERNS_SECTION_OVERHEAD_BYTES


# ── C4: reversible archive of existing resource_anomaly rows ─────────────────


def _seed_archive_store(store: GlobalLearningStore) -> dict[str, list[str]]:
    """A store with anomalies, real patterns, and an unrelated soft-delete.

    Returns the ids by role. The ``foreign_soft_delete`` row is NOT an
    anomaly: it was archived by something else, so the reverse must leave it
    alone (a predicate-keyed reverse would wrongly resurrect it).
    """
    anomaly_ids = [
        _record(store, "resource_anomaly", f"anomaly-{i}", description="PID grew")
        for i in range(3)
    ]
    insight_ids = [
        _record(store, "semantic_insight", f"insight-{i}", description="Useful.")
        for i in range(2)
    ]
    foreign_id = _record(store, "semantic_insight", "foreign", description="Archived elsewhere.")
    store.soft_delete_pattern(foreign_id)
    return {
        "anomalies": anomaly_ids,
        "insights": insight_ids,
        "foreign_soft_delete": foreign_id,
    }


def _active_ids(store: GlobalLearningStore, pattern_type: str) -> set[str]:
    """Ids of the active rows of one type, read straight from the table."""
    with store._get_connection() as conn:
        rows = conn.execute(
            "SELECT id FROM patterns WHERE pattern_type = ? AND COALESCE(active, 1) = 1",
            (pattern_type,),
        ).fetchall()
    return {r["id"] for r in rows}


class TestResourceAnomalyArchive:
    """C4: archive existing resource_anomaly rows, reversibly, without deleting.

    The archive is keyed on the recorded id set. A reverse keyed on the
    predicate ``pattern_type='resource_anomaly' AND active=0`` cannot tell
    rows this migration archived from rows anything else archived.
    """

    def test_archive_deactivates_only_anomalies_and_counts_them(self, tmp_path: Path) -> None:
        from marianne.learning.migration import archive_resource_anomalies

        store = GlobalLearningStore(tmp_path / "learning.db")
        try:
            seeded = _seed_archive_store(store)
            result = archive_resource_anomalies(store)
            assert result.archived == 3
            assert set(result.pattern_ids) == set(seeded["anomalies"])
            assert _active_ids(store, "resource_anomaly") == set()
            assert _active_ids(store, "semantic_insight") == set(seeded["insights"])
        finally:
            store.close()

    def test_archive_is_idempotent(self, tmp_path: Path) -> None:
        from marianne.learning.migration import archive_resource_anomalies

        store = GlobalLearningStore(tmp_path / "learning.db")
        try:
            _seed_archive_store(store)
            assert archive_resource_anomalies(store).archived == 3
            second = archive_resource_anomalies(store)
            assert second.archived == 0
            assert second.pattern_ids == ()
        finally:
            store.close()

    def test_archive_deletes_nothing(self, tmp_path: Path) -> None:
        from marianne.learning.migration import archive_resource_anomalies

        store = GlobalLearningStore(tmp_path / "learning.db")
        try:
            _seed_archive_store(store)
            with store._get_connection() as conn:
                before = conn.execute("SELECT COUNT(*) AS count FROM patterns").fetchone()["count"]
            archive_resource_anomalies(store)
            with store._get_connection() as conn:
                after = conn.execute("SELECT COUNT(*) AS count FROM patterns").fetchone()["count"]
            assert after == before == 6
        finally:
            store.close()

    def test_reverse_restores_exactly_the_recorded_set(self, tmp_path: Path) -> None:
        from marianne.learning.migration import (
            archive_resource_anomalies,
            restore_resource_anomalies,
        )

        store = GlobalLearningStore(tmp_path / "learning.db")
        try:
            seeded = _seed_archive_store(store)
            result = archive_resource_anomalies(store)
            restored = restore_resource_anomalies(store, result)
            assert restored == 3
            assert _active_ids(store, "resource_anomaly") == set(seeded["anomalies"])
            # the unrelated soft-delete is still archived — not resurrected
            assert seeded["foreign_soft_delete"] not in _active_ids(store, "semantic_insight")
        finally:
            store.close()

    def test_stats_still_count_archived_rows(self, tmp_path: Path) -> None:
        from marianne.learning.migration import archive_resource_anomalies

        store = GlobalLearningStore(tmp_path / "learning.db")
        try:
            _seed_archive_store(store)
            before = store.get_execution_stats()["total_patterns"]
            archive_resource_anomalies(store)
            after = store.get_execution_stats()["total_patterns"]
            assert before == after == 6
        finally:
            store.close()

    def test_archive_survives_a_store_reopen(self, tmp_path: Path) -> None:
        """The archive is on disk, not in memory."""
        from marianne.learning.migration import archive_resource_anomalies

        db = tmp_path / "learning.db"
        store = GlobalLearningStore(db)
        _seed_archive_store(store)
        assert archive_resource_anomalies(store).archived == 3
        store.close()

        reopened = GlobalLearningStore(db)
        try:
            assert _active_ids(reopened, "resource_anomaly") == set()
            assert archive_resource_anomalies(reopened).archived == 0
        finally:
            reopened.close()

    def test_archive_records_when_it_ran(self, tmp_path: Path) -> None:
        from marianne.learning.migration import archive_resource_anomalies

        store = GlobalLearningStore(tmp_path / "learning.db")
        try:
            _seed_archive_store(store)
            result = archive_resource_anomalies(store)
            assert result.archived_at.tzinfo is not None
        finally:
            store.close()

    def test_reverse_leaves_a_reactivated_row_alone(self, tmp_path: Path) -> None:
        """A row something else re-activated is not counted as restored by us."""
        from marianne.learning.migration import (
            archive_resource_anomalies,
            restore_resource_anomalies,
        )

        store = GlobalLearningStore(tmp_path / "learning.db")
        try:
            seeded = _seed_archive_store(store)
            result = archive_resource_anomalies(store)
            # something else brings the first anomaly back on its own
            with store._get_connection() as conn:
                conn.execute(
                    "UPDATE patterns SET active = 1 WHERE id = ?",
                    (seeded["anomalies"][0],),
                )
            assert restore_resource_anomalies(store, result) == 2
            assert _active_ids(store, "resource_anomaly") == set(seeded["anomalies"])
        finally:
            store.close()

    def test_reverse_ignores_an_id_that_no_longer_exists(self, tmp_path: Path) -> None:
        """The reverse does not fail or over-count when a recorded id is gone."""
        from marianne.learning.migration import AnomalyArchiveResult, restore_resource_anomalies

        store = GlobalLearningStore(tmp_path / "learning.db")
        try:
            seeded = _seed_archive_store(store)
            with store._get_connection() as conn:
                conn.execute(
                    "UPDATE patterns SET active = 0 WHERE id IN (?, ?)",
                    tuple(seeded["anomalies"][:2]),
                )
            gone = AnomalyArchiveResult(
                archived=3,
                pattern_ids=(*seeded["anomalies"][:2], "does-not-exist"),
                archived_at=datetime.now(UTC),
            )
            assert restore_resource_anomalies(store, gone) == 2
        finally:
            store.close()

    def test_archive_includes_rows_with_null_active(self, tmp_path: Path) -> None:
        """A pre-v14 row (NULL active) is treated as active and archived."""
        from marianne.learning.migration import archive_resource_anomalies

        store = GlobalLearningStore(tmp_path / "learning.db")
        try:
            seeded = _seed_archive_store(store)
            with store._get_connection() as conn:
                conn.execute(
                    "UPDATE patterns SET active = NULL WHERE id = ?",
                    (seeded["anomalies"][1],),
                )
            result = archive_resource_anomalies(store)
            assert result.archived == 3
            with store._get_connection() as conn:
                still_null = conn.execute(
                    "SELECT COUNT(*) AS count FROM patterns WHERE id = ? AND active IS NULL",
                    (seeded["anomalies"][1],),
                ).fetchone()["count"]
            assert still_null == 0
        finally:
            store.close()

    def test_archive_and_reverse_handle_more_rows_than_sqlites_variable_limit(
        self, tmp_path: Path
    ) -> None:
        """The live store has ~44,000 anomaly rows; SQLite caps bound variables.

        Found by running the migration on a copy of the live store: binding one
        placeholder per id raises ``too many SQL variables`` past 32,766. This
        is deliberately larger than that limit.
        """
        from marianne.learning.migration import (
            archive_resource_anomalies,
            restore_resource_anomalies,
        )

        store = GlobalLearningStore(tmp_path / "learning.db")
        n = 33_000
        try:
            # write directly: record_pattern() per row would be far too slow
            with store.batch_connection() as conn:
                conn.executemany(
                    "INSERT INTO patterns (id, pattern_type, pattern_name, description, "
                    "occurrence_count, first_seen, last_seen, last_confirmed, "
                    "led_to_success_count, led_to_failure_count, effectiveness_score, "
                    "variance, context_tags, priority_score, active) "
                    "VALUES (?, 'resource_anomaly', ?, 'PID grew', 1, ?, ?, ?, "
                    "0, 0, 0.5, 0.0, '[]', 0.5, 1)",
                    [
                        (f"anom-{i:06d}", f"anomaly-{i}", "2026-01-01T00:00:00",
                         "2026-01-01T00:00:00", "2026-01-01T00:00:00")
                        for i in range(n)
                    ],
                )
                assert conn.execute("SELECT COUNT(*) FROM patterns").fetchone()[0] == n

            result = archive_resource_anomalies(store)
            assert result.archived == n
            assert len(result.pattern_ids) == n

            with store._get_connection() as conn:
                active = conn.execute(
                    "SELECT COUNT(*) FROM patterns WHERE COALESCE(active, 1) = 1"
                ).fetchone()[0]
                total = conn.execute("SELECT COUNT(*) FROM patterns").fetchone()[0]
            assert active == 0
            assert total == n  # nothing deleted

            assert restore_resource_anomalies(store, result) == n
            with store._get_connection() as conn:
                active = conn.execute(
                    "SELECT COUNT(*) FROM patterns WHERE COALESCE(active, 1) = 1"
                ).fetchone()[0]
            assert active == n
        finally:
            store.close()
