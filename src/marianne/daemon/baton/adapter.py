"""BatonAdapter — wires the baton into the conductor.

Step 28: Replace monolithic execution with the baton's event-driven model.

The adapter is the bridge between the conductor (JobManager) and the baton
(BatonCore). It handles:

1. **Job submission → baton registration** (Surface 1)
   JobConfig → Sheet[] → SheetExecutionState[] → BatonCore.register_job()

2. **Dispatch callback → backend acquisition** (Surface 2)
   BatonCore dispatches → adapter acquires backend → spawns musician task

3. **Prompt assembly** (Surface 3)
   Creates SheetContext, calls PromptBuilder.build_sheet_prompt()

4. **State synchronization** (Surface 4)
   BatonSheetStatus ↔ CheckpointState.SheetStatus mapping

5. **EventBus integration** (Surface 5)
   Baton events → ObserverEvent format → EventBus.publish()

6. **Rate limit callback bridge** (Surface 6)
   Musician extracts wait time → SheetAttemptResult → baton handles

7. **Lifecycle** (Surface 8)
   The adapter is always initialized by the conductor at startup

Design decisions:
- Checkpoint is source of truth. Baton rebuilds from checkpoint on restart.
- Save checkpoint FIRST, then update baton state (prevents re-execution).
- The adapter does NOT own the baton's main loop — the manager runs it.
- Concert support: sequential score submission (option 1 from wiring analysis).

Wiring analysis: ``step-28-wiring-analysis.md`` from the v1-beta-v3
movement-2 workspace (preserved in the project's private history archive).
"""

from __future__ import annotations

import asyncio
import os
import signal
import stat as _stat
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from marianne.core.checkpoint import AuthoredEntry
from marianne.core.config.a2a import AgentCard
from marianne.core.config.classes import InstrumentResolution
from marianne.core.config.execution import (
    CodeExecutionConfig,
    SkipWhenCommand,
    StaleDetectionConfig,
)
from marianne.core.config.flow import ConcertTrigger
from marianne.core.config.instrument_settings import coerce_first_output_timeout
from marianne.core.config.instruments import validate_openai_response_format
from marianne.core.constants import VALIDATION_PASS_RATE_KEY
from marianne.core.errors.codes import ErrorCode
from marianne.core.expressions import parse_expression
from marianne.core.sheet import Sheet
from marianne.daemon.a2a.inbox import A2AInbox
from marianne.daemon.a2a.registry import AgentCardRegistry
from marianne.daemon.baton.backend_pool import InstrumentNotRegisteredError
from marianne.daemon.baton.core import BatonCore, CronHandler
from marianne.daemon.baton.events import (
    MEMORY_CONFIG_ERROR,
    MEMORY_UNSUPPORTED,
    A2ATaskRouted,
    A2ATaskSubmitted,
    CronTick,
    EscalationResolved,
    FermataCheck,
    FlowConcertSubmitted,
    FlowRunFinished,
    LoopFactsReady,
    RateLimitHit,
    SheetAttemptResult,
    SheetSkipped,
    StaleCheck,
    to_observer_event,
)
from marianne.daemon.baton.flow import FlowActionRequest
from marianne.daemon.baton.flow_actions import execute_run_action, prefetch_file_facts
from marianne.daemon.baton.musician import sheet_task
from marianne.daemon.baton.skip import evaluate_skip_command
from marianne.daemon.baton.state import (
    AttemptContext,
    AttemptMode,
    BatonSheetStatus,
    SheetExecutionState,
)
from marianne.daemon.output_hub import OutputStreamHub
from marianne.daemon.technique_router import TechniqueRouter
from marianne.execution.base import (
    FIRST_OUTPUT_TIMEOUT_UNSET,
    RESPONSE_FORMAT_UNSET,
    FirstOutputTimeoutResolution,
    ResponseFormatResolution,
)
from marianne.execution.validation.history import FailureHistoryStore, HistoricalFailure
from marianne.utils.process import (
    _proc_start_ticks as _leader_start_ticks,
)
from marianne.utils.process import safe_killpg as _safe_killpg

if TYPE_CHECKING:
    from marianne.core.checkpoint import AppliedPatternDict, CheckpointState
    from marianne.core.config.flow import LoopConfig, SheetTriggerConfig
    from marianne.core.config.job import PromptConfig
    from marianne.core.config.learning import LearningConfig
    from marianne.core.config.memory import MemoryConfig
    from marianne.core.config.spec import SpecCorpusConfig, SpecFragment
    from marianne.core.config.workspace import CrossSheetConfig
    from marianne.core.flow_state import FlowState
    from marianne.daemon.baton.backend_pool import BackendPool
    from marianne.daemon.baton.dispatch import DispatchConfig
    from marianne.daemon.baton.memory_gate import MemoryDispatchGate
    from marianne.daemon.baton.prompt import PromptRenderer
    from marianne.daemon.baton.timer import TimerHandle
    from marianne.daemon.event_bus import EventBus
    from marianne.daemon.mcp_pool import McpPoolManager
    from marianne.daemon.types import ObserverEvent
    from marianne.learning.store import GlobalLearningStore
    from marianne.learning.store.models import PatternRecord

from marianne.core.logging import get_logger

_logger = get_logger("daemon.baton.adapter")

# Type alias for the persist callback.
# Called after significant baton state transitions to persist the
# CheckpointState to the registry for crash recovery.
# Phase 2: replaces the old StateSyncCallback that mapped between
# two state representations. Now there's one shared SheetState —
# persistence is all that's needed.
PersistCallback = Callable[[str], None]
FlowPauseCallback = Callable[[str], Awaitable[None]]
FlowConcertCallback = Callable[
    [str, str | ConcertTrigger], Awaitable[tuple[bool, str | None, str | None]]
]

# #206: async reporter mirroring baton rate limits to the daemon-level
# RateLimitCoordinator. Signature: (instrument, wait_seconds, job_id,
# sheet_num). The manager injects its ``_on_rate_limit`` here; the adapter
# only ever WRITES through it (the baton's own InstrumentState remains the
# single authority for dispatch decisions).
RateLimitReporter = Callable[[str, float, str, int], Awaitable[None]]

# #133: sync provider of runtime diagnostics for failure-evidence enrichment.
# job_id -> {"observer_events": [ObserverEvent-shaped dicts, newest first],
# "resources": {"memory_mb": ...}} or None. Manager injects a closure over
# ObserverRecorder's in-memory ring + ResourceMonitor's cached memory read —
# both pure in-process reads, safe in the dispatch path. READ-only.
DiagnosticSnapshotFn = Callable[[str], "dict[str, Any] | None"]

# Backward compat aliases — tests may import these
StateSyncCallback = Callable[[str, int, str, SheetExecutionState | None], None]

# Phase 1 process lifecycle: grace window between SIGTERM and SIGKILL when
# preempt-killing process groups for a deregistering job. The backend's own
# finally block uses the same interval independently (belt and suspenders).
# See docs/specs/2026-04-16-process-lifecycle-design.md (Change 3).
_KILL_GRACE_SECONDS = 2.0

# Inbox depth monitoring (#222). The inbox is intentionally unbounded, so a
# sustained-large depth means the consumer is falling behind (a stall) rather
# than normal load — instantaneous depth is O(active sheets), well under this.
# Crossing the threshold emits a rate-limited WARNING so the trend is visible
# long before OOM. The real liveness fixes are timeouts (#309, #310).
_INBOX_WARN_SIZE = 512
_INBOX_WARN_INTERVAL = 30.0  # seconds between repeated high-water warnings

# GH #624: one event handler that raises must not end the event loop. Each
# failure is logged at error with its traceback. A handler that fails the SAME
# way repeatedly is not retried in a hot loop: after MORE than this many
# consecutive failures of one event type, further events of that type are
# logged at warning (with the running count) and not passed to the handler —
# so a handler is invoked at most (threshold + 1) times in a row. The (threshold
# + 1)th invocation is its chance to recover. A different event type is still
# handled. Only a SUCCESS of the failing event type clears its bound — a
# success of another type does not, or an inbox alternating the two would
# invoke the broken handler on every occurrence. Counted, not timed, so the
# bound is deterministic.
_HANDLER_FAILURE_SKIP_THRESHOLD = 8


@dataclass
class ProcessGroupCleanupResult:
    """Observable process-group effects of one Baton deregistration."""

    cleanup_generation: str = "unbound"
    tracked_process_groups: int = 0
    sigterm_attempted: int = 0
    sigterm_succeeded: int = 0
    sigterm_failed: int = 0
    sigterm_skipped: int = 0
    escalation_state: str = "not_needed"
    sigkill_attempted: int = 0
    sigkill_succeeded: int = 0
    sigkill_failed: int = 0
    residual_check_state: str = "unverified"
    residual_process_groups: int | None = None

    def to_dict(self) -> dict[str, int | str | None]:
        """Return identifier-free cleanup evidence for status and logs."""
        return asdict(self)


# Phase 2: identity mappings — kept for test backward compat
_BATON_TO_CHECKPOINT: dict[BatonSheetStatus, str] = {
    s: s.value for s in BatonSheetStatus
}
_CHECKPOINT_TO_BATON: dict[str, BatonSheetStatus] = {
    s.value: s for s in BatonSheetStatus
}

# #452: statuses whose persisted fallback identity survives recovery and
# registration. A COMPLETED/SKIPPED/CANCELLED sheet that fell back to a
# fallback instrument finished there — its checkpoint carries the true
# identity (advance_fallback + F-490 sync), and the Sheet entity only knows
# the primary. Rewriting the name while the model writes stay guarded
# fabricates a never-executed instrument/model pair. FAILED is deliberately
# absent: a recovered failed sheet retries from the primary (#187/#190),
# and its name/model/history all reset together.
_KEEP_IDENTITY: frozenset[BatonSheetStatus] = frozenset(
    {
        BatonSheetStatus.COMPLETED,
        BatonSheetStatus.SKIPPED,
        BatonSheetStatus.CANCELLED,
    }
)


def baton_to_checkpoint_status(status: BatonSheetStatus) -> str:
    """Identity mapping — Phase 2 unified the enums.

    Kept for backward compatibility with tests that import this function.
    Since BatonSheetStatus IS SheetStatus, this is just status.value.
    """
    return status.value


def checkpoint_to_baton_status(status: str) -> BatonSheetStatus:
    """Reconstruct SheetStatus from string — Phase 2 unified the enums.

    Kept for backward compatibility with tests that import this function.
    """
    return BatonSheetStatus(status)


def _price_row_for(
    models: list[Any], effective_model: str | None, default_model: str | None,
) -> Any:
    """The ModelCapacity row a sheet is priced at (GH #522).

    The sheet's effective model wins (exact name, then names compared with a
    ``[1m]`` suffix stripped), then the profile's default model, then the
    first row. ``models`` is non-empty by the caller's check.
    """

    def _norm(name: str | None) -> str:
        return (name or "").removesuffix("[1m]").lower()

    for wanted in (effective_model, default_model):
        if not wanted:
            continue
        for row in models:
            if row.name == wanted:
                return row
        for row in models:
            if _norm(row.name) == _norm(wanted):
                return row
    return models[0]


def _mcp_runtime_socket_paths(
    pool: Any,
    mcp_servers: dict[str, str],
) -> dict[str, Path]:
    """Resolve active MCP technique names to pool Unix socket paths."""

    socket_paths: dict[str, Path] = {}
    get_socket_path = getattr(pool, "get_socket_path", None)
    is_running = getattr(pool, "is_running", None)
    if not callable(get_socket_path):
        return socket_paths

    for technique_name, server_name in mcp_servers.items():
        if callable(is_running) and not is_running(str(server_name)):
            continue
        raw_path = get_socket_path(str(server_name))
        if raw_path is None:
            continue
        socket_paths[str(technique_name)] = Path(raw_path)
    return socket_paths


def _mcp_socket_bind_mounts(socket_paths: dict[str, Path]) -> list[Path]:
    """Return host directories that must be visible to sandboxed code mode."""

    mounts = {
        path.parent
        for path in socket_paths.values()
        if path.is_absolute()
    }
    return sorted(mounts)


# =============================================================================
# EventBus integration — Surface 5
# =============================================================================


def attempt_result_to_observer_event(
    result: SheetAttemptResult,
) -> ObserverEvent:
    """Convert a SheetAttemptResult to the ObserverEvent format.

    Maps baton musician results to the event names the EventBus
    subscribers expect (dashboard, learning hub, notifications).

    Args:
        result: The musician's execution report.

    Returns:
        Dict matching the ObserverEvent TypedDict shape.
    """
    if result.rate_limited:
        event_name = "rate_limit.active"
    elif result.execution_success and result.validation_pass_rate >= 100.0:
        event_name = "sheet.completed"
    elif result.execution_success:
        event_name = "sheet.partial"
    else:
        event_name = "sheet.failed"

    return {
        "job_id": result.job_id,
        "sheet_num": result.sheet_num,
        "event": event_name,
        "data": {
            "instrument": result.instrument_name,
            "attempt": result.attempt,
            "success": result.execution_success,
            VALIDATION_PASS_RATE_KEY: result.validation_pass_rate,
            "cost_usd": result.cost_usd,
            "duration_seconds": result.duration_seconds,
            "rate_limited": result.rate_limited,
            "error_classification": result.error_classification,
            "model_used": result.model_used,
        },
        "timestamp": result.timestamp,
    }


def skipped_to_observer_event(event: SheetSkipped) -> ObserverEvent:
    """Convert a SheetSkipped event to ObserverEvent format.

    Args:
        event: The sheet skip event.

    Returns:
        Dict matching the ObserverEvent TypedDict shape.
    """
    return {
        "job_id": event.job_id,
        "sheet_num": event.sheet_num,
        "event": "sheet.skipped",
        "data": {"reason": event.reason},
        "timestamp": event.timestamp,
    }


# =============================================================================
# Sheet conversion utilities
# =============================================================================


def _authored_entries(sheet: Any) -> list[AuthoredEntry]:
    """The sheet entity's chain as the score authored it: primary first, then the fallbacks."""
    head_config = dict(sheet.instrument_config)
    raw = head_config.get("model")
    entries = [
        AuthoredEntry(
            name=sheet.instrument_name,
            model=str(raw) if raw is not None else None,
            config=head_config,
        )
    ]
    for name, fallback_config in zip(
        sheet.instrument_fallbacks, sheet.instrument_fallback_configs, strict=False
    ):
        entry_config = dict(fallback_config)
        raw_fallback = entry_config.get("model")
        entries.append(
            AuthoredEntry(
                name=name,
                model=str(raw_fallback) if raw_fallback is not None else None,
                config=entry_config,
            )
        )
    return entries


def sheets_to_execution_states(
    sheets: list[Sheet],
    *,
    max_retries: int = 3,
    max_completion: int = 5,
) -> dict[int, SheetExecutionState]:
    """Convert Sheet entities to SheetExecutionState dict for baton registration.

    Each Sheet becomes a SheetExecutionState with the baton's extended
    tracking fields. The sheet_num is the dict key.

    Args:
        sheets: List of Sheet entities from build_sheets().
        max_retries: Maximum normal retry attempts per sheet.
        max_completion: Maximum completion mode attempts per sheet.

    Returns:
        Dict of sheet_num → SheetExecutionState.
    """
    states: dict[int, SheetExecutionState] = {}
    for sheet in sheets:
        raw_model = sheet.instrument_config.get("model")
        states[sheet.num] = SheetExecutionState(
            sheet_num=sheet.num,
            instrument_name=sheet.instrument_name,
            instrument_resolution=(
                sheet.instrument_resolution
                if isinstance(sheet.instrument_resolution, InstrumentResolution)
                else None
            ),
            model=str(raw_model) if raw_model is not None else None,
            max_retries=max_retries,
            max_completion=max_completion,
            fallback_chain=list(sheet.instrument_fallbacks),
            fallback_configs=[dict(c) for c in sheet.instrument_fallback_configs],
            balance_chain=bool(getattr(sheet, "balance_chain", False)),
            primary_config=dict(sheet.instrument_config),
            sheet_timeout_seconds=sheet.timeout_seconds,
        )
        states[sheet.num].remember_primary_identity()
    return states


def extract_dependencies(config: Any) -> dict[int, list[int]]:
    """Extract baton-compatible dependency graph from a JobConfig.

    The baton expects: ``{sheet_num: [dep_sheet_num, ...]}``

    When ``config.sheet.dependencies`` is set (non-empty), it is used
    as the authoritative DAG.  Stage-level dependencies are expanded to
    sheet-level: if stage S has a fan-out of 3 (sheets 4,5,6) and
    depends on stage T (sheets 1,2,3), each of 4/5/6 depends on all of
    1/2/3.  Stages not listed in the dependencies map are treated as
    having no dependencies (independent).

    When ``config.sheet.dependencies`` is empty or absent, falls back to
    the legacy linear chain: all sheets in stage N+1 depend on all sheets
    in stage N.

    Args:
        config: Parsed JobConfig with sheet.get_fan_out_metadata().

    Returns:
        Dict of sheet_num → list of dependency sheet_nums.
    """
    total = config.sheet.total_sheets

    # Group sheets by stage
    stage_sheets: dict[int, list[int]] = {}
    for num in range(1, total + 1):
        meta = config.sheet.get_fan_out_metadata(num)
        stage = meta.stage
        stage_sheets.setdefault(stage, []).append(num)

    raw_deps = getattr(config.sheet, "dependencies", None)
    yaml_deps: dict[int, list[int]] = (
        raw_deps if isinstance(raw_deps, dict) else {}
    )

    if yaml_deps:
        # Check if dependencies are already expanded to sheet-level.
        # The config model expands stage-level deps to sheet-level at parse
        # time (SheetConfig._expand_fan_out) and clears fan_out={} to prevent
        # re-expansion.  When that has happened, the dep keys are sheet nums
        # (potentially > total_stages) and the values reference sheet nums.
        # We must NOT re-expand already-expanded deps — that produces wrong
        # results (GH#167 variant: double expansion).
        fan_out = getattr(config.sheet, "fan_out", None)
        already_expanded = not fan_out  # fan_out cleared → deps are sheet-level

        if already_expanded:
            _logger.debug(
                "extract_dependencies.using_pre_expanded",
                extra={
                    "sheet_count": total,
                    "dep_entries": len(yaml_deps),
                },
            )
            # Deps are already sheet-level.  Ensure every sheet has an entry
            # (sheets not in the map have no dependencies).
            deps: dict[int, list[int]] = {}
            for num in range(1, total + 1):
                deps[num] = list(yaml_deps.get(num, []))
            return deps

        # Dependencies are still stage-level (fan_out not yet applied, or
        # no fan-out declared).  Expand each stage-level dep to sheet level.
        _logger.debug(
            "extract_dependencies.expanding_stage_deps",
            extra={"stage_count": len(stage_sheets), "dep_edges": len(yaml_deps)},
        )
        deps = {}
        for stage, sheet_nums in stage_sheets.items():
            stage_deps: list[int] = yaml_deps.get(stage, [])
            # Expand: replace each dep-stage with ALL sheets in that stage
            expanded: list[int] = []
            for dep_stage in stage_deps:
                expanded.extend(stage_sheets.get(dep_stage, [dep_stage]))
            for sn in sheet_nums:
                deps[sn] = list(expanded)
        return deps

    # Fallback: linear chain (legacy behavior for scores without
    # explicit dependencies).
    _logger.debug(
        "extract_dependencies.linear_fallback",
        extra={"stage_count": len(stage_sheets)},
    )
    sorted_stages = sorted(stage_sheets.keys())
    deps = {}

    for i, stage in enumerate(sorted_stages):
        if i == 0:
            for num in stage_sheets[stage]:
                deps[num] = []
        else:
            prev_stage = sorted_stages[i - 1]
            prev_sheets = stage_sheets[prev_stage]
            for num in stage_sheets[stage]:
                deps[num] = list(prev_sheets)

    return deps


# =============================================================================
# BatonAdapter — the central wiring module
# =============================================================================


def _attempt_entry_config(
    sheet_config: object, state: SheetExecutionState,
) -> dict[str, Any]:
    """The config of the chain entry this attempt runs on.

    Position 0 is the state's ``primary_config`` when the chain carries one
    (`balance` may have rotated a different entry to the front, #473) and
    the sheet's merged instrument_config otherwise; a fallback position is
    its index-aligned entry in ``fallback_configs`` (#342).
    """
    if state.current_instrument_index == 0:
        if state.primary_config is not None:
            return state.primary_config
        return sheet_config if isinstance(sheet_config, dict) else {}
    fallback_idx = state.current_instrument_index - 1
    if fallback_idx < len(state.fallback_configs) and isinstance(
        state.fallback_configs[fallback_idx], dict,
    ):
        return state.fallback_configs[fallback_idx]
    return {}


@dataclass
class UnchangedVerdict:
    skip: bool
    reason: str = ""
    detail: str = ""
    stdout_tail: str = ""


class BatonAdapter:
    """Bridges the conductor (JobManager) and the baton (BatonCore).

    The adapter owns:
    - A BatonCore instance (event loop, sheet registry, state machine)
    - A mapping of job_id → Sheet[] (for prompt rendering at dispatch time)
    - Active musician tasks (asyncio.Task per dispatched sheet)

    The adapter does NOT own:
    - The BackendPool (injected by the manager)
    - The EventBus (injected by the manager)
    - The CheckpointState (managed by the manager's state backend)

    Usage::

        adapter = BatonAdapter(event_bus=bus)
        adapter.set_backend_pool(pool)

        # Register a job
        adapter.register_job("j1", sheets, deps)

        # Run the baton (blocks until shutdown)
        await adapter.run()
    """

    def __init__(
        self,
        *,
        event_bus: EventBus | None = None,
        max_concurrent_sheets: int = 10,
        state_sync_callback: StateSyncCallback | None = None,
        persist_callback: PersistCallback | None = None,
        learning_store: GlobalLearningStore | None = None,
        rate_limit_reporter: RateLimitReporter | None = None,
        diagnostic_snapshot_fn: DiagnosticSnapshotFn | None = None,
        flow_pause_callback: FlowPauseCallback | None = None,
        flow_concert_callback: FlowConcertCallback | None = None,
    ) -> None:
        """Initialize the BatonAdapter.

        Args:
            event_bus: Optional EventBus for publishing events to subscribers.
            max_concurrent_sheets: Global concurrency ceiling for dispatch.
            state_sync_callback: Deprecated — kept for backward compat.
                Phase 2 uses persist_callback instead.
            persist_callback: Called with job_id after significant state
                transitions (terminal, dispatch) to persist CheckpointState
                to the registry. Replaces the sync layer.
            learning_store: Optional GlobalLearningStore handle for injecting
                learned patterns into prompts (#200). None (and store-less
                paths) cleanly skip the layer.
            rate_limit_reporter: Optional async write-through to the daemon's
                RateLimitCoordinator (#206). Every RateLimitHit the run loop
                processes is mirrored here so daemon-level consumers
                (backpressure, submit-time warnings, the scheduler) see the
                same limits the baton is already enforcing at dispatch.
                None (tests, standalone use) skips the mirror.
            diagnostic_snapshot_fn: Optional sync runtime-diagnostics
                provider (#133): observer file/process events + resource
                state attached to the retry failure-evidence context so the
                agent sees what its previous attempt actually did. Fail-open;
                None skips enrichment (plain #201 evidence).
        """
        from marianne.daemon.baton.timer import TimerWheel

        # Shared inbox breaks the circular dependency: TimerWheel needs
        # the inbox to deliver fired events, BatonCore needs the timer
        # to schedule them. Create the inbox first, pass to both.
        inbox: asyncio.Queue[Any] = asyncio.Queue()
        self._timer_wheel = TimerWheel(inbox)
        self._baton = BatonCore(timer=self._timer_wheel, inbox=inbox)
        self._event_bus = event_bus
        self._max_concurrent_sheets = max_concurrent_sheets
        self._persist_callback = persist_callback
        self._learning_store = learning_store
        self._rate_limit_reporter = rate_limit_reporter
        self._diagnostic_snapshot_fn = diagnostic_snapshot_fn
        self._flow_pause_callback = flow_pause_callback
        self._flow_concert_callback = flow_concert_callback
        self._flow_pause_announced: set[str] = set()
        # Deprecated compat attributes — tests set/read these directly
        self._state_sync_callback = state_sync_callback
        self._synced_status: dict[tuple[str, int], str] = {}

        # Job → Sheet mapping for prompt rendering
        self._job_sheets: dict[str, dict[int, Sheet]] = {}

        # Active musician tasks: (job_id, sheet_num) → Task
        self._active_tasks: dict[tuple[str, int], asyncio.Task[Any]] = {}
        self._active_dispatch_epochs: dict[tuple[str, int], int] = {}
        self._flow_fact_tasks: dict[tuple[str, str, int], asyncio.Task[None]] = {}
        self._flow_action_tasks: dict[tuple[str, int, int], asyncio.Task[None]] = {}
        # Acquired instrument/model for each live musician. Sheet state can be
        # relabelled WAITING or advanced to a fallback before this task exits.
        self._active_execution_details: dict[
            tuple[str, int], tuple[str, str | None]
        ] = {}
        # Monotonic dispatch time per live musician, so a drain can say how
        # long each sheet it is waiting on has been running (GH #476).
        self._active_started_at: dict[tuple[str, int], float] = {}
        self._baton.set_active_execution_probe(self._is_execution_active)

        # Idle-based stale detection (#349/#350). Per-job config captured at
        # registration; per-sheet dispatch time (wall clock) is the floor for
        # the idle window so pre-existing workspace files / a quiet start don't
        # false-positive, and re-dispatch (retry) resets the window. The marker
        # set records sheets cancelled *for staleness* so _on_musician_done
        # classifies the synthetic failure as STALE rather than CANCELLED.
        self._stale_configs: dict[str, StaleDetectionConfig] = {}
        self._stale_dispatch_time: dict[tuple[str, int], float] = {}
        self._stale_markers: set[tuple[str, int]] = set()
        # #344: consecutive idle-AND-alive strikes per sheet. The kill is
        # deferred while the subprocess is alive (a silent finalize / network
        # wait looks idle but is not stuck); only after
        # ``max_idle_checks_before_kill`` strikes is an alive sheet killed.
        self._stale_idle_strikes: dict[tuple[str, int], int] = {}
        # #361: sheets currently being polled for a FERMATA resolution marker.
        # The run loop reconciles this against FERMATA status: a newly-FERMATA
        # sheet gets EscalationNeeded published + a FermataCheck scheduled; a
        # sheet that has left FERMATA is discarded. Handles both fresh entry and
        # restart-recovery uniformly.
        self._fermata_polling: set[tuple[str, int]] = set()

        # Last time an inbox high-water WARNING was emitted (#222), so the loop
        # doesn't spam a log line on every event once the queue is deep.
        self._inbox_warn_logged_at: float = 0.0

        # Phase 1 process lifecycle: in-memory PID/PGID tracking per
        # dispatched sheet. Populated by the backend's
        # ``_on_process_group_spawned`` callback (wired by
        # ``_musician_wrapper``), cleared by the wrapper's finally and by
        # ``_on_musician_done``. Read by ``deregister_job`` to drive
        # preemptive killpg. In-memory only — lost on conductor restart,
        # which is Phase 4 recovery's job.
        #
        # Phase 3 replaces this with SheetState.process_pid/pgid; this
        # dict may then be kept as a fast-path cache or removed entirely.
        # See docs/specs/2026-04-16-process-lifecycle-design.md (Change 3).
        self._active_pids: dict[tuple[str, int], tuple[int, int]] = {}
        # GH #487 kill-safety: kernel start ticks of each tracked group
        # leader, captured at _track_process time alongside the (pid, pgid)
        # pair. ``_active_pids`` values stay bare (pid, pgid) 2-tuples for
        # every existing reader/test; the identity lives HERE, keyed the
        # same. The kill consumers verify the leader's identity before
        # killpg: a stale entry whose pgid was recycled by an unrelated
        # process is refused (logged, never signalled), so a missed untrack
        # can never route TERM->KILL into a live unrelated group.
        self._active_pid_ticks: dict[tuple[str, int], int | None] = {}
        self._cleanup_generation_counter = 0
        self._event_generation_counter = 0
        self._cleanup_generations: dict[str, str] = {}
        self._cleanup_results: dict[
            tuple[str, str], ProcessGroupCleanupResult
        ] = {}

        # Interactive-mode sheets per job. Recorded at dispatch when the
        # sheet's merged instrument_config opts into interactive execution.
        # The stale check consults this to SKIP the workspace-mtime idle
        # kill for these sheets — the interactive driver owns idle handling
        # (busy/idle screen detection + nudges); two independent
        # kill-deciders would race. Dead-task detection still applies.
        # Cleared on deregister.
        self._interactive_sheets: dict[str, set[int]] = {}

        # #352 inc-3: live per-sheet output streaming. Instruments emit
        # drain chunks into hub writers wired per dispatch; `mzt watch`
        # consumes via the job.output.stream IPC handler. Ephemeral —
        # rings clear on deregister, lost on restart (stdout_tail persists).
        self._output_hub = OutputStreamHub()

        # BackendPool — injected via set_backend_pool()
        self._backend_pool: BackendPool | None = None
        self._mcp_pool: McpPoolManager | None = None

        # Per-job PromptRenderer — created when prompt_config is provided
        self._job_renderers: dict[str, PromptRenderer] = {}

        # Per-job CrossSheetConfig — enables cross-sheet context (F-210)
        self._job_cross_sheet: dict[str, CrossSheetConfig] = {}
        # Per-job LearningConfig — gates global learned-pattern prompt
        # injection. Outcome recording is owned elsewhere; this map only
        # controls whether prior patterns are fed back into the next prompt.
        self._job_learning_configs: dict[str, LearningConfig] = {}

        # Per-job spec corpus (#204). The manager loads + populates the frozen
        # SpecCorpusConfig off-loop and passes it here; per-sheet tag filtering
        # at dispatch is a pure dict op (no I/O). Only stored when fragments
        # exist, so _build_spec_fragments returns None for spec-less jobs.
        self._job_spec_config: dict[str, SpecCorpusConfig] = {}
        self._job_spec_tags: dict[str, dict[int, list[str]]] = {}

        # Per-job completion events — set when all sheets reach terminal state
        self._completion_events: dict[str, asyncio.Event] = {}

        # Per-job TechniqueRouter — created when the job declares techniques.
        # The router classifies musician output (prose, code, tool calls, A2A)
        # and is consumed by sheet_task() at dispatch time. Jobs without
        # techniques have no router (backward compat — classification skipped).
        self._job_routers: dict[str, TechniqueRouter] = {}

        # Per-job technique declarations — stored when the job declares
        # techniques so the dispatch loop can resolve them per-sheet into a
        # manifest for prompt injection. Jobs without techniques are absent
        # from this map (backward compat — resolution skipped, manifest None).
        self._job_techniques: dict[str, dict[str, Any]] = {}

        # Memory (GH #496): jobs that declare a `memory:` key, and the gate the
        # conductor injects. All logic lives in daemon/baton/memory_gate.py; a job
        # without `memory:` is absent from this map and never touches the gate.
        self._memory_gate: MemoryDispatchGate | None = None
        self._job_memory: dict[str, tuple[MemoryConfig, dict[int, str]]] = {}

        # Internal A2A runtime state. Agent cards are registered per running
        # job; inboxes hold delegated tasks until the target's next A2A-enabled
        # sheet renders its prompt. These structures are in-memory only today;
        # restart persistence requires a checkpoint schema extension.
        self._a2a_registry = AgentCardRegistry()
        self._a2a_inboxes: dict[str, A2AInbox] = {}
        self._a2a_job_agents: dict[str, str] = {}
        # #209: per-job opt-in code execution config (default None = off).
        self._job_code_execution: dict[str, CodeExecutionConfig] = {}

        # #360/#119: per-job, per-sheet skip_when command predicates. Evaluated at
        # dispatch time in _musician_wrapper before any render/backend work;
        # exit 0 → terminal skip. Absent job/sheet → no predicate (no-op).
        self._job_skip_commands: dict[str, dict[int, SkipWhenCommand]] = {}

        # #570: per-job skip_when unchanged predicate structures
        self._job_skip_unchanged: dict[str, dict[int, SkipWhenCommand]] = {}
        self._job_unchanged_enabled: set[str] = set()
        self._job_unchanged_taint: dict[str, set[int]] = {}
        self._job_unchanged_deps: dict[str, dict[int, tuple[int, ...]]] = {}
        self._job_unchanged_skipped: dict[str, set[int]] = {}
        self._job_unchanged_tails: dict[str, dict[int, str]] = {}
        self._job_unchanged_pending: dict[
            tuple[str, int, int | None], tuple[dict[str, str], list[dict[str, str]]]
        ] = {}
        self._job_unchanged_unusable: set[str] = set()
        self._job_ledger_scope: dict[str, str] = {}
        self._job_declared_products: dict[str, dict[int, list[str]]] = {}

        # Per-job completion status: True = all sheets completed, False = has failures
        self._completion_results: dict[str, bool] = {}

        # Running state
        self._running = False
        self._baton_task: asyncio.Task[Any] | None = None

        # Set when the adapter stops (run() exits or shutdown() is called) so
        # waiters on wait_for_completion() don't sit on a completion event that
        # will never fire once the engine is gone (#309). The wait stays free of
        # any total timeout — jobs legitimately run for hours — and leans on
        # per-sheet StaleCheck for genuinely-stuck sheets.
        self._shutdown_event = asyncio.Event()

        # GH #624: per-event handler fault accounting (see
        # _HANDLER_FAILURE_SKIP_THRESHOLD) and the reason the loop ended
        # without a shutdown request, if it ever does.
        self._consecutive_handler_failures = 0
        self._last_failed_event_type: str | None = None
        self._loop_fault: str | None = None

    @property
    def baton(self) -> BatonCore:
        """The underlying BatonCore instance."""
        return self._baton

    @property
    def output_hub(self) -> OutputStreamHub:
        """Live per-sheet output rings + subscriptions (#352 inc-3)."""
        return self._output_hub

    @property
    def is_running(self) -> bool:
        """Whether the baton's event loop is running."""
        return self._running

    @property
    def loop_fault(self) -> str | None:
        """Why the event loop ended without a shutdown request, or ``None``.

        ``None`` while the loop is healthy, has not started, or stopped because
        a shutdown was requested. Otherwise a one-line reason naming the
        exception that ended it. The manager and the health check read this
        property rather than recomputing liveness from the task handle.
        """
        return self._loop_fault

    def set_backend_pool(self, pool: BackendPool) -> None:
        """Inject the BackendPool for backend acquisition.

        Must be called before dispatching any sheets.

        Args:
            pool: The backend pool from the manager.
        """
        self._backend_pool = pool
        # The pool's registry is the truth for "loaded and usable": the baton
        # must not seat a fallback the pool would refuse (#607). A pool that
        # cannot enumerate its profiles cannot vouch for any, so it binds none
        # and the baton's own registration stays the voucher.
        self._baton.set_profile_authority(
            pool if callable(getattr(pool, "loaded_profile_names", None)) else None
        )

    def set_cron_handler(self, handler: CronHandler) -> None:
        """Configure the recurring-score callback on the baton core."""
        self._baton.set_cron_handler(handler)

    def schedule_cron_tick(
        self,
        delay_seconds: float,
        event: CronTick,
    ) -> TimerHandle:
        """Schedule a recurring-score tick on the shared timer wheel."""
        return self._timer_wheel.schedule(delay_seconds, event)

    def cancel_cron_tick(self, handle: TimerHandle) -> bool:
        """Cancel a recurring-score tick that has not fired yet."""
        return self._timer_wheel.cancel(handle)

    def set_mcp_pool(self, pool: McpPoolManager | None) -> None:
        """Inject the shared MCP pool used for dispatch-time config files."""
        self._mcp_pool = pool

    def set_memory_gate(self, gate: MemoryDispatchGate | None) -> None:
        """Inject the memory dispatch gate; jobs already registered are handed to it."""
        self._memory_gate = gate
        if gate is not None:
            for job_id, (memory, names) in self._job_memory.items():
                gate.register_job(job_id, memory, names)

    def configure_retry(
        self,
        *,
        base_delay: float | None = None,
        exponential_base: float | None = None,
        max_delay: float | None = None,
        jitter: bool | None = None,
        startup_failure_floor: float | None = None,
        startup_failure_window: float | None = None,
    ) -> None:
        """Thread the score's RetryConfig backoff settings to the baton (#196).

        Pass-through to ``BatonCore.configure_retry``. Called once per job at
        registration (and recovery) so score-level ``retry:`` timing reaches the
        scheduler instead of the hardcoded defaults.
        """
        self._baton.configure_retry(
            base_delay=base_delay,
            exponential_base=exponential_base,
            max_delay=max_delay,
            jitter=jitter,
            startup_failure_floor=startup_failure_floor,
            startup_failure_window=startup_failure_window,
        )

    # =========================================================================
    # Job Registration — Surface 1
    # =========================================================================

    def register_job(
        self,
        job_id: str,
        sheets: list[Sheet],
        dependencies: dict[int, list[int]],
        *,
        max_cost_usd: float | None = None,
        max_sheet_cost_usd: float | None = None,
        max_retries: int = 3,
        max_completion: int = 5,
        completion_threshold_percent: float = 0.0,
        escalation_enabled: bool = False,
        self_healing_enabled: bool = False,
        prompt_config: PromptConfig | None = None,
        learning_config: LearningConfig | None = None,
        parallel_enabled: bool | None = None,
        parallel_max_concurrent: int | None = None,
        parallel_fail_fast: bool = False,
        cross_sheet: CrossSheetConfig | None = None,
        pacing_seconds: float = 0.0,
        live_sheets: dict[int, SheetExecutionState] | None = None,
        techniques: dict[str, Any] | None = None,
        memory: MemoryConfig | None = None,
        memory_movement_names: dict[int, str] | None = None,
        stale_detection: StaleDetectionConfig | None = None,
        spec_config: SpecCorpusConfig | None = None,
        spec_tags: dict[int, list[str]] | None = None,
        stagger_delay_ms: int = 0,
        skip_when: dict[int, SkipWhenCommand] | None = None,
        code_execution: CodeExecutionConfig | None = None,
        agent_card: AgentCard | None = None,
        cleanup_generation: str | None = None,
        schedule_id: str | None = None,
        scheduled_due_at: float | None = None,
        loops: dict[str, LoopConfig] | None = None,
        triggers: dict[str, SheetTriggerConfig] | None = None,
        flow_state: FlowState | None = None,
        flow_variables: dict[str, Any] | None = None,
        declared_products: dict[int, list[str]] | None = None,
        ledger_scope: str | None = None,
    ) -> None:
        """Register a job with the baton for event-driven execution.

        Converts Sheet entities to SheetExecutionState and registers
        them with the baton's sheet registry.

        Phase 2: when ``live_sheets`` is provided, uses those SheetState
        objects directly instead of creating new ones. This ensures the
        baton writes to the same objects that live in ``_live_states``,
        eliminating the need for a sync layer.

        Args:
            job_id: Unique job identifier (conductor job_id).
            sheets: Sheet entities from build_sheets().
            dependencies: Dependency graph {sheet_num: [dep_nums]}.
            max_cost_usd: Optional per-job cost limit.
            max_retries: Max normal retry attempts per sheet.
            max_completion: Max completion mode attempts per sheet.
            escalation_enabled: Enter fermata on exhaustion.
            self_healing_enabled: Try self-healing on exhaustion.
            prompt_config: Optional PromptConfig for full prompt rendering.
                When provided, creates a PromptRenderer for this job that
                handles the complete 9-layer prompt assembly pipeline.
            parallel_enabled: Whether parallel execution is enabled. Explicit
                False enforces the score-facing serial contract; None retains
                legacy direct-caller scheduling behavior.
            parallel_max_concurrent: Score-owned dispatch ceiling when parallel
                execution is enabled. None preserves legacy/global behavior.
            parallel_fail_fast: Stop starting new sheets in this job after a
                failure when parallel execution is enabled.
            cross_sheet: Optional CrossSheetConfig for cross-sheet context
                (F-210). When provided, the adapter collects previous sheet
                outputs and workspace files at dispatch time.
            cleanup_generation: Optional manager-issued execution generation.
                Direct adapter registrations allocate their own local value.
        """
        self._ensure_job_state_collections()
        self._flow_pause_announced.discard(job_id)
        self.begin_cleanup_generation(job_id, cleanup_generation)

        # Store sheets for prompt rendering at dispatch time
        self._job_sheets[job_id] = {s.num: s for s in sheets}

        # Capture idle stale-detection config (#349/#350); default = disabled.
        self._stale_configs[job_id] = stale_detection or StaleDetectionConfig()

        # Store cross-sheet config (F-210)
        if cross_sheet is not None:
            self._job_cross_sheet[job_id] = cross_sheet
        if learning_config is not None:
            self._job_learning_configs[job_id] = learning_config
        else:
            self._job_learning_configs.pop(job_id, None)

        # Store spec corpus (#204). Only when fragments exist — an empty
        # corpus stores nothing, so _build_spec_fragments returns None.
        if spec_config is not None and spec_config.fragments:
            self._job_spec_config[job_id] = spec_config
        if spec_tags:
            self._job_spec_tags[job_id] = spec_tags
        if skip_when:
            self._job_skip_commands[job_id] = {
                n: r for n, r in skip_when.items() if r.command is not None
            }
        else:
            self._job_skip_commands.pop(job_id, None)

        self._index_unchanged(
            job_id,
            sheets,
            dependencies,
            skip_when,
            loops,
            declared_products=declared_products,
            ledger_scope=ledger_scope,
            enabled=True,
        )

        # Create PromptRenderer if config is available (F-104)
        if prompt_config is not None:
            from marianne.daemon.baton.prompt import PromptRenderer

            total_sheets = len(sheets)
            total_stages = len({s.movement for s in sheets}) or 1
            self._job_renderers[job_id] = PromptRenderer(
                prompt_config=prompt_config,
                total_sheets=total_sheets,
                total_stages=total_stages,
                parallel_enabled=bool(parallel_enabled),
                job_id=job_id,
                schedule_id=schedule_id,
                scheduled_due_at=scheduled_due_at,
            )

        # Create completion event for this job
        self._completion_events[job_id] = asyncio.Event()

        # Stage 2a: instantiate a TechniqueRouter when techniques are declared.
        # The router is shared across all sheets in the job (it is stateless —
        # pure regex classification, no per-sheet setup). Jobs that declare
        # zero techniques (or omit the argument entirely) do not get a
        # router, so sheet_task() skips classification and output_kind stays
        # None. This preserves backward compatibility for scores written
        # before techniques existed.
        if techniques:
            self._job_routers[job_id] = TechniqueRouter()
            self._job_techniques[job_id] = techniques

        if memory is not None:
            self._job_memory[job_id] = (memory, dict(memory_movement_names or {}))
            if self._memory_gate is not None:
                self._memory_gate.register_job(job_id, memory, memory_movement_names)

        # #209: code execution needs a router to classify output into code
        # blocks, even when no techniques are declared. Store the config and
        # ensure a router exists when opted in.
        if code_execution is not None and code_execution.enabled:
            self._job_code_execution[job_id] = code_execution
            if job_id not in self._job_routers:
                self._job_routers[job_id] = TechniqueRouter()

        self._register_a2a_job(job_id, agent_card)

        # Phase 2: use live_sheets (shared with _live_states) when provided.
        # This makes the baton write directly to the same SheetState objects
        # the manager serves via get_job_status — no sync layer needed.
        if live_sheets is not None:
            # Enrich existing SheetState objects with baton scheduling fields.
            # Identity writes (#452) apply only to non-terminal sheets. The
            # production caller (manager.py) always passes fresh PENDING
            # states, where the writes are idempotent over primary values —
            # but the baton's states ARE the manager's live states (mutation
            # is persistence), so a future re-register over an executed
            # COMPLETED-on-fallback sheet must not rewrite its identity.
            # Scheduling enrichment still applies to every live sheet.
            for sheet in sheets:
                s = live_sheets.get(sheet.num)
                if s is not None:
                    s.adopt_authored_chain(
                        _authored_entries(sheet), finished=s.status in _KEEP_IDENTITY
                    )
                    s.max_retries = max_retries
                    s.max_completion = max_completion
                    s.sheet_timeout_seconds = sheet.timeout_seconds
            states = live_sheets
        else:
            states = sheets_to_execution_states(
                sheets,
                max_retries=max_retries,
                max_completion=max_completion,
            )

        # Register with baton. Adapter-managed records always expose an integer
        # event generation; direct BatonCore callers retain legacy None.
        event_generation = self._next_event_generation()
        self._baton.register_job(
            job_id,
            states,
            dependencies,
            escalation_enabled=escalation_enabled,
            self_healing_enabled=self_healing_enabled,
            pacing_seconds=pacing_seconds,
            max_concurrent=(
                parallel_max_concurrent
                if parallel_enabled is True
                else 1 if parallel_enabled is False else None
            ),
            fail_fast=parallel_fail_fast if parallel_enabled is True else False,
            stagger_delay_ms=stagger_delay_ms if parallel_enabled is not False else 0,
            completion_threshold_percent=completion_threshold_percent,
            event_generation=event_generation,
            workspace=(sheets[0].workspace if sheets else None),  # #201: for healing ErrorContext
            loops=loops,
            triggers=triggers,
            flow_state=flow_state,
            flow_variables=flow_variables,
        )

        # Set cost limits if configured
        if max_cost_usd is not None:
            self._baton.set_job_cost_limit(job_id, max_cost_usd)
        if max_sheet_cost_usd is not None:
            for sheet in sheets:
                self._baton.set_sheet_cost_limit(job_id, sheet.num, max_sheet_cost_usd)

        _logger.info(
            "adapter.job_registered",
            extra={
                "job_id": job_id,
                "sheet_count": len(sheets),
                "dependency_count": len(dependencies),
                "max_retries": max_retries,
                "max_completion": max_completion,
            },
        )

        # Kick the event loop so dispatch_ready runs for the newly registered
        # sheets.  Without this the loop blocks on inbox.get() forever
        # because no musician or timer has produced an event yet. Coalesced (#222).
        self._baton.enqueue_dispatch_retry()

    def get_router(self, job_id: str) -> TechniqueRouter | None:
        """Return the per-job TechniqueRouter, or None if not activated.

        The router is created by :meth:`register_job` when the job declares
        one or more techniques. Jobs without techniques (the default for
        legacy scores) have no router and classification is skipped.

        Args:
            job_id: The job to look up.

        Returns:
            The job's TechniqueRouter if one was activated, else None.
        """
        return self._job_routers.get(job_id)

    def get_a2a_inbox(self, job_id: str) -> A2AInbox | None:
        """Return the per-job A2A inbox, or None when no card is registered."""
        self._ensure_a2a_state()
        return self._a2a_inboxes.get(job_id)

    def get_process_group_cleanup_result(
        self,
        job_id: str,
        cleanup_generation: str | None = None,
    ) -> ProcessGroupCleanupResult | None:
        """Return the live cleanup evidence for a deregistered job.

        The returned result is intentionally live while the SIGTERM grace
        callback is pending.  Callers can therefore observe the later
        SIGKILL and residual-process check instead of retaining the initial
        ``pending`` snapshot forever.
        """
        self._ensure_job_state_collections()
        generation = cleanup_generation or self._cleanup_generations.get(job_id)
        if generation is None:
            return None
        return self._cleanup_results.get((job_id, generation))

    def begin_cleanup_generation(
        self,
        job_id: str,
        cleanup_generation: str | None = None,
    ) -> str:
        """Begin or bind one local execution generation for cleanup evidence."""
        self._ensure_job_state_collections()
        generation = cleanup_generation
        if generation is None:
            self._cleanup_generation_counter += 1
            generation = f"cleanup-{self._cleanup_generation_counter}"
        current = self._cleanup_generations.get(job_id)
        if current == generation:
            return generation

        self._cleanup_generations[job_id] = generation
        # Mature historical results are no longer observable once a fresh
        # execution begins. Pending results stay alive only until their
        # captured grace callback records and logs its old-generation result.
        for key, result in list(self._cleanup_results.items()):
            if (
                key[0] == job_id
                and key[1] != generation
                and result.escalation_state != "pending"
            ):
                self._cleanup_results.pop(key, None)
        return generation

    def _ensure_a2a_state(self) -> None:
        """Initialize A2A attributes for normal and __new__ test instances."""
        if not hasattr(self, "_a2a_registry"):
            self._a2a_registry = AgentCardRegistry()
        if not hasattr(self, "_a2a_inboxes"):
            self._a2a_inboxes = {}
        if not hasattr(self, "_a2a_job_agents"):
            self._a2a_job_agents = {}

    def _ensure_job_state_collections(self) -> None:
        """Initialize late-added per-job maps for __new__ test instances."""
        if not hasattr(self, "_flow_pause_announced"):
            self._flow_pause_announced = set()
        if not hasattr(self, "_job_learning_configs"):
            self._job_learning_configs = {}
        if not hasattr(self, "_cleanup_generation_counter"):
            self._cleanup_generation_counter = 0
        if not hasattr(self, "_event_generation_counter"):
            self._event_generation_counter = 0
        if not hasattr(self, "_cleanup_generations"):
            self._cleanup_generations = {}
        if not hasattr(self, "_cleanup_results"):
            self._cleanup_results = {}
        if not hasattr(self, "_job_skip_commands"):
            self._job_skip_commands = {}
        if not hasattr(self, "_job_skip_unchanged"):
            self._job_skip_unchanged = {}
        if not hasattr(self, "_job_unchanged_enabled"):
            self._job_unchanged_enabled = set()
        if not hasattr(self, "_job_unchanged_taint"):
            self._job_unchanged_taint = {}
        if not hasattr(self, "_job_unchanged_deps"):
            self._job_unchanged_deps = {}
        if not hasattr(self, "_job_unchanged_skipped"):
            self._job_unchanged_skipped = {}
        if not hasattr(self, "_job_unchanged_tails"):
            self._job_unchanged_tails = {}
        if not hasattr(self, "_job_unchanged_pending"):
            self._job_unchanged_pending = {}
        if not hasattr(self, "_job_unchanged_unusable"):
            self._job_unchanged_unusable = set()
        if not hasattr(self, "_job_ledger_scope"):
            self._job_ledger_scope = {}
        if not hasattr(self, "_job_declared_products"):
            self._job_declared_products = {}

    def _next_event_generation(self) -> int:
        """Allocate a public custody identity for one managed registration."""
        self._ensure_job_state_collections()
        self._event_generation_counter += 1
        return self._event_generation_counter

    def _finish_cleanup_tracking(self, job_id: str, cleanup_generation: str) -> None:
        """Drop cleanup bookkeeping once no grace callback needs ownership."""
        self._cleanup_results.pop((job_id, cleanup_generation), None)
        if (
            self._cleanup_generations.get(job_id) == cleanup_generation
            and job_id not in self._baton._jobs
        ):
            self._cleanup_generations.pop(job_id, None)

    def _register_a2a_job(
        self,
        job_id: str,
        agent_card: AgentCard | None,
    ) -> None:
        """Register or clear the adapter's A2A state for a baton job."""
        self._ensure_a2a_state()
        if agent_card is None:
            self._a2a_registry.deregister(job_id)
            self._a2a_inboxes.pop(job_id, None)
            self._a2a_job_agents.pop(job_id, None)
            return

        self._a2a_registry.register(job_id, agent_card)
        self._a2a_job_agents[job_id] = agent_card.name

        inbox = self._a2a_inboxes.get(job_id)
        if inbox is None or inbox.agent_name != agent_card.name:
            self._a2a_inboxes[job_id] = A2AInbox(
                job_id=job_id,
                agent_name=agent_card.name,
            )

    def _render_a2a_context_for_dispatch(self, job_id: str) -> str | None:
        """Render and accept pending A2A inbox tasks for prompt injection."""
        self._ensure_a2a_state()
        inbox = self._a2a_inboxes.get(job_id)
        if inbox is None:
            return None

        pending = inbox.get_pending_tasks()
        if not pending:
            return None

        context = inbox.render_pending_context()
        if not context:
            return None

        for task in pending:
            inbox.mark_accepted(task.task_id)
        return context

    async def _publish_baton_observer_event(self, event: Any) -> None:
        """Publish a baton event to the observer bus without baton handling."""
        if self._event_bus is None:
            return

        try:
            await self._event_bus.publish(to_observer_event(event))
        except Exception:  # noqa: BLE001 — structured logger reports adapter.a2a_event_publish_failed
            _logger.warning(
                "adapter.a2a_event_publish_failed",
                extra={"event_type": type(event).__name__},
                exc_info=True,
            )

    async def _route_a2a_requests(self, event: SheetAttemptResult) -> None:
        """Route structured A2A requests from a completed sheet to inboxes."""
        if not event.execution_success or not event.a2a_requests:
            return

        registration_token = self._baton.get_job_registration_token(event.job_id)
        if not self._event_source_is_current(event, registration_token):
            return

        self._ensure_a2a_state()
        source_agent = self._a2a_job_agents.get(event.job_id, event.job_id)
        for request in event.a2a_requests:
            if not self._event_source_is_current(event, registration_token):
                return
            target_agent = str(request.get("target_agent", "")).strip()
            description = str(request.get("task_description", "")).strip()
            if not target_agent or not description:
                _logger.warning(
                    "adapter.a2a.request_ignored",
                    extra={
                        "job_id": event.job_id,
                        "sheet_num": event.sheet_num,
                        "reason": "missing target_agent or task_description",
                    },
                )
                continue

            context = request.get("context")
            if not isinstance(context, dict):
                context = {}
            context = dict(context)
            context.setdefault("source_job_id", event.job_id)
            context.setdefault("source_sheet_num", event.sheet_num)

            submitted = A2ATaskSubmitted(
                job_id=event.job_id,
                sheet_num=event.sheet_num,
                target_agent=target_agent,
                task_description=description,
                context=context,
            )
            await self._publish_baton_observer_event(submitted)
            # Observer publication is an await boundary. The source may have
            # been deregistered/reused while subscribers ran; stale work must
            # not cross the registration boundary into another job's inbox.
            if not self._event_source_is_current(event, registration_token):
                return

            target_job_id = self._a2a_registry.get_job_id_for_agent(target_agent)
            inbox = (
                self._a2a_inboxes.get(target_job_id)
                if target_job_id is not None
                else None
            )
            if target_job_id is None or inbox is None:
                _logger.warning(
                    "adapter.a2a.target_not_registered",
                    extra={
                        "job_id": event.job_id,
                        "sheet_num": event.sheet_num,
                        "target_agent": target_agent,
                    },
                )
                continue

            task = inbox.submit_task(
                source_job_id=event.job_id,
                source_agent=source_agent,
                description=description,
                context=context,
            )
            if self._persist_callback:
                self._persist_callback(target_job_id)

            routed = A2ATaskRouted(
                job_id=event.job_id,
                sheet_num=event.sheet_num,
                source_agent=source_agent,
                target_agent=target_agent,
                task_id=task.task_id,
            )
            await self._publish_baton_observer_event(routed)

    def _event_source_is_current(
        self,
        event: Any,
        registration_token: int | None,
    ) -> bool:
        """Revalidate both private registration and public event custody."""
        return (
            registration_token is not None
            and self._baton.is_job_registration_current(
                event.job_id, registration_token
            )
            and self._baton._event_generation_is_current(
                event.job_id,
                event.event_generation,
                event_type=type(event).__name__,
            )
        )

    @staticmethod
    def _leader_identity_matches(
        pid: int, recorded_ticks: int | None,
    ) -> bool:
        """GH #487 kill-safety: whether ``pid`` is still the tracked leader.

        Compares the leader's CURRENT kernel start ticks against the ticks
        captured at ``_track_process`` time (the ``DescendantIdentity``
        discipline). Refuse-only and fail-open:

        * no recorded ticks (probe gap at track time, legacy entry, or
          non-Linux) → True (proceed) — the #344 rule that a probe gap
          must never skip a legitimate kill;
        * recorded ticks but ``/proc/<pid>/stat`` unreadable NOW → True —
          the entry's process is provably dead-ish or the probe failed;
          killpg is the cleanup being asked for either way;
        * recorded ticks differ from the current ones → False (REFUSE) —
          the PID was reaped and recycled into an unrelated process; a
          group kill would hit whoever owns the pgid now.
        """
        if recorded_ticks is None:
            return True
        current = _leader_start_ticks(pid)
        if current is None:
            return True
        return current == recorded_ticks

    def _kill_active_pgroups(
        self,
        job_id: str,
        cleanup_generation: str,
    ) -> ProcessGroupCleanupResult:
        """Preempt-kill process groups for all active sheets of a job.

        Phase 1 item 5: sends SIGTERM to each tracked ``pgid`` synchronously,
        then schedules a follow-up SIGKILL after a grace window. The
        backend's own finally block performs the same escalation
        independently (belt and suspenders: preempt for responsiveness,
        ``finally`` for correctness). Both kill paths are idempotent.

        Daemon-own-group guard: never killpg a pgid matching
        ``os.getpgid(0)``. If ``start_new_session`` silently failed at
        spawn the subprocess could land in the daemon's own group;
        killing it would take the daemon down.

        Entries for this job are popped from ``_active_pids`` as they are
        processed so follow-on ``deregister_job`` work cannot re-kill.

        Args:
            job_id: The job whose active sheets should have their process
                groups torn down.
        """
        keys = [k for k in self._active_pids if k[0] == job_id]
        result = ProcessGroupCleanupResult(
            cleanup_generation=cleanup_generation,
            tracked_process_groups=len(keys),
        )
        if not keys:
            return result

        try:
            daemon_pgid: int | None = os.getpgid(0)
        except OSError:
            daemon_pgid = None

        sigterm_pgids: list[int] = []
        for key in keys:
            entry = self._active_pids.pop(key, None)
            recorded_ticks = self._active_pid_ticks.pop(key, None)
            if entry is None:
                continue
            _pid, pgid = entry
            if not self._leader_identity_matches(_pid, recorded_ticks):
                # GH #487: the tracked leader was reaped and the PID now
                # belongs to a different process — this entry is stale and
                # its pgid may name an unrelated live group. Never signal
                # on stale authority; log the refusal for forensics.
                _logger.error(
                    "adapter.kill.refused_recycled_pgid",
                    extra={
                        "job_id": job_id,
                        "sheet_num": key[1],
                        "pid": _pid,
                        "pgid": pgid,
                        "recorded_start_ticks": recorded_ticks,
                    },
                )
                result.sigterm_skipped += 1
                continue
            if pgid == daemon_pgid:
                # Suspicious: the spawned process shares our group.
                # Refuse to kill — the spawn-site safety check should have
                # caught this at spawn time, but guard here too.
                _logger.warning(
                    "adapter.deregister.pgid_matches_daemon",
                    extra={
                        "job_id": job_id,
                        "sheet_num": key[1],
                        "pgid": pgid,
                    },
                )
                result.sigterm_skipped += 1
                continue
            result.sigterm_attempted += 1
            try:
                if _safe_killpg(
                    pgid,
                    signal.SIGTERM,
                    context="adapter.deregister_sigterm",
                ):
                    sigterm_pgids.append(pgid)
                    result.sigterm_succeeded += 1
                else:
                    result.sigterm_failed += 1
            except (ProcessLookupError, PermissionError):
                result.sigterm_failed += 1

        if not sigterm_pgids:
            result.escalation_state = "not_scheduled"
            return result

        # Schedule SIGKILL escalation after grace. Fire-and-forget: if the
        # processes already exited (most likely — SIGTERM usually wins),
        # killpg raises ProcessLookupError, which we swallow.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No running loop — ``deregister_job`` was called from a
            # non-async context (tests, shutdown). SIGTERM alone suffices
            # for those paths; the backend's finally will escalate.
            result.escalation_state = "unavailable"
            return result

        result.escalation_state = "pending"
        result.residual_check_state = "pending"

        def _sigkill_pgroups(
            pgids: list[int] = sigterm_pgids,
            _daemon: int | None = daemon_pgid,
        ) -> None:
            result.escalation_state = "performed"
            for pgid in pgids:
                if pgid == _daemon:
                    continue
                result.sigkill_attempted += 1
                try:
                    if _safe_killpg(
                        pgid,
                        signal.SIGKILL,
                        context="adapter.deregister_sigkill",
                    ):
                        result.sigkill_succeeded += 1
                    else:
                        result.sigkill_failed += 1
                except (ProcessLookupError, PermissionError):
                    result.sigkill_failed += 1

            residual = 0
            check_unavailable = False
            for pgid in pgids:
                if pgid == _daemon:
                    continue
                try:
                    check_sent = _safe_killpg(
                        pgid,
                        0,
                        context="adapter.deregister_residual_check",
                    )
                except ProcessLookupError:
                    continue
                except PermissionError:
                    residual += 1
                except OSError:
                    check_unavailable = True
                else:
                    if check_sent:
                        residual += 1
                    else:
                        check_unavailable = True
            if check_unavailable:
                result.residual_check_state = "unverified"
                result.residual_process_groups = None
            else:
                result.residual_check_state = "residual" if residual else "clear"
                result.residual_process_groups = residual
            _logger.info(
                "adapter.deregister.cleanup_verified",
                extra={"job_id": job_id, **result.to_dict()},
            )
            self._finish_cleanup_tracking(job_id, cleanup_generation)

        loop.call_later(_KILL_GRACE_SECONDS, _sigkill_pgroups)
        return result

    def _kill_interactive_sessions(self, job_id: str) -> None:
        """Best-effort tmux cleanup for all interactive sessions of a job.

        PID tracking only covers the currently-active musician task. A prior
        interactive attempt can fail validation, clear its PID entry, and still
        leave its tmux session alive if cleanup was interrupted or tmux did not
        remove the session. On job cancellation/deregistration, kill every
        deterministic ``mzt-{job}-s*`` session so stale attempts cannot keep
        writing to the workspace after the job is gone from the roster.
        """
        try:
            from marianne.execution.instruments.interactive.tmux import (
                job_session_prefix,
                kill_sessions_with_prefix_sync,
            )

            killed = kill_sessions_with_prefix_sync(job_session_prefix(job_id))
        except Exception:  # noqa: BLE001 — structured logger reports adapter.interactive_session_sweep_failed
            _logger.warning(
                "adapter.interactive_session_sweep_failed",
                extra={"job_id": job_id},
                exc_info=True,
            )
            return
        if killed:
            _logger.warning(
                "adapter.interactive_sessions_killed",
                extra={"job_id": job_id, "sessions": killed, "count": len(killed)},
            )

    def deregister_job(self, job_id: str) -> ProcessGroupCleanupResult:
        """Remove a job from the adapter and baton.

        Cleans up all per-job state including active tasks.

        Args:
            job_id: The job to remove.
        """
        self._ensure_job_state_collections()
        cleanup_generation = self._cleanup_generations.get(job_id)
        if cleanup_generation is None:
            cleanup_generation = self.begin_cleanup_generation(job_id)

        # Phase 1 item 5: preempt-kill subprocess groups BEFORE cancelling
        # asyncio tasks. Task.cancel() delivers CancelledError through the
        # `await proc.communicate()` in the backend, whose finally block
        # will then kill the same group — but only when the await actually
        # wakes. A process blocked in an uninterruptible syscall would
        # leave the finally stuck. Preempt-SIGTERM forces the process to
        # exit, which unblocks communicate, which runs finally. Belt and
        # suspenders.
        cleanup_result = self._kill_active_pgroups(
            job_id,
            cleanup_generation,
        )
        result_key = (job_id, cleanup_generation)
        previous_cleanup = self._cleanup_results.get(result_key)
        if (
            cleanup_result.tracked_process_groups == 0
            and previous_cleanup is not None
        ):
            cleanup_result = previous_cleanup
        else:
            self._cleanup_results[result_key] = cleanup_result
        self._kill_interactive_sessions(job_id)

        # Cancel active musician tasks, but retain their occupancy records until
        # each task is physically done with cancellation cleanup/backend release.
        keys_to_cancel = [
            key for key in self._active_tasks if key[0] == job_id
        ]
        for key in keys_to_cancel:
            task = self._active_tasks[key]
            task.cancel(msg=f"deregister_job({job_id})")
        if keys_to_cancel:
            _logger.info(
                "adapter.deregister_job.tasks_cancelled",
                extra={
                    "job_id": job_id,
                    "cancelled_sheets": [k[1] for k in keys_to_cancel],
                },
            )

        # Remove from baton
        self._baton.deregister_job(job_id)

        # Only a pending SIGKILL/residual-check callback needs historical
        # bookkeeping. Terminal cleanup evidence is returned to the caller and
        # must not accumulate per unique recurrence ID in a long-lived daemon.
        if cleanup_result.escalation_state != "pending":
            self._finish_cleanup_tracking(job_id, cleanup_generation)

        # Remove sheet mapping, renderer, cross-sheet config, and completion tracking
        self._job_sheets.pop(job_id, None)
        self._job_renderers.pop(job_id, None)
        self._job_cross_sheet.pop(job_id, None)
        self._job_learning_configs.pop(job_id, None)
        self._job_spec_config.pop(job_id, None)
        self._job_spec_tags.pop(job_id, None)
        self._completion_events.pop(job_id, None)
        self._completion_results.pop(job_id, None)
        self._job_routers.pop(job_id, None)
        self._job_techniques.pop(job_id, None)
        _memory_gate = getattr(self, "_memory_gate", None)
        job_memory = getattr(self, "_job_memory", {})
        if job_memory.pop(job_id, None) is not None and _memory_gate is not None:
            _memory_gate.deregister_job(job_id)
        self._ensure_a2a_state()
        self._a2a_registry.deregister(job_id)
        self._a2a_inboxes.pop(job_id, None)
        self._a2a_job_agents.pop(job_id, None)
        self._job_code_execution.pop(job_id, None)
        self._job_skip_commands.pop(job_id, None)
        self._job_skip_unchanged.pop(job_id, None)
        self._job_unchanged_enabled.discard(job_id)
        self._job_unchanged_taint.pop(job_id, None)
        self._job_unchanged_deps.pop(job_id, None)
        self._job_unchanged_skipped.pop(job_id, None)
        self._job_unchanged_tails.pop(job_id, None)
        self._job_unchanged_unusable.discard(job_id)
        self._job_ledger_scope.pop(job_id, None)
        self._job_declared_products.pop(job_id, None)
        pending_keys = [pk for pk in self._job_unchanged_pending if pk[0] == job_id]
        for pk in pending_keys:
            self._job_unchanged_pending.pop(pk, None)
        self._interactive_sheets.pop(job_id, None)
        # #352 inc-3: drop the job's output rings (memory bound).
        self._output_hub.clear_job(job_id)

        # Idle stale-detection cleanup (#349/#350): drop the job config and any
        # per-sheet idle-window / stale-marker state for this job.
        self._stale_configs.pop(job_id, None)
        stale_keys = [k for k in self._stale_dispatch_time if k[0] == job_id]
        for k in stale_keys:
            self._stale_dispatch_time.pop(k, None)
            self._stale_markers.discard(k)
            self._stale_idle_strikes.pop(k, None)
        for k in [k for k in self._stale_idle_strikes if k[0] == job_id]:
            self._stale_idle_strikes.pop(k, None)
        for k in [k for k in self._fermata_polling if k[0] == job_id]:
            self._fermata_polling.discard(k)

        # Clean up vestigial _synced_status entries (Phase 2: sync layer
        # removed but dict retained for compatibility). Defensive cleanup
        # prevents memory leaks if anything accidentally populates it.
        if hasattr(self, "_synced_status") and self._synced_status:
            self._synced_status = {
                k: v for k, v in self._synced_status.items() if k[0] != job_id
            }

        _logger.info("adapter.job_deregistered", extra={"job_id": job_id})
        return cleanup_result

    # =========================================================================
    # Job Recovery — Step 29: Restart Recovery
    # =========================================================================

    def recover_job(
        self,
        job_id: str,
        sheets: list[Sheet],
        dependencies: dict[int, list[int]],
        checkpoint: CheckpointState,
        *,
        max_cost_usd: float | None = None,
        max_sheet_cost_usd: float | None = None,
        max_retries: int = 3,
        max_completion: int = 5,
        completion_threshold_percent: float = 0.0,
        escalation_enabled: bool = False,
        self_healing_enabled: bool = False,
        prompt_config: PromptConfig | None = None,
        learning_config: LearningConfig | None = None,
        parallel_enabled: bool | None = None,
        parallel_max_concurrent: int | None = None,
        parallel_fail_fast: bool = False,
        cross_sheet: CrossSheetConfig | None = None,
        pacing_seconds: float = 0.0,
        live_sheets: dict[int, SheetExecutionState] | None = None,
        techniques: dict[str, Any] | None = None,
        memory: MemoryConfig | None = None,
        memory_movement_names: dict[int, str] | None = None,
        stale_detection: StaleDetectionConfig | None = None,
        spec_config: SpecCorpusConfig | None = None,
        spec_tags: dict[int, list[str]] | None = None,
        stagger_delay_ms: int = 0,
        skip_when: dict[int, SkipWhenCommand] | None = None,
        code_execution: CodeExecutionConfig | None = None,
        agent_card: AgentCard | None = None,
        loops: dict[str, LoopConfig] | None = None,
        triggers: dict[str, SheetTriggerConfig] | None = None,
        flow_variables: dict[str, Any] | None = None,
        declared_products: dict[int, list[str]] | None = None,
        ledger_scope: str | None = None,
    ) -> None:
        """Recover a job from a checkpoint after conductor restart.

        Rebuilds baton state from the persisted CheckpointState. Terminal
        sheets (completed, failed, skipped) keep their status. In-progress
        sheets are reset to PENDING because their musicians died when the
        conductor restarted. Attempt counts are preserved to avoid infinite
        retries.

        Design invariant: Checkpoint is the source of truth. The baton
        rebuilds from checkpoint, not the reverse.

        Args:
            job_id: Unique job identifier.
            sheets: Sheet entities from build_sheets() — same config
                that produced the original job.
            dependencies: Dependency graph {sheet_num: [dep_nums]}.
            checkpoint: Persisted CheckpointState loaded from workspace.
            max_cost_usd: Optional per-job cost limit.
            max_retries: Max normal retry attempts per sheet.
            max_completion: Max completion mode attempts per sheet.
            escalation_enabled: Enter fermata on exhaustion.
            self_healing_enabled: Try self-healing on exhaustion.
            prompt_config: Optional PromptConfig for prompt rendering.
            parallel_enabled: Whether parallel execution is enabled. Explicit
                False restores the score-facing serial contract; None retains
                legacy direct-caller scheduling behavior.
            parallel_max_concurrent: Restored score-owned dispatch ceiling.
            parallel_fail_fast: Restored score-owned fail-fast policy.
            cross_sheet: Optional CrossSheetConfig for cross-sheet context (F-210).
        """
        self._ensure_job_state_collections()
        self._flow_pause_announced.discard(job_id)

        # Store sheets for prompt rendering
        self._job_sheets[job_id] = {s.num: s for s in sheets}

        # Capture idle stale-detection config (#349/#350); default = disabled.
        # Recovered jobs get fresh idle windows when their sheets re-dispatch.
        self._stale_configs[job_id] = stale_detection or StaleDetectionConfig()

        # Store cross-sheet config (F-210)
        if cross_sheet is not None:
            self._job_cross_sheet[job_id] = cross_sheet
        if learning_config is not None:
            self._job_learning_configs[job_id] = learning_config
        else:
            self._job_learning_configs.pop(job_id, None)

        # Store spec corpus (#204). Only when fragments exist — an empty
        # corpus stores nothing, so _build_spec_fragments returns None.
        if spec_config is not None and spec_config.fragments:
            self._job_spec_config[job_id] = spec_config
        if spec_tags:
            self._job_spec_tags[job_id] = spec_tags
        if skip_when:
            self._job_skip_commands[job_id] = {
                n: r for n, r in skip_when.items() if r.command is not None
            }
        else:
            self._job_skip_commands.pop(job_id, None)

        self._index_unchanged(
            job_id,
            sheets,
            dependencies,
            skip_when,
            loops,
            declared_products=declared_products,
            ledger_scope=ledger_scope,
            enabled=False,
        )

        # Create PromptRenderer if config is available
        if prompt_config is not None:
            from marianne.daemon.baton.prompt import PromptRenderer

            total_sheets = len(sheets)
            total_stages = len({s.movement for s in sheets}) or 1
            self._job_renderers[job_id] = PromptRenderer(
                prompt_config=prompt_config,
                total_sheets=total_sheets,
                total_stages=total_stages,
                parallel_enabled=bool(parallel_enabled),
                job_id=checkpoint.job_id,
                schedule_id=checkpoint.schedule_id,
                scheduled_due_at=checkpoint.scheduled_due_at,
            )

        # Create completion event
        self._completion_events[job_id] = asyncio.Event()

        # Restore technique state for resumed jobs so Stage 1 resolution and
        # Stage 2a classification survive a conductor restart. Without this
        # the resumed job would run without its declared techniques — the
        # manifest would never inject and the router would never classify.
        if techniques:
            self._job_routers[job_id] = TechniqueRouter()
            self._job_techniques[job_id] = techniques

        if memory is not None:
            self._job_memory[job_id] = (memory, dict(memory_movement_names or {}))
            if self._memory_gate is not None:
                self._memory_gate.register_job(job_id, memory, memory_movement_names)
                # Dispatch directories the previous conductor process left behind in this
                # job's workspaces are dead; nothing else would ever remove them.
                self._memory_gate.schedule_config_sweep({s.workspace for s in sheets})

        # #209: restore opt-in code execution across resume so a resumed
        # job still classifies + runs code blocks (router ensured even
        # without techniques).
        if code_execution is not None and code_execution.enabled:
            self._job_code_execution[job_id] = code_execution
            if job_id not in self._job_routers:
                self._job_routers[job_id] = TechniqueRouter()

        self._register_a2a_job(job_id, agent_card)

        # Build SheetExecutionState with recovered statuses and attempt counts
        states: dict[int, SheetExecutionState] = {}
        for sheet in sheets:
            cp_sheet = checkpoint.sheets.get(sheet.num)

            if cp_sheet is not None:
                # On restart, active/transient sheets reset to PENDING:
                # - in_progress/dispatched: musician was killed on restart
                # - waiting: rate limit timers lost on restart
                # - retry_scheduled: retry timers lost on restart
                # - fermata: re-evaluate escalation on restart
                # Terminal sheets (completed, failed, skipped, cancelled)
                # keep their status. Pending/ready stay as-is.
                _RESET_ON_RESTART = frozenset({
                    BatonSheetStatus.IN_PROGRESS,
                    BatonSheetStatus.DISPATCHED,
                    BatonSheetStatus.WAITING,
                    BatonSheetStatus.RETRY_SCHEDULED,
                    # #361: FERMATA is NOT reset — a composer-decision pause must
                    # survive restart (silent re-run of a sheet that already
                    # touched production is catastrophic). The run loop's
                    # reconcile re-arms marker polling for recovered FERMATA sheets.
                })
                baton_status = (
                    BatonSheetStatus.PENDING
                    if cp_sheet.status in _RESET_ON_RESTART
                    else cp_sheet.status
                )

                # Carry forward attempt counts to avoid infinite retries
                normal_attempts = cp_sheet.attempt_count
                completion_attempts = cp_sheet.completion_attempts
            else:
                # Sheet not in checkpoint — treat as fresh PENDING
                baton_status = BatonSheetStatus.PENDING
                normal_attempts = 0
                completion_attempts = 0

            # Phase 2: update the live SheetState in-place when available,
            # so the baton operates on the same objects as _live_states.
            if live_sheets is not None and sheet.num in live_sheets:
                state = live_sheets[sheet.num]
            else:
                raw_model = sheet.instrument_config.get("model")
                state = SheetExecutionState(
                    sheet_num=sheet.num,
                    instrument_name=sheet.instrument_name,
                    model=str(raw_model) if raw_model is not None else None,
                )

            # Populate instrument identity from the Sheet entity — except for
            # terminal fallen-back sheets (#452). The checkpoint may have
            # instrument_name=None for sheets that were never dispatched
            # (e.g., dependency-cascaded failures), which is what the
            # Sheet-entity write covers. But a COMPLETED/SKIPPED/CANCELLED
            # sheet that fell back finished ON the fallback: the checkpoint
            # holds its true identity (advance_fallback + F-490 sync), and
            # rewriting only the name (the model writes below are guarded)
            # fabricates a never-executed instrument/model pair that then
            # persists durably — the live SheetState IS the checkpoint's.
            if baton_status not in _KEEP_IDENTITY:
                state.instrument_name = sheet.instrument_name
                state.instrument_resolution = (
                    sheet.instrument_resolution
                    if isinstance(sheet.instrument_resolution, InstrumentResolution)
                    else None
                )
            state.adopt_authored_chain(
                _authored_entries(sheet), finished=baton_status in _KEEP_IDENTITY
            )
            state.max_retries = max_retries
            state.max_completion = max_completion
            state.sheet_timeout_seconds = sheet.timeout_seconds
            state.status = baton_status
            state.normal_attempts = normal_attempts
            state.completion_attempts = completion_attempts
            # Reset instrument fallback position for non-terminal sheets.
            # A recovered/resumed sheet must start from the primary
            # instrument, not stay stuck on whatever fallback it died on.
            # Terminal sheets (COMPLETED, SKIPPED) keep their instrument
            # history for diagnostics.
            _TERMINAL = {
                BatonSheetStatus.COMPLETED,
                BatonSheetStatus.SKIPPED,
                BatonSheetStatus.CANCELLED,
            }
            if baton_status not in _TERMINAL:
                state.current_instrument_index = 0
                # GH#190: also clear the stale fallback record so the status
                # display doesn't show a phantom "(was X: rate_limit)" tag for a
                # sheet that now restarts clean from its primary instrument.
                state.instrument_fallback_history = []
                state.fallback_attempts = {}

            states[sheet.num] = state

        # Drop any stale baton entry before re-registering. `register_job`
        # silently no-ops on duplicate job_id (a safety guard for accidental
        # double-registers from other paths), which collides with recover_job's
        # documented invariant ("Checkpoint is the source of truth. The baton
        # rebuilds from checkpoint, not the reverse"). Without this deregister,
        # a `mzt recover` followed by `mzt resume` on a live conductor finds
        # the prior failed sheet states intact in the baton, fires
        # `is_job_complete` immediately, and re-FAILs the job — forcing the
        # operator to restart the conductor before recover takes effect.
        self._baton.deregister_job(job_id)
        event_generation = self._next_event_generation()
        self._baton.register_job(
            job_id,
            states,
            dependencies,
            escalation_enabled=escalation_enabled,
            self_healing_enabled=self_healing_enabled,
            pacing_seconds=pacing_seconds,
            max_concurrent=(
                parallel_max_concurrent
                if parallel_enabled is True
                else 1 if parallel_enabled is False else None
            ),
            fail_fast=parallel_fail_fast if parallel_enabled is True else False,
            stagger_delay_ms=stagger_delay_ms if parallel_enabled is not False else 0,
            completion_threshold_percent=completion_threshold_percent,
            event_generation=event_generation,
            workspace=(sheets[0].workspace if sheets else None),  # #201: for healing ErrorContext
            loops=loops,
            triggers=triggers,
            flow_state=checkpoint.flow,
            flow_variables=flow_variables,
        )

        # Set cost limits if configured
        if max_cost_usd is not None:
            self._baton.set_job_cost_limit(job_id, max_cost_usd)
        if max_sheet_cost_usd is not None:
            for sheet in sheets:
                self._baton.set_sheet_cost_limit(job_id, sheet.num, max_sheet_cost_usd)

        _logger.info(
            "adapter.job_recovered",
            extra={
                "job_id": job_id,
                "sheet_count": len(sheets),
                "recovered_terminal": sum(
                    1 for s in states.values()
                    if s.status in (
                        BatonSheetStatus.COMPLETED,
                        BatonSheetStatus.FAILED,
                        BatonSheetStatus.SKIPPED,
                    )
                ),
                "recovered_pending": sum(
                    1 for s in states.values()
                    if s.status == BatonSheetStatus.PENDING
                ),
            },
        )

        # Kick the event loop so dispatch_ready runs for recovered sheets. Coalesced (#222).
        self._baton.enqueue_dispatch_retry()

    def get_sheet(self, job_id: str, sheet_num: int) -> Sheet | None:
        """Get a Sheet entity for a registered job.

        Args:
            job_id: The job identifier.
            sheet_num: The sheet number.

        Returns:
            The Sheet entity, or None if not found.
        """
        job_sheets = self._job_sheets.get(job_id)
        if job_sheets is None:
            return None
        return job_sheets.get(sheet_num)

    # =========================================================================
    # =========================================================================
    # Completion Mode Prompt
    # =========================================================================

    def _build_failure_history(
        self, job_id: str, sheet_num: int
    ) -> list[HistoricalFailure] | None:
        """Recent validation failures from PRIOR sheets, for prompt injection (#207).

        Cross-sheet learning: a sheet sees what earlier sheets failed so it can
        avoid the same mistakes. Reads the baton's live execution sheets (the
        SheetState objects carrying validation_details — the same objects in
        _live_states), excludes the current sheet, and returns the most recent
        failures (capped). Returns None when there's nothing to inject so the
        renderer cleanly skips the layer. This is orthogonal to the COMPLETION
        suffix, which carries the *current* sheet's own last-attempt failures.
        """
        job_record = self._baton._jobs.get(job_id)
        if job_record is None:
            return None
        failures = FailureHistoryStore(job_record.sheets).query_recent_failures(
            sheet_num
        )
        return failures or None

    async def _build_learned_patterns(
        self, instrument_name: str, *, job_id: str | None = None
    ) -> list[tuple[str, str]] | None:
        """Learned patterns for the executing instrument, for injection (#200).

        Queries the GlobalLearningStore for instrument-specific + universal
        patterns, excluding quarantined (untrusted) ones, and converts each to
        a compact prompt string paired with its PatternRecord ID.
        ``get_patterns`` is a SYNCHRONOUS sqlite query and this runs on the
        conductor event loop, so it is dispatched off-loop via
        ``asyncio.to_thread`` — the #243 contract. Returns None when there's no
        store handle or nothing relevant, so the renderer cleanly skips the layer
        (matching #207's failure-history shape). ``limit`` is set a little above
        the renderer's display cap (``_format_patterns_section`` shows the top 5)
        to leave headroom for empty-description records dropped below.
        """
        if self._learning_store is None:
            return None
        if not self._learning_patterns_enabled(job_id):
            return None
        records = await asyncio.to_thread(
            self._learning_store.get_patterns,
            instrument_name=instrument_name,
            include_universal=True,
            exclude_quarantined=True,
            limit=10,
            min_priority=0.1,
        )
        entries = [
            (r.id, s) for r in records if (s := self._pattern_to_str(r)) is not None
        ]
        return entries or None

    def _learning_patterns_enabled(self, job_id: str | None) -> bool:
        """Return whether global learned-pattern prompt injection is enabled."""
        if job_id is None:
            return True
        self._ensure_job_state_collections()
        config = self._job_learning_configs.get(job_id)
        if config is None:
            return True
        return bool(config.enabled and config.use_global_patterns)

    def _record_applied_patterns(
        self,
        job_id: str,
        sheet_num: int,
        patterns: list[tuple[str, str]] | None,
    ) -> None:
        """Persist pattern IDs/descriptions injected into the current attempt.

        The prompt only needs strings, but the learning feedback loop needs to
        know which PatternRecords were actually applied when the sheet outcome
        is later aggregated.
        """
        job_record = self._baton._jobs.get(job_id)
        if job_record is None:
            return
        sheet_state = job_record.sheets.get(sheet_num)
        if sheet_state is None:
            return

        entries = patterns or []
        sheet_state.applied_patterns = cast(
            "list[AppliedPatternDict]",
            [
                {"id": pattern_id, "description": description}
                for pattern_id, description in entries
            ],
        )
        if self._persist_callback:
            self._persist_callback(job_id)

    def _build_spec_fragments(
        self, job_id: str, sheet_num: int
    ) -> list[SpecFragment] | None:
        """Spec-corpus fragments for this sheet, tag-filtered, for injection (#204).

        The manager loads + populates the per-job SpecCorpusConfig off the event
        loop; this is a PURE dict op at dispatch (no I/O). Filters by the sheet's
        declared ``spec_tags`` — an untagged sheet (no entry) gets ALL fragments,
        the documented contract (JobConfig.spec_tags). Returns None when there's
        no spec or the filter is empty, so the renderer cleanly skips the layer
        (matching #200/#207).
        """
        spec_config = self._job_spec_config.get(job_id)
        if spec_config is None:
            return None
        tags = self._job_spec_tags.get(job_id, {}).get(sheet_num, [])
        fragments = spec_config.get_fragments_by_tags(tags)
        return fragments or None

    @staticmethod
    def _pattern_to_str(pattern: PatternRecord) -> str | None:
        """Render one PatternRecord as a compact prompt line, or None to skip.

        The effectiveness marker matches ``_format_patterns_section``'s legend
        (``prompts/templating.py``: ✓ = high, ○ = moderate, ⚠ = low/untested).
        Records with no description carry nothing actionable, so they're
        dropped rather than injected as a bare name.
        """
        if not pattern.description:
            return None
        if pattern.effectiveness_score >= 0.7:
            marker = "✓"
        elif pattern.effectiveness_score >= 0.4:
            marker = "○"
        else:
            marker = "⚠"
        line = f"[{marker}] {pattern.pattern_name}: {pattern.description}"
        if pattern.suggested_action:
            line += f" → {pattern.suggested_action}"
        return line

    @staticmethod
    def _build_completion_suffix(state: SheetExecutionState) -> str:
        """Build a specific completion suffix from the last attempt's results.

        Instead of the generic "some validations passed but not all," this
        extracts which validations failed from the last attempt's result
        so the agent knows exactly what to fix. Without this specificity,
        agents produce the same partial output every completion attempt.

        Args:
            state: The sheet's execution state with attempt_results.

        Returns:
            Completion prompt suffix with specific failure details.
        """
        base = (
            "Some validations passed but not all. "
            "Review what's done and complete the remaining work."
        )

        # Try to extract specific failure details from the last attempt
        if not state.attempt_results:
            return base

        last = state.attempt_results[-1]
        details = getattr(last, "validation_details", None)
        if not details or not isinstance(details, dict):
            return base

        # Build a specific message listing what failed
        parts = [base, "", "Specifically, these validations FAILED:"]

        # The validation_details dict may have structured results
        # from the ValidationEngine, or simple pass/fail counts.
        # Extract what we can.
        failed_count = details.get("failed", 0)
        passed_count = details.get("passed", 0)
        if failed_count > 0:
            parts.append(
                f"  {passed_count} passed, {failed_count} failed "
                f"(pass rate: {details.get('pass_percentage', 0):.0f}%)"
            )

        # If the ValidationEngine included per-rule results, show them
        results = details.get("results")
        if isinstance(results, list):
            for r in results:
                if isinstance(r, dict) and not r.get("passed", True):
                    desc = r.get("description", "unknown check")
                    path = r.get("path", "")
                    pattern = r.get("pattern", "")
                    msg = f"  - FAILED: {desc}"
                    if path:
                        msg += f" (path: {path})"
                    if pattern:
                        msg += f" (expected: {pattern})"
                    parts.append(msg)

        parts.append("")
        parts.append(
            "Focus on fixing the FAILED validations above. "
            "Do not redo work that already passed."
        )

        return "\n".join(parts)

    def _build_healing_context(
        self,
        state: SheetExecutionState,
        job_id: str,
        sheet_num: int,
    ) -> dict[str, Any] | None:
        """Gather the prior attempt's failure signals for retry-prompt enrichment (#201).

        Reads the deterministic, already-captured SheetState failure fields
        (validation details, grounding guidance, error code/message, stderr,
        error history) into an ephemeral dict consumed by ``build_preamble`` ->
        ``format_failure_evidence``. The agent then sees specifically what failed
        instead of retrying blind. #133 additionally attaches runtime
        diagnostics (observer events from the failed attempt's window +
        resource state) when the daemon injected a provider.

        Must be called BEFORE the per-dispatch clear of ``validation_details`` /
        ``error_code`` / ``error_message`` (they hold the prior attempt's values
        at that point). Returns ``None`` when there is no failure signal (e.g.
        the first attempt) so the caller falls back to the generic preamble.

        Pure read into an ephemeral dict — no state mutation, no DB write, no
        in-memory/on-disk drift point.
        """
        error_history = [
            rec.error_code
            for rec in (state.error_history or [])
            if getattr(rec, "error_code", None)
        ]
        ctx: dict[str, Any] = {
            "error_code": state.error_code,
            "error_message": state.error_message,
            "validation_details": state.validation_details,
            "grounding_guidance": state.grounding_guidance,
            "stderr_tail": state.stderr_tail,
            "error_history": error_history or None,
        }
        if not any(v for v in ctx.values()):
            return None

        # #133: enrich an EXISTING failure context with runtime diagnostics —
        # observer file/process events from the failed attempt's window and
        # resource state. Never creates a context from runtime data alone
        # (a clean first attempt stays None). Fail-open: a raising provider
        # degrades to the plain #201 evidence.
        if self._diagnostic_snapshot_fn is not None:
            try:
                snap = self._diagnostic_snapshot_fn(job_id)
            except Exception:  # noqa: BLE001 — structured logger reports adapter.diagnostic_snapshot_failed
                _logger.warning(
                    "adapter.diagnostic_snapshot_failed",
                    exc_info=True,
                    extra={"job_id": job_id, "sheet_num": sheet_num},
                )
                snap = None
            if snap:
                events = snap.get("observer_events") or []
                dispatched_at = self._stale_dispatch_time.get(
                    (job_id, sheet_num), 0.0
                )
                attempt_events = [
                    e
                    for e in events
                    if float(e.get("timestamp", 0.0)) >= dispatched_at
                ]
                if attempt_events:
                    ctx["observer_events"] = attempt_events
                if snap.get("resources"):
                    ctx["resources"] = snap["resources"]
        return ctx

    # Cross-Sheet Context — F-210
    # =========================================================================

    def _collect_cross_sheet_context(
        self,
        job_id: str,
        current_sheet_num: int,
    ) -> tuple[dict[int, str], dict[str, str]]:
        """Collect cross-sheet context for a sheet about to be dispatched.

        Reads completed sheets' stdout from baton state and workspace files
        matching capture_files patterns. This replicates the legacy runner's
        ContextBuildingMixin._populate_cross_sheet_context() for the baton path.

        Args:
            job_id: The job this sheet belongs to.
            current_sheet_num: The sheet about to be dispatched.

        Returns:
            Tuple of (previous_outputs, previous_files).
            previous_outputs: {sheet_num: stdout_tail} from completed sheets.
            previous_files: {file_path: content} from captured workspace files.
        """
        import glob as glob_module
        from pathlib import Path

        previous_outputs: dict[int, str] = {}
        previous_files: dict[str, str] = {}

        cross_sheet = self._job_cross_sheet.get(job_id)
        if cross_sheet is None:
            return previous_outputs, previous_files

        # --- Auto-capture stdout from completed sheets ---
        if cross_sheet.auto_capture_stdout:
            job_state = self._baton._jobs.get(job_id)
            if job_state is not None:
                # Determine lookback window
                if cross_sheet.lookback_sheets > 0:
                    start_sheet = max(
                        1, current_sheet_num - cross_sheet.lookback_sheets
                    )
                else:
                    start_sheet = 1

                max_chars = cross_sheet.max_output_chars

                for prev_num in range(start_sheet, current_sheet_num):
                    prev_state = job_state.sheets.get(prev_num)
                    if prev_state is None:
                        continue

                    # F-251: Inject [SKIPPED] placeholder for skipped
                    # upstream sheets (#120 parity with legacy runner).
                    # Fan-in prompts see explicit gaps instead of silent
                    # omissions.
                    # GH #570: An upstream skipped as unchanged provides its
                    # recorded stdout_tail rather than an omission placeholder.
                    if prev_state.status == BatonSheetStatus.SKIPPED:
                        unchanged_tail = self._job_unchanged_tails.get(job_id, {}).get(prev_num)
                        if unchanged_tail is not None:
                            stdout = unchanged_tail
                            if len(stdout) > max_chars:
                                stdout = stdout[:max_chars] + "\n... [truncated]"
                            previous_outputs[prev_num] = stdout
                            continue
                        previous_outputs[prev_num] = "[SKIPPED]"
                        continue

                    # Only collect stdout from completed sheets
                    if prev_state.status != BatonSheetStatus.COMPLETED:
                        continue
                    # Get stdout from the last successful attempt
                    stdout = self._get_completed_stdout(prev_state)
                    if stdout:
                        if len(stdout) > max_chars:
                            stdout = stdout[:max_chars] + "\n... [truncated]"
                        previous_outputs[prev_num] = stdout

        # --- Capture files from workspace ---
        if cross_sheet.capture_files:
            job_sheets = self._job_sheets.get(job_id, {})
            # Use the current sheet's workspace for pattern expansion
            current_sheet = job_sheets.get(current_sheet_num)
            workspace = current_sheet.workspace if current_sheet else None
            if workspace is not None:
                max_chars = cross_sheet.max_output_chars
                template_vars = {
                    "workspace": str(workspace),
                    "sheet_num": current_sheet_num,
                }
                for pattern in cross_sheet.capture_files:
                    try:
                        expanded = pattern
                        for var, val in template_vars.items():
                            expanded = expanded.replace(
                                f"{{{{ {var} }}}}", str(val)
                            )
                            expanded = expanded.replace(
                                f"{{{{{var}}}}}", str(val)
                            )
                        if not Path(expanded).is_absolute():
                            expanded = str(workspace / expanded)
                        for file_path in glob_module.glob(expanded):
                            path = Path(file_path)
                            if path.is_file():
                                try:
                                    content = path.read_text(encoding="utf-8")
                                    # F-250: Redact credentials BEFORE
                                    # truncation. Workspace files may contain
                                    # API keys written by agents — redact
                                    # before injecting into prompts.
                                    from marianne.utils.credential_scanner import (
                                        redact_credentials,
                                    )

                                    content = (
                                        redact_credentials(content) or content
                                    )
                                    if len(content) > max_chars:
                                        content = (
                                            content[:max_chars]
                                            + "\n... [truncated]"
                                        )
                                    previous_files[str(path)] = content
                                except (OSError, UnicodeDecodeError) as e:
                                    _logger.warning(
                                        "adapter.cross_sheet.file_read_error",
                                        extra={
                                            "path": str(path),
                                            "error": str(e),
                                        },
                                    )
                    except Exception as e:  # noqa: BLE001 — structured logger reports adapter.cross_sheet.pattern_error
                        _logger.warning(
                            "adapter.cross_sheet.pattern_error",
                            extra={"pattern": pattern, "error": str(e)},
                        )

        return previous_outputs, previous_files

    @staticmethod
    def _get_completed_stdout(state: SheetExecutionState) -> str:
        """Extract stdout_tail from the last successful attempt of a sheet.

        Walks attempt_results in reverse to find the most recent successful
        attempt and returns its stdout_tail.

        Args:
            state: The sheet's execution state.

        Returns:
            The stdout_tail from the last successful attempt, or empty string.
        """
        for result in reversed(state.attempt_results):
            if result.execution_success and result.stdout_tail:
                return str(result.stdout_tail)
        return ""

    # === Skip-when unchanged helpers (GH #570) ===============================

    def _index_unchanged(
        self,
        job_id: str,
        sheets: list[Sheet],
        dependencies: dict[int, list[int]],
        skip_when: dict[int, SkipWhenCommand] | None,
        loops: Any | None,
        declared_products: dict[int, list[str]] | None,
        ledger_scope: str | None,
        enabled: bool,
    ) -> None:
        from marianne.core.config.flow import span_range

        self._job_skip_unchanged.pop(job_id, None)
        self._job_unchanged_taint.pop(job_id, None)
        self._job_unchanged_deps.pop(job_id, None)
        self._job_unchanged_skipped[job_id] = set()
        self._job_unchanged_tails[job_id] = {}
        self._job_unchanged_unusable.discard(job_id)
        if enabled:
            self._job_unchanged_enabled.add(job_id)
        else:
            self._job_unchanged_enabled.discard(job_id)

        if declared_products:
            self._job_declared_products[job_id] = declared_products
        else:
            self._job_declared_products.pop(job_id, None)

        if ledger_scope:
            self._job_ledger_scope[job_id] = ledger_scope
        else:
            self._job_ledger_scope.pop(job_id, None)

        deps_map: dict[int, tuple[int, ...]] = {
            s.num: tuple(dependencies.get(s.num, [])) for s in sheets
        }
        self._job_unchanged_deps[job_id] = deps_map

        ruled = {n: rule for n, rule in (skip_when or {}).items() if rule.unchanged}

        loop_members: set[int] = set()
        if loops:
            for span in loops:
                loop_members.update(span_range(span))

        evaluable: dict[int, SkipWhenCommand] = {}
        for n, rule in ruled.items():
            if n in loop_members:
                _logger.warning(
                    "adapter.skip_unchanged.loop_member_ignored",
                    job_id=job_id,
                    sheet_num=n,
                    reason=(
                        "loop members always re-execute on every iteration; "
                        "skip_when.unchanged is ignored"
                    ),
                )
            else:
                evaluable[n] = rule

        if evaluable:
            self._job_skip_unchanged[job_id] = evaluable

        taint_set: set[int] = set()
        for ruled_sheet in evaluable:
            taint_set.add(ruled_sheet)
            queue = list(deps_map.get(ruled_sheet, ()))
            visited = set(queue)
            while queue:
                curr = queue.pop(0)
                taint_set.add(curr)
                for parent in deps_map.get(curr, ()):
                    if parent not in visited:
                        visited.add(parent)
                        queue.append(parent)

        self._job_unchanged_taint[job_id] = taint_set

    async def _evaluate_unchanged(
        self,
        job_id: str,
        sheet: Sheet,
        inputs: dict[str, str],
        sources: list[dict[str, str]],
    ) -> UnchangedVerdict:
        from marianne.daemon.baton import unchanged
        from marianne.daemon.baton.pass_ledger import PassLedger

        if job_id in self._job_unchanged_unusable:
            _logger.warning(
                "adapter.skip_unchanged.ledger_unusable",
                job_id=job_id,
                sheet_num=sheet.num,
            )
            return UnchangedVerdict(skip=False, reason="ledger_unusable")

        scope = self._job_ledger_scope.get(job_id, job_id)
        ledger_root = PassLedger.job_root(sheet.workspace, scope)
        ledger = PassLedger(ledger_root)
        record = await ledger.lookup(sheet.movement, sheet.voice)
        if record is None:
            _logger.info("adapter.skip_unchanged.no_record", job_id=job_id, sheet_num=sheet.num)
            return UnchangedVerdict(skip=False, reason="no_record")

        if record.workspace != str(sheet.workspace.resolve()):
            _logger.info(
                "adapter.skip_unchanged.workspace_moved",
                job_id=job_id,
                sheet_num=sheet.num,
            )
            return UnchangedVerdict(skip=False, reason="workspace_moved")

        diff_comp = unchanged.first_difference(record.inputs, inputs)
        if diff_comp is not None:
            source_diff = unchanged.describe_source_change(record.sources, sources)
            detail = f"{diff_comp} ({source_diff})" if source_diff else diff_comp
            _logger.info(
                "adapter.skip_unchanged.input_changed",
                job_id=job_id,
                sheet_num=sheet.num,
                component=diff_comp,
                detail=detail,
            )
            return UnchangedVerdict(skip=False, reason="input_changed", detail=detail)

        # Hashing reads product files: off the baton loop, so a large product cannot stall it.
        changed_prod = await asyncio.to_thread(
            unchanged.changed_products, sheet.workspace, record.products
        )
        if changed_prod is not None:
            _logger.info(
                "adapter.skip_unchanged.product_changed",
                job_id=job_id,
                sheet_num=sheet.num,
                path=changed_prod,
            )
            return UnchangedVerdict(skip=False, reason="product_changed", detail=changed_prod)

        deps = self._job_unchanged_deps.get(job_id, {}).get(sheet.num, ())
        skipped_set = self._job_unchanged_skipped.get(job_id, set())
        for d in deps:
            if d not in skipped_set:
                _logger.info(
                    "adapter.skip_unchanged.dependency_ran",
                    job_id=job_id,
                    sheet_num=sheet.num,
                    dependency=d,
                )
                return UnchangedVerdict(skip=False, reason="dependency_ran", detail=str(d))

        reason = f"{unchanged.REASON_PREFIX} (movement {sheet.movement})"
        return UnchangedVerdict(skip=True, reason=reason, stdout_tail=record.stdout_tail)

    async def _invalidate_before_execute(self, job_id: str, sheet_num: int) -> None:
        from marianne.daemon.baton.pass_ledger import PassLedger

        deps_map = self._job_unchanged_deps.get(job_id, {})
        children_map: dict[int, list[int]] = {}
        for child, parents in deps_map.items():
            for p in parents:
                children_map.setdefault(p, []).append(child)

        closure: set[int] = {sheet_num}
        queue = [sheet_num]
        while queue:
            curr = queue.pop(0)
            for child in children_map.get(curr, []):
                if child not in closure:
                    closure.add(child)
                    queue.append(child)

        evaluable = self._job_skip_unchanged.get(job_id, {})
        ruled_sheets = [n for n in closure if n in evaluable]
        if not ruled_sheets:
            return

        job_sheets = self._job_sheets.get(job_id, {})
        keys_to_invalidate: list[tuple[int, int | None]] = []
        workspace = None
        for n in ruled_sheets:
            sh = job_sheets.get(n)
            if sh is not None:
                keys_to_invalidate.append((sh.movement, sh.voice))
                if workspace is None:
                    workspace = sh.workspace

        if not keys_to_invalidate or workspace is None:
            return

        scope = self._job_ledger_scope.get(job_id, job_id)
        ledger_root = PassLedger.job_root(workspace, scope)
        ledger = PassLedger(ledger_root)
        try:
            await ledger.invalidate(keys_to_invalidate)
        except OSError as exc:
            _logger.error(
                "adapter.skip_unchanged.invalidate_failed",
                job_id=job_id,
                sheet_num=sheet_num,
                error=str(exc),
            )
            self._job_unchanged_unusable.add(job_id)

    async def _record_pass_on_event(self, event: Any) -> None:
        import datetime

        from marianne.daemon.baton import unchanged
        from marianne.daemon.baton.events import SheetAttemptResult
        from marianne.daemon.baton.pass_ledger import PassLedger, PassRecord
        from marianne.daemon.baton.state import BatonSheetStatus

        if not isinstance(event, SheetAttemptResult):
            return

        key = (event.job_id, event.sheet_num, event.event_generation)
        pending = self._job_unchanged_pending.pop(key, None)
        if pending is None:
            return

        job_state = self._baton._jobs.get(event.job_id)
        if job_state is None:
            return
        sheet_state = job_state.sheets.get(event.sheet_num)
        if sheet_state is None or sheet_state.status is not BatonSheetStatus.COMPLETED:
            return

        sh = self._job_sheets.get(event.job_id, {}).get(event.sheet_num)
        if sh is None:
            return

        inputs, sources = pending
        scope = self._job_ledger_scope.get(event.job_id, event.job_id)
        declared = self._job_declared_products.get(event.job_id, {}).get(event.sheet_num, [])
        try:
            prod_hashes = await asyncio.to_thread(
                unchanged.product_digests, sh.workspace, declared
            )
            record = PassRecord(
                job_id=event.job_id,
                ledger_scope=scope,
                sheet_num=event.sheet_num,
                movement=sh.movement,
                voice=sh.voice,
                workspace=str(sh.workspace.resolve()),
                marianne_version=inputs.get("marianne_version", "0.1.0"),
                passed_at=datetime.datetime.now(datetime.UTC).isoformat(),
                attempt=1,
                inputs=inputs,
                sources=sources,
                products=prod_hashes,
                stdout_tail=event.stdout_tail or "",
            )
            ledger_root = PassLedger.job_root(sh.workspace, scope)
            ledger = PassLedger(ledger_root)
            await ledger.write(record)
        except Exception as exc:  # noqa: BLE001 -- fail-open on record write failure
            _logger.warning(
                "adapter.skip_unchanged.record_failed",
                job_id=event.job_id,
                sheet_num=event.sheet_num,
                error=str(exc),
            )

    # =========================================================================
    # Completion Signaling
    # =========================================================================

    async def wait_for_completion(self, job_id: str) -> bool:
        """Wait until a job reaches terminal state.

        Blocks until all sheets in the job are completed, failed, skipped,
        or cancelled. Used by the manager's _run_job_task to await baton
        execution.

        Args:
            job_id: The job to wait for.

        Returns:
            True if all sheets completed successfully, False if any failed.

        Raises:
            KeyError: If the job is not registered.
        """
        event = self._completion_events.get(job_id)
        if event is None:
            raise KeyError(f"Job '{job_id}' is not registered with the adapter")

        # Shutdown-responsive wait (#309): block on the completion event OR the
        # adapter shutdown, whichever happens first. NO total timeout — a job
        # may legitimately run for hours; per-sheet StaleCheck handles stuck
        # sheets, and the manager applies a 24h job ceiling. If shutdown wins
        # while the job is still in-flight we RAISE rather than return False:
        # returning False would record a healthy interrupted job as failed.
        completion_task = asyncio.ensure_future(event.wait())
        shutdown_task = asyncio.ensure_future(self._shutdown_event.wait())
        try:
            await asyncio.wait(
                {completion_task, shutdown_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if self._shutdown_event.is_set() and not event.is_set():
                # GH #624: the shutdown event is also set when the loop ENDED
                # WITHOUT a shutdown request (see ``run``'s ``finally``). Say
                # which one won. One text for both told the operator a shutdown
                # was in progress when in fact the conductor had faulted — and
                # that text is what the manager logs as the cancel reason.
                if self._loop_fault is not None:
                    raise asyncio.CancelledError(
                        f"conductor fault while waiting for job '{job_id}':"
                        f" {self._loop_fault}"
                    )
                raise asyncio.CancelledError(
                    f"baton adapter shutting down while waiting for job '{job_id}'"
                )
            return self._completion_results.get(job_id, False)
        finally:
            for task in (completion_task, shutdown_task):
                if not task.done():
                    task.cancel()

    def has_job(self, job_id: str) -> bool:
        """Whether the baton is currently tracking this job.

        Delegates to the baton's presence predicate. Used by the manager to
        cancel auto-recovered baton jobs that have no wrapper task (#162).
        """
        return self._baton.has_job(job_id)

    def has_completed_sheets(self, job_id: str) -> bool:
        """Check if any sheet in the job reached COMPLETED status.

        F-145: Used by the manager to set completed_new_work after baton
        execution. The zero-work guard for concert chaining needs to know
        whether any sheet completed new work — not just whether all
        sheets succeeded.

        Args:
            job_id: The job to check.

        Returns:
            True if at least one sheet completed, False otherwise.
        """
        job = self._baton._jobs.get(job_id)
        if job is None:
            return False
        return any(
            s.status == BatonSheetStatus.COMPLETED
            for s in job.sheets.values()
        )

    def clear_instrument_rate_limit(
        self,
        instrument: str | None = None,
    ) -> int:
        """Clear instrument rate limit state in the baton core.

        Delegates to ``BatonCore.clear_instrument_rate_limit()``.  Also
        moves WAITING sheets back to PENDING so they can be re-dispatched.

        Args:
            instrument: Instrument name to clear, or ``None`` for all.

        Returns:
            Number of instruments whose rate limit was cleared.
        """
        return self._baton.clear_instrument_rate_limit(instrument)

    def _persist_dirty_jobs(self) -> None:
        """Persist all jobs that have dirty state to the registry.

        Phase 2: replaces the sync layer. The baton writes directly to
        SheetState objects in _live_states. This method tells the manager
        to serialize and save the CheckpointState for each active job.
        """
        if self._persist_callback is None:
            return
        for job_id in self._baton._jobs:
            try:
                self._persist_callback(job_id)
            except Exception:  # noqa: BLE001 — structured logger reports adapter.persist_failed
                _logger.warning(
                    "adapter.persist_failed",
                    extra={"job_id": job_id},
                    exc_info=True,
                )

    @staticmethod
    def _job_succeeded(job: Any) -> bool:
        """Whether a completed job's sheets represent success (#172).

        A job succeeds when every sheet either COMPLETED or was *deliberately*
        SKIPPED. The cascade-vs-deliberate discriminant is the one the baton
        already uses in ``_is_dep_satisfied``: a SKIPPED sheet with
        ``error_code is None`` was an intentional skip (``--start-sheet`` /
        ``skip_when`` / escalation-skip) and should not fail the job; a SKIPPED
        sheet with ``error_code`` set was cascade-blocked by a failed upstream
        and IS a failure. FAILED/CANCELLED never count as success.

        Previously this was ``all(status == COMPLETED)``, which marked a job
        FAILED whenever any sheet was skipped — even when all intended work
        finished (the #172 bug; also why ``--fresh -s N`` failed, #186).
        """
        for s in job.sheets.values():
            if s.status == BatonSheetStatus.COMPLETED:
                continue
            if s.status == BatonSheetStatus.SKIPPED and s.error_code is None:
                continue  # deliberate skip — not a failure
            return False
        return True

    def _check_completions(self) -> None:
        """Check all registered jobs for completion and signal waiters.

        Called after every event in the baton's main loop. When a job's
        sheets are all terminal, sets the completion event so
        wait_for_completion() unblocks.
        """
        for job_id, event in list(self._completion_events.items()):
            if event.is_set():
                continue  # Already signaled
            if self._baton.is_job_complete(job_id):
                # Determine success (#172): COMPLETED, or *deliberately* SKIPPED.
                job = self._baton._jobs.get(job_id)
                all_success = True if job is None else self._job_succeeded(job)
                self._completion_results[job_id] = all_success
                event.set()
                sheet_statuses = {
                    sn: s.status.value
                    for sn, s in job.sheets.items()
                } if job else {}
                _logger.info(
                    "adapter.job_complete",
                    extra={
                        "job_id": job_id,
                        "all_success": all_success,
                        "sheet_statuses": sheet_statuses,
                    },
                )

    # =========================================================================
    # Dispatch Callback — Surface 2
    # =========================================================================

    def _send_dispatch_failure(
        self,
        job_id: str,
        sheet_num: int,
        instrument_name: str,
        error_msg: str,
        state: SheetExecutionState | None = None,
        unavailable: bool = False,
        memory_unsupported: bool = False,
        memory_config_error: bool = False,
    ) -> None:
        """Send a SheetAttemptResult failure event when dispatch cannot proceed.

        F-152: Without this, backend acquisition failures cause either:
        - Infinite dispatch loops (sheet stays READY, re-dispatched every cycle)
        - Silent deadlocks (sheet set to DISPATCHED but no musician spawned)

        The failure event enters the baton's normal state machine, which handles
        retry decisions, dependent sheet propagation, and terminal state transition.

        Args:
            job_id: The job this sheet belongs to.
            sheet_num: The sheet that failed to dispatch.
            instrument_name: The instrument that was requested.
            error_msg: Description of why dispatch failed.
            state: Optional execution state. When given, the failure carries the
                next attempt number and the state's ``dispatch_epoch``; without
                it the attempt is ``1`` and the epoch is ``None``.
            unavailable: Classify the failure as ``INSTRUMENT_UNAVAILABLE`` with
                error code ``E505`` (the instrument could not be reached).
            memory_unsupported: Classify the failure as a memory refusal
                (``MEMORY_DELIVERY_UNSUPPORTED``) with error code ``E505``. The
                baton does not retry a memory refusal on the instrument that
                refused it: it advances the fallback chain and fails the sheet
                once the chain is spent. Covers an instrument that cannot be
                handed an MCP config and a dispatch that opened memory
                sessions without a manifest (GH #556).
            memory_config_error: Classify the failure as a memory
                *configuration* refusal (``MEMORY_CONFIG_ERROR``) with error
                code ``E301`` (GH #572): the attachment names a conductor
                endpoint that does not exist, or sets a key only the operator
                may set. The baton fails the sheet at once — no retry, no
                fallback move, no instrument-health charge — because no
                instrument can deliver a misconfigured attachment.

        With none of the flags the failure is classified ``E505`` and carries no
        error code, and the baton applies its ordinary retry rules.
        """
        attempt = 1
        if state is not None:
            attempt = state.normal_attempts + state.completion_attempts + 1

        failure = SheetAttemptResult(
            job_id=job_id,
            sheet_num=sheet_num,
            instrument_name=instrument_name,
            attempt=attempt,
            event_generation=self._baton.get_job_generation(job_id),
            dispatch_epoch=state.dispatch_epoch if state is not None else None,
            execution_success=False,
            error_classification=(
                MEMORY_UNSUPPORTED if memory_unsupported
                else "INSTRUMENT_UNAVAILABLE" if unavailable
                else MEMORY_CONFIG_ERROR if memory_config_error
                else "E505"
            ),
            error_code=(
                "E505" if unavailable or memory_unsupported
                else ErrorCode.CONFIG_INVALID.value if memory_config_error
                else None
            ),
            error_message=error_msg,
        )
        self._baton.inbox.put_nowait(failure)
        _logger.warning(
            "adapter.dispatch.failure_event_sent",
            extra={
                "job_id": job_id,
                "sheet_num": sheet_num,
                "instrument": instrument_name,
                "error": error_msg,
            },
        )

    def _prepare_dispatch_techniques(
        self,
        job_id: str,
        sheet: Sheet,
        resolved: Any | None,
    ) -> tuple[str | None, dict[str, str], Path | None, bool, list[Path], bool]:
        """Prepare all technique/MCP artifacts before acquiring a backend."""
        technique_manifest: str | None = None
        technique_skill_docs: dict[str, str] = {}
        mcp_config_path: Path | None = None
        mcp_code_bridge_active = False
        mcp_bind_mounts: list[Path] = []
        output_router_active = False
        if resolved is None:
            return (
                technique_manifest,
                technique_skill_docs,
                mcp_config_path,
                mcp_code_bridge_active,
                mcp_bind_mounts,
                output_router_active,
            )

        output_router_active = bool(resolved.mcp_servers or resolved.protocols)
        if resolved.manifest:
            technique_manifest = resolved.manifest
        technique_skill_docs.update(resolved.skill_docs)
        if "a2a" in resolved.protocols:
            a2a_context = self._render_a2a_context_for_dispatch(job_id)
            if a2a_context:
                technique_skill_docs["a2a-runtime-context"] = a2a_context
        if self._mcp_pool is not None and resolved.mcp_servers:
            from marianne.execution.interface_gen import (
                InterfaceGenerator,
                declarations_from_mcp_servers,
            )

            mcp_config_path = self._mcp_pool.generate_mcp_config_file(
                sheet.workspace,
                server_names=[
                    str(server_name) for server_name in resolved.mcp_servers.values()
                ],
            )
            runtime_paths = _mcp_runtime_socket_paths(
                self._mcp_pool,
                {
                    str(technique_name): str(server_name)
                    for technique_name, server_name in resolved.mcp_servers.items()
                },
            )
            if runtime_paths:
                declarations = declarations_from_mcp_servers(
                    {
                        str(technique_name): str(server_name)
                        for technique_name, server_name in resolved.mcp_servers.items()
                        if str(technique_name) in runtime_paths
                    }
                )
                generator = InterfaceGenerator()
                socket_path_strings: dict[str, str] = {}
                for technique_name, socket_path in runtime_paths.items():
                    socket_path_strings[technique_name] = str(socket_path)
                    server_name = str(resolved.mcp_servers.get(technique_name, ""))
                    if server_name:
                        socket_path_strings[server_name] = str(socket_path)
                runtime_source = generator.generate_implementation(
                    declarations,
                    socket_paths=socket_path_strings,
                )
                if runtime_source:
                    technique_skill_docs["mcp-code-interfaces"] = (
                        generator.generate_stubs(declarations)
                    )
                    sheet.workspace.mkdir(parents=True, exist_ok=True)
                    (sheet.workspace / "techniques_rt.py").write_text(
                        runtime_source,
                        encoding="utf-8",
                    )
                    mcp_code_bridge_active = True
                    mcp_bind_mounts = _mcp_socket_bind_mounts(runtime_paths)
        return (
            technique_manifest,
            technique_skill_docs,
            mcp_config_path,
            mcp_code_bridge_active,
            mcp_bind_mounts,
            output_router_active,
        )

    async def _dispatch_callback(
        self,
        job_id: str,
        sheet_num: int,
        state: SheetExecutionState,
    ) -> bool:
        """Dispatch a sheet for execution.

        Called by dispatch_ready() when a sheet is ready to execute.
        Acquires a backend, creates an AttemptContext, and spawns a
        musician task.

        F-152: All early-return paths now send a SheetAttemptResult failure
        event to the baton inbox. This ensures the baton state machine
        handles the failure (retry, propagation, terminal transition)
        instead of leaving the sheet in READY or DISPATCHED forever.

        Args:
            job_id: The job this sheet belongs to.
            sheet_num: The sheet to dispatch.
            state: The sheet's current execution state.
        """
        registration_token = self._baton.get_job_registration_token(job_id)
        event_generation = self._baton.get_job_generation(job_id)
        if registration_token is None or event_generation is None:
            return False

        sheet = self.get_sheet(job_id, sheet_num)
        if sheet is None:
            _logger.error(
                "adapter.dispatch.sheet_not_found",
                extra={"job_id": job_id, "sheet_num": sheet_num},
            )
            self._send_dispatch_failure(
                job_id, sheet_num,
                state.instrument_name or "",
                f"Sheet {sheet_num} not found in adapter registry",
                state=state,
            )
            return True

        registered_state = self._baton.get_sheet_state(job_id, sheet_num)
        if registered_state is None:
            return False

        if self._backend_pool is None:
            _logger.error(
                "adapter.dispatch.no_backend_pool",
                extra={"job_id": job_id, "sheet_num": sheet_num},
            )
            self._send_dispatch_failure(
                job_id, sheet_num,
                sheet.instrument_name,
                "No backend pool available — adapter not fully initialized",
                state=state,
            )
            return True

        # Use the execution state's instrument_name, not the Sheet entity's.
        # After instrument fallback, state.instrument_name reflects the
        # fallback instrument while sheet.instrument_name still has the
        # original. Without this, the baton thinks it switched instruments
        # but the backend pool acquires the original instrument's backend.
        effective_instrument = state.instrument_name or ""

        # Resolve required technique documents before reserving a backend.
        # Missing required context is a dispatch failure, not a pool leak.
        job_techniques = getattr(self, "_job_techniques", {}).get(job_id)
        resolved_techniques = None
        if job_techniques:
            from marianne.daemon.baton.techniques import (
                movement_phase_name,
                resolve_techniques_for_sheet,
            )

            phase = movement_phase_name(sheet.movement or sheet_num)
            try:
                resolved_techniques = resolve_techniques_for_sheet(
                    job_techniques, phase, movement=sheet.movement or sheet_num,
                )
            except Exception as exc:  # noqa: BLE001 — dispatch failure is delivered to the baton for retry handling
                self._send_dispatch_failure(
                    job_id,
                    sheet_num,
                    effective_instrument,
                    "Required technique resolution failed: "
                    f"{type(exc).__name__}: {exc}",
                    state=state,
                )
                return True

        try:
            (
                technique_manifest,
                technique_skill_docs,
                mcp_config_path,
                mcp_code_bridge_active,
                mcp_bind_mounts,
                output_router_active,
            ) = self._prepare_dispatch_techniques(
                job_id, sheet, resolved_techniques
            )
        except Exception as exc:  # noqa: BLE001 — dispatch failure is delivered to the baton for retry handling
            self._send_dispatch_failure(
                job_id,
                sheet_num,
                effective_instrument,
                "Technique/MCP setup failed before backend acquisition: "
                f"{type(exc).__name__}: {exc}",
                state=state,
            )
            return True

        # Memory (GH #496): one dict lookup for a job without `memory:`. Everything
        # else lives in memory_gate.py; the sessions it opens are torn down by the
        # musician's cleanup, or by every early exit below (`_memory_teardown`).
        memory_dispatch: str | None = None
        memory_manifest: str | None = None
        if job_id in getattr(self, "_job_memory", {}):
            # Local import (like SheetIdentity below): a dispatch for a job without `memory:`
            # must import no memory module (tests/memory/test_memory_gate_adapter.py).
            from marianne.daemon.baton.memory_gate import MemoryConfigError

            try:
                (
                    memory_manifest, mcp_config_path, memory_dispatch,
                ) = await self._prepare_dispatch_memory(
                    job_id, sheet, mcp_config_path,
                )
            except MemoryConfigError as exc:
                # GH #572: the attachment is misconfigured — a deterministic fact about the
                # score and the conductor's config, not about this instrument. Typed so the
                # baton can fail the sheet at once; the message already names the attachment
                # and the `memory_backends.cam.<name>` key.
                message = f"Memory setup failed before backend acquisition: {exc}"
                if exc.config_key is not None and exc.config_key not in message:
                    # The operator-only refusal names the section, not the endpoint's key
                    # (the score, not the endpoint table, is at fault); say the key anyway
                    # so the error names it as the issue requires.
                    message = f"{message} (config key: `{exc.config_key}`)"
                self._send_dispatch_failure(
                    job_id, sheet_num, effective_instrument,
                    message,
                    state=state,
                    memory_config_error=True,
                )
                return True
            except Exception as exc:  # noqa: BLE001 — dispatch failure is delivered to the baton for retry handling
                self._send_dispatch_failure(
                    job_id, sheet_num, effective_instrument,
                    f"Memory setup failed before backend acquisition: {exc}",
                    state=state,
                )
                return True

        # Interactive-mode request (per-sheet, from the merged instrument
        # config). Tri-state: key absent → None (the pool applies the
        # profile's default — interactive for instruments with verified
        # support); explicit true/false wins. Interactive sheets get a
        # tmux-session backend and skip the workspace-mtime stale kill
        # (the driver owns idle handling). isinstance guard: fail-open to
        # the profile default on a malformed config rather than crashing.
        _icfg = sheet.instrument_config
        _raw_interactive = _icfg.get("interactive") if isinstance(_icfg, dict) else None
        interactive_requested: bool | None = (
            None if _raw_interactive is None else bool(_raw_interactive)
        )

        try:
            # Acquire backend from pool, passing model from the execution state.
            # F-150: instrument_config.model was silently ignored at dispatch.
            # GH#337: read model from state.model (not sheet.instrument_config)
            # so that after advance_fallback clears the model, the fallback
            # instrument acquires a backend with its profile's default_model
            # instead of inheriting the primary's (possibly incompatible) model.
            model_override = state.model
            try:
                backend = await self._backend_pool.acquire(
                    effective_instrument,
                    model=str(model_override) if model_override is not None else None,
                    working_directory=sheet.workspace,
                    interactive=interactive_requested,
                )
            except ValueError:
                if not self._is_dispatch_registration_current(
                    job_id, sheet_num, registration_token, registered_state
                ):
                    await self._memory_teardown(job_id, memory_dispatch)
                    return False
                if (
                    interactive_requested
                    and effective_instrument != sheet.instrument_name
                ):
                    # Interactive was explicitly requested for the PRIMARY
                    # instrument, but we are on a FALLBACK that lacks
                    # verified interactive support. Degrade to headless
                    # rather than dead-ending the sheet (reliability >
                    # features). The primary-instrument misconfiguration
                    # case still fails fast (effective == instrument_name).
                    # A None request never raises here — the pool resolves
                    # it per the fallback's own profile.
                    _logger.warning(
                        "adapter.dispatch.interactive_fallback_degraded",
                        extra={
                            "job_id": job_id,
                            "sheet_num": sheet_num,
                            "fallback_instrument": effective_instrument,
                            "primary_instrument": sheet.instrument_name,
                        },
                    )
                    backend = await self._backend_pool.acquire(
                        effective_instrument,
                        model=str(model_override)
                        if model_override is not None else None,
                        working_directory=sheet.workspace,
                        interactive=False,
                    )
                else:
                    raise
        except asyncio.CancelledError:
            await self._memory_teardown(job_id, memory_dispatch)
            raise
        except Exception as exc:  # noqa: BLE001 — structured logger reports adapter.dispatch.backend_acquire_failed
            await self._memory_teardown(job_id, memory_dispatch)
            if not self._is_dispatch_registration_current(
                job_id, sheet_num, registration_token, registered_state
            ):
                return False
            # F-152: Catch ALL exceptions, not just ValueError/RuntimeError.
            # NotImplementedError (unsupported instrument kind) previously
            # escaped and caused infinite dispatch loops.
            _logger.error(
                "adapter.dispatch.backend_acquire_failed",
                extra={
                    "job_id": job_id,
                    "sheet_num": sheet_num,
                    "instrument": effective_instrument,
                    "error": str(exc),
                },
            )
            self._send_dispatch_failure(
                job_id, sheet_num,
                effective_instrument,
                f"Backend acquisition failed for instrument "
                f"'{effective_instrument}': {exc}",
                state=state,
                unavailable=isinstance(exc, InstrumentNotRegisteredError),
            )
            return True

        if not self._is_dispatch_registration_current(
            job_id, sheet_num, registration_token, registered_state
        ):
            await self._release_and_teardown(
                effective_instrument, backend, job_id, memory_dispatch,
            )
            return False

        if memory_dispatch is not None:
            from marianne.daemon.baton.memory_gate import can_deliver, lookup_profile

            refusal = can_deliver(backend, lookup_profile(self._backend_pool, effective_instrument))
            if refusal is not None:
                await self._release_and_teardown(
                    effective_instrument, backend, job_id, memory_dispatch,
                )
                if not self._is_dispatch_registration_current(
                    job_id, sheet_num, registration_token, registered_state
                ):
                    return False
                self._send_dispatch_failure(
                    job_id, sheet_num, effective_instrument,
                    f"memory_delivery_unsupported: {effective_instrument}: {refusal}",
                    state=state,
                    memory_unsupported=True,
                )
                return True

        try:
            task, mode = self._create_musician_task_after_acquire(
                job_id=job_id,
                sheet_num=sheet_num,
                sheet=sheet,
                state=state,
                backend=backend,
                effective_instrument=effective_instrument,
                technique_manifest=technique_manifest,
                technique_skill_docs=technique_skill_docs,
                memory_manifest=memory_manifest,
                mcp_config_path=mcp_config_path,
                output_router_active=output_router_active,
                mcp_code_bridge_active=mcp_code_bridge_active,
                mcp_bind_mounts=mcp_bind_mounts,
                event_generation=event_generation,
                memory_dispatch=memory_dispatch,
            )
        except Exception as exc:  # noqa: BLE001 — structured logger reports adapter.dispatch.mcp_config_reset_failed
            if hasattr(backend, "set_mcp_config"):
                try:
                    backend.set_mcp_config(None)
                except Exception:  # noqa: BLE001 — cleanup on a failed dispatch must not mask the dispatch error
                    _logger.warning(
                        "adapter.dispatch.mcp_config_reset_failed",
                        extra={"job_id": job_id, "sheet_num": sheet_num},
                        exc_info=True,
                    )
            await self._release_and_teardown(
                effective_instrument, backend, job_id, memory_dispatch,
            )
            if not self._is_dispatch_registration_current(
                job_id, sheet_num, registration_token, registered_state
            ):
                return False
            self._send_dispatch_failure(
                job_id,
                sheet_num,
                effective_instrument,
                "Post-acquisition dispatch setup failed: "
                f"{type(exc).__name__}: {exc}",
                state=state,
            )
            return True
        self._active_tasks[(job_id, sheet_num)] = task
        if memory_dispatch is not None and self._memory_gate is not None:
            self._memory_gate.set_owner(job_id, memory_dispatch, task)
        self._active_dispatch_epochs[(job_id, sheet_num)] = state.dispatch_epoch
        self._active_execution_details[(job_id, sheet_num)] = (
            effective_instrument,
            state.model,
        )
        self._active_started_at[(job_id, sheet_num)] = time.monotonic()
        task.add_done_callback(
            lambda t: self._on_musician_done(
                job_id,
                sheet_num,
                t,
                event_generation=event_generation,
                dispatch_epoch=state.dispatch_epoch,
            )
        )
        if memory_dispatch is not None:
            # Backstop for a task cancelled before it ever started (its finally
            # never runs). The gate's teardown is idempotent, so this is a no-op
            # when the musician's own cleanup already ran.
            task.add_done_callback(
                lambda _t: self._memory_backstop(job_id, memory_dispatch)
            )

        _logger.info(
            "adapter.dispatch.spawned",
            extra={
                "job_id": job_id,
                "sheet_num": sheet_num,
                "instrument": effective_instrument,
                "primary_instrument": sheet.instrument_name,
                "attempt": state.attempt_count,
                "mode": mode.value,
            },
        )
        # The one lifecycle beat the bus did not carry: a viewer cannot show
        # "sheet 4 is playing on codex-cli" without it (orchestra view, GH #468).
        if self._event_bus is not None:
            dispatched: ObserverEvent = {
                "job_id": job_id,
                "sheet_num": sheet_num,
                "event": "sheet.dispatched",
                "data": {
                    "instrument": effective_instrument,
                    "attempt": state.attempt_count,
                    "mode": mode.value,
                },
                "timestamp": time.time(),
            }
            try:
                await self._event_bus.publish(dispatched)
            except Exception:  # noqa: BLE001 — structured logger reports adapter.dispatch_event_publish_failed
                _logger.warning(
                    "adapter.dispatch_event_publish_failed",
                    extra={"job_id": job_id, "sheet_num": sheet_num},
                    exc_info=True,
                )
        return True

    def _is_dispatch_registration_current(
        self,
        job_id: str,
        sheet_num: int,
        registration_token: int,
        registered_state: SheetExecutionState,
    ) -> bool:
        """Whether an awaited dispatch still owns the exact sheet identity."""
        return (
            self._baton.is_job_registration_current(
                job_id, registration_token
            )
            and self._baton.get_sheet_state(job_id, sheet_num) is registered_state
        )

    def _create_musician_task_after_acquire(
        self,
        *,
        job_id: str,
        sheet_num: int,
        sheet: Sheet,
        state: SheetExecutionState,
        backend: Any,
        effective_instrument: str,
        technique_manifest: str | None,
        technique_skill_docs: dict[str, str],
        mcp_config_path: Path | None,
        output_router_active: bool,
        mcp_code_bridge_active: bool,
        mcp_bind_mounts: list[Path],
        event_generation: int,
        memory_manifest: str | None,
        memory_dispatch: str | None,
    ) -> tuple[asyncio.Task[None], AttemptMode]:
        """Finish all fallible setup while the caller still owns the lease."""
        prior_failure = self._build_healing_context(state, job_id, sheet_num)
        state.validation_passed = None
        state.validation_details = None
        state.error_message = None
        state.error_code = None

        attempt_number = state.normal_attempts + state.completion_attempts + 1
        state.attempt_count = attempt_number

        from marianne.execution.instruments.interactive import InteractiveCliBackend

        if isinstance(backend, InteractiveCliBackend):
            backend.set_attempt_identity(job_id, sheet_num, attempt_number)
            knobs = (
                sheet.instrument_config
                if isinstance(sheet.instrument_config, dict)
                else {}
            )
            raw_max = knobs.get("interactive_max_nudges")
            raw_msg = knobs.get("interactive_nudge_message")
            raw_policy = knobs.get("interactive_nudge_policy")
            raw_instrument = knobs.get("interactive_nudge_instrument")
            raw_timeout = knobs.get("interactive_nudge_timeout_seconds")
            backend.configure_interactive(
                max_nudges=int(raw_max) if raw_max is not None else None,
                nudge_message=str(raw_msg) if raw_msg is not None else None,
                nudge_policy=str(raw_policy) if raw_policy is not None else None,
                nudge_instrument=str(raw_instrument) if raw_instrument is not None else None,
                nudge_timeout_seconds=float(raw_timeout) if raw_timeout is not None else None,
                backend_factory=(
                    self._backend_pool.create_one_off
                    if self._backend_pool is not None else None
                ),
            )
            self._interactive_sheets.setdefault(job_id, set()).add(sheet_num)
        else:
            sheets_set = self._interactive_sheets.get(job_id)
            if sheets_set is not None:
                sheets_set.discard(sheet_num)

        # Opt-in structured output (W-F1/W-F2): resolve this sheet's merged
        # instrument_config.response_format ONCE, request-locally. The
        # pooled HTTP singleton is shared by concurrent sheets across jobs,
        # so a per-sheet value written to a mutable backend attribute can
        # transfer into another sheet's payload (inherit-during-flight) or
        # be overwritten before this sheet's payload build defeats an
        # explicit null. The resolution rides AttemptContext →
        # SheetRequestState → execute(); an explicit null opts out of a
        # profile default and an absent key leaves RESPONSE_FORMAT_UNSET
        # (the backend applies its profile default at execute). The shared
        # wire-contract validator raises ValueError here — surfacing as a
        # structured dispatch failure with a real pool release, never a
        # silent drop.
        _icfg_rf = _attempt_entry_config(sheet.instrument_config, state)
        sheet_response_format: ResponseFormatResolution = RESPONSE_FORMAT_UNSET
        if state.expected_route is not None:
            from marianne.execution.instruments.cli_backend import PluginCliBackend
            from marianne.execution.instruments.openai_compat_backend import OpenAICompatibleBackend

            if not isinstance(backend, (OpenAICompatibleBackend, PluginCliBackend)):
                raise ValueError("attempt_route_drift: backend cannot verify guarded route")

        if "response_format" in _icfg_rf:
            if hasattr(backend, "set_response_format"):
                _raw_rf = _icfg_rf["response_format"]
                sheet_response_format = (
                    validate_openai_response_format(_raw_rf)
                    if _raw_rf is not None
                    else None
                )
            else:
                # Loud refusal (2026-09-29, runtime-cli-schema-20260929):
                # a configured schema the seat cannot enforce fails
                # dispatch — never the retired log-and-ignore that ran
                # the sheet unschematized. The enclosing post-acquisition
                # handler converts this into a structured dispatch
                # failure with a real pool release.
                raise ValueError(
                    f"instrument '{effective_instrument}' backend "
                    f"{type(backend).__name__} cannot enforce "
                    "instrument_config.response_format — refusing to "
                    "dispatch the sheet without its schema guarantee"
                )

        first_output_timeout: FirstOutputTimeoutResolution = FIRST_OUTPUT_TIMEOUT_UNSET
        if "first_output_timeout_seconds" in _icfg_rf:
            from marianne.execution.instruments.cli_backend import PluginCliBackend

            if isinstance(backend, PluginCliBackend):
                raw_bound = _icfg_rf["first_output_timeout_seconds"]
                if raw_bound is None:
                    first_output_timeout = None
                else:
                    try:
                        first_output_timeout = coerce_first_output_timeout(raw_bound)
                    except (TypeError, ValueError, OverflowError) as exc:
                        raise ValueError(
                            "instrument_config.first_output_timeout_seconds "
                            "must be a finite positive number or null"
                        ) from exc
            else:
                _logger.warning(
                    "adapter.dispatch.first_output_timeout_unsupported",
                    extra={
                        "job_id": job_id,
                        "sheet_num": sheet_num,
                        "backend": type(backend).__name__,
                    },
                )

        # Reasoning effort (GH #535): the level of the chain entry this
        # attempt runs on, judged against THIS backend's profile before any
        # spawn. A fallback entry has its own config, so the primary's level
        # never follows the sheet onto a different profile. A level the seat
        # cannot apply fails dispatch — the sheet never runs at an effort its
        # author did not ask for.
        sheet_effort: str | None = None
        _raw_effort = _icfg_rf.get("effort")
        if _raw_effort is not None:
            from marianne.core.config.instrument_settings import EFFORT_LEVELS

            if _raw_effort not in EFFORT_LEVELS:
                raise ValueError(
                    "instrument_config.effort must be one of "
                    f"{', '.join(EFFORT_LEVELS)}, got {_raw_effort!r}"
                )
            _effort_refusal = getattr(backend, "effort_refusal", None)
            if not callable(_effort_refusal):
                raise ValueError(
                    f"instrument '{effective_instrument}' backend "
                    f"{type(backend).__name__} cannot apply "
                    f"instrument_config.effort {_raw_effort!r}: it carries no "
                    "reasoning-effort mapping (the profile's effort: block); "
                    "accepted levels: none"
                )
            _refusal = _effort_refusal(
                _raw_effort, schema_mode=isinstance(sheet_response_format, dict),
            )
            if _refusal is not None:
                raise ValueError(
                    f"instrument '{effective_instrument}' {_refusal}. Refusing "
                    "to dispatch the sheet at an effort it did not ask for"
                )
            sheet_effort = _raw_effort

        # Per-sheet toolset (GH #534): same shape as effort. The names are the
        # harness's own, so the only judge is this backend's profile.
        sheet_tools: tuple[str, ...] | None = None
        _raw_tools = _icfg_rf.get("tools")
        if _raw_tools is not None:
            if not isinstance(_raw_tools, (list, tuple)) or not all(
                isinstance(t, str) for t in _raw_tools
            ):
                raise ValueError(
                    f"instrument_config.tools must be a list of tool names, got {_raw_tools!r}"
                )
            _tools_refusal = getattr(backend, "tools_refusal", None)
            if not callable(_tools_refusal):
                _shown = ", ".join(_raw_tools) if _raw_tools else "[] (no tools)"
                raise ValueError(
                    f"instrument '{effective_instrument}' backend "
                    f"{type(backend).__name__} cannot apply "
                    f"instrument_config.tools {_shown}: it carries no tools "
                    "mapping (the profile's tools: block); known tools: none declared"
                )
            _trefusal = _tools_refusal(list(_raw_tools))
            if _trefusal is not None:
                raise ValueError(
                    f"instrument '{effective_instrument}' {_trefusal}. Refusing "
                    "to dispatch the sheet with a toolset it did not ask for"
                )
            sheet_tools = tuple(_raw_tools)

        mode = AttemptMode.NORMAL
        completion_suffix: str | None = None
        if state.completion_attempts > 0 and state.can_complete:
            mode = AttemptMode.COMPLETION
            completion_suffix = self._build_completion_suffix(state)
        elif state.healing_attempts > 0:
            mode = AttemptMode.HEALING

        prev_outputs, prev_files = self._collect_cross_sheet_context(
            job_id, sheet_num
        )
        flow = self._baton._jobs[job_id].flow
        context = AttemptContext(
            attempt_number=attempt_number,
            mode=mode,
            dispatch_epoch=state.dispatch_epoch,
            flow_vars=flow.indices_for(sheet_num) if flow is not None else {},
            completion_prompt_suffix=completion_suffix,
            previous_outputs=prev_outputs,
            previous_files=prev_files,
            healing_context=(
                prior_failure if mode != AttemptMode.COMPLETION else None
            ),
            response_format=sheet_response_format,
            first_output_timeout_seconds=first_output_timeout,
            effort=sheet_effort,
            tools=sheet_tools,
            expected_route=state.expected_route,
            route_model_override=_icfg_rf.get("model"),
            route_provider_override=_icfg_rf.get("provider"),
            model=state.model,
            max_tokens=(
                int(_icfg_rf["max_tokens"])
                if _icfg_rf.get("max_tokens") is not None else None
            ),
            temperature=(
                float(_icfg_rf["temperature"])
                if _icfg_rf.get("temperature") is not None else None
            ),
            http_timeout_seconds=(
                float(_icfg_rf["timeout_seconds"])
                if _icfg_rf.get("timeout_seconds") is not None else None
            ),
        )
        if mcp_config_path is not None:
            if hasattr(backend, "set_mcp_config"):
                backend.set_mcp_config(mcp_config_path)
            else:
                _logger.warning(
                    "adapter.dispatch.mcp_config_unsupported",
                    extra={
                        "job_id": job_id,
                        "sheet_num": sheet_num,
                        "backend": type(backend).__name__,
                        "path": str(mcp_config_path),
                    },
                )
        return (
            asyncio.create_task(
                self._musician_wrapper(
                    job_id=job_id,
                    sheet=sheet,
                    backend=backend,
                    context=context,
                    effective_instrument=effective_instrument,
                    technique_manifest=technique_manifest,
                    technique_skill_docs=technique_skill_docs,
                    memory_manifest=memory_manifest,
                    output_router_active=output_router_active,
                    mcp_code_bridge_active=mcp_code_bridge_active,
                    mcp_bind_mounts=mcp_bind_mounts,
                    event_generation=event_generation,
                    effective_model=(
                        str(state.model) if state.model is not None else None
                    ),
                    memory_dispatch=memory_dispatch,
                ),
                name=f"musician-{job_id}-s{sheet_num}",
            ),
            mode,
        )

    async def _musician_wrapper(
        self,
        *,
        job_id: str,
        sheet: Sheet,
        backend: Any,
        context: AttemptContext,
        effective_instrument: str | None = None,
        technique_manifest: str | None = None,
        technique_skill_docs: dict[str, str] | None = None,
        memory_manifest: str | None,
        output_router_active: bool = False,
        mcp_code_bridge_active: bool = False,
        mcp_bind_mounts: list[Path] | None = None,
        event_generation: int | None = None,
        effective_model: str | None = None,
        memory_dispatch: str | None,
    ) -> None:
        """Wrapper around sheet_task that handles backend release.

        The musician plays once and reports. This wrapper ensures the
        backend is always released, even if the musician crashes.

        Args:
            job_id: The job identifier.
            sheet: The sheet to execute.
            backend: The acquired backend.
            context: The attempt context from the baton.
            effective_instrument: The instrument name to use for acquire/
                release and attempt result reporting. After instrument
                fallback, this differs from sheet.instrument_name.
            technique_manifest: Optional technique manifest text resolved
                by the dispatch loop for this sheet's phase. Passed through
                to PromptRenderer.render() for Stage 1 prompt injection.
            technique_skill_docs: Technique skill documents resolved for this
                sheet's phase, keyed by name. Passed through to
                PromptRenderer.render() alongside ``technique_manifest``.
            memory_manifest: The memory block this sheet's prompt must carry
                when the score declares ``memory:`` (GH #496); ``None`` when the
                sheet has no active attachment. Required on purpose (GH #556):
                a caller that forgets it must not silently run a memory sheet.
            output_router_active: Whether this sheet's resolved techniques
                need post-execution output classification. A2A delegation and
                parsed MCP tool calls are phase-scoped; code execution remains
                controlled separately by the job's code execution config.
            mcp_code_bridge_active: Whether this dispatch materialized a
                workspace ``techniques_rt.py`` module for MCP-backed code mode.
            mcp_bind_mounts: Host socket directories to expose if bwrap
                sandboxing is available for code mode.
            event_generation: The job's event generation at dispatch, stamped
                on the events this wrapper emits so the baton can tell them
                from those of an earlier registration of the same job id.
            effective_model: The model this attempt is priced as, when the
                sheet is bound to one; selects the profile's price row and
                names the model in the ``adapter.price_row`` log. Used for
                pricing only here: the model the backend runs is carried to
                ``sheet_task`` by ``context``.
            memory_dispatch: The id of this dispatch's open memory sessions,
                torn down by the wrapper's ``finally``; ``None`` without memory.

        Reports a dispatch failure (never runs the sheet) when a memory session is
        open but no manifest announces it: the gate never produces that pair, so it
        means a caller dropped the manifest (GH #556). That failure is classified
        like a memory refusal (``MEMORY_DELIVERY_UNSUPPORTED``, code ``E505``), so
        the instrument that refused it is not retried: the sheet moves to the next
        instrument in its fallback chain, each instrument once, and fails with none
        left. The ``finally`` still runs, so the backend is released and the
        sessions are torn down.
        """
        # Resolve the instrument name for this execution before try/finally.
        # After fallback, effective_instrument differs from sheet.instrument_name.
        # Must be bound before try so it's always available in finally for release.
        actual_instrument = effective_instrument or sheet.instrument_name

        # Phase 1 item 4: wire the per-dispatch process-group callback so
        # _active_pids captures (pid, pgid) at subprocess spawn time. The
        # closure binds (job_id, sheet.num) at wire time so backend reuse
        # (same backend instance serving different sheets sequentially)
        # cannot smear PID/PGID across sheet keys. HTTP backends do not
        # spawn subprocesses and lack this slot — feature-detect.
        if hasattr(backend, "_on_process_group_spawned"):
            _jid = job_id
            _snum = sheet.num

            def _track_process(pid: int, pgid: int) -> None:
                self._active_pids[(_jid, _snum)] = (pid, pgid)
                # GH #487: capture the leader's kernel start ticks NOW, while
                # the spawn is still owned by this dispatch. killpg consumers
                # refuse the group when the leader's ticks later differ (PID
                # recycled into a new group leader). Unreadable (None) is
                # recorded as such — the guard then stays fail-open, which
                # keeps the probe-gap-never-kills discipline of #344.
                self._active_pid_ticks[(_jid, _snum)] = _leader_start_ticks(pid)

            backend._on_process_group_spawned = _track_process

        # #352 inc-3: wire the live output sink for this dispatch. The hub
        # writer line-buffers, redacts, rings, and fans out to any
        # `mzt watch` subscribers. CLI instruments are exclusive while in
        # flight (pool free-list), so per-dispatch mutation is race-free.
        if hasattr(backend, "set_output_callback"):
            backend.set_output_callback(
                self._output_hub.make_writer(job_id, sheet.num)
            )

        try:
            # GH #556: a live memory session must be announced. The gate returns the
            # manifest and the dispatch id from one call, so this pair cannot be
            # produced by a correct dispatch path; it means a caller dropped the
            # manifest. Without this the sheet ran with memory tools wired in and
            # no prompt block naming them, and reported success.
            if memory_dispatch is not None and not memory_manifest:
                _logger.error(
                    "adapter.memory_manifest_missing",
                    extra={"job_id": job_id, "sheet_num": sheet.num,
                           "dispatch_id": memory_dispatch},
                )
                self._send_dispatch_failure(
                    job_id,
                    sheet.num,
                    actual_instrument,
                    "memory_manifest_missing: this dispatch opened memory sessions "
                    f"({memory_dispatch!r}) but carries no memory block; refusing to "
                    "run a memory sheet without announcing its memory",
                    memory_unsupported=True,
                )
                return

            # The baton inbox accepts BatonEvent (union type), but
            # sheet_task is typed to put SheetAttemptResult specifically.
            # This is safe because SheetAttemptResult IS a BatonEvent.
            # We cast to satisfy the invariant Queue type parameter.
            inbox = cast(asyncio.Queue[SheetAttemptResult], self._baton.inbox)

            # Compute job-level totals for template rendering (F-104)
            job_sheets = self._job_sheets.get(job_id, {})
            total_sheets = len(job_sheets)
            # Count distinct movements across all sheets
            total_movements = len({s.movement for s in job_sheets.values()}) or 1

            # #360/#119: runtime skip_when evaluation. A score may declare a
            # per-sheet shell predicate; if it exits 0, skip this sheet BEFORE
            # any render or backend execution. Fail-open on timeout/error (a
            # broken predicate must never silently drop real work). The sheet is
            # cleanly DISPATCHED at this point (this wrapper runs as a task after
            # dispatch_ready emitted SheetDispatched), so emitting SheetSkipped
            # transitions DISPATCHED → SKIPPED (error_code=None), which releases
            # dependents on the next dispatch cycle. The done-callback still
            # fires on this early return, releasing the acquired backend.
            swc = self._job_skip_commands.get(job_id, {}).get(sheet.num)
            if swc is not None:
                should_skip, reason = await evaluate_skip_command(
                    swc,
                    workspace=sheet.workspace,
                    context={
                        **sheet.template_variables(
                            total_sheets=total_sheets,
                            total_movements=total_movements,
                        ),
                        **context.flow_vars,
                    },
                    sheet_num=sheet.num,
                )
                if should_skip:
                    # Put on the real (untyped) baton inbox — the local `inbox`
                    # is narrowed to SheetAttemptResult for sheet_task's contract.
                    await self._baton.inbox.put(
                        SheetSkipped(
                            job_id=job_id,
                            sheet_num=sheet.num,
                            reason=reason,
                            event_generation=event_generation,
                            dispatch_epoch=context.dispatch_epoch,
                        )
                    )
                    return

            # Resolve the instrument profile once — used for raw_prompt
            # bypass on the renderer AND profile-pricing lookup below.
            profile = None
            if self._backend_pool is not None:
                try:
                    registry = getattr(self._backend_pool, "_registry", None)
                    if registry is not None:
                        profile = registry.get(actual_instrument)
                except Exception:  # noqa: BLE001 — dispatch continues without profile rendering and pricing metadata
                    _logger.warning(
                        "adapter.instrument_profile_unavailable",
                        instrument=actual_instrument, job_id=job_id, sheet_num=sheet.num,
                        exc_info=True,
                    )
                    profile = None

            # Use PromptRenderer if available (full 9-layer pipeline)
            renderer = self._job_renderers.get(job_id)
            pre_rendered: str | None = None
            pre_preamble: str | None = None
            context_delivery = None
            if renderer is not None:
                # #200: learned-pattern lookup is a sync sqlite query — resolve
                # it off the event loop (await) BEFORE the synchronous render().
                learned_pattern_entries = await self._build_learned_patterns(
                    actual_instrument, job_id=job_id,
                )
                self._record_applied_patterns(
                    job_id,
                    sheet.num,
                    learned_pattern_entries,
                )
                try:
                    rendered = renderer.render(
                        sheet, context,
                        patterns=(
                            [text for _, text in learned_pattern_entries]
                            if learned_pattern_entries
                            else None
                        ),
                        technique_manifest=technique_manifest,
                        technique_skill_docs=technique_skill_docs,
                        memory_manifest=memory_manifest,
                        failure_history=self._build_failure_history(job_id, sheet.num),
                        spec_fragments=self._build_spec_fragments(job_id, sheet.num),
                        raw_prompt=(
                            getattr(profile, "raw_prompt", False)
                            if profile is not None
                            else False
                        ),
                    )
                    pre_rendered = rendered.prompt
                    pre_preamble = rendered.preamble
                    context_delivery = rendered
                except Exception as exc:  # noqa: BLE001 — dispatch failure is delivered to the baton for retry handling
                    self._send_dispatch_failure(
                        job_id,
                        sheet.num,
                        actual_instrument,
                        "Prompt/context assembly failed: "
                        f"{type(exc).__name__}: {exc}",
                    )
                    return

            # #570: skip_when unchanged predicate evaluation
            rule = self._job_skip_unchanged.get(job_id, {}).get(sheet.num)
            if rule is not None:
                evaluating = job_id in self._job_unchanged_enabled
                first_attempt = context.attempt_number == 1 and context.mode is AttemptMode.NORMAL
                raw_prompt = (
                    bool(getattr(profile, "raw_prompt", False))
                    if profile is not None
                    else False
                )
                delivery_rendered = context_delivery
                if evaluating:
                    if delivery_rendered is None:
                        _logger.warning(
                            "adapter.skip_unchanged.no_renderer",
                            job_id=job_id,
                            sheet_num=sheet.num,
                        )
                    elif raw_prompt:
                        _logger.warning(
                            "adapter.skip_unchanged.raw_prompt",
                            job_id=job_id,
                            sheet_num=sheet.num,
                        )
                    elif not first_attempt:
                        _logger.info(
                            "adapter.skip_unchanged.not_first_attempt",
                            job_id=job_id,
                            sheet_num=sheet.num,
                        )

                if delivery_rendered is not None and first_attempt and not raw_prompt:
                    from marianne.daemon.baton import unchanged

                    inputs = unchanged.dispatch_digest(
                        rendered=delivery_rendered,
                        sheet=sheet,
                        instrument=actual_instrument,
                        model=effective_model,
                        profile=profile,
                    )
                    sources = unchanged.source_digests(delivery_rendered.prompt_receipt)
                    if evaluating:
                        verdict = await self._evaluate_unchanged(
                            job_id, sheet, inputs=inputs, sources=sources
                        )
                        if verdict.skip:
                            self._job_unchanged_skipped[job_id].add(sheet.num)
                            self._job_unchanged_tails[job_id][sheet.num] = verdict.stdout_tail
                            _logger.info(
                                "adapter.sheet.skipped_unchanged",
                                job_id=job_id,
                                sheet_num=sheet.num,
                                reason=verdict.reason,
                            )
                            await self._baton.inbox.put(
                                SheetSkipped(
                                    job_id=job_id,
                                    sheet_num=sheet.num,
                                    reason=verdict.reason,
                                    event_generation=event_generation,
                                    dispatch_epoch=context.dispatch_epoch,
                                )
                            )
                            return
                    self._job_unchanged_pending[(job_id, sheet.num, event_generation)] = (
                        inputs,
                        sources,
                    )

            if sheet.num in self._job_unchanged_taint.get(job_id, ()):
                await self._invalidate_before_execute(job_id, sheet.num)

            # Resolve profile pricing from instrument registry (F-180). The
            # row is the model this sheet is bound to (an alias pin, or the
            # fallback's own model after advance_fallback), then the profile's
            # default, then its first row (GH #522: a pinned seat used to be
            # priced at the default row, so a claude-code seat pinned to
            # Sonnet on a GLM-default host read as $0).
            cost_input: float | None = None
            cost_output: float | None = None
            cost_cache_read: float | None = None
            cost_cache_write: float | None = None
            if profile is not None:
                try:
                    if (
                        hasattr(profile, "models")
                        and profile.models
                    ):
                        model_cap = _price_row_for(
                            profile.models, effective_model, profile.default_model,
                        )
                        cost_input = model_cap.cost_per_1k_input
                        cost_output = model_cap.cost_per_1k_output
                        cost_cache_read = model_cap.cost_per_1k_cache_read
                        cost_cache_write = model_cap.cost_per_1k_cache_write
                        _logger.debug(
                            "adapter.price_row",
                            extra={
                                "job_id": job_id,
                                "sheet_num": sheet.num,
                                "instrument": actual_instrument,
                                "model": effective_model,
                                "priced_as": model_cap.name,
                            },
                        )
                except Exception:  # noqa: BLE001 — profile pricing is best-effort; the hardcoded table applies
                    _logger.debug(
                        "adapter.profile_pricing_unavailable",
                        extra={"job_id": job_id, "instrument": actual_instrument},
                        exc_info=True,
                    )

            # #209: when this job opted into code execution, classify the
            # sheet's output (Stage 2a) AND run any code blocks through the
            # sandbox executor (Stage 3). Default-off: a job without
            # code_execution.enabled passes neither, so output_kind stays
            # None and no agent-generated code ever runs.
            code_exec_cfg = self._job_code_execution.get(job_id)
            technique_router = (
                self._job_routers.get(job_id)
                if (
                    output_router_active
                    or code_exec_cfg is not None
                    or mcp_code_bridge_active
                )
                else None
            )
            code_executor = None
            if code_exec_cfg is not None or mcp_code_bridge_active:
                from marianne.execution.code_mode import CodeModeExecutor

                code_executor = CodeModeExecutor(
                    workspace=sheet.workspace,
                    timeout_seconds=(
                        code_exec_cfg.timeout_seconds
                        if code_exec_cfg is not None
                        else 30.0
                    ),
                    use_sandbox=True,  # falls back unsandboxed if no bwrap
                    bind_mounts=mcp_bind_mounts or [],
                )

            await sheet_task(
                job_id=job_id,
                sheet=sheet,
                backend=backend,
                attempt_context=context,
                inbox=inbox,
                total_sheets=total_sheets,
                total_movements=total_movements,
                rendered_prompt=pre_rendered,
                preamble=pre_preamble,
                memory_manifest=memory_manifest,
                cost_per_1k_input=cost_input,
                cost_per_1k_output=cost_output,
                cost_per_1k_cache_read=cost_cache_read,
                cost_per_1k_cache_write=cost_cache_write,
                instrument_override=actual_instrument,
                technique_router=technique_router,
                code_executor=code_executor,
                context_delivery=context_delivery,
                event_generation=event_generation,
            )
        finally:
            # Phase 1 item 4: idempotent clear of the PID/PGID entry. The
            # entry may have been cleared already by deregister_job's
            # preempt-kill path or by _on_musician_done; pop with default
            # is safe either way. Running here ensures cleanup even when
            # _musician_wrapper is awaited directly (tests) rather than
            # scheduled as a task with a done callback.
            self._active_pids.pop((job_id, sheet.num), None)
            self._active_pid_ticks.pop((job_id, sheet.num), None)
            # Detach the closure so a backend recycled through the free
            # list does not smear stale state onto its next dispatch.
            if hasattr(backend, "_on_process_group_spawned"):
                backend._on_process_group_spawned = None

            # #352 inc-3: detach the output sink (same smear hazard) and
            # flush any unterminated partial line into the ring.
            if hasattr(backend, "set_output_callback"):
                backend.set_output_callback(None)
            self._output_hub.flush(job_id, sheet.num)

            if hasattr(backend, "set_mcp_config"):
                backend.set_mcp_config(None)

            # Always release the backend — use the same instrument name
            # that was used for acquire (actual_instrument), not the Sheet
            # entity's original instrument_name which doesn't change after
            # fallback. Mismatched acquire/release corrupts the pool's
            # in_flight counts.
            #
            # Shield from cancellation: if the task is cancelled during
            # shutdown/modify, CancelledError could interrupt the release
            # await, leaving the pool's in_flight counter permanently
            # inflated. Shield ensures the release completes even during
            # task cancellation.
            if self._backend_pool is not None:
                try:
                    await asyncio.shield(
                        self._backend_pool.release(
                            actual_instrument, backend
                        )
                    )
                except (Exception, asyncio.CancelledError):  # noqa: BLE001 — structured logger reports adapter.backend_release_failed
                    _logger.warning(
                        "adapter.backend_release_failed",
                        extra={
                            "job_id": job_id,
                            "sheet_num": sheet.num,
                        },
                        exc_info=True,
                    )

            # Memory sessions end with the dispatch, after the backend is free.
            await self._memory_teardown(job_id, memory_dispatch)

    async def _prepare_dispatch_memory(
        self,
        job_id: str,
        sheet: Sheet,
        mcp_config_path: Path | None,
    ) -> tuple[str | None, Path | None, str | None]:
        """Open this sheet's memory sessions; ``(manifest, mcp config, dispatch id)``.

        Raises when memory cannot be delivered (no gate, or the gate refuses); nothing
        stays open on a raise. Returns the inputs unchanged when no attachment is
        active for this sheet.
        """
        gate = getattr(self, "_memory_gate", None)
        if gate is None:
            raise RuntimeError(
                "the score declares `memory:` but this conductor has no memory gate"
            )
        from marianne.daemon.baton.memory_gate import SheetIdentity
        from marianne.daemon.baton.techniques import movement_phase_name

        movement = sheet.movement or sheet.num
        prepared = await gate.deliver(
            job_id,
            SheetIdentity(sheet.num, movement, movement_phase_name(movement)),
            timeout_seconds=sheet.timeout_seconds,
            existing_mcp_config=mcp_config_path,
            workspace=sheet.workspace,
        )
        if prepared is None:
            return None, mcp_config_path, None
        return prepared.manifest, prepared.mcp_config_path, prepared.dispatch_id

    async def _release_and_teardown(
        self, instrument: str, backend: Any, job_id: str, memory_dispatch: str | None,
    ) -> None:
        """Release the backend and end the memory sessions in ONE shielded task.

        A cancel while this awaits cannot skip either step: the task runs to the end on
        its own. Release goes first and is attempted even if teardown would fail.
        """
        pool = self._backend_pool

        async def both() -> None:
            try:
                if pool is not None:
                    await pool.release(instrument, backend)
            finally:
                await self._memory_teardown(job_id, memory_dispatch)

        inner = asyncio.ensure_future(both())
        # The event loop keeps only a weak reference to a task: hold a strong one until done.
        tasks = self.__dict__.setdefault("_release_tasks", set())
        tasks.add(inner)
        inner.add_done_callback(tasks.discard)
        await asyncio.shield(inner)

    def _memory_backstop(self, job_id: str, memory_dispatch: str) -> None:
        gate = getattr(self, "_memory_gate", None)
        if gate is not None and gate.is_open(job_id, memory_dispatch):
            gate.schedule_teardown(job_id, memory_dispatch)

    async def _memory_teardown(self, job_id: str, memory_dispatch: str | None) -> None:
        """End one dispatch's memory sessions. Never raises; a no-op without memory."""
        gate = getattr(self, "_memory_gate", None)
        if memory_dispatch is None or gate is None:
            return
        cancelled = False
        try:
            inner = asyncio.ensure_future(gate.teardown(job_id, memory_dispatch))
            tasks = self.__dict__.setdefault("_release_tasks", set())
            tasks.add(inner)
            inner.add_done_callback(tasks.discard)
            await asyncio.shield(inner)
        except asyncio.CancelledError:
            cancelled = True  # the shielded teardown keeps running; re-raised below
        except Exception:  # noqa: BLE001 — teardown must not mask the dispatch outcome
            _logger.warning(
                "adapter.memory_teardown_failed",
                extra={"job_id": job_id, "dispatch_id": memory_dispatch},
                exc_info=True,
            )
        if cancelled:
            raise asyncio.CancelledError

    def _on_musician_done(
        self,
        job_id: str,
        sheet_num: int,
        task: asyncio.Task[Any],
        *,
        event_generation: int | None = None,
        dispatch_epoch: int | None = None,
    ) -> None:
        """Callback when a musician task completes.

        Removes the task from tracking. Any unhandled exceptions are
        logged but do not crash the adapter.

        Args:
            job_id: The job identifier.
            sheet_num: The sheet number.
            task: The completed task.
        """
        key = (job_id, sheet_num)
        if self._active_tasks.get(key) is not task:
            # Deregistration may remove this task and a reused job ID may put a
            # new task under the same key before the old done callback runs.
            # Consume any exception, but never clear replacement authority or
            # inject the old task's terminal event into the new registration.
            stale_exception = None if task.cancelled() else task.exception()
            if stale_exception is not None:
                _logger.error(
                    "adapter.musician.stale_task_exception",
                    extra={
                        "job_id": job_id,
                        "sheet_num": sheet_num,
                        "error": str(stale_exception),
                    },
                )
            return

        self._active_tasks.pop(key, None)
        self._active_dispatch_epochs.pop(key, None)
        self._active_execution_details.pop(key, None)
        self._active_started_at.pop(key, None)
        # Releasing physical occupancy may make another job dispatchable even
        # when no further musician/timer event is pending. Wake the loop after
        # the task authority is gone; coalescing prevents redundant retries.
        self._baton.enqueue_dispatch_retry()
        # Phase 1 item 4: idempotent clear. The spawn-site finally already
        # runs kill-on-exit; this pop handles the case where no subprocess
        # was ever spawned (HTTP backend, early error) or deregister_job
        # already preempt-killed and cleared.
        self._active_pids.pop(key, None)
        self._active_pid_ticks.pop(key, None)

        # Stale-detection cleanup (#349/#350): consume the stale marker (set by
        # the StaleCheck handler before it cancelled this task) and drop the
        # idle-window dispatch timestamp. Done in all completion paths so no
        # state leaks; the marker decides the cancellation's classification.
        is_stale = (job_id, sheet_num) in self._stale_markers
        self._stale_markers.discard((job_id, sheet_num))
        self._stale_dispatch_time.pop((job_id, sheet_num), None)
        self._stale_idle_strikes.pop((job_id, sheet_num), None)

        if task.cancelled():
            # Cancelled tasks never report to the baton — the sheet stays
            # DISPATCHED, consuming a concurrency slot. Inject a synthetic
            # failure so the baton's state machine handles cleanup.
            # Only needed if the job is still registered (not deregistered
            # during cancel/shutdown, which removes all sheets).
            state = self._baton.get_sheet_state(job_id, sheet_num)
            if state is not None and state.status == BatonSheetStatus.DISPATCHED:
                from marianne.daemon.baton.events import SheetAttemptResult as SAR
                self._baton.inbox.put_nowait(SAR(
                    job_id=job_id,
                    sheet_num=sheet_num,
                    instrument_name=state.instrument_name or "",
                    attempt=state.normal_attempts + 1,
                    event_generation=event_generation,
                    dispatch_epoch=dispatch_epoch,
                    execution_success=False,
                    error_classification="STALE" if is_stale else "CANCELLED",
                    error_message=(
                        "Musician task stale-terminated (idle timeout exceeded)"
                        if is_stale
                        else "Musician task cancelled"
                    ),
                ))
            _logger.warning(
                "adapter.musician.cancelled",
                extra={
                    "job_id": job_id,
                    "sheet_num": sheet_num,
                    "instrument": state.instrument_name if state else "unknown",
                },
            )
        elif task.exception():
            _logger.error(
                "adapter.musician.exception",
                extra={
                    "job_id": job_id,
                    "sheet_num": sheet_num,
                    "error": str(task.exception()),
                },
            )

    # =========================================================================
    # EventBus Publishing — Surface 5
    # =========================================================================

    async def publish_sheet_skipped(self, event: SheetSkipped) -> None:
        """Publish a sheet skip event to the EventBus.

        Args:
            event: The sheet skip event.
        """
        if self._event_bus is None:
            return

        obs_event = skipped_to_observer_event(event)
        try:
            await self._event_bus.publish(obs_event)
        except Exception:  # noqa: BLE001 — structured logger reports adapter.event_publish_failed
            _logger.warning(
                "adapter.event_publish_failed",
                extra={
                    "job_id": event.job_id,
                    "sheet_num": event.sheet_num,
                },
                exc_info=True,
            )

    async def publish_job_event(
        self,
        job_id: str,
        event_name: str,
        data: dict[str, Any] | None = None,
    ) -> None:
        """Publish a job-level event to the EventBus.

        Args:
            job_id: The job identifier.
            event_name: Event name (e.g., "job.started", "job.completed").
            data: Optional event data.
        """
        if self._event_bus is None:
            return

        event: ObserverEvent = {
            "job_id": job_id,
            "sheet_num": 0,
            "event": event_name,
            "data": data or {},
            "timestamp": time.time(),
        }
        try:
            await self._event_bus.publish(event)
        except Exception:  # noqa: BLE001 — structured logger reports adapter.job_event_publish_failed
            _logger.warning(
                "adapter.job_event_publish_failed",
                extra={"job_id": job_id, "event": event_name},
                exc_info=True,
            )

    async def _publish_fallback_events(self) -> None:
        """Drain and publish InstrumentFallback events from the baton core.

        Called after each event cycle in the main loop. The baton core
        collects InstrumentFallback events as side effects of event
        processing and dispatch. This method drains them and publishes
        to the EventBus for dashboard, learning hub, and notifications.
        """
        events = self._baton.drain_fallback_events()
        if not events:
            return

        if self._event_bus is None:
            return

        from marianne.daemon.baton.events import to_observer_event

        for fallback_ev in events:
            obs_event = to_observer_event(fallback_ev)
            try:
                await self._event_bus.publish(obs_event)
            except Exception:  # noqa: BLE001 — structured logger reports adapter.fallback_event_publish_failed
                _logger.warning(
                    "adapter.fallback_event_publish_failed",
                    extra={
                        "job_id": fallback_ev.job_id,
                        "sheet_num": fallback_ev.sheet_num,
                        "from_instrument": fallback_ev.from_instrument,
                        "to_instrument": fallback_ev.to_instrument,
                    },
                    exc_info=True,
                )

    async def _publish_skip_events(self) -> None:
        """Drain canonical skip transitions and publish observer events."""
        for event in self._baton.drain_skip_events():
            await self.publish_sheet_skipped(event)

    async def _publish_flow_events(self) -> None:
        """Publish loop and trigger transitions after their checkpoint write."""
        for event in self._baton.drain_flow_events():
            await self._publish_baton_observer_event(event)

    def _is_execution_active(self, job_id: str, sheet_num: int) -> bool:
        """Whether adapter task authority says this musician is still live."""
        task = self._active_tasks.get((job_id, sheet_num))
        return task is not None and not task.done()

    def active_musicians(self) -> list[dict[str, Any]]:
        """Every musician still in flight: job, sheet, instrument, model, elapsed.

        The rows a graceful drain is waiting on (GH #476). Task authority is
        what counts — a sheet relabelled WAITING on the baton side is still
        in flight while its task runs.
        """
        now = time.monotonic()
        rows: list[dict[str, Any]] = []
        for key, task in self._active_tasks.items():
            if task.done():
                continue
            job_id, sheet_num = key
            details = self._active_execution_details.get(key)
            started = self._active_started_at.get(key)
            rows.append({
                "job_id": job_id,
                "sheet_num": sheet_num,
                "instrument": details[0] if details else "",
                "model": details[1] if details else None,
                "elapsed_seconds": round(now - started, 1) if started else None,
            })
        rows.sort(key=lambda r: (r["job_id"], r["sheet_num"]))
        return rows

    def _build_dispatch_config(self) -> DispatchConfig:
        """Build dispatch limits from live task authority and score policy."""
        active: dict[tuple[str, int], tuple[str, str | None]] = {}
        for key, task in self._active_tasks.items():
            if task.done():
                continue
            details = self._active_execution_details.get(key)
            if details is None:
                job = self._baton._jobs.get(key[0])
                sheet = job.sheets.get(key[1]) if job is not None else None
                if sheet is None:
                    continue
                details = (sheet.instrument_name or "", sheet.model)
            active[key] = details
        return self._baton.build_dispatch_config(
            max_concurrent_sheets=self._max_concurrent_sheets,
            active_executions=active,
        )

    # =========================================================================
    # Hot reload (#408) — live-resize surface used by reload_configuration
    # =========================================================================

    @property
    def max_concurrent_sheets(self) -> int:
        """Live global sheet-dispatch ceiling."""
        return self._max_concurrent_sheets

    def set_max_concurrent_sheets(self, limit: int) -> None:
        """Live-resize the global sheet-dispatch ceiling (#408, #231 pattern).

        The run loop rebuilds ``DispatchConfig`` from this attribute every
        cycle, so an in-place update takes effect on the next dispatch pass —
        no object replacement, no baton restart. Lowering never cancels
        in-flight sheets: running executions drain, new dispatch waits until
        the global running count drops below the new limit. Raising enqueues a
        coalesced ``DispatchRetry`` so waiting sheets dispatch immediately
        instead of idling until an unrelated event.
        """
        self._max_concurrent_sheets = limit
        self._baton.enqueue_dispatch_retry()

    def sync_model_concurrency(self, caps: dict[str, int]) -> dict[str, list[str]]:
        """Replace the live per-model cap map from fresh profiles (#408).

        Delegates to ``BatonCore.sync_model_concurrency`` (atomic swap with
        removal) and wakes the dispatch loop so a raised cap releases
        waiting sheets without waiting for an unrelated event.
        """
        diff = self._baton.sync_model_concurrency(caps)
        if diff["added"] or diff["changed"] or diff["removed"]:
            self._baton.enqueue_dispatch_retry()
        return diff

    def model_concurrency_snapshot(self) -> dict[str, int]:
        """Live per-model cap map copy (for status exposure, #408)."""
        return self._baton.model_concurrency_snapshot()

    # =========================================================================
    # Main Loop
    # =========================================================================

    def _maybe_warn_inbox_depth(self, qsize: int, event_type: str) -> bool:
        """Emit a rate-limited WARNING when the inbox is too deep (#222).

        The inbox is unbounded by design, so a sustained-large depth signals a
        consumer stall, not normal load. Returns True iff a warning was emitted
        (so the condition is unit-testable without log capture).
        """
        if qsize < _INBOX_WARN_SIZE:
            return False
        now = time.monotonic()
        if now - self._inbox_warn_logged_at < _INBOX_WARN_INTERVAL:
            return False
        self._inbox_warn_logged_at = now
        _logger.warning(
            "adapter.inbox_high_water",
            queue_size=qsize,
            high_water=self._baton._inbox_high_water,
            event_type=event_type,
            threshold=_INBOX_WARN_SIZE,
        )
        return True

    # =========================================================================
    # Stale detection (#349/#350)
    # =========================================================================

    def _schedule_stale_detection(self, job_id: str, sheet_num: int) -> None:
        """Schedule stale checks for a freshly-dispatched sheet.

        Always schedules the timeout safety net at ``sheet_timeout + 60`` (which
        catches a task that dies without reporting). When idle detection is
        enabled for the job, additionally records the dispatch time (the floor
        of the idle window) and schedules the first idle check one
        ``check_interval_seconds`` out; the handler reschedules itself.
        """
        state = self._baton.get_sheet_state(job_id, sheet_num)
        event_generation = self._baton.get_job_generation(job_id)
        timeout = (
            getattr(state, "sheet_timeout_seconds", 1800.0) if state else 1800.0
        )
        self._timer_wheel.schedule(
            timeout + 60.0,
            StaleCheck(
                job_id=job_id,
                sheet_num=sheet_num,
                event_generation=event_generation,
                dispatch_epoch=state.dispatch_epoch if state is not None else None,
            ),
        )
        cfg = self._stale_configs.get(job_id)
        if cfg is not None and cfg.enabled:
            # Reset the idle window on every (re-)dispatch so a retry gets a
            # fresh grace period and an old StaleCheck can't kill a new attempt.
            self._stale_dispatch_time[(job_id, sheet_num)] = time.time()
            self._timer_wheel.schedule(
                cfg.check_interval_seconds,
                StaleCheck(
                    job_id=job_id,
                    sheet_num=sheet_num,
                    event_generation=event_generation,
                    dispatch_epoch=state.dispatch_epoch if state is not None else None,
                ),
            )

    # Paths the CONDUCTOR writes inside a workspace while a sheet runs. They
    # must not count as musician activity or the idle clock never advances
    # (GH #413): the observer recorder appends to its jsonl many times a
    # minute (including for its own writes), ``logs/marianne.log`` is a
    # symlink to the daemon log that ``Path.stat`` follows, and context
    # receipts are written by the adapter at dispatch.
    _CONDUCTOR_OWNED_WORKSPACE_PARTS: frozenset[str] = frozenset(
        {".marianne-observer.jsonl", ".marianne", "logs"}
    )

    @classmethod
    def _workspace_census(cls, workspace: Path) -> tuple[float, OSError | None]:
        """Newest mtime among the workspace's MUSICIAN-written files, and the
        error that cut the walk short (``None`` when it ran to the end).

        Returns 0.0 if the workspace is absent. Skips symlinks (``lstat``, so
        a link to the daemon log does not import the daemon's write cadence)
        and the conductor-owned subtrees in ``_CONDUCTOR_OWNED_WORKSPACE_PARTS``
        (GH #413). The workspace directory's OWN mtime is not a signal either:
        the conductor creating ``logs/`` or the observer jsonl in the root
        bumps it. The caller already floors the idle clock at dispatch time.

        GH #627: this runs on the baton's event loop while musicians build and
        delete trees under ``.marianne-scratch``. On Python 3.11 ``Path.rglob``
        raises ``FileNotFoundError`` when a directory it has listed is removed
        before it is entered (3.12 skips it), and ``is_dir`` raises for a root
        that cannot be resolved; either one used to leave the stale-check
        handler and end the loop. The walk itself is unchanged. An ``OSError`` now stops it and is
        returned with the newest mtime seen so far, which is then a lower
        bound: the caller must not read an interrupted census as "idle".
        """
        newest = 0.0
        owned = cls._CONDUCTOR_OWNED_WORKSPACE_PARTS
        try:
            if not workspace.is_dir():
                return 0.0, None
            for child in workspace.rglob("*"):
                try:
                    rel_parts = child.relative_to(workspace).parts
                except ValueError:
                    continue
                if rel_parts and rel_parts[0] in owned:
                    continue
                try:
                    stat = child.lstat()
                except OSError:
                    continue
                if _stat.S_ISLNK(stat.st_mode):
                    continue
                newest = max(newest, stat.st_mtime)
        except OSError as exc:
            return newest, exc
        return newest, None

    @classmethod
    def _newest_workspace_mtime(cls, workspace: Path) -> float:
        """The newest mtime :meth:`_workspace_census` saw (interrupted or not)."""
        return cls._workspace_census(workspace)[0]

    def _census_part(
        self, event: StaleCheck, watch_index: int | None, root: Path, failed_parts: list[str]
    ) -> float:
        """Read one root of the idle census; never raises (GH #627).

        ``watch_index`` is ``None`` for the workspace, else the root's place
        in the watch list. A failed part is named by a fixed label
        (``workspace``, ``watch_paths[N]``), never a rendered path, so
        reporting cannot raise on the value that failed; the label is built
        only when a part fails, so a clean census pays nothing for it.
        """
        try:
            newest, interrupted = self._workspace_census(root)
        except Exception:  # noqa: BLE001 — reported; an unreadable activity signal must not end the loop
            self._report_census_failure(event, self._census_label(watch_index), failed_parts)
            return 0.0
        if interrupted is not None:
            # Expected while a musician builds: a directory vanished mid-walk.
            part = self._census_label(watch_index)
            failed_parts.append(part)
            _logger.info(
                "adapter.stale_check.census_interrupted",
                extra={
                    "job_id": event.job_id,
                    "sheet_num": event.sheet_num,
                    "part": part,
                    "error": f"{type(interrupted).__name__}: {interrupted}",
                },
            )
        return newest

    @staticmethod
    def _census_label(watch_index: int | None) -> str:
        return "workspace" if watch_index is None else f"watch_paths[{watch_index}]"

    @staticmethod
    def _report_census_failure(event: StaleCheck, part: str, failed_parts: list[str]) -> None:
        """Record and log a part of the idle census that raised unexpectedly.

        Call from an ``except`` block: the traceback is the active exception.
        """
        failed_parts.append(part)
        _logger.error(
            "adapter.stale_check.census_failed",
            extra={"job_id": event.job_id, "sheet_num": event.sheet_num, "part": part},
            exc_info=True,
        )

    @staticmethod
    def _stale_watch_dirs(cfg: StaleDetectionConfig, sheet: Sheet) -> list[Path]:
        """Resolve ``stale_detection.watch_paths`` for one sheet (GH #516).

        Each entry may use ``~`` and the ``{{ workspace }}`` /
        ``{{ project_root }}`` templates. Entries that do not resolve to an
        existing directory are skipped silently: the walk is an activity
        signal, never a gate.
        """
        if not cfg.watch_paths:
            return []
        # ``project_root`` is a score variable of any YAML type. ``str`` of it
        # can raise (an integer past Python's int-to-str digit limit does);
        # then only the entries that use the template are unusable (GH #627).
        project_root: str | None
        try:
            project_root = str(sheet.variables.get("project_root", "")) if sheet.variables else ""
        except Exception:  # noqa: BLE001 — a variable that cannot be rendered names no directory
            project_root = None
        resolved: list[Path] = []
        for raw in cfg.watch_paths:
            text = raw.replace("{{ workspace }}", str(sheet.workspace)).replace(
                "{{workspace}}", str(sheet.workspace)
            )
            if project_root is not None:
                text = text.replace("{{ project_root }}", project_root).replace(
                    "{{project_root}}", project_root
                )
            if "{{" in text:
                continue
            # Score-authored text, evaluated on the baton loop (GH #627):
            # ``expanduser`` raises for an unknown user and ``is_dir`` for a
            # path that cannot be resolved. Either way the entry names no
            # usable directory, like one that does not exist.
            try:
                path = Path(text).expanduser()
                usable = path.is_dir()
            except (OSError, RuntimeError, ValueError):
                continue
            if usable:
                resolved.append(path)
        return resolved

    @staticmethod
    def _process_is_alive(pid: int) -> bool:
        """Whether ``pid`` is a live (non-zombie) process (#344).

        Reads ``/proc/<pid>/stat`` (a virtual-FS read — microseconds, never
        blocks the event loop on disk). Returns:

        * ``False`` only when the process is provably gone or a zombie
          (``Z``/``X``) — safe to kill.
        * ``True`` for any live state, AND fails OPEN: any read/parse error
          (process not found is the one definitive ``False``; permission
          errors, non-Linux platforms, malformed stat) returns ``True`` so a
          probe gap can never cause a false-kill of a working agent.

        PID reuse, if it ever occurred within a check interval, would make a
        gone process look alive → extra deferral (the safe direction), never a
        false-kill, so no start-time guard is needed for correctness.
        """
        try:
            with open(f"/proc/{pid}/stat", "rb") as fh:
                raw = fh.read()
        except FileNotFoundError:
            return False  # process is gone
        except OSError:
            return True  # cannot probe (permissions/platform) → fail open
        try:
            # comm (field 2) is parenthesised and may contain spaces/parens;
            # the state char is the first token after the final ')'.
            close = raw.rfind(b")")
            state = raw[close + 2 : close + 3].decode("ascii", "replace")
        except (ValueError, IndexError):
            return True  # malformed → fail open
        return state not in ("Z", "X", "x")

    async def _handle_stale_check(self, event: StaleCheck) -> None:
        """Handle a StaleCheck event.

        Branch A — task dead/absent: if still DISPATCHED, inject a synthetic
        STALE result (the timeout-safety-net path), unchanged from before.

        Branch B — task alive, idle detection enabled: if the workspace has had
        no write for ``idle_timeout_seconds`` (measured from the later of last
        write and dispatch time), mark the sheet stale and cancel its task —
        ``_on_musician_done`` then injects exactly one STALE result. Otherwise
        reschedule the next check at ``check_interval_seconds``.

        Branch C — task alive, idle detection disabled: reschedule at the legacy
        60s interval (a pure no-op for stale detection).
        """
        if not self._baton._event_generation_is_current(
            event.job_id,
            event.event_generation,
            event_type=type(event).__name__,
        ):
            return
        live_state = self._baton.get_sheet_state(event.job_id, event.sheet_num)
        if (live_state is not None and event.dispatch_epoch is not None
                and live_state.dispatch_epoch != event.dispatch_epoch):
            return

        key = (event.job_id, event.sheet_num)
        task = self._active_tasks.get(key)

        if task is None or task.done():
            state = self._baton.get_sheet_state(event.job_id, event.sheet_num)
            if state is not None and state.status == BatonSheetStatus.DISPATCHED:
                _logger.warning(
                    "adapter.stale_check.task_dead",
                    extra={"job_id": event.job_id, "sheet_num": event.sheet_num},
                )
                self._baton.inbox.put_nowait(
                    SheetAttemptResult(
                        job_id=event.job_id,
                        sheet_num=event.sheet_num,
                        instrument_name=state.instrument_name or "",
                        attempt=state.normal_attempts + 1,
                        event_generation=event.event_generation,
                        dispatch_epoch=event.dispatch_epoch,
                        execution_success=False,
                        error_classification="STALE",
                        error_message=(
                            f"Sheet {event.sheet_num}: musician task dead "
                            f"with no result reported"
                        ),
                    )
                )
            await self._baton.handle_event(event)
            return

        # Interactive sheets: the tmux driver owns idle handling (busy/idle
        # screen detection + nudge budget + the sheet timeout). Skip the
        # workspace-mtime idle kill entirely — an interactive agent
        # legitimately thinks/talks without writing files, and two
        # independent kill-deciders racing on the same musician task would
        # produce non-deterministic cancellations. The dead-task branch
        # above still applies (a dead musician task is reaped normally).
        if event.sheet_num in self._interactive_sheets.get(event.job_id, set()):
            self._timer_wheel.schedule(
                60.0,
                StaleCheck(
                    job_id=event.job_id,
                    sheet_num=event.sheet_num,
                    event_generation=event.event_generation,
                    dispatch_epoch=event.dispatch_epoch,
                ),
            )
            await self._baton.handle_event(event)
            return

        cfg = self._stale_configs.get(event.job_id)
        if cfg is not None and cfg.enabled:
            sheet = self._job_sheets.get(event.job_id, {}).get(event.sheet_num)
            last_active = self._stale_dispatch_time.get(key, time.time())
            # GH #627: nothing the census reads may end the loop. Each part is
            # read on its own, in the order it always was (the workspace, then
            # the watch paths, then each watched root); a part that is
            # interrupted or raises is recorded, and what the other parts show
            # still counts.
            failed_parts: list[str] = []
            if sheet is not None:
                last_active = max(
                    last_active,
                    self._census_part(event, None, sheet.workspace, failed_parts),
                )
                # GH #516: writes outside the workspace (a project worktree,
                # a scratch clone) are activity when the score names the root.
                watched_roots: list[Path] = []
                try:
                    # list(): the resolver's result is consumed inside this
                    # guard, so one that fails while being iterated is caught
                    # here too.
                    watched_roots = list(self._stale_watch_dirs(cfg, sheet))
                except Exception:  # noqa: BLE001 — reported; an unreadable activity signal must not end the loop
                    self._report_census_failure(event, "watch_paths", failed_parts)
                for index, watched in enumerate(watched_roots):
                    last_active = max(
                        last_active,
                        self._census_part(event, index, watched, failed_parts),
                    )
            idle_seconds = time.time() - last_active
            if idle_seconds >= cfg.idle_timeout_seconds and failed_parts:
                # Past the idle timeout by everything that could be read, and a
                # part could not be read to the end: idleness is unknown. No
                # strike and no kill are decided on it (the strike count stays
                # as it was), the cadence continues, and the sheet timeout
                # remains the wall. Activity seen in the readable parts, or a
                # dispatch still inside the timeout, takes the normal path
                # below and resets the strikes as usual.
                self._timer_wheel.schedule(
                    cfg.check_interval_seconds,
                    StaleCheck(
                        job_id=event.job_id,
                        sheet_num=event.sheet_num,
                        event_generation=event.event_generation,
                        dispatch_epoch=event.dispatch_epoch,
                    ),
                )
                await self._baton.handle_event(event)
                return
            if idle_seconds >= cfg.idle_timeout_seconds:
                # #344: idle (no file writes) does NOT prove stuck. Probe the
                # subprocess; while it is alive, defer the kill — a silent
                # finalize or a network/model-API wait looks idle but is
                # working. Kill an ALIVE-but-idle sheet only after
                # ``max_idle_checks_before_kill`` consecutive strikes (bounded
                # backstop; the subprocess timeout is the ultimate wall). A
                # dead/zombie/gone subprocess is killed immediately. The probe
                # fails OPEN (no PID / unreadable → treat as alive → defer) so
                # a probe gap can never cause a false-kill.
                pid_entry = self._active_pids.get(key)
                alive = self._process_is_alive(pid_entry[0]) if pid_entry else True
                if alive:
                    strikes = self._stale_idle_strikes.get(key, 0) + 1
                    self._stale_idle_strikes[key] = strikes
                    if strikes < cfg.max_idle_checks_before_kill:
                        _logger.warning(
                            "adapter.stale_check.alive_idle_deferred",
                            extra={
                                "job_id": event.job_id,
                                "sheet_num": event.sheet_num,
                                "idle_seconds": round(idle_seconds, 1),
                                "idle_timeout_seconds": cfg.idle_timeout_seconds,
                                "strike": strikes,
                                "max_idle_checks_before_kill": (
                                    cfg.max_idle_checks_before_kill
                                ),
                            },
                        )
                        self._timer_wheel.schedule(
                            cfg.check_interval_seconds,
                            StaleCheck(
                                job_id=event.job_id,
                                sheet_num=event.sheet_num,
                                event_generation=event.event_generation,
                                dispatch_epoch=event.dispatch_epoch,
                            ),
                        )
                        await self._baton.handle_event(event)
                        return
                    _logger.error(
                        "adapter.stale_check.alive_idle_backstop_kill",
                        extra={
                            "job_id": event.job_id,
                            "sheet_num": event.sheet_num,
                            "idle_seconds": round(idle_seconds, 1),
                            "strikes": strikes,
                        },
                    )
                else:
                    _logger.warning(
                        "adapter.stale_check.dead_subprocess_kill",
                        extra={
                            "job_id": event.job_id,
                            "sheet_num": event.sheet_num,
                            "idle_seconds": round(idle_seconds, 1),
                        },
                    )
                # Dead/zombie, OR alive past the backstop → kill. Mark BEFORE
                # cancel so _on_musician_done classifies the synthetic failure
                # as STALE. Do NOT inject here — the done-callback injects
                # exactly one result (no double-fire).
                self._stale_idle_strikes.pop(key, None)
                self._stale_markers.add(key)
                task.cancel()
                await self._baton.handle_event(event)
                return
            # Active again (workspace write within the timeout) → reset strikes.
            self._stale_idle_strikes.pop(key, None)
            self._timer_wheel.schedule(
                cfg.check_interval_seconds,
                StaleCheck(
                    job_id=event.job_id,
                    sheet_num=event.sheet_num,
                    event_generation=event.event_generation,
                    dispatch_epoch=event.dispatch_epoch,
                ),
            )
            await self._baton.handle_event(event)
            return

        # Idle detection disabled — legacy 60s reschedule.
        self._timer_wheel.schedule(
            60.0,
            StaleCheck(
                job_id=event.job_id,
                sheet_num=event.sheet_num,
                event_generation=event.event_generation,
                dispatch_epoch=event.dispatch_epoch,
            ),
        )
        await self._baton.handle_event(event)

    # === FERMATA resolution polling (#361) =================================

    _FERMATA_POLL_INTERVAL_SECONDS = 5.0
    _FERMATA_DECISIONS = frozenset({"retry", "skip", "accept", "fail"})

    def _fermata_marker_dir(self, job_id: str, sheet_num: int) -> Path | None:
        """Job-id-scoped marker directory for a FERMATA sheet, or None.

        Job-id scoping (the per-invocation id) is the unanimous-lab mitigation
        for the top hazard: a stale ``sheet-N.<decision>`` marker from a PREVIOUS
        run silently auto-resolving a NEW run's FERMATA (#361).
        """
        sheet = self._job_sheets.get(job_id, {}).get(sheet_num)
        if sheet is None or sheet.workspace is None:
            return None
        return Path(sheet.workspace) / "markers" / "fermata" / job_id

    async def _reconcile_fermata_polling(self) -> None:
        """Match FERMATA marker-polling to current FERMATA status (#361).

        Run after every event. A sheet newly in FERMATA gets ``EscalationNeeded``
        published (dashboard/notification observability) + a first ``FermataCheck``
        scheduled; a sheet that has left FERMATA is dropped. This uniformly covers
        fresh exhaustion entry AND restart-recovered FERMATA sheets — no separate
        recovery path needed.
        """
        current: set[tuple[str, int]] = set()
        for job_id, job in self._baton._jobs.items():
            for sheet_num, sheet in job.sheets.items():
                if sheet.status != BatonSheetStatus.FERMATA:
                    continue
                key = (job_id, sheet_num)
                current.add(key)
                if key in self._fermata_polling:
                    continue
                self._fermata_polling.add(key)
                registration_token = job.registration_token
                marker_dir = self._fermata_marker_dir(job_id, sheet_num)
                await self.publish_job_event(
                    job_id,
                    "baton.sheet.escalation_needed",
                    {
                        "sheet_num": sheet_num,
                        "reason": sheet.fermata_reason or "composer decision required",
                        "options": sorted(self._FERMATA_DECISIONS),
                        "marker_dir": str(marker_dir) if marker_dir else "",
                        "event_generation": job.event_generation,
                    },
                )
                if not self._baton.is_job_registration_current(
                    job_id, registration_token
                ):
                    self._fermata_polling.discard(key)
                    continue
                self._timer_wheel.schedule(
                    self._FERMATA_POLL_INTERVAL_SECONDS,
                    FermataCheck(
                        job_id=job_id,
                        sheet_num=sheet_num,
                        event_generation=job.event_generation,
                    ),
                )
                _logger.info(
                    "adapter.fermata.polling_started",
                    extra={"job_id": job_id, "sheet_num": sheet_num},
                )
        for key in self._fermata_polling - current:
            self._fermata_polling.discard(key)

    @staticmethod
    def _scan_fermata_markers(marker_dir: Path, sheet_num: int) -> list[Path]:
        """Valid decision-marker files for a sheet (sync — run in executor)."""
        try:
            entries = list(marker_dir.iterdir())
        except OSError:
            return []
        return [
            p
            for p in entries
            if p.is_file()
            and p.stem == f"sheet-{sheet_num}"
            and p.suffix.lstrip(".") in BatonAdapter._FERMATA_DECISIONS
        ]

    @staticmethod
    def _prepare_fermata_marker_consumption(marker: Path) -> Path:
        """Calculate the consumed-marker destination without mutating disk."""
        return marker.parent / "consumed" / marker.name

    def resolve_fermata(
        self, job_id: str, sheet_num: int, decision: str
    ) -> tuple[bool, str]:
        """Resolve a FERMATA sheet on the composer's behalf (#361).

        Backs ``mzt resolve`` via the ``job.resolve_escalation`` IPC method.
        Writes the SAME decision marker a composer would create by hand,
        then enqueues an immediate ``FermataCheck`` so the existing poll
        handler consumes it — one consumption path, restart-safe (the
        marker survives a crash between write and consumption), and the
        ``consumed/`` audit trail is preserved.

        Returns:
            ``(ok, message)`` — ``ok`` False with a diagnostic message when
            the decision is invalid or the sheet is not in FERMATA.
        """
        if decision not in self._FERMATA_DECISIONS:
            valid = ", ".join(sorted(self._FERMATA_DECISIONS))
            return False, f"Invalid decision '{decision}' — expected one of: {valid}"

        state = self._baton.get_sheet_state(job_id, sheet_num)
        if state is None:
            return False, f"Unknown sheet {sheet_num} for job '{job_id}'"
        if state.status != BatonSheetStatus.FERMATA:
            return False, (
                f"Sheet {sheet_num} is {state.status.value}, not FERMATA — "
                "only FERMATA sheets await a resolution"
            )

        marker_dir = self._fermata_marker_dir(job_id, sheet_num)
        if marker_dir is None:
            return False, f"No workspace known for job '{job_id}' sheet {sheet_num}"
        try:
            marker_dir.mkdir(parents=True, exist_ok=True)
            (marker_dir / f"sheet-{sheet_num}.{decision}").touch()
        except OSError as exc:
            return False, f"Failed to write resolution marker: {exc}"

        self._baton.inbox.put_nowait(
            FermataCheck(
                job_id=job_id,
                sheet_num=sheet_num,
                event_generation=self._baton.get_job_generation(job_id),
            )
        )
        _logger.info(
            "adapter.fermata.resolved_via_ipc",
            extra={
                "job_id": job_id,
                "sheet_num": sheet_num,
                "decision": decision,
            },
        )
        return True, f"Resolution '{decision}' recorded for sheet {sheet_num}"

    async def _handle_fermata_check(self, event: FermataCheck) -> None:
        """Poll for a composer resolution marker on a FERMATA sheet (#361).

        A valid ``{marker_dir}/sheet-{N}.<decision>`` is consumed (atomic rename
        into ``consumed/``) and turned into the existing ``EscalationResolved``
        event for ``_handle_escalation_resolved``. Filesystem work runs off the
        event loop via ``run_in_executor``. Reschedules itself only while the
        sheet stays FERMATA; the reconcile loop re-arms a sheet that is still
        FERMATA after this returns without rescheduling.
        """
        if not self._baton._event_generation_is_current(
            event.job_id,
            event.event_generation,
            event_type=type(event).__name__,
        ):
            return

        registration_token = self._baton.get_job_registration_token(event.job_id)
        if registration_token is None:
            return
        key = (event.job_id, event.sheet_num)
        state = self._baton.get_sheet_state(event.job_id, event.sheet_num)
        if state is None or state.status != BatonSheetStatus.FERMATA:
            self._fermata_polling.discard(key)  # left FERMATA / gone → stop
            return

        marker_dir = self._fermata_marker_dir(event.job_id, event.sheet_num)
        markers: list[Path] = []
        if marker_dir is not None:
            markers = await asyncio.get_running_loop().run_in_executor(
                None, self._scan_fermata_markers, marker_dir, event.sheet_num
            )

        # The filesystem scan awaited an executor. A deregistration/reuse in
        # that window must neither reschedule the old poll nor consume its
        # marker for the replacement.
        if not self._baton.is_job_registration_current(
            event.job_id, registration_token
        ):
            self._fermata_polling.discard(key)
            return

        def _reschedule() -> None:
            self._timer_wheel.schedule(
                self._FERMATA_POLL_INTERVAL_SECONDS,
                FermataCheck(
                    job_id=event.job_id,
                    sheet_num=event.sheet_num,
                    event_generation=event.event_generation,
                ),
            )

        if len(markers) > 1:
            # Ambiguous — refuse to choose; keep polling until disambiguated.
            _logger.warning(
                "adapter.fermata.ambiguous_markers",
                extra={
                    "job_id": event.job_id,
                    "sheet_num": event.sheet_num,
                    "markers": sorted(m.name for m in markers),
                },
            )
            _reschedule()
            return
        if not markers:
            _reschedule()
            return

        marker = markers[0]
        decision = marker.suffix.lstrip(".")
        try:
            consumed_marker = await asyncio.get_running_loop().run_in_executor(
                None, self._prepare_fermata_marker_consumption, marker
            )
        except OSError:
            _reschedule()  # vanished/raced → retry next poll
            return
        # Destination planning yielded to the event loop. Revalidate before
        # the consequential directory creation, atomic rename, and resolution
        # enqueue. Keeping them in this no-await admission section prevents a
        # reused job ID from losing its live marker to an old worker.
        if not self._event_source_is_current(event, registration_token):
            self._fermata_polling.discard(key)
            return
        try:
            consumed_marker.parent.mkdir(parents=True, exist_ok=True)
            marker.rename(consumed_marker)
        except OSError:
            _reschedule()  # vanished/raced → retry next poll
            return
        # Hand the decision to the existing resolve handler. Stop polling this
        # sheet; the resolve transitions it out of FERMATA, and reconcile re-arms
        # only if (unexpectedly) it is still FERMATA next cycle.
        self._fermata_polling.discard(key)
        self._baton.inbox.put_nowait(
            EscalationResolved(
                job_id=event.job_id,
                sheet_num=event.sheet_num,
                decision=decision,
                event_generation=event.event_generation,
            )
        )
        _logger.info(
            "adapter.fermata.resolved_from_marker",
            extra={
                "job_id": event.job_id,
                "sheet_num": event.sheet_num,
                "decision": decision,
            },
        )

    async def _report_rate_limit_cross_job(self, event: RateLimitHit) -> None:
        """Mirror a rate limit to the daemon-level coordinator (#206).

        The baton's own InstrumentState already blocks dispatch for ALL
        jobs (instrument state is baton-wide) — this write-through keeps
        the daemon's ``RateLimitCoordinator`` truthful so its consumers
        (backpressure escalation, submit-time warnings, the scheduler)
        see the same limits. Fail-open: a broken mirror must never break
        the dispatch loop — a missed report only costs observability,
        never correctness.
        """
        if self._rate_limit_reporter is None:
            return
        try:
            await self._rate_limit_reporter(
                event.instrument,
                event.wait_seconds,
                event.job_id,
                event.sheet_num,
            )
        except Exception:  # noqa: BLE001 — structured logger reports adapter.rate_limit_report_failed
            _logger.warning(
                "adapter.rate_limit_report_failed",
                exc_info=True,
                extra={
                    "instrument": event.instrument,
                    "job_id": event.job_id,
                    "sheet_num": event.sheet_num,
                },
            )

    def _cancel_flow_reset_tasks(self) -> None:
        """Cancel musicians whose dispatch epoch a loop or goto has superseded."""
        for key, task in list(self._active_tasks.items()):
            job_id, sheet_num = key
            captured = self._active_dispatch_epochs.get(key)
            state = self._baton.get_sheet_state(job_id, sheet_num)
            if (captured is not None and state is not None
                    and state.dispatch_epoch != captured and not task.done()):
                task.cancel(msg=f"flow reset superseded sheet {sheet_num}")

    def _start_flow_fact_tasks(self) -> None:
        """Schedule pending file snapshots after the checkpoint write."""
        for job_id, job in self._baton._jobs.items():
            if job.flow is None:
                continue
            for span, run in job.flow.state.loops.items():
                if run.phase != "awaiting_facts" or run.facts_request_id is None:
                    continue
                key = (job_id, span, run.facts_request_id)
                if key in self._flow_fact_tasks:
                    continue
                task = asyncio.create_task(
                    self._fetch_flow_facts(job_id, span, run.facts_request_id),
                    name=f"flow-facts-{job_id}-{span}-{run.facts_request_id}",
                )
                self._flow_fact_tasks[key] = task

                def done(
                    finished: asyncio.Task[None],
                    key: tuple[str, str, int] = key,
                ) -> None:
                    self._flow_fact_tasks.pop(key, None)
                    if not finished.cancelled():
                        finished.exception()

                task.add_done_callback(done)

    async def _announce_flow_pauses(self) -> None:
        if self._flow_pause_callback is None:
            return
        for job_id, job in self._baton._jobs.items():
            if (job.flow is None or job.flow.state.pause_reason is None
                    or job_id in self._flow_pause_announced):
                continue
            try:
                await self._flow_pause_callback(job_id)
            except Exception:
                _logger.error("adapter.flow_pause_failed", extra={"job_id": job_id}, exc_info=True)
                continue
            self._flow_pause_announced.add(job_id)

    def _start_flow_action_tasks(self) -> None:
        """Launch checkpointed off-loop effects once per chain cursor."""
        for job_id, job in self._baton._jobs.items():
            if job.flow is None:
                continue
            for request in job.flow.drain_effects():
                key = (job_id, request.chain_id, request.cursor)
                task = asyncio.create_task(
                    self._execute_flow_action(job_id, request),
                    name=f"flow-action-{job_id}-{request.chain_id}-{request.cursor}",
                )
                self._flow_action_tasks[key] = task

                def done(
                    finished: asyncio.Task[None],
                    key: tuple[str, int, int] = key,
                ) -> None:
                    self._flow_action_tasks.pop(key, None)
                    if not finished.cancelled():
                        finished.exception()

                task.add_done_callback(done)

    async def _execute_flow_action(self, job_id: str, request: FlowActionRequest) -> None:
        job = self._baton._jobs.get(job_id)
        if job is None or job.flow is None:
            return
        action = request.action
        if action.run is not None:
            if job.workspace is None:
                self._baton.inbox.put_nowait(FlowRunFinished(
                    job_id, request.chain_id, request.cursor, None, False, None,
                    error="flow run has no workspace", event_generation=job.event_generation,
                ))
                return
            variables = dict(job.flow.plan.variables)
            variables.update(job.flow.indices_for(request.sheet_num))
            try:
                outcome = await execute_run_action(
                    action.run, workspace=job.workspace, job_id=job_id,
                    sheet_num=request.sheet_num, fired_epoch=request.fired_epoch,
                    chain_id=request.chain_id, cursor=request.cursor, attempt=request.attempt,
                    variables=variables,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — subprocess failure is delivered in FlowRunFinished
                self._baton.inbox.put_nowait(FlowRunFinished(
                    job_id, request.chain_id, request.cursor, None, False, None,
                    error=f"{type(exc).__name__}: {exc}",
                    event_generation=job.event_generation,
                ))
                return
            _logger.info(
                "flow_run.cleanup",
                job_id=job_id,
                supervisor_pid=outcome.supervisor_pid,
                reparented_orphans=outcome.reparented_orphans,
            )
            self._baton.inbox.put_nowait(FlowRunFinished(
                job_id, request.chain_id, request.cursor, outcome.exit_code,
                outcome.timed_out, outcome.log_path, error=outcome.error,
                supervisor_pid=outcome.supervisor_pid,
                reparented_orphans=outcome.reparented_orphans,
                event_generation=job.event_generation,
            ))
            return
        child_id: str | None
        message: str | None
        if self._baton.get_job_pause_reason(job_id) == "cost_limit_exceeded":
            accepted, child_id, message = False, None, "parent cost limit exceeded"
        elif action.concert is None or self._flow_concert_callback is None:
            accepted, child_id, message = False, None, "concert submission callback unavailable"
        else:
            try:
                accepted, child_id, message = await self._flow_concert_callback(
                    job_id, action.concert
                )
            except Exception as exc:  # noqa: BLE001 — callback failure is delivered in FlowConcertSubmitted
                accepted, child_id, message = False, None, f"{type(exc).__name__}: {exc}"
        if accepted:
            _logger.info(
                "flow.concert.submitted", job_id=job_id, sheet_num=request.sheet_num,
                chain_id=request.chain_id, child_job_id=child_id,
            )
        else:
            # A refused chain is the end of a self-chaining engagement; it
            # must be visible without reading the flow state by hand.
            _logger.warning(
                "flow.concert.refused", job_id=job_id, sheet_num=request.sheet_num,
                chain_id=request.chain_id, child_job_id=child_id, reason=message,
            )
        self._baton.inbox.put_nowait(FlowConcertSubmitted(
            job_id, request.chain_id, request.cursor, accepted, child_id, message,
            event_generation=job.event_generation,
        ))

    async def _fetch_flow_facts(self, job_id: str, span: str, request_id: int) -> None:
        job = self._baton._jobs.get(job_id)
        if job is None or job.flow is None:
            return
        run = job.flow.state.loops.get(span)
        config = job.flow.plan.loops.get(span)
        if run is None or config is None or config.until is None:
            return
        templates = parse_expression(config.until).references().files
        variables = dict(job.flow.plan.variables)
        variables.update(job.flow.indices_for(int(span.partition("-")[0])))
        error: str | None = None
        files = {}
        if job.workspace is None:
            error = "flow file condition has no workspace"
        else:
            try:
                files = await prefetch_file_facts(
                    job.workspace, templates, variables, run.iteration_started_at,
                )
            except TimeoutError:
                error = "flow file facts timed out"
            except OSError as exc:
                error = f"flow file facts failed: {exc}"
            except Exception as exc:  # noqa: BLE001 — prefetch failure is delivered in LoopFactsReady
                error = f"flow file facts failed: {type(exc).__name__}: {exc}"
        self._baton.inbox.put_nowait(LoopFactsReady(
            job_id=job_id,
            span=span,
            request_id=request_id,
            files=files,
            error=error,
            event_generation=job.event_generation,
        ))

    async def _handle_one_event(self, event: Any) -> bool:
        """Handle ONE inbox event: its handler, then its event-specific mirror.

        GH #624. This is the only part of a loop iteration the per-event guard
        covers. Returns ``True`` if the event was handled and ``False`` if it
        was skipped because its handler has failed the same way more than
        ``_HANDLER_FAILURE_SKIP_THRESHOLD`` times running: the event is then
        logged at warning with the running count and dropped, so a
        deterministic handler fault cannot spin the loop. Other event types
        are unaffected. Only a success of the FAILING event type clears its
        bound; a success of another type does not.
        """
        event_type = type(event).__name__
        # Strictly greater: the (threshold + 1)th event of the failing type is
        # still invoked. That one is the handler's chance to recover — with
        # `>=` the type would be silenced at the bound and could never earn
        # the reset, so "a success clears the bound" would be unreachable.
        if (
            self._consecutive_handler_failures > _HANDLER_FAILURE_SKIP_THRESHOLD
            and event_type == self._last_failed_event_type
        ):
            self._consecutive_handler_failures += 1
            _logger.warning(
                "adapter.event_handler_skipped",
                event_type=event_type,
                consecutive_failures=self._consecutive_handler_failures,
            )
            return False

        # StaleCheck has its own handler: dead-task → synthetic STALE;
        # alive-but-idle → cancel (idle detection, #349/#350); alive +
        # busy/disabled → reschedule.
        if isinstance(event, StaleCheck):
            await self._handle_stale_check(event)
        elif isinstance(event, FermataCheck):
            # #361: poll for a composer's resolution marker on a paused
            # (FERMATA) sheet — its own handler, not the baton's.
            await self._handle_fermata_check(event)
        else:
            if (
                isinstance(event, SheetAttemptResult)
                and self._baton._event_generation_is_current(
                    event.job_id,
                    event.event_generation,
                    event_type=type(event).__name__,
                )
            ):
                await self._route_a2a_requests(event)
            await self._baton.handle_event(event)
            await self._record_pass_on_event(event)

        # #206: mirror instrument rate limits to the daemon-level
        # coordinator AFTER the baton has applied its own state
        # (WAITING transitions, expiry timer). The baton remains the
        # sole dispatch authority; this is observability write-through.
        if isinstance(event, RateLimitHit):
            await self._report_rate_limit_cross_job(event)
        return True

    async def run(self) -> None:
        """Run the baton's event loop with dispatch integration.

        Processes events from the inbox, updates state, dispatches
        ready sheets, and publishes events to the EventBus.

        Runs until the baton receives a ShutdownRequested event.

        GH #624: an exception raised while ONE event is handled is logged at
        error with its traceback and the event type, and the loop goes on to
        the next event. If the loop still ends without a shutdown request —
        a fault in the per-event cycle is not covered by that guard —
        ``loop_fault`` says why, and nothing restarts it: a crashed loop stays
        crashed and visible until an operator restarts the conductor.
        """
        from marianne.daemon.baton.dispatch import dispatch_ready

        # A fresh run() starts healthy; a previous fault does not carry over.
        self._loop_fault = None
        self._consecutive_handler_failures = 0
        self._last_failed_event_type = None
        self._running = True
        _logger.info("adapter.started")

        # Start the timer wheel drain task — fires scheduled events
        # (rate limit expiry, retry delays) into the baton's inbox.
        # Wrapped in a restart loop so a crash doesn't silently kill
        # all timer-based recovery (rate limit expiry, retry backoff).
        async def _timer_with_restart() -> None:
            while not self._baton._shutting_down:
                try:
                    await self._timer_wheel.run()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _logger.error(
                        "adapter.timer_wheel_crashed",
                        exc_info=True,
                    )
                    await asyncio.sleep(1.0)  # Brief pause before restart

        timer_task = asyncio.create_task(
            _timer_with_restart(), name="baton-timer-wheel"
        )

        try:
            # Initial dispatch cycle — pick up PENDING sheets from resume/restart
            # without waiting for the first event. Without this, sheets mapped
            # from WAITING→PENDING on restart sit idle until an unrelated event
            # (e.g., a completion from another job) triggers dispatch.
            config = self._build_dispatch_config()
            initial_result = await dispatch_ready(
                self._baton, config, self._dispatch_callback
            )
            if initial_result.dispatched_sheets:
                _logger.info(
                    "adapter.initial_dispatch",
                    extra={
                        "count": len(initial_result.dispatched_sheets),
                        "sheets": [
                            f"{jid}:{sn}"
                            for jid, sn in initial_result.dispatched_sheets
                        ],
                    },
                )
                for d_job_id, _d_sheet_num in initial_result.dispatched_sheets:
                    if self._persist_callback:
                        self._persist_callback(d_job_id)
            for b_job_id, _b_sheet_num in initial_result.blocked_sheets:
                if self._persist_callback:
                    self._persist_callback(b_job_id)
            await self._publish_skip_events()
            self._start_flow_fact_tasks()
            self._start_flow_action_tasks()

            while not self._baton._shutting_down:
                event = await self._baton.inbox.get()

                qsize = self._baton.inbox.qsize()
                self._baton.observe_inbox_depth(qsize)
                _logger.debug(
                    "adapter.event_loop.received",
                    event_type=type(event).__name__,
                    queue_size=qsize,
                )
                self._maybe_warn_inbox_depth(qsize, type(event).__name__)

                # GH #624: the HANDLER of this one event is guarded; the
                # per-event cycle below it always runs (see _handle_one_event).
                # An exception here used to leave the whole loop: every job
                # was cancelled, nothing dispatched again, and the conductor
                # kept reporting Ready.
                try:
                    handled = await self._handle_one_event(event)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Logged EVERY time, whatever the count: visibility is
                    # never traded for quiet. The event is dropped, not
                    # replayed — its handler just failed on it, and replaying
                    # would risk applying its state change twice.
                    self._consecutive_handler_failures += 1
                    self._last_failed_event_type = type(event).__name__
                    _logger.error(
                        "adapter.event_handler_failed",
                        event_type=self._last_failed_event_type,
                        dropped=True,
                        consecutive_failures=self._consecutive_handler_failures,
                        exc_info=True,
                    )
                else:
                    if handled and type(event).__name__ == self._last_failed_event_type:
                        # Only a SUCCESS OF THE FAILING TYPE clears its own
                        # bound: it is evidence that this handler recovered.
                        # A success of some other event type says nothing about
                        # this one — if it cleared the bound, an inbox
                        # alternating the two would invoke the broken handler
                        # on every occurrence, forever. A skipped event is no
                        # success either, and leaves the count climbing.
                        self._consecutive_handler_failures = 0
                        self._last_failed_event_type = None

                # #361: start/stop FERMATA marker polling to match status —
                # arms newly-FERMATA sheets (fresh exhaustion OR restart-recovered)
                # and drops resolved/timed-out ones.
                await self._reconcile_fermata_polling()

                # Phase 2: persist to registry if state changed.
                # The baton writes directly to SheetState objects in
                # _live_states — no sync needed. Just persist.
                if self._baton._state_dirty and self._persist_callback:
                    self._persist_dirty_jobs()
                    self._baton._state_dirty = False
                self._cancel_flow_reset_tasks()
                await self._announce_flow_pauses()
                self._start_flow_fact_tasks()
                self._start_flow_action_tasks()
                await self._publish_flow_events()

                # Dispatch ready sheets after every event
                config = self._build_dispatch_config()
                dispatch_result = await dispatch_ready(
                    self._baton, config, self._dispatch_callback
                )

                # Sync dispatched sheets so status display shows in_progress
                if dispatch_result.dispatched_sheets:
                    _logger.info(
                        "adapter.dispatch_sync",
                        extra={
                            "count": len(dispatch_result.dispatched_sheets),
                            "sheets": [
                                f"{jid}:{sn}"
                                for jid, sn in dispatch_result.dispatched_sheets
                            ],
                        },
                    )
                for d_job_id, d_sheet_num in dispatch_result.dispatched_sheets:
                    # Persist dispatch state (sheet moved to DISPATCHED)
                    if self._persist_callback:
                        self._persist_callback(d_job_id)
                    # Schedule the timeout safety net and (when enabled) the
                    # idle-detection cadence for this freshly-dispatched sheet.
                    self._schedule_stale_detection(d_job_id, d_sheet_num)
                for b_job_id, _b_sheet_num in dispatch_result.blocked_sheets:
                    if self._persist_callback:
                        self._persist_callback(b_job_id)

                # Publish scheduler side-effect events to EventBus.
                await self._publish_skip_events()
                await self._publish_fallback_events()
                await self._publish_flow_events()

                # Check for job completions after dispatch
                self._check_completions()

        except asyncio.CancelledError:
            _logger.info("adapter.cancelled")
            raise
        except Exception as exc:
            # GH #624: the loop ended WITHOUT a shutdown request. Nothing here
            # restarts it — a restart would re-run the initial dispatch and
            # re-arm flow tasks (new lifecycle surface), and would mask a
            # deterministic fault by retrying it forever. The loop stays
            # down, says why, and the manager and health check read
            # ``loop_fault`` so the conductor stops reporting Ready.
            self._loop_fault = (
                f"the baton event loop stopped without a shutdown request "
                f"({type(exc).__name__}: {exc})"
            )
            _logger.error(
                "adapter.loop_ended_unexpectedly",
                reason=self._loop_fault,
                consecutive_handler_failures=self._consecutive_handler_failures,
                exc_info=True,
            )
            raise
        finally:
            for task in self._flow_action_tasks.values():
                task.cancel()
            if self._flow_action_tasks:
                await asyncio.gather(*self._flow_action_tasks.values(), return_exceptions=True)
            self._flow_action_tasks.clear()
            for task in self._flow_fact_tasks.values():
                task.cancel()
            if self._flow_fact_tasks:
                await asyncio.gather(*self._flow_fact_tasks.values(), return_exceptions=True)
            self._flow_fact_tasks.clear()
            timer_task.cancel()
            await self._timer_wheel.shutdown()
            self._running = False
            # Every exit passes here, so liveness is settled from the one fact
            # that defines it — was a shutdown REQUESTED? — not from which
            # exception happened to be caught above. ``_shutting_down`` is the
            # baton's own flag, set by ShutdownRequested; anything else that
            # ends the loop is a fault, including a BaseException no
            # ``except Exception`` clause sees.
            if not self._baton._shutting_down and self._loop_fault is None:
                self._loop_fault = "the baton event loop stopped without a shutdown request"
                _logger.error(
                    "adapter.loop_ended_unexpectedly",
                    reason=self._loop_fault,
                    consecutive_handler_failures=self._consecutive_handler_failures,
                )
            # Release any wait_for_completion() waiters — the loop is gone, so
            # their completion events would otherwise never fire (#309).
            self._shutdown_event.set()
            _logger.info("adapter.stopped", loop_fault=self._loop_fault)

    async def shutdown(self) -> None:
        """Gracefully shut down the adapter.

        Cancels all active musician tasks and closes the backend pool.
        """
        # Release wait_for_completion() waiters first (#309) so a caller blocked
        # on an in-flight job unblocks as the engine tears down.
        self._shutdown_event.set()

        # Cancel all active tasks
        if self._active_tasks:
            affected = [
                {"job_id": k[0], "sheet_num": k[1]}
                for k in self._active_tasks
            ]
            _logger.warning(
                "adapter.shutdown.cancelling_tasks",
                extra={"tasks": affected, "count": len(affected)},
            )
        for key, task in self._active_tasks.items():
            task.cancel(msg=f"adapter shutdown (job={key[0]}, sheet={key[1]})")
        self._active_tasks.clear()
        self._active_execution_details.clear()
        self._active_started_at.clear()

        # Close backend pool
        if self._backend_pool is not None:
            try:
                await self._backend_pool.close_all()
            except Exception:  # noqa: BLE001 — structured logger reports adapter.pool_close_failed
                _logger.warning("adapter.pool_close_failed", exc_info=True)

        _logger.info("adapter.shutdown_complete")
