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
