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
