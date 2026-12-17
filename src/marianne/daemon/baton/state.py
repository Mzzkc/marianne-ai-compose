"""Baton state model — the conductor's execution memory.

These are the data structures the baton uses to track what's happening
during a performance: which sheets are in what state, which instruments
are healthy, how many attempts have been made, what the cost budget
looks like. This is the conductor's working memory — separate from
the persistent CheckpointState, which is the sheet's record of outcomes.

The baton state persists to SQLite (in ``~/.marianne/marianne-state.db``)
for restart recovery. All models support ``to_dict()``/``from_dict()``
serialization for this purpose.

Key types:

- ``BatonSheetStatus`` — extended status enum (pending → ready → dispatched
  → running → completed/failed/skipped, plus waiting and fermata)
- ``SheetExecutionState`` — per-sheet tracking (attempts, costs, status)
- ``InstrumentState`` — per-instrument tracking (rate limits, circuit breaker)
- ``BatonJobState`` — per-job tracking (sheets, cost, pause state)
- ``AttemptContext`` — what the conductor tells the musician for each attempt
- ``CircuitBreakerState`` — three-state circuit breaker (closed/open/half-open)

See: ``docs/plans/2026-03-26-baton-design.md`` — Persistent State section
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

# Cap for fallback history per sheet — mirrors MAX_ERROR_HISTORY in checkpoint.py
MAX_FALLBACK_HISTORY: int = 50

# =============================================================================
# Enums
# =============================================================================
# Phase 2: BatonSheetStatus is now an alias for SheetStatus.
# SheetStatus has all 11 states (Phase 1 expanded it from 5 to 11).
# The RUNNING member was renamed to IN_PROGRESS in SheetStatus.
# Since RUNNING was never assigned to any sheet (DISPATCHED is the
# de facto running state), the rename has no behavioral impact.
from marianne.core.checkpoint import TERMINAL_SHEET_STATUSES, SheetStatus
from marianne.core.config.instruments import InstrumentRouteBinding
from marianne.daemon.baton.events import SheetAttemptResult
from marianne.execution.base import (
    FIRST_OUTPUT_TIMEOUT_UNSET,
    RESPONSE_FORMAT_UNSET,
    FirstOutputTimeoutResolution,
    ResponseFormatResolution,
)

BatonSheetStatus = SheetStatus

# Terminal sheet statuses: ONE definition lives beside SheetStatus
# (core/checkpoint.py); this is the baton's name for it (GH #225).
_TERMINAL_BATON_STATUSES = TERMINAL_SHEET_STATUSES

# Statuses that satisfy downstream dependencies
_SATISFIED_BATON_STATUSES = frozenset({
    BatonSheetStatus.COMPLETED,
    BatonSheetStatus.SKIPPED,
})

# Statuses eligible for dispatch
_DISPATCHABLE_BATON_STATUSES = frozenset({
    BatonSheetStatus.PENDING,
    BatonSheetStatus.READY,
})


class AttemptMode(str, Enum):
    """The mode a sheet attempt runs in.

    - ``NORMAL`` — standard execution (first try or retry)
    - ``COMPLETION`` — partial validation passed, trying to complete
    - ``HEALING`` — self-healing after retry exhaustion
    """

    NORMAL = "normal"
    COMPLETION = "completion"
    HEALING = "healing"


class CircuitBreakerState(str, Enum):
    """Three-state circuit breaker for per-instrument health tracking.

    - ``CLOSED`` — healthy, accepting requests
    - ``OPEN`` — unhealthy, rejecting requests, waiting for recovery timer
    - ``HALF_OPEN`` — probing, allowing one request to test recovery
    """

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


# =============================================================================
# AttemptContext — what the conductor tells the musician
# =============================================================================


@dataclass
class AttemptContext:
    """Context provided by the conductor to the musician for a single attempt.

    Each dispatch carries this context so the musician knows:
    - Which attempt this is (1 = first try, 2+ = retry)
    - What mode to operate in (normal/completion/healing)
    - Any extra context for non-normal modes
    - Learned patterns from the learning store (instrument-scoped)
    - Previous attempt results (for failure history injection)
    """

    attempt_number: int
    """1-based attempt number. First try = 1, first retry = 2, etc."""

    mode: AttemptMode
    dispatch_epoch: int | None = None
    flow_vars: dict[str, int] = field(default_factory=dict)
    """The execution mode for this attempt."""

    completion_prompt_suffix: str | None = None
    """For completion mode: appended to the prompt to fix partial failures."""

    healing_context: dict[str, Any] | None = None
    """For healing mode: diagnostic context from self-healing analysis."""

    previous_results: list[SheetAttemptResult] | None = None
    """Previous attempt results for failure history injection into prompts."""

    learned_patterns: list[str] | None = None
    """Patterns from the learning store, scoped to this instrument."""

    total_sheets: int = 1
    """Total concrete sheet count in the job (for preamble and template vars)."""

    total_movements: int = 1
    """Total movement count in the job (for template vars)."""

    previous_outputs: dict[int, str] = field(default_factory=dict)
    """Stdout outputs from completed sheets. Keys are sheet numbers (1-indexed).
    Populated by the adapter from completed sheet attempt results."""

    previous_files: dict[str, str] = field(default_factory=dict)
    """File contents captured via capture_files patterns. Keys are file paths.
    Populated by the adapter from workspace files matching CrossSheetConfig patterns."""

    response_format: ResponseFormatResolution = RESPONSE_FORMAT_UNSET
    """Per-sheet structured-output resolution for this attempt (W-F1/W-F2).

    Tri-state: ``RESPONSE_FORMAT_UNSET`` (the sheet did not configure one —
    the backend applies its profile default at execute), ``None`` (explicit
    opt-out of a profile default), or a validated mapping forwarded to the
    OpenAI-compatible wire contract. Resolved ONCE at dispatch (adapter,
    validated by the shared wire-contract validator) and consumed
    request-locally by the musician via ``SheetRequestState`` — it never
    rides the shared pooled backend as mutable attribute state.
    """

    model: str | None = None
    max_tokens: int | None = None
    temperature: float | None = None
    http_timeout_seconds: float | None = None
    expected_route: InstrumentRouteBinding | None = None
    route_model_override: str | None = None
    route_provider_override: str | None = None
    first_output_timeout_seconds: FirstOutputTimeoutResolution = FIRST_OUTPUT_TIMEOUT_UNSET
    """CLI first-output bound: unset inherits the profile, None disables it,
    and a positive number overrides it request-locally for this attempt."""

    effort: str | None = None
    """Reasoning-effort level from this attempt's chain entry
    (instrument_config.effort, GH #535); None keeps the profile default.
    Checked against the profile at dispatch, consumed request-locally."""

    tools: tuple[str, ...] | None = None
    """Harness tool names from this attempt's chain entry
    (instrument_config.tools, GH #534); None keeps the harness default and
    () means no tools. Checked against the profile at dispatch, consumed
    request-locally."""


# =============================================================================
# SheetExecutionState — Phase 2 type alias
# =============================================================================
#
# SheetExecutionState was a dataclass that duplicated fields from SheetState
# (the checkpoint's Pydantic model). Phase 2 of the unified state model
# (docs/plans/2026-04-07-unified-state-spec.md) eliminates the duplication
# by aliasing SheetExecutionState to SheetState. All baton scheduling fields
# and methods (record_attempt, can_retry, advance_fallback, etc.) are now
# on SheetState directly.
#
# The alias preserves backward compatibility: all existing code that imports
# SheetExecutionState from this module continues to work. Construction via
# SheetExecutionState(sheet_num=1, instrument_name="x") creates a SheetState.
# BatonSheetStatus enum values are coerced to SheetStatus via string matching.
#
# The original dataclass is preserved below (commented out) for reference
# during the transition period. It will be removed once all tests are migrated.
# =============================================================================

from marianne.core.checkpoint import SheetState

SheetExecutionState = SheetState




# =============================================================================
# InstrumentState — per-instrument tracking
# =============================================================================


def route_label(instrument: str, model: str | None) -> str:
    """How a route is named to people and in keys: ``instrument:model``, or the instrument."""
    return f"{instrument}:{model}" if model else instrument


@dataclass
class InstrumentState:
    """Per-instrument state tracking for rate limits, circuit breakers, and concurrency.

    The baton tracks each instrument's health independently. Rate limits
    on claude-code don't affect gemini-cli. Circuit breaker thresholds
    are per-instrument. Concurrency limits come from the InstrumentProfile.
    """

    name: str
    """Instrument name (matches InstrumentProfile.name)."""

    max_concurrent: int
    """Maximum concurrent sheets on this instrument (from InstrumentProfile)."""

    running_count: int = 0
    """Number of currently running sheets on this instrument."""

    last_dispatch_at: float = 0.0
    """Monotonic time of the most recent dispatch on this instrument (#340).

    The dispatch stagger gate skips a same-instrument sheet when
    ``now - last_dispatch_at < stagger_delay_ms``, spreading a burst of
    simultaneously-ready same-instrument sheets to avoid a same-provider API
    burst. Default 0.0 means "never dispatched" (gate passes immediately)."""

    rate_limited: bool = False
    """Whether every model on this instrument is held by a rate limit.

    Set by a limit whose model is unknown. A limit that names its model is
    recorded in ``model_holds`` and holds that model alone (GH #640)."""

    rate_limit_expires_at: float | None = None
    """Monotonic time when the instrument-wide rate limit is expected to clear."""

    model_holds: dict[str, float] = field(default_factory=dict)
    """Rate limits that named their model: model name → monotonic expiry.

    One harness profile can front several providers, so a limit on one model
    says nothing about the others (GH #640)."""

    circuit_breaker: CircuitBreakerState = CircuitBreakerState.CLOSED
    """Current circuit breaker state."""

    consecutive_failures: int = 0
    """Consecutive failures across all jobs for this instrument."""

    circuit_breaker_threshold: int = 5
    """Number of consecutive failures to trip the circuit breaker."""

    circuit_breaker_recovery_at: float | None = None
    """Monotonic time for circuit breaker recovery check."""

    def route_limited(self, model: str | None) -> bool:
        """Whether a route on this instrument is held by a rate limit.

        ``model`` is the route's resolved model (the sheet's own, else its
        profile's default). An instrument-wide hold holds every route. A model
        hold holds its own model; a route whose model is unknown cannot be
        told apart from the held one, so any model hold holds it.
        """
        if self.rate_limited:
            return True
        if not self.model_holds:
            return False
        return model is None or model in self.model_holds

    def route_hold_expires_at(self, model: str | None) -> float | None:
        """Monotonic time the route's hold ends, or None when no hold states one.

        The later of the instrument-wide hold and the holds that apply to the
        route: its own model's, or every model's when its model is unknown.
        """
        expiries: list[float] = []
        if self.rate_limited and self.rate_limit_expires_at is not None:
            expiries.append(self.rate_limit_expires_at)
        if model is None:
            expiries.extend(self.model_holds.values())
        elif model in self.model_holds:
            expiries.append(self.model_holds[model])
        return max(expiries) if expiries else None

    @property
    def is_available(self) -> bool:
        """Whether this instrument can accept new sheets.

        Available when not rate-limited as a whole and circuit breaker is not
        open. Half-open allows one probe request through. A hold on one model
        does not make the instrument unavailable (GH #640).
        """
        if self.rate_limited:
            return False
        return self.circuit_breaker != CircuitBreakerState.OPEN

    @property
    def at_capacity(self) -> bool:
        """Whether all concurrent slots are in use."""
        return self.running_count >= self.max_concurrent

    def record_success(self) -> None:
        """Record a successful execution on this instrument.

        Resets consecutive failures. If circuit breaker is half-open,
        closes it (the probe succeeded).
        """
        self.consecutive_failures = 0
        if self.circuit_breaker == CircuitBreakerState.HALF_OPEN:
            self.circuit_breaker = CircuitBreakerState.CLOSED

    def record_failure(self) -> None:
        """Record a failed execution on this instrument.

        Increments consecutive failures. If threshold reached, opens
        the circuit breaker. If already half-open, reopens it.
        """
        self.consecutive_failures += 1

        if self.circuit_breaker == CircuitBreakerState.HALF_OPEN:
            # Probe failed — back to open
            self.circuit_breaker = CircuitBreakerState.OPEN
        elif self.consecutive_failures >= self.circuit_breaker_threshold:
            self.circuit_breaker = CircuitBreakerState.OPEN

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a dict for SQLite persistence."""
        return {
            "name": self.name,
            "max_concurrent": self.max_concurrent,
            "rate_limited": self.rate_limited,
            "rate_limit_expires_at": self.rate_limit_expires_at,
            "model_holds": dict(self.model_holds),
            "circuit_breaker": self.circuit_breaker.value,
            "consecutive_failures": self.consecutive_failures,
            "circuit_breaker_threshold": self.circuit_breaker_threshold,
            "circuit_breaker_recovery_at": self.circuit_breaker_recovery_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InstrumentState:
        """Restore from a serialized dict."""
        state = cls(
            name=data["name"],
            max_concurrent=data.get("max_concurrent", 4),
        )
        state.rate_limited = data.get("rate_limited", False)
        state.rate_limit_expires_at = data.get("rate_limit_expires_at")
        state.model_holds = {
            str(model): float(expiry)
            for model, expiry in (data.get("model_holds") or {}).items()
        }
        state.circuit_breaker = CircuitBreakerState(
            data.get("circuit_breaker", "closed")
        )
        state.consecutive_failures = data.get("consecutive_failures", 0)
        state.circuit_breaker_threshold = data.get("circuit_breaker_threshold", 5)
        state.circuit_breaker_recovery_at = data.get("circuit_breaker_recovery_at")
        return state


# =============================================================================
# BatonJobState — per-job tracking
# =============================================================================


@dataclass
class BatonJobState:
    """The baton's per-job tracking during a performance.

    Contains all sheet states for a job, plus job-level flags
    (paused, pacing, cost tracking).
    """

    job_id: str
    """The unique job identifier."""

    total_sheets: int
    """Total number of sheets in this job."""

    paused: bool = False
    """Whether dispatching is paused for this job."""

    pacing_active: bool = False
    """Whether inter-sheet pacing delay is currently active."""

    sheets: dict[int, SheetExecutionState] = field(default_factory=dict)
    """Map of sheet_num → SheetExecutionState."""

    def register_sheet(self, sheet: SheetExecutionState) -> None:
        """Register a sheet's execution state with this job."""
        self.sheets[sheet.sheet_num] = sheet

    def get_sheet(self, sheet_num: int) -> SheetExecutionState | None:
        """Get a sheet's execution state, or None if not registered."""
        return self.sheets.get(sheet_num)

    @property
    def total_cost_usd(self) -> float:
        """Total cost across all sheets in this job."""
        return sum(s.total_cost_usd for s in self.sheets.values())

    @property
    def completed_count(self) -> int:
        """Number of sheets in COMPLETED status."""
        return sum(
            1 for s in self.sheets.values()
            if s.status == BatonSheetStatus.COMPLETED
        )

    @property
    def terminal_count(self) -> int:
        """Number of sheets in a terminal status (completed, failed, skipped)."""
        return sum(1 for s in self.sheets.values() if s.status.is_terminal)

    @property
    def is_complete(self) -> bool:
        """Whether all registered sheets have reached a terminal status."""
        if not self.sheets:
            return False
        return all(s.status.is_terminal for s in self.sheets.values())

    @property
    def running_sheets(self) -> list[SheetExecutionState]:
        """Sheets currently in RUNNING status."""
        return [
            s for s in self.sheets.values()
            if s.status == BatonSheetStatus.IN_PROGRESS
        ]

    @property
    def has_any_failed(self) -> bool:
        """Whether any sheet has reached FAILED status."""
        return any(
            s.status == BatonSheetStatus.FAILED for s in self.sheets.values()
        )
