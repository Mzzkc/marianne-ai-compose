"""Checkpoint and state management models.

Defines the state that gets persisted between runs for resumable orchestration.
"""

from __future__ import annotations

import math
import os
from collections.abc import Callable
from datetime import datetime
from enum import Enum
from typing import Any, Literal, Required, cast

from pydantic import BaseModel, Field, model_validator
from typing_extensions import TypedDict

from marianne.core.config.classes import ClassSnapshot, InstrumentResolution
from marianne.core.config.instruments import InstrumentRouteBinding
from marianne.core.errors.codes import ErrorCategory, ExitReason
from marianne.core.flow_state import FlowState
from marianne.core.logging import get_logger
from marianne.core.prompt_receipt import PromptReceipt
from marianne.utils.time import utc_now

# Literal variant to avoid shadowing the IsolationMode enum in core.config.workspace.
IsolationModeLiteral = Literal["worktree", "none"]

# Module-level logger for checkpoint operations
_logger = get_logger("checkpoint")

# Constants for output capture
MAX_OUTPUT_CAPTURE_BYTES: int = 51200  # 50KB - last N bytes of stdout/stderr to capture

# Constants for error history (Task 10: Error History Model)
MAX_ERROR_HISTORY: int = 50  # Maximum number of error records to keep per sheet
MAX_INSTRUMENT_FALLBACK_HISTORY: int = 50  # Maximum fallback records per sheet
MAX_ATTEMPT_HISTORY: int = 50  # Maximum per-attempt records per sheet (GH #434)
MAX_CIRCUIT_BREAKER_HISTORY: int = 50  # Maximum CB transition records per job

# Type alias for error types
ErrorType = Literal["transient", "rate_limit", "permanent"]

# --- TypedDict definitions for structured state fields ---


class ValidationDetailDict(TypedDict, total=False):
    """Schema for individual validation result entries in SheetState.validation_details.

    Most keys are optional (total=False) to support partial dicts from
    legacy data and simplified test fixtures.  ``passed`` is required
    because a validation result without a pass/fail status is meaningless.
    """

    rule_type: str
    description: str | None
    path: str | None
    pattern: str | None
    field_path: str | None
    source_path: str | None
    source_field_path: str | None
    sha256: str | None
    key_field: str | None
    passed: Required[bool]
    actual_value: str | None
    expected_value: str | None
    error_message: str | None
    checked_at: str  # ISO format datetime
    check_duration_ms: float
    confidence: float
    confidence_factors: dict[str, float]
    failure_reason: str | None
    failure_category: str | None
    suggested_fix: str | None
    error_type: str | None


class PromptMetricsDict(TypedDict, total=False):
    """Schema for prompt analysis metrics in SheetState.prompt_metrics.

    All keys are optional (total=False) to support partial metrics from
    legacy data or simplified test fixtures.
    """

    character_count: int
    estimated_tokens: int
    line_count: int
    word_count: int
    has_file_references: bool
    referenced_paths: list[str]


class ProgressSnapshotDict(TypedDict, total=False):
    """Schema for execution progress snapshots in SheetState.progress_snapshots.

    All keys are optional (total=False) because snapshots may contain varying
    subsets depending on when they were captured.
    """

    sheet_num: int
    bytes_received: int
    lines_received: int
    elapsed_seconds: float
    phase: str  # "starting", "executing", "completed"
    snapshot_at: str  # ISO format datetime


class ErrorContextDict(TypedDict, total=False):
    """Schema for error context in CheckpointErrorRecord.context.

    All keys optional since context varies by error type.
    Values may be None when the information is not available.
    """

    exit_code: int | None
    signal: int | None
    category: str | None


class AppliedPatternDict(TypedDict):
    """Schema for a single applied pattern in SheetState.applied_patterns.

    Replaces the parallel ``applied_pattern_ids`` / ``applied_pattern_descriptions``
    lists with a single structured list for safety and clarity.
    """

    id: str
    description: str


class OutcomeDataDict(TypedDict, total=False):
    """Schema for structured outcome data in SheetState.outcome_data.

    All keys optional since this is extensible for learning/pattern recognition.
    """

    escalation_record_id: str
    escalation_skipped: bool


class SynthesisResultDict(TypedDict, total=False):
    """Schema for synthesis result entries in CheckpointState.synthesis_results.

    All keys are optional (total=False) to support partial data from
    legacy state files and test fixtures.
    """

    batch_id: str
    sheets: list[int]
    strategy: Literal["merge", "summarize", "pass_through"]
    status: Literal["pending", "ready", "done", "failed"]
    created_at: str | None  # ISO format datetime, or None if not set
    completed_at: str | None
    sheet_outputs: dict[int, str]
    synthesized_content: str | None
    error_message: str | None
    metadata: dict[str, Any]
    conflict_detection: dict[str, Any] | None


class SheetStatus(str, Enum):
    """Status of a single sheet.

    The baton tracks 11 scheduling states. Status display and persistence
    use all 11. Consumers that only care about terminal/non-terminal can
    check ``is_terminal``.
    """

    PENDING = "pending"
    READY = "ready"              # Dependencies met, eligible for dispatch
    DISPATCHED = "dispatched"    # Sent to musician, not yet running
    IN_PROGRESS = "in_progress"  # Musician actively executing (alias: RUNNING)
    WAITING = "waiting"          # Blocked on rate-limited instrument
    RETRY_SCHEDULED = "retry_scheduled"  # Failed, awaiting retry timer
    FERMATA = "fermata"          # Paused for escalation decision
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        """Whether this status represents a final state."""
        return self in _TERMINAL_SHEET_STATUSES

    @property
    def is_active(self) -> bool:
        """Whether this status means the sheet is currently executing."""
        return self in (SheetStatus.DISPATCHED, SheetStatus.IN_PROGRESS)


_TERMINAL_SHEET_STATUSES = frozenset({
    SheetStatus.COMPLETED,
    SheetStatus.FAILED,
    SheetStatus.SKIPPED,
    SheetStatus.CANCELLED,
})


class OutcomeCategory(str, Enum):
    """Classification of sheet execution outcome (#7)."""

    SUCCESS_FIRST_TRY = "success_first_try"
    SUCCESS_RETRY = "success_retry"
    SUCCESS_COMPLETION = "success_completion"
    FAILED_EXHAUSTED = "failed_exhausted"
    FAILED_FATAL = "failed_fatal"
    SKIPPED_BY_ESCALATION = "skipped_by_escalation"


class JobStatus(str, Enum):
    """Status of an entire job run."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    PAUSED = "paused"
    PAUSED_AT_CHAIN = "paused_at_chain"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        """Whether the job has finished (completed, failed, or cancelled).

        Paused states are NOT terminal: the job can resume. Every consumer
        that needs the terminal job set reads ``TERMINAL_JOB_STATUSES`` so
        there is one source of truth (GH #225).
        """
        return self in TERMINAL_JOB_STATUSES


TERMINAL_JOB_STATUSES = frozenset({
    JobStatus.COMPLETED,
    JobStatus.FAILED,
    JobStatus.CANCELLED,
})
"""The job-level terminal set — the single definition (GH #225)."""

TERMINAL_SHEET_STATUSES = _TERMINAL_SHEET_STATUSES
"""Public alias for the sheet-level terminal set."""


class CheckpointErrorRecord(BaseModel):
    """Record of a single error occurrence during sheet execution.

    Stores structured error information for debugging and pattern analysis.
    Error history is trimmed to MAX_ERROR_HISTORY records per sheet to
    prevent unbounded state growth.
    """

    timestamp: datetime = Field(
        default_factory=utc_now,
        description="When the error occurred (UTC)",
    )
    error_type: ErrorType = Field(
        description="Error classification: transient, rate_limit, or permanent",
    )
    error_code: str = Field(
        description="Error code for categorization (e.g., E001, E002)",
    )
    error_message: str = Field(
        description="Human-readable error description",
    )
    attempt_number: int = Field(
        ge=1,
        description="Which attempt this error occurred on (1-based)",
    )
    context: dict[str, Any] = Field(
        default_factory=dict,
        description="Additional context — see ErrorContextDict for common keys "
        "(exit_code: int, signal: int, category: str). Accepts arbitrary values "
        "for extensibility.",
    )
    stdout_tail: str | None = Field(
        default=None,
        description="Last portion of stdout when error occurred",
    )
    stderr_tail: str | None = Field(
        default=None,
        description="Last portion of stderr when error occurred",
    )
    stack_trace: str | None = Field(
        default=None,
        description="Stack trace if exception was caught",
    )


# Backward compatibility alias (renamed from ErrorRecord to CheckpointErrorRecord)
ErrorRecord = CheckpointErrorRecord


class InstrumentIdentity(BaseModel):
    """The configured primary identity, including an explicit default model."""

    name: str = Field(description="Primary instrument name.")
    model: str | None = Field(description="Primary model; None uses the profile default.")


class AuthoredEntry(BaseModel):
    """One entry of a sheet's authored instrument chain, exactly as the score wrote it."""

    name: str = Field(description="Profile name of this chain entry.")
    model: str | None = Field(
        default=None, description="Model this entry names; None uses the profile default."
    )
    config: dict[str, Any] = Field(
        default_factory=dict, description="The entry's whole config (model, effort, tools, ...)."
    )


class FlowAttemptRecord(BaseModel):
    """Bounded evidence retained when a flow transition reopens a sheet."""

    epoch: int = Field(ge=0, description="Dispatch epoch before the reset.")
    cause: str = Field(description="Reason this sheet was reopened.")
    loop_indices: dict[str, int] = Field(default_factory=dict, description="Active loop indices.")
    status: SheetStatus = Field(description="Status before reset.")
    validation_passed: bool | None = Field(default=None, description="Last validation outcome.")
    passed_validations: list[str] = Field(default_factory=list, description="Passed checks.")
    failed_validations: list[str] = Field(default_factory=list, description="Failed checks.")
    stdout_tail: str | None = Field(default=None, description="Last 500 output characters.")
    stderr_tail: str | None = Field(default=None, description="Last 500 error characters.")
    total_cost_usd: float = Field(default=0.0, description="Accumulated sheet cost.")
    recorded_at: datetime = Field(default_factory=utc_now, description="Record timestamp.")


_ATTEMPT_ERROR_MESSAGE_MAX = 300


def _attempt_error_message(result: Any) -> str | None:
    """A failed attempt's redacted cause, trimmed; None for a success."""
    if getattr(result, "execution_success", False):
        return None
    message = getattr(result, "error_message", None)
    if not message:
        return None
    text = " ".join(str(message).split())
    if len(text) > _ATTEMPT_ERROR_MESSAGE_MAX:
        text = text[: _ATTEMPT_ERROR_MESSAGE_MAX - 1] + "…"
    return text


def execution_history_records(
    state: CheckpointState,
    sheet_num: int | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Every sheet's attempt records, newest first, for ``mzt history`` (GH #488).

    The checkpoint's per-sheet ``attempt_history`` is the conductor's one
    persisted, redacted record of each attempt; history is a view over it.
    """
    rows: list[dict[str, Any]] = []
    for num, sheet in state.sheets.items():
        if sheet_num is not None and num != sheet_num:
            continue
        for entry in sheet.attempt_history:
            rows.append({
                "sheet_num": num,
                "attempt_num": entry.get("attempt"),
                "instrument": entry.get("instrument"),
                "model": entry.get("model"),
                "success": entry.get("success"),
                "exit_code": entry.get("exit_code"),
                "exit_reason": entry.get("exit_reason"),
                "error_code": entry.get("error_code"),
                "error_message": entry.get("error_message"),
                "duration_seconds": entry.get("duration_seconds"),
                "executed_at": entry.get("timestamp"),
            })
    rows.sort(key=lambda row: str(row.get("executed_at") or ""), reverse=True)
    return rows[: max(limit, 0)]


class SheetState(BaseModel):
    """State for a single sheet."""

    sheet_num: int = Field(ge=1)
    status: SheetStatus = SheetStatus.PENDING
    started_at: datetime | None = None
    completed_at: datetime | None = None
    attempt_count: int = 0
    exit_code: int | None = None
    error_message: str | None = None
    error_category: ErrorCategory | None = None
    error_code: str | None = Field(
        default=None,
        description="Structured error code from ErrorClassifier (e.g., 'E001', 'E006'). "
        "More specific than error_category — distinguishes stale (E006) from timeout (E001).",
    )
    validation_passed: bool | None = None
    validation_details: list[ValidationDetailDict] | None = None

    # Sheet-first architecture identity (movement 1: sheet entity model)
    instrument_name: str | None = Field(
        default=None,
        description="Instrument used for this sheet, e.g. 'claude-code', 'gemini-cli'. "
        "Populated at execution time from the resolved Sheet entity.",
    )
    instrument_model: str | None = Field(
        default=None,
        description="Model used by the instrument, e.g. 'gemini-2.5-pro'. "
        "Populated at execution time from backend metadata.",
    )
    instrument_resolution: InstrumentResolution | None = Field(
        default=None, description="Class-to-profile resolution frozen for this sheet."
    )
    primary_identity: InstrumentIdentity | None = Field(
        default=None, description="Configured primary instrument and model for flow resets."
    )
    authored_chain: list[AuthoredEntry] | None = Field(
        default=None,
        description="The sheet's instrument chain in authored order (primary first), "
        "captured before anything moves. Every rewind restores the live route, model, "
        "config and fallback order from it, and every dispatch-time move promotes one of "
        "its entries. None (old checkpoints) restores the primary's identity only.",
    )
    distinct_model_group: int | None = Field(
        default=None,
        description="Index of the sheet.distinct_models group this sheet belongs to "
        "(#607): sheets of one group are never seated on one effective model. "
        "None (and old checkpoints) = no independence requirement.",
    )
    dispatch_epoch: int = Field(
        default=0, ge=0, description="Generation bumped whenever flow reopens this sheet."
    )
    flow_history: list[FlowAttemptRecord] = Field(
        default_factory=list, description="Last ten sheet states before flow resets."
    )
    movement: int | None = Field(
        default=None,
        description="Movement number this sheet belongs to (was: stage). "
        "Populated at execution time from the Sheet entity.",
    )
    voice: int | None = Field(
        default=None,
        description="Voice number within a harmonized movement (was: instance). "
        "None for solo movements. Populated from Sheet entity.",
    )

    # Exit signal differentiation (Task 3: Exit Signal Differentiation)
    exit_signal: int | None = Field(
        default=None,
        description="Signal number if process was killed (e.g., 9=SIGKILL, 15=SIGTERM)",
    )
    exit_reason: ExitReason | None = Field(
        default=None,
        description="Why execution ended: completed, timeout, killed, or error",
    )
    execution_duration_seconds: float | None = Field(
        default=None,
        description="How long the sheet execution took in seconds",
    )

    # Partial completion tracking
    completion_attempts: int = Field(
        default=0,
        description="Number of completion prompt attempts for partial recovery",
    )
    passed_validations: list[str] = Field(
        default_factory=list,
        description="Descriptions of validations that passed",
    )
    failed_validations: list[str] = Field(
        default_factory=list,
        description="Descriptions of validations that failed",
    )
    last_pass_percentage: float | None = Field(
        default=None,
        description="Last validation pass percentage",
    )
    execution_mode: Literal["normal", "completion", "retry"] | None = Field(
        default=None,
        description="Last execution mode: normal, completion, or retry",
    )

    # Learning metadata (Phase 1: Learning Foundation)
    outcome_data: OutcomeDataDict | None = Field(
        default=None,
        description="Structured outcome data for learning and pattern recognition",
    )
    confidence_score: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Aggregate confidence in outcome quality (0.0-1.0)",
    )
    learned_patterns: list[str] = Field(
        default_factory=list,
        description="Patterns recognized from this sheet execution",
    )
    similar_outcomes_count: int = Field(
        default=0,
        description="Deprecated: always 0. Retained for SQLite schema compatibility.",
    )
    success_without_retry: bool = Field(
        default=False,
        description="Whether sheet succeeded without needing any retry or completion mode",
    )
    outcome_category: OutcomeCategory | None = Field(
        default=None,
        description="Outcome classification using OutcomeCategory enum (Q015/#37).",
    )

    # Raw output capture for debugging (last N bytes to avoid memory issues)
    stdout_tail: str | None = Field(
        default=None,
        description="Last 10KB of stdout for debugging failed executions",
    )
    stderr_tail: str | None = Field(
        default=None,
        description="Last 10KB of stderr for debugging failed executions",
    )
    output_truncated: bool = Field(
        default=False,
        description="True if output was larger than capture limit and was truncated",
    )
    structured_output: dict[str, Any] | None = Field(
        default=None,
        description=(
            "The validated JSON object of the latest attempt of a sheet that set "
            "instrument_config.response_format, kept whole (not a tail) and "
            "credential-redacted, so a caller can read it from job.status or "
            "`mzt status --json` after the job completes. None when the sheet has "
            "no response_format or the attempt failed (GH #489)."
        ),
    )
    structured_output_omitted: bool = Field(
        default=False,
        description=(
            "True when the latest attempt produced a validated object but it was "
            "not kept: its compact JSON exceeded 64 KiB "
            "(STRUCTURED_OUTPUT_MAX_BYTES) or redaction broke it. Read the sheet's "
            "output stream or have the sheet write a file instead (GH #489)."
        ),
    )

    # Preflight metrics (Task 2: Prompt Metrics and Pre-flight Checks)
    prompt_metrics: PromptMetricsDict | None = Field(
        default=None,
        description="Prompt analysis metrics (character_count, estimated_tokens, etc.)",
    )
    prompt_receipt: PromptReceipt | None = Field(
        default=None,
        description=(
            "What the latest attempt that assembled a prompt delivered, by source: "
            "ordered prelude/cadenza/technique/memory/template sources with declared "
            "and resolved path, sha256, bytes, and the reason a declared source was "
            "dropped; plus total_bytes, an ESTIMATED token count and the prompt's "
            "sha256. Hashes and sizes only, never prompt text. None on checkpoints "
            "written before GH #546 and on attempts that failed before assembly. "
            "prompt_metrics keeps its older text-count shape; the receipt is separate."
        ),
    )
    preflight_warnings: list[str] = Field(
        default_factory=list,
        description="Warnings from preflight checks (large prompts, missing files, etc.)",
    )

    # Execution progress tracking (Task 4: Execution Progress Tracking)
    progress_snapshots: list[ProgressSnapshotDict] = Field(
        default_factory=list,
        description="Periodic progress records during execution (bytes, lines, phase)",
    )
    last_activity_at: datetime | None = Field(
        default=None,
        description="Last time activity was observed during execution",
    )

    # Error history tracking (Task 10: Error History Model)
    error_history: list[CheckpointErrorRecord] = Field(
        default_factory=list,
        description="History of errors encountered during sheet execution (max 10)",
    )

    # Per-attempt history (GH #434): which instrument played each attempt,
    # for how long, and how it ended. ``execution_duration_seconds`` and
    # ``instrument_name`` are overwritten per attempt, so a 1,800 s stall on
    # the first instrument followed by a 69 s success on the fallback read as
    # a 69 s success everywhere; this list is the record that survives.
    attempt_history: list[dict[str, Any]] = Field(
        default_factory=list,
        description="One record per attempt: {attempt, instrument, model, "
        "model_used, prompt_sha256, prompt_bytes, duration_seconds, success, "
        "exit_reason, error_classification, error_code, error_message, "
        "exit_code, timestamp}. Persisted (max 50) "
        "for status, diagnose and `mzt history`; error_message is the "
        "musician's redacted cause text.",
    )

    # Instrument fallback history (M5: per-sheet instrument fallbacks)
    instrument_fallback_history: list[dict[str, str]] = Field(
        default_factory=list,
        description="Records each instrument fallback event: "
        "{from: str, to: str, reason: str, timestamp: str}. "
        "Persisted for resume support and post-execution analysis.",
    )

    # Scheduling fields (Phase 3: baton scheduling state, persisted for
    # crash recovery and observability — users see rate_limited/retry_scheduled
    # instead of just "in_progress")
    fire_at: datetime | None = Field(
        default=None,
        description="When this sheet should next be dispatched. None = immediately "
        "eligible. Used for retry backoff, rate limit recovery, and cron-style "
        "scheduled execution. The baton dispatches when fire_at <= now.",
    )
    rate_limit_expires_at: datetime | None = Field(
        default=None,
        description="When the rate limit blocking this sheet is expected to clear. "
        "Shown in status display so operators know when execution will resume.",
    )
    healing_attempts: int = Field(
        default=0,
        description="Number of self-healing attempts for this sheet.",
    )

    # --- Baton scheduling fields (Phase 2: unified state model) ---
    # These fields were previously on SheetExecutionState (baton/state.py).
    # Moved here so the baton writes to SheetState directly — no sync layer.

    fermata_entered_at: float | None = Field(
        default=None,
        description="Wall-clock time the sheet entered FERMATA (composer-decision "
        "pause), or None. Set in the baton's exhaustion Path 3; checkpointed so "
        "FERMATA survives a conductor restart and status can show how long it has "
        "been waiting (#361).",
    )
    fermata_reason: str | None = Field(
        default=None,
        description="Human-readable reason the sheet entered FERMATA (e.g. retry "
        "exhaustion summary), surfaced by `mzt status`. None when not in FERMATA (#361).",
    )
    judgment_count: int = Field(
        default=0,
        description="Number of times the AI judgment client has RESOLVED a "
        "FERMATA on this sheet (#203). The durable loop-terminating cap "
        "counter: incremented only on an actual judge resolution (which "
        "itself persists state), so the cap survives restarts. Defers do "
        "not count.",
    )
    last_judgment: dict[str, Any] | None = Field(
        default=None,
        description="Most recent judgment-client outcome for this sheet "
        "(#203): {decision, confidence, rationale, resolved, timestamp}. "
        "Surfaced by `mzt status`; model-generated content is "
        "non-authoritative.",
    )

    normal_attempts: int = Field(
        default=0,
        description="Number of failed execution attempts (excludes rate-limited and "
        "successful attempts). This is the retry budget counter.",
    )
    max_retries: int = Field(
        default=3,
        description="Maximum normal retry attempts before exhaustion.",
    )
    max_completion: int = Field(
        default=5,
        description="Maximum completion mode attempts.",
    )
    total_cost_usd: float = Field(
        default=0.0,
        description="Cumulative cost across all attempts for this sheet.",
    )
    cost_uncertain: bool = Field(
        default=False,
        description="True when any attempt ran on an instrument with no "
        "per-token pricing, so total_cost_usd is a $0 placeholder rather than "
        "a real figure (#346). Sticky — once uncertain, stays uncertain.",
    )
    total_duration_seconds: float = Field(
        default=0.0,
        description="Cumulative execution duration across all attempts.",
    )
    next_retry_at: float | None = Field(
        default=None,
        exclude=True,
        description="Monotonic time when next retry is scheduled. "
        "Transient — not persisted (timers are lost on restart).",
    )
    dispatched_at: float | None = Field(
        default=None,
        exclude=True,
        description="Monotonic time when the sheet was last dispatched. "
        "Transient — used by StaleCheck for hung sheet detection.",
    )
    dispatch_blocked_reason: str | None = Field(
        default=None,
        description="Stable reason the ready sheet was most recently held by "
        "the dispatch scheduler instead of being started. Examples: "
        "model_concurrency, global_concurrency, rate_limited, circuit_breaker, "
        "model_independence, stagger. Cleared when the sheet dispatches or is reset.",
    )
    dispatch_blocked_at: datetime | None = Field(
        default=None,
        description="When dispatch_blocked_reason was first recorded for the "
        "current wait.",
    )
    dispatch_blocked_details: dict[str, Any] = Field(
        default_factory=dict,
        description="Structured scheduler details for dispatch_blocked_reason "
        "(for example model_key/model_count/model_limit).",
    )
    model: str | None = Field(
        default=None,
        description="Model used by this sheet's instrument. For per-model "
        "concurrency tracking.",
    )

    # Instrument fallback fields
    fallback_chain: list[str] = Field(
        default_factory=list,
        description="Resolved fallback instrument chain. Empty = no fallbacks.",
    )
    fallback_configs: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Per-fallback config overrides, index-aligned with "
        "fallback_chain (#342). Applied on advance_fallback (currently the "
        "'model' key). Empty (default) = no overrides; bare-profile fallbacks "
        "use an empty dict. Old checkpoints lacking it default to [].",
    )
    current_instrument_index: int = Field(
        default=0,
        description="Position in the instrument chain. 0 = primary instrument.",
    )
    balance_chain: bool = Field(
        default=False,
        description="The sheet's alias asked for `balance` (#473): at dispatch "
        "the conductor may start the sheet on the chain entry with the lowest "
        "live occupancy instead of the primary. Old checkpoints default to False.",
    )
    primary_config: dict[str, Any] | None = Field(
        default=None,
        description="Config of the chain entry at position 0, index-aligned with "
        "fallback_configs for the rest (#473). Populated from the sheet's merged "
        "instrument_config at registration; `balance` rotates it with the chain "
        "so the entry that runs is the entry whose config is read. None (old "
        "checkpoints, states built without it) means the sheet's own config.",
    )
    fallback_attempts: dict[str, int] = Field(
        default_factory=dict,
        description="Retry count per instrument in the chain.",
    )

    # Per-sheet timeout for stale detection
    sheet_timeout_seconds: float = Field(
        default=1800.0,
        description="Per-sheet execution timeout in seconds. Used by "
        "StaleCheck to detect hung sheets. Populated from Sheet entity "
        "at registration time.",
    )

    # Transient — not persisted (populated during execution, lost on restart)
    attempt_results: list[Any] = Field(
        default_factory=list,
        exclude=True,
        description="Full SheetAttemptResult for each attempt. Transient — "
        "enables the conductor's retry/completion/healing decisions.",
    )

    # Display status — derived from status + scheduling fields for human display.
    # Computed at serialization time, not stored. Allows status display to show
    # "retry in 45s" or "rate limited (clears in 12m)" without consumers
    # needing to interpret the raw enum + scheduling fields.
    display_status: str | None = Field(
        default=None,
        description="Human-readable status string derived from scheduling state. "
        "Computed by the status renderer, not authoritative.",
    )

    # Pattern feedback loop tracking (v9 evolution: Pattern Feedback Loop Closure)
    applied_patterns: list[AppliedPatternDict] = Field(
        default_factory=list,
        description="Patterns applied/injected for this sheet execution (structured list).",
    )

    @property
    def applied_pattern_ids(self) -> list[str]:
        """Backward-compatible accessor for pattern IDs."""
        return [p["id"] for p in self.applied_patterns]

    @applied_pattern_ids.setter
    def applied_pattern_ids(self, value: list[str]) -> None:
        """Backward-compatible setter: rebuilds applied_patterns from IDs.

        Preserves existing descriptions where indices match.
        """
        existing_descs = [p["description"] for p in self.applied_patterns]
        self.applied_patterns = [
            AppliedPatternDict(
                id=pid,
                description=existing_descs[i] if i < len(existing_descs) else "",
            )
            for i, pid in enumerate(value)
        ]

    @property
    def applied_pattern_descriptions(self) -> list[str]:
        """Backward-compatible accessor for pattern descriptions."""
        return [p["description"] for p in self.applied_patterns]

    @applied_pattern_descriptions.setter
    def applied_pattern_descriptions(self, value: list[str]) -> None:
        """Backward-compatible setter: rebuilds applied_patterns from descriptions.

        Preserves existing IDs where indices match.
        """
        existing_ids = [p["id"] for p in self.applied_patterns]
        self.applied_patterns = [
            AppliedPatternDict(
                id=existing_ids[i] if i < len(existing_ids) else "",
                description=desc,
            )
            for i, desc in enumerate(value)
        ]

    # Grounding integration (v11 evolution: Grounding→Pattern Integration)
    grounding_passed: bool | None = Field(
        default=None,
        description="Whether all grounding hooks passed (None if not enabled)",
    )
    grounding_confidence: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Average confidence across grounding hooks (0.0-1.0)",
    )
    grounding_guidance: str | None = Field(
        default=None,
        description="Recovery guidance from failed grounding hooks",
    )

    # Cost tracking (v4 evolution: Cost Circuit Breaker)
    input_tokens: int | None = Field(
        default=None,
        description="Input tokens consumed by this sheet execution",
    )
    output_tokens: int | None = Field(
        default=None,
        description="Output tokens produced by this sheet execution",
    )
    total_input_tokens: int = Field(
        default=0,
        description="Input tokens summed over every attempt of this sheet",
    )
    total_output_tokens: int = Field(
        default=0,
        description="Output tokens summed over every attempt of this sheet",
    )
    total_cache_read_tokens: int = Field(
        default=0,
        description=(
            "Input tokens the provider served from its prompt cache, summed "
            "over every attempt. Billed at the cache rate; the first number a "
            "token-efficiency measure moves. 0 when the profile has no "
            "cache_read_tokens_path."
        ),
    )
    total_cache_write_tokens: int = Field(
        default=0,
        description="Input tokens written into the provider's prompt cache, summed over attempts",
    )
    estimated_cost: float | None = Field(
        default=None,
        description="Estimated cost in USD for this sheet",
    )
    cost_confidence: float = Field(
        default=1.0,
        ge=0.0,
        le=1.0,
        description="Confidence in cost estimate (1.0=exact, 0.7=estimated from chars)",
    )

    # Developer feedback (GH#15: Developer Feedback Mode)
    agent_feedback: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Structured feedback from the agent about this sheet execution. "
            "Extracted from agent output via feedback_pattern regex. "
            "Typically includes keys like 'confidence', 'blockers', 'notes'."
        ),
    )

    # Additive fields follow existing fields to preserve schema-registry order.
    expected_route: InstrumentRouteBinding | None = Field(
        default=None, description="Durable reviewed route for this sheet's guarded HTTP requests",
    )
    model_echo_status: Literal["observed", "absent", "malformed", "empty"] | None = Field(
        default=None, description="HTTP model echo provenance; legacy absence is unverified",
    )
    model_observed: str | None = Field(
        default=None, description="Verbatim nonempty HTTP response model, never a fallback",
    )
    model_requested: str | None = Field(
        default=None, description="Exact model sent in this attempt's HTTP request",
    )

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_patterns(cls, data: Any) -> Any:
        """Convert legacy parallel lists to structured applied_patterns."""
        if isinstance(data, dict):
            ids = data.pop("applied_pattern_ids", None)
            descs = data.pop("applied_pattern_descriptions", None)
            if (ids or descs) and "applied_patterns" not in data:
                ids = ids or []
                descs = descs or []
                max_len = max(len(ids), len(descs))
                data["applied_patterns"] = [
                    {"id": ids[i] if i < len(ids) else "",
                     "description": descs[i] if i < len(descs) else ""}
                    for i in range(max_len)
                ]
        return data

    @model_validator(mode="after")
    def _enforce_status_invariants(self) -> SheetState:
        """Warn and auto-fill when status-dependent fields are missing.

        Invariants:
        - COMPLETED → completed_at must be set
        - IN_PROGRESS → started_at must be set
        - FAILED → error_message must be set
        """
        if self.status == SheetStatus.COMPLETED and self.completed_at is None:
            _logger.debug(
                "sheet_state.invariant_autofill",
                sheet_num=self.sheet_num,
                field="completed_at",
                status="COMPLETED",
            )
            self.completed_at = utc_now()

        if self.status == SheetStatus.IN_PROGRESS and self.started_at is None:
            _logger.debug(
                "sheet_state.invariant_autofill",
                sheet_num=self.sheet_num,
                field="started_at",
                status="IN_PROGRESS",
            )
            self.started_at = utc_now()

        if self.status == SheetStatus.FAILED and self.error_message is None:
            _logger.debug(
                "sheet_state.invariant_autofill",
                sheet_num=self.sheet_num,
                field="error_message",
                status="FAILED",
            )
            self.error_message = "Unknown failure (no error message recorded)"

        return self

    # --- Baton scheduling methods (Phase 2: unified state model) ---
    # These methods were previously on SheetExecutionState (baton/state.py).
    # Now on SheetState so the baton operates on one shared object.

    def record_attempt(self, result: Any) -> None:
        """Record an attempt result and update tracking state.

        Only non-successful, non-rate-limited attempts increment
        ``normal_attempts``. Successes and rate-limited attempts are
        recorded in ``attempt_results`` for history but don't consume
        retry budget.
        """
        self.attempt_results.append(result)
        self.total_cost_usd += result.cost_usd
        self.total_input_tokens += int(getattr(result, "input_tokens", 0) or 0)
        self.total_output_tokens += int(getattr(result, "output_tokens", 0) or 0)
        self.total_cache_read_tokens += int(getattr(result, "cache_read_tokens", 0) or 0)
        self.total_cache_write_tokens += int(getattr(result, "cache_write_tokens", 0) or 0)
        # #346: sticky — once any attempt lacked instrument pricing, the
        # accumulated cost is a $0-placeholder mix and stays cost-uncertain.
        if getattr(result, "cost_uncertain", False):
            self.cost_uncertain = True
        # GH #546: the receipt of what this attempt's prompt was made of. An
        # attempt that failed before assembly has none and must not erase the
        # last real one; ``attempt_history`` carries the per-attempt hash.
        receipt = getattr(result, "prompt_receipt", None)
        if isinstance(receipt, PromptReceipt):
            self.prompt_receipt = receipt
            self.prompt_metrics = {"estimated_tokens": receipt.estimated_tokens}
        # #202: fold in warn-only preflight notes (deduped) for status/diagnose.
        for warning in getattr(result, "preflight_warnings", None) or []:
            if warning not in self.preflight_warnings:
                self.preflight_warnings.append(warning)
        self.total_duration_seconds += result.duration_seconds
        self.execution_duration_seconds = result.duration_seconds
        import datetime as _dt

        # The attempt number is the sheet's persisted count, which dispatch
        # sets before the attempt runs. ``attempt_results`` is transient
        # (excluded from the checkpoint), so its length restarted at 1 after
        # every resume while the sheet kept counting (GH #492).
        self.attempt_history.append({
            "attempt": self.attempt_count or len(self.attempt_results),
            # The dispatch epoch the attempt ran in; a flow reopen starts a new one.
            "epoch": self.dispatch_epoch,
            "instrument": getattr(result, "instrument_name", None) or self.instrument_name,
            "model": self.instrument_model,
            # GH #546: the model that answered (the echo, when the backend gives
            # one) and the sha256 and size of the prompt this attempt sent.
            "model_used": getattr(result, "model_used", None),
            "prompt_sha256": receipt.prompt_sha256 if isinstance(receipt, PromptReceipt) else None,
            "prompt_bytes": receipt.total_bytes if isinstance(receipt, PromptReceipt) else None,
            "duration_seconds": round(float(result.duration_seconds), 3),
            "success": bool(getattr(result, "execution_success", False)),
            "exit_reason": getattr(result, "exit_reason", None),
            "error_classification": getattr(result, "error_classification", None),
            "error_code": getattr(result, "error_code", None),
            # The cause, not just the category: the musician redacts
            # credentials before setting this (GH #143 — a diagnose line
            # reading "TRANSIENT" alone sent an operator to the logs).
            "error_message": _attempt_error_message(result),
            "exit_code": getattr(result, "exit_code", None),
            "timestamp": _dt.datetime.now(tz=_dt.UTC).isoformat(),
        })
        if len(self.attempt_history) > MAX_ATTEMPT_HISTORY:
            self.attempt_history = self.attempt_history[-MAX_ATTEMPT_HISTORY:]
        # Each attempt replaces evidence, including unverified legacy/failure
        # results. An earlier successful echo must not survive a later attempt.
        self.model_echo_status = getattr(result, "model_echo_status", None)
        self.model_observed = getattr(result, "model_observed", None)
        self.model_requested = getattr(result, "model_requested", None)
        self.exit_code = getattr(result, "exit_code", None)
        self.error_message = getattr(result, "error_message", None)
        self.error_code = getattr(result, "error_code", None)
        self.stdout_tail = getattr(result, "stdout_tail", None) or None
        self.stderr_tail = getattr(result, "stderr_tail", None) or None
        structured = getattr(result, "structured_output", None)
        self.structured_output = structured if isinstance(structured, dict) else None
        self.structured_output_omitted = bool(
            getattr(result, "structured_output_omitted", False)
        )

        validation_details = getattr(result, "validation_details", None)
        validation_results: list[ValidationDetailDict] = []
        if isinstance(validation_details, dict):
            raw_results = validation_details.get("results")
            if isinstance(raw_results, list):
                validation_results = [
                    cast(ValidationDetailDict, item)
                    for item in raw_results
                    if isinstance(item, dict)
                ]
            elif validation_details.get("error"):
                validation_results = [
                    {
                        "rule_type": "validation_engine",
                        "description": "Validation engine error",
                        "path": None,
                        "pattern": None,
                        "passed": False,
                        "actual_value": None,
                        "expected_value": None,
                        "error_message": str(validation_details["error"]),
                        "checked_at": utc_now().isoformat(),
                        "check_duration_ms": 0.0,
                        "confidence": 0.0,
                        "confidence_factors": {},
                        "failure_reason": str(validation_details["error"]),
                        "failure_category": "error",
                        "suggested_fix": None,
                        "error_type": "internal_error",
                    }
                ]

            pass_percentage = validation_details.get("pass_percentage")
            if isinstance(pass_percentage, (int, float)):
                self.last_pass_percentage = float(pass_percentage)
            else:
                self.last_pass_percentage = getattr(
                    result, "validation_pass_rate", None
                )
        elif getattr(result, "validations_total", 0):
            self.last_pass_percentage = getattr(result, "validation_pass_rate", None)

        if validation_results:
            self.validation_details = validation_results
            self.validation_passed = all(
                detail.get("passed", False) for detail in validation_results
            )
            self.passed_validations = [
                str(detail.get("description") or detail.get("rule_type") or "validation")
                for detail in validation_results
                if detail.get("passed", False)
            ]
            self.failed_validations = [
                str(detail.get("description") or detail.get("rule_type") or "validation")
                for detail in validation_results
                if not detail.get("passed", False)
            ]
        elif getattr(result, "validations_total", 0):
            self.validation_details = []
            self.validation_passed = (
                getattr(result, "validation_pass_rate", 0.0) >= 100.0
            )
            self.passed_validations = []
            self.failed_validations = []
        elif getattr(result, "execution_success", False):
            self.validation_passed = None
            self.validation_details = None
            self.passed_validations = []
            self.failed_validations = []

        if not result.rate_limited and not result.execution_success:
            self.normal_attempts += 1

    @property
    def can_retry(self) -> bool:
        """Whether this sheet has remaining retry budget."""
        return self.normal_attempts < self.max_retries

    @property
    def can_complete(self) -> bool:
        """Whether this sheet has remaining completion mode budget."""
        return self.completion_attempts < self.max_completion

    @property
    def is_exhausted(self) -> bool:
        """Whether both retry and completion budgets are exhausted."""
        return not self.can_retry and not self.can_complete

    @property
    def total_attempts(self) -> int:
        """Total attempts across all modes."""
        return self.normal_attempts + self.completion_attempts + self.healing_attempts

    @property
    def has_fallback_available(self) -> bool:
        """Whether there is another instrument in the fallback chain to try."""
        return self.current_instrument_index < len(self.fallback_chain)

    def advance_fallback(
        self,
        reason: str,
        *,
        skip: Callable[[str, str | None], bool] | None = None,
    ) -> str | None:
        """Advance to the next instrument in the fallback chain.

        Records the transition, switches instrument_name, resets retry
        budget, and increments current_instrument_index.

        Returns the new instrument name, or None if the chain is exhausted.

        ``skip`` (declared independence, #607) names models the sheet must not
        run on: ``skip(instrument, model)`` is True for an entry to step past.
        The walk steps past those entries to the first acceptable one, and each
        step is recorded like any other advance. When every remaining entry is
        skipped the sheet is left exactly as it was, so the caller's
        no-fallback branch still holds. Without ``skip`` nothing changes.
        """
        if not self.has_fallback_available:
            return None

        # Decide how far to walk before touching anything, so a walk that runs
        # off the end of the chain leaves the sheet untouched.
        steps = 1
        if skip is not None:
            index = self.current_instrument_index
            while self._entry_is_skipped(index, skip) and index + 1 < len(self.fallback_chain):
                index += 1
            if self._entry_is_skipped(index, skip):
                _logger.warning(
                    "baton.sheet.independence_walk_exhausted",
                    extra={"sheet_num": self.sheet_num, "instrument": self.instrument_name},
                )
                return None
            steps = index - self.current_instrument_index + 1

        from_instrument = self.instrument_name or ""
        self.fallback_attempts[from_instrument] = self.normal_attempts

        # The index captured BEFORE moving — the entry the walk LANDS on (and
        # its index-aligned config) sits at ``current + steps - 1``.
        idx = self.current_instrument_index + steps - 1
        to_instrument = self.fallback_chain[idx]
        self.current_instrument_index += steps
        self.instrument_name = to_instrument

        # Apply this fallback's own model override if its score-local alias
        # configured one (#342); otherwise clear to None so the fallback uses
        # its profile default (GH#337 — never inherit the *primary's* model,
        # which may be invalid for a different instrument). The bounds check
        # tolerates old checkpoints whose fallback_configs predates this field.
        if idx < len(self.fallback_configs):
            self.model = self.fallback_configs[idx].get("model")
        else:
            self.model = None
        # Keep the display field in step with the dispatch field, otherwise
        # `mzt status` pairs the fallback instrument with the primary alias's
        # model — a pairing that never ran (GH #377, #399).
        self.instrument_model = self.model

        # Fresh retry budget for the new instrument
        self.normal_attempts = 0
        self.completion_attempts = 0

        # Record the transition. A step past a skipped entry is a transition of
        # its own, so the history shows the route not taken and why.
        import datetime as _dt

        origin = from_instrument
        for offset in range(steps):
            passed = self.fallback_chain[self.current_instrument_index - steps + offset]
            last = offset == steps - 1
            self.instrument_fallback_history.append({
                "from": origin,
                "to": passed,
                "reason": reason if last else "independence",
                "timestamp": _dt.datetime.now(tz=_dt.UTC).isoformat(),
            })
            origin = passed

        # Trim to prevent unbounded growth
        if len(self.instrument_fallback_history) > MAX_INSTRUMENT_FALLBACK_HISTORY:
            self.instrument_fallback_history = (
                self.instrument_fallback_history[-MAX_INSTRUMENT_FALLBACK_HISTORY:]
            )

        return to_instrument

    def _entry_is_skipped(self, index: int, skip: Callable[[str, str | None], bool]) -> bool:
        """Whether ``skip`` refuses the chain entry at ``index`` (past the end: no)."""
        if index >= len(self.fallback_chain):
            return False
        config = self.fallback_configs[index] if index < len(self.fallback_configs) else {}
        return bool(skip(self.fallback_chain[index], config.get("model")))

    def reset_for_retry(self) -> None:
        """Reset this sheet to PENDING with a full, fresh retry budget.

        Typed mirror of ``recover.py``'s ``_reset_sheet_data_for_retry`` (which
        operates on the serialized dict). Used by the daemon resume path (#185)
        so a recovered sheet starts over from the TOP of its instrument chain
        with full budgets — not stuck on the fallback it died on (#187) with
        exhausted budgets (which would immediately re-fail). Clears error
        provenance so the status display doesn't show a phantom failure/fallback
        tag (#190) after a clean restart.
        """
        self.status = SheetStatus.PENDING
        self.error_message = None
        self.error_code = None
        self.completed_at = None
        self.normal_attempts = 0
        self.completion_attempts = 0
        self.attempt_count = 0
        self.healing_attempts = 0
        # #187: restart from the primary instrument, not the dead fallback.
        self.current_instrument_index = 0
        self.restore_primary_identity()
        # #190: drop the stale fallback record so a clean restart shows no
        # phantom "(was X: rate_limit)" tag.
        self.instrument_fallback_history = []
        self.fallback_attempts = {}
        self.clear_dispatch_block()

    def remember_primary_identity(self) -> None:
        """Capture the authored chain and primary before any move changes the live layout."""
        self.primary_identity = InstrumentIdentity(
            name=self.instrument_name or "", model=self.model
        )
        self.authored_chain = self._live_chain()

    def _live_chain(self) -> list[AuthoredEntry]:
        """The live layout as entries: position 0 first, then the fallbacks in order."""
        head_config = (
            dict(self.primary_config)
            if self.primary_config is not None
            else ({"model": self.model} if self.model else {})
        )
        entries = [
            AuthoredEntry(name=self.instrument_name or "", model=self.model, config=head_config)
        ]
        for idx, name in enumerate(self.fallback_chain):
            entry_config = (
                dict(self.fallback_configs[idx]) if idx < len(self.fallback_configs) else {}
            )
            raw = entry_config.get("model")
            entries.append(
                AuthoredEntry(
                    name=name, model=str(raw) if raw is not None else None, config=entry_config
                )
            )
        return entries

    def restore_primary_identity(self) -> None:
        """Return to the authored primary: route, model, config and fallback order together.

        The authored chain is the one source of truth. A sheet whose capacity move
        (or ``balance``) promoted another entry comes back exactly as authored, so
        the entry that runs is always the entry whose config is read. A checkpoint
        written before the chain existed restores the identity and lifts the
        authored primary's own config out of the live fallback list.
        """
        if self.authored_chain:
            head = self.authored_chain[0]
            self.current_instrument_index = 0
            self.instrument_name = head.name
            self.model = head.model
            self.instrument_model = head.model
            self.primary_config = dict(head.config)
            self.fallback_chain = [entry.name for entry in self.authored_chain[1:]]
            self.fallback_configs = [dict(entry.config) for entry in self.authored_chain[1:]]
            return
        if self.primary_identity is None:
            _logger.warning("flow.reset.primary_unknown", extra={"sheet_num": self.sheet_num})
            return
        identity = self.primary_identity
        # Old checkpoint: a reorder put the authored primary into the fallback list.
        # Swap it back with the entry that was promoted over it.
        for idx, name in enumerate(self.fallback_chain):
            cfg = self.fallback_configs[idx] if idx < len(self.fallback_configs) else {}
            if name == identity.name and cfg.get("model") == identity.model:
                if self.instrument_name != identity.name or self.model != identity.model:
                    promoted_name = self.instrument_name or ""
                    promoted_config = (
                        dict(self.primary_config)
                        if self.primary_config is not None
                        else ({"model": self.model} if self.model else {})
                    )
                    self.fallback_chain[idx] = promoted_name
                    while len(self.fallback_configs) <= idx:
                        self.fallback_configs.append({})
                    self.fallback_configs[idx] = promoted_config
                    self.primary_config = dict(cfg)
                break
        self.instrument_name = identity.name
        self.model = identity.model
        self.instrument_model = identity.model

    def adopt_authored_chain(self, entries: list[AuthoredEntry], *, finished: bool) -> None:
        """Take the score's authored chain (registration and recovery), one way for both.

        A sheet that has not finished restarts on the authored primary. A finished
        sheet keeps the entry it finished on, with THAT entry's config, so a
        recovered record never pairs one entry's identity with another's config.
        """
        if not entries:
            return
        running = (self.instrument_name, self.model)
        self.authored_chain = [entry.model_copy(deep=True) for entry in entries]
        self.primary_identity = InstrumentIdentity(name=entries[0].name, model=entries[0].model)
        if not finished:
            self.restore_primary_identity()
            return
        head = self.authored_chain[0]
        self.fallback_chain = [entry.name for entry in self.authored_chain[1:]]
        self.fallback_configs = [dict(entry.config) for entry in self.authored_chain[1:]]
        self.primary_config = dict(head.config)
        if self.current_instrument_index == 0 and running != (head.name, head.model):
            for entry in self.authored_chain:
                if (entry.name, entry.model) == running:
                    self.primary_config = dict(entry.config)
                    break

    def attempted_in_epoch(self) -> bool:
        """Whether this sheet has already run in its current dispatch epoch.

        A record without an epoch stamp (an older checkpoint) counts as current, so
        a sheet with unstamped history keeps its route, as it always did.
        """
        epoch = self.dispatch_epoch
        return any(record.get("epoch", epoch) == epoch for record in self.attempt_history)

    def reset_for_flow(self, cause: str, loop_indices: dict[str, int] | None = None) -> None:
        """Reopen a sheet while preserving money, duration, and bounded history."""
        self.flow_history.append(FlowAttemptRecord(
            epoch=self.dispatch_epoch,
            cause=cause,
            loop_indices=dict(loop_indices or {}),
            status=self.status,
            validation_passed=self.validation_passed,
            passed_validations=list(self.passed_validations),
            failed_validations=list(self.failed_validations),
            stdout_tail=self.stdout_tail[-500:] if self.stdout_tail else None,
            stderr_tail=self.stderr_tail[-500:] if self.stderr_tail else None,
            total_cost_usd=self.total_cost_usd,
        ))
        self.flow_history = self.flow_history[-10:]
        self.status = SheetStatus.PENDING
        self.dispatch_epoch += 1
        self.completed_at = None
        self.error_message = None
        self.error_code = None
        self.normal_attempts = 0
        self.completion_attempts = 0
        self.healing_attempts = 0
        self.attempt_count = 0
        self.current_instrument_index = 0
        self.restore_primary_identity()
        self.fallback_attempts = {}
        self.fermata_entered_at = None
        self.fermata_reason = None
        self.next_retry_at = None
        self.clear_dispatch_block()

    def mark_dispatch_blocked(
        self,
        reason: str,
        details: dict[str, Any] | None = None,
    ) -> bool:
        """Record that the ready sheet is waiting on dispatch capacity.

        Returns True when persisted state changed. Repeated dispatch cycles
        with the same reason/details keep the original timestamp so the state
        backend is not rewritten every scheduler wake.
        """
        normalized_details = dict(details or {})
        if (
            self.dispatch_blocked_reason == reason
            and self.dispatch_blocked_details == normalized_details
            and self.dispatch_blocked_at is not None
        ):
            return False
        self.dispatch_blocked_reason = reason
        self.dispatch_blocked_details = normalized_details
        self.dispatch_blocked_at = utc_now()
        return True

    def clear_dispatch_block(self) -> bool:
        """Clear any previously recorded dispatch wait reason."""
        if (
            self.dispatch_blocked_reason is None
            and self.dispatch_blocked_at is None
            and not self.dispatch_blocked_details
        ):
            return False
        self.dispatch_blocked_reason = None
        self.dispatch_blocked_at = None
        self.dispatch_blocked_details = {}
        return True

    # --- Compatibility methods for Phase 2 transition ---
    # These match the SheetExecutionState dataclass API so the type alias
    # (SheetExecutionState = SheetState) works without changing callers.

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dict. Compatibility with dataclass SheetExecutionState."""
        return self.model_dump(mode="json")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SheetState:
        """Restore from dict. Compatibility with dataclass SheetExecutionState."""
        return cls.model_validate(data)

    def capture_output(
        self,
        stdout: str,
        stderr: str,
        max_bytes: int = MAX_OUTPUT_CAPTURE_BYTES,
    ) -> None:
        """Capture tail of stdout/stderr for debugging.

        Stores the last `max_bytes` of each output stream. Sets output_truncated
        to True if either stream was larger than the limit. Both truncated and
        untruncated tails are stored strictly UTF-8-encodable: every tail is
        round-tripped through UTF-8 with errors="replace", so a lone surrogate
        or other invalid byte from a mis-decoded subprocess stream never
        survives into state or `--json` machine output (issue #495).

        Credential scanning (F-003): Before storing, both streams are scanned
        for API key patterns (sk-ant-*, AKIA*, AIzaSy*, Bearer tokens) and
        matches are replaced with [REDACTED_*] placeholders. This prevents
        leaked credentials from propagating to learning store, dashboard,
        diagnostics, and MCP resources.

        Args:
            stdout: Full stdout string from execution.
            stderr: Full stderr string from execution.
            max_bytes: Maximum bytes to capture per stream (default 50 KiB).
        """
        from marianne.utils.credential_scanner import redact_credentials

        # Convert to bytes to measure actual size, then slice
        stdout_bytes = stdout.encode("utf-8", errors="replace")
        stderr_bytes = stderr.encode("utf-8", errors="replace")

        stdout_truncated = len(stdout_bytes) > max_bytes
        stderr_truncated = len(stderr_bytes) > max_bytes

        # Capture tail (last N bytes) and decode back to string.
        # Both branches apply the same explicit decode policy: every stored
        # tail is round-tripped through UTF-8 with errors="replace" so state
        # is always strictly encodable regardless of producer bytes (issue
        # #495 — a lone surrogate from a mis-decoded subprocess stream must
        # never survive into conductor state).
        if stdout_truncated:
            self.stdout_tail = stdout_bytes[-max_bytes:].decode(
                "utf-8", errors="replace"
            )
        else:
            self.stdout_tail = (
                stdout.encode("utf-8", errors="replace").decode(
                    "utf-8", errors="replace"
                )
                if stdout
                else None
            )

        if stderr_truncated:
            self.stderr_tail = stderr_bytes[-max_bytes:].decode(
                "utf-8", errors="replace"
            )
        else:
            self.stderr_tail = (
                stderr.encode("utf-8", errors="replace").decode(
                    "utf-8", errors="replace"
                )
                if stderr
                else None
            )

        # Scan and redact credential patterns before storage (F-003)
        self.stdout_tail = redact_credentials(self.stdout_tail)
        self.stderr_tail = redact_credentials(self.stderr_tail)

        self.output_truncated = stdout_truncated or stderr_truncated

    def add_error_to_history(self, error: CheckpointErrorRecord) -> None:
        """Append an error record and enforce the history size limit.

        All callers that add errors to ``error_history`` should use this
        method instead of appending directly so that the list never exceeds
        ``MAX_ERROR_HISTORY`` entries.

        Args:
            error: The error record to add.
        """
        self.error_history.append(error)
        if len(self.error_history) > MAX_ERROR_HISTORY:
            self.error_history = self.error_history[-MAX_ERROR_HISTORY:]

    def add_fallback_to_history(self, record: dict[str, str]) -> None:
        """Append a fallback record and enforce the history size limit.

        All callers that add entries to ``instrument_fallback_history``
        should use this method instead of appending directly so the list
        never exceeds ``MAX_INSTRUMENT_FALLBACK_HISTORY`` entries.

        Args:
            record: Dict with keys from, to, reason, timestamp.
        """
        self.instrument_fallback_history.append(record)
        if len(self.instrument_fallback_history) > MAX_INSTRUMENT_FALLBACK_HISTORY:
            self.instrument_fallback_history = self.instrument_fallback_history[
                -MAX_INSTRUMENT_FALLBACK_HISTORY:
            ]


class CheckpointState(BaseModel):
    """Complete checkpoint state for a job run.

    This is the primary state object that gets persisted and restored
    for resumable job execution.

    Zombie Detection:
        A job is considered a "zombie" when the state shows RUNNING status
        but the associated process (tracked by `pid`) is no longer alive.
        This can happen when:
        - External timeout wrapper sends SIGKILL
        - System crash or forced termination
        - WSL shutdown while job running

        Use `is_zombie()` to detect this state, and `mark_zombie_detected()`
        to recover from it.

    Worktree Isolation:
        When isolation is enabled, jobs execute in a separate git worktree.
        The worktree tracking fields record the worktree state for:
        - Resume operations (reuse existing worktree)
        - Cleanup on completion (remove or preserve based on outcome)
        - Debugging (know which worktree was used)
    """

    # Job identification
    job_id: str = Field(description="Unique ID for this job run")
    job_name: str = Field(description="Name from job config")
    config_hash: str | None = Field(default=None, description="Hash of config for change detection")

    # Config storage for resume (Task 3: Config Storage)
    config_snapshot: dict[str, Any] | None = Field(
        default=None,
        description="Serialized JobConfig for resume without config file",
    )
    instrument_classes: ClassSnapshot | None = Field(
        default=None, description="Capability class chains frozen when this job was admitted."
    )
    config_path: str | None = Field(
        default=None,
        description="Original config file path for fallback and debugging",
    )
    runtime_variables: dict[str, str] = Field(
        default_factory=dict,
        description="Per-invocation template variables from `mzt run --var "
        "k=v` (#359). Persisted so resume re-applies them — the default "
        "resume path re-reads the YAML and would otherwise drop them. "
        "Merged into prompt.variables with CLI overriding YAML.",
    )

    mailbox_traffic: dict[str, Any] | None = Field(
        default=None,
        description="Body-free per-send metadata retained before scratch inbox cleanup.",
    )

    # Timestamps
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    started_at: datetime | None = None
    completed_at: datetime | None = None

    # Absolute score wall-clock authority. Nullable for checkpoints written
    # before score-specific deadline support.
    max_wall_seconds: float | None = Field(
        default=None,
        description="Configured score wall-clock limit in seconds",
    )
    wall_deadline_at: float | None = Field(
        default=None,
        description="Persisted absolute Unix epoch deadline for this job",
    )
    terminal_reason: str | None = Field(
        default=None,
        description="Machine-readable terminal reason such as timed_out",
    )

    # Progress tracking
    total_sheets: int = Field(ge=1)
    last_completed_sheet: int = Field(
        default=0, description="Last successfully completed sheet number"
    )
    current_sheet: int | None = Field(default=None, description="Currently processing sheet")
    status: JobStatus = JobStatus.PENDING

    # Sheet-level state
    sheets: dict[int, SheetState] = Field(default_factory=dict)
    flow: FlowState = Field(
        default_factory=FlowState, description="Persisted loop and trigger state."
    )

    # Sheet-first architecture fields (movement 1)
    instruments_used: list[str] = Field(
        default_factory=list,
        description="Distinct instrument names used across all sheets in this job. "
        "Populated from Sheet entities at execution time.",
    )
    total_movements: int | None = Field(
        default=None,
        description="Total movement count for status display grouping. "
        "None for legacy jobs that don't use movements.",
    )

    # Run options (#361): request-level flags persisted so resume and
    # conductor-restart recovery inherit them. Before these fields, every
    # resume silently dropped escalation/healing to False (the flags lived
    # only on the original JobRequest, which is not persisted).
    escalation_enabled: bool = Field(
        default=False,
        description="Enter FERMATA on retry exhaustion (effective value: "
        "the run's --escalation OR --self-healing). Inherited on resume.",
    )
    self_healing_enabled: bool = Field(
        default=False,
        description="Self-healing pipeline enabled for this run. "
        "Inherited on resume.",
    )

    # Execution metadata
    pid: int | None = Field(default=None, description="Process ID of running orchestrator")
    error_message: str | None = None
    total_retry_count: int = Field(default=0, description="Total retries across all sheets")
    rate_limit_waits: int = Field(default=0, description="Number of rate limit waits")
    quota_waits: int = Field(default=0, description="Number of token quota exhaustion waits")
    resume_at: str | None = Field(
        default=None,
        description="ISO timestamp for when to resume after rate limit pause",
    )

    # Cumulative cost tracking (v4 evolution: Cost Circuit Breaker)
    total_input_tokens: int = Field(
        default=0,
        description="Total input tokens consumed across all sheets",
    )
    total_output_tokens: int = Field(
        default=0,
        description="Total output tokens produced across all sheets",
    )
    total_cache_read_tokens: int = Field(
        default=0,
        description="Input tokens served from the provider's prompt cache across all sheets",
    )
    total_cache_write_tokens: int = Field(
        default=0,
        description="Input tokens written into the provider's prompt cache across all sheets",
    )
    total_estimated_cost: float = Field(
        default=0.0,
        description="Total estimated cost in USD for the job",
    )
    cost_limit_reached: bool = Field(
        default=False,
        description="Whether a cost limit was hit, causing job pause",
    )

    # Worktree isolation tracking (v2 evolution: Worktree Isolation)
    worktree_path: str | None = Field(
        default=None,
        description="Path to active worktree for isolated execution",
    )
    worktree_branch: str | None = Field(
        default=None,
        description="Branch name in the worktree (None or '(detached)' if detached HEAD)",
    )
    worktree_locked: bool = Field(
        default=False,
        description="Whether worktree is currently locked",
    )
    worktree_base_commit: str | None = Field(
        default=None,
        description="Commit SHA the worktree was created from",
    )
    isolation_mode: IsolationModeLiteral | None = Field(
        default=None,
        description="Isolation mode used: 'worktree', 'none', or None (not configured)",
    )
    isolation_fallback_used: bool = Field(
        default=False,
        description="True if isolation was configured but fell back to workspace",
    )

    # Parallel execution tracking (v17 evolution: Parallel Sheet Execution)
    parallel_enabled: bool = Field(
        default=False,
        description="Whether parallel execution mode is enabled for this job",
    )
    parallel_max_concurrent: int = Field(
        default=1,
        description="Maximum concurrent sheets when parallel mode is enabled",
    )
    parallel_fail_fast: bool = Field(
        default=True,
        description="Whether a sheet failure prevents new sheets from starting",
    )
    parallel_stagger_delay_ms: int = Field(
        default=0,
        description="Per-job delay between same-instrument parallel launches",
    )
    parallel_batches_executed: int = Field(
        default=0,
        description="Number of parallel batches executed so far",
    )
    sheets_in_progress: list[int] = Field(
        default_factory=list,
        description="Sheet numbers currently executing in parallel (empty if none)",
    )

    # Synthesis tracking (v18 evolution: Result Synthesizer Pattern)
    synthesis_results: dict[str, SynthesisResultDict] = Field(
        default_factory=dict,
        description="Synthesis results keyed by batch_id (v18: Result Synthesizer)",
    )

    # Hook execution results (observability: detached hook logging)
    hook_results: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Persisted hook execution results for post-mortem diagnostics",
    )

    # Spec corpus tracking (Phase 1: Spec Corpus Pipeline)
    spec_corpus_hash: str = Field(
        default="",
        description="Hash of the spec corpus loaded at job start. "
        "Used for drift detection — if the corpus changes between runs, "
        "the learning store can correlate outcomes to the correct corpus version. "
        "Empty string means no spec corpus was configured.",
    )

    # Circuit breaker state history (observability: CB persistence)
    circuit_breaker_history: list[dict[str, Any]] = Field(
        default_factory=list,
        description="History of circuit breaker state transitions for post-mortem diagnostics",
    )

    expected_route: InstrumentRouteBinding | None = Field(
        default=None, description="Reviewed route retained for execution and resume admission",
    )
    schedule_id: str | None = Field(
        default=None,
        description="Original native schedule lineage; absent when unknown or unassociated",
    )
    scheduled_due_at: float | None = Field(
        default=None,
        description="Original native child due time (Unix seconds), never recomputed on resume",
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_legacy_deadline_fields(cls, data: Any) -> Any:
        """Treat malformed nullable legacy deadline fields as absent.

        A checkpoint loaded during resume must never mint a replacement
        deadline. A valid persisted absolute deadline remains authoritative;
        invalid or incomplete legacy values fall back to daemon-only timeout
        behavior and emit a structured diagnostic.
        """
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        diagnostics: list[str] = []

        for field_name in ("max_wall_seconds", "wall_deadline_at"):
            raw = normalized.get(field_name)
            if raw is None:
                continue
            if isinstance(raw, bool):
                diagnostics.append(f"{field_name}:not_numeric")
                normalized[field_name] = None
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                diagnostics.append(f"{field_name}:not_numeric")
                normalized[field_name] = None
                continue
            if not math.isfinite(value) or value <= 0:
                diagnostics.append(f"{field_name}:not_positive_finite")
                normalized[field_name] = None
                continue
            normalized[field_name] = value

        if (
            normalized.get("max_wall_seconds") is not None
            and normalized.get("wall_deadline_at") is None
        ):
            diagnostics.append("wall_deadline_at:missing_for_score_limit")

        terminal_reason = normalized.get("terminal_reason")
        if terminal_reason is not None and not isinstance(terminal_reason, str):
            diagnostics.append("terminal_reason:not_text")
            normalized["terminal_reason"] = None

        if diagnostics:
            _logger.warning(
                "checkpoint.deadline_fields_malformed",
                job_id=normalized.get("job_id"),
                diagnostic=";".join(dict.fromkeys(diagnostics)),
                fallback=(
                    "daemon_timeout_only"
                    if normalized.get("wall_deadline_at") is None
                    else "deadline"
                ),
            )
        return normalized

    @model_validator(mode="after")
    def _enforce_status_invariants(self) -> CheckpointState:
        """Auto-fill started_at and clear completed_at when job is RUNNING.

        Invariants:
        - RUNNING → started_at must be set (F-493)
        - RUNNING → completed_at must be None (F-518)

        This ensures that status display shows correct elapsed time
        instead of "0.0s elapsed" or negative time.
        """
        if self.status == JobStatus.RUNNING:
            if self.started_at is None:
                _logger.debug(
                    "checkpoint_state.invariant_autofill",
                    job_id=self.job_id,
                    field="started_at",
                    status="RUNNING",
                )
                self.started_at = utc_now()

            # F-518: Clear stale completed_at from previous run.
            # A running job has no completion time. Stale completed_at
            # causes _compute_elapsed() to calculate negative time.
            if self.completed_at is not None:
                _logger.debug(
                    "checkpoint_state.invariant_clear",
                    job_id=self.job_id,
                    field="completed_at",
                    status="RUNNING",
                    cleared_value=self.completed_at.isoformat(),
                )
                self.completed_at = None

        return self

    def record_hook_result(self, result: dict[str, Any]) -> None:
        """Append a hook result to the checkpoint state.

        Args:
            result: Serialized HookResult dict from hook execution.
        """
        self.hook_results.append(result)
        self.updated_at = utc_now()

    def record_circuit_breaker_change(
        self,
        state: str,
        trigger: str,
        consecutive_failures: int,
    ) -> None:
        """Record a circuit breaker state transition.

        Persists circuit breaker state changes so that ``mzt status``
        can display ground-truth CB state instead of inferring it from
        failure patterns.

        Args:
            state: Current CB state after transition ("closed", "open", "half_open").
            trigger: What caused the transition (e.g., "failure_recorded", "success_recorded").
            consecutive_failures: Number of consecutive failures at time of transition.
        """
        self.circuit_breaker_history.append({
            "state": state,
            "timestamp": utc_now().isoformat(),
            "trigger": trigger,
            "consecutive_failures": consecutive_failures,
        })
        # Bound the history so multi-day jobs with flapping backends don't grow
        # circuit_breaker_history without limit (parity with error_history and
        # instrument_fallback_history).
        if len(self.circuit_breaker_history) > MAX_CIRCUIT_BREAKER_HISTORY:
            self.circuit_breaker_history = self.circuit_breaker_history[
                -MAX_CIRCUIT_BREAKER_HISTORY:
            ]
        self.updated_at = utc_now()

        _logger.debug(
            "circuit_breaker_change_recorded",
            job_id=self.job_id,
            state=state,
            trigger=trigger,
            consecutive_failures=consecutive_failures,
        )

    def add_synthesis(self, batch_id: str, result: SynthesisResultDict) -> None:
        """Add or update a synthesis result.

        Args:
            batch_id: The batch identifier.
            result: Synthesis result as dict (from SynthesisResult.to_dict()).
        """
        self.synthesis_results[batch_id] = result
        self.updated_at = utc_now()

        _logger.debug(
            "synthesis_added",
            job_id=self.job_id,
            batch_id=batch_id,
            status=result.get("status"),
        )

    def get_next_sheet(self) -> int | None:
        """Determine the next sheet to process.

        Returns None if all sheets are complete.
        """
        if self.status in (JobStatus.COMPLETED, JobStatus.CANCELLED):
            return None

        # Check for in-progress sheet (resume from crash)
        if self.current_sheet is not None:
            sheet_state = self.sheets.get(self.current_sheet)
            if sheet_state and sheet_state.status == SheetStatus.IN_PROGRESS:
                return self.current_sheet

        # Find next pending sheet after last completed
        for sheet_num in range(self.last_completed_sheet + 1, self.total_sheets + 1):
            sheet_state = self.sheets.get(sheet_num)
            if sheet_state is None:
                return sheet_num
            if sheet_state.status in (SheetStatus.PENDING, SheetStatus.FAILED):
                return sheet_num

        return None

    def mark_sheet_started(self, sheet_num: int) -> None:
        """Mark a sheet as started."""
        previous_status = self.status
        self.current_sheet = sheet_num
        self.status = JobStatus.RUNNING
        self.updated_at = utc_now()

        if sheet_num not in self.sheets:
            self.sheets[sheet_num] = SheetState(sheet_num=sheet_num)

        sheet = self.sheets[sheet_num]
        sheet.status = SheetStatus.IN_PROGRESS
        sheet.started_at = utc_now()
        sheet.attempt_count += 1
        # Clear stale fields from previous attempts so retry starts clean.
        sheet.error_message = None
        sheet.exit_code = None
        sheet.execution_mode = None

        _logger.debug(
            "sheet_started",
            job_id=self.job_id,
            sheet_num=sheet_num,
            attempt_count=sheet.attempt_count,
            previous_status=previous_status.value,
            total_sheets=self.total_sheets,
        )

    def mark_sheet_completed(
        self,
        sheet_num: int,
        validation_passed: bool = True,
        validation_details: list[ValidationDetailDict] | None = None,
        execution_duration_seconds: float | None = None,
    ) -> None:
        """Mark a sheet as completed.

        Args:
            sheet_num: Sheet number that completed.
            validation_passed: Whether validation checks passed.
            validation_details: Detailed validation results.
            execution_duration_seconds: How long the sheet execution took.
        """
        self.updated_at = utc_now()

        if sheet_num not in self.sheets:
            self.sheets[sheet_num] = SheetState(sheet_num=sheet_num)
        sheet = self.sheets[sheet_num]
        sheet.status = SheetStatus.COMPLETED
        sheet.completed_at = utc_now()
        sheet.exit_code = 0
        sheet.validation_passed = validation_passed
        sheet.validation_details = validation_details
        if validation_details is not None:
            sheet.passed_validations = [
                str(detail.get("description") or detail.get("rule_type") or "validation")
                for detail in validation_details
                if detail.get("passed", False)
            ]
            sheet.failed_validations = [
                str(detail.get("description") or detail.get("rule_type") or "validation")
                for detail in validation_details
                if not detail.get("passed", False)
            ]
            if validation_details:
                passed = len(sheet.passed_validations)
                sheet.last_pass_percentage = passed / len(validation_details) * 100.0
            else:
                sheet.last_pass_percentage = 100.0
        elif validation_passed:
            sheet.failed_validations = []
            if sheet.last_pass_percentage is not None:
                sheet.last_pass_percentage = 100.0
        if execution_duration_seconds is not None:
            sheet.execution_duration_seconds = execution_duration_seconds

        # Only advance the watermark, never retreat it (Q016/#37).
        # In parallel execution, sheets may complete out of order.
        if sheet_num > self.last_completed_sheet:
            self.last_completed_sheet = sheet_num
        self.current_sheet = None

        # Check if job is complete — all sheets must be completed, not just
        # the highest-numbered one, to handle parallel out-of-order completion.
        job_completed = (
            len(self.sheets) >= self.total_sheets
            and all(
                s.status == SheetStatus.COMPLETED
                for s in self.sheets.values()
            )
        )
        if job_completed:
            self.status = JobStatus.COMPLETED
            self.completed_at = utc_now()

        _logger.debug(
            "sheet_completed",
            job_id=self.job_id,
            sheet_num=sheet_num,
            validation_passed=validation_passed,
            attempt_count=sheet.attempt_count,
            job_completed=job_completed,
            progress=f"{self.last_completed_sheet}/{self.total_sheets}",
        )

    def mark_sheet_failed(
        self,
        sheet_num: int,
        error_message: str,
        error_category: ErrorCategory | str | None = None,
        exit_code: int | None = None,
        exit_signal: int | None = None,
        exit_reason: ExitReason | None = None,
        execution_duration_seconds: float | None = None,
        error_code: str | None = None,
    ) -> None:
        """Mark a sheet as failed.

        Args:
            sheet_num: Sheet number that failed.
            error_message: Human-readable error description.
            error_category: Error category from ErrorClassifier (e.g., "signal", "timeout").
            exit_code: Process exit code (None if killed by signal).
            exit_signal: Signal number if killed by signal (e.g., 9=SIGKILL, 15=SIGTERM).
            exit_reason: Why execution ended ("completed", "timeout", "killed", "error").
            execution_duration_seconds: How long the sheet execution took.
            error_code: Structured error code (e.g., "E001", "E006"). More specific
                than error_category — distinguishes stale (E006) from timeout (E001).
        """
        self.updated_at = utc_now()

        if sheet_num not in self.sheets:
            self.sheets[sheet_num] = SheetState(sheet_num=sheet_num)
        sheet = self.sheets[sheet_num]
        sheet.status = SheetStatus.FAILED
        sheet.completed_at = utc_now()
        sheet.error_message = error_message
        if error_category is not None and not isinstance(error_category, ErrorCategory):
            try:
                error_category = ErrorCategory(error_category)
            except ValueError:
                _logger.warning("unknown_error_category", value=error_category)
                error_category = None
        sheet.error_category = error_category
        sheet.error_code = error_code
        sheet.exit_code = exit_code
        sheet.exit_signal = exit_signal
        sheet.exit_reason = exit_reason
        if execution_duration_seconds is not None:
            sheet.execution_duration_seconds = execution_duration_seconds

        self.current_sheet = None
        self.total_retry_count += 1

        _logger.debug(
            "sheet_failed",
            job_id=self.job_id,
            sheet_num=sheet_num,
            error_category=error_category,
            exit_code=exit_code,
            exit_signal=exit_signal,
            exit_reason=exit_reason,
            attempt_count=sheet.attempt_count,
            total_retry_count=self.total_retry_count,
            error_message=error_message[:100] if error_message else None,
        )

    def mark_sheet_skipped(
        self,
        sheet_num: int,
        reason: str | None = None,
    ) -> None:
        """Mark a sheet as skipped.

        v21 Evolution: Proactive Checkpoint System - supports skipping sheets
        via checkpoint response.

        Args:
            sheet_num: Sheet number to skip.
            reason: Optional reason for skipping (stored in error_message field).
        """
        self.updated_at = utc_now()

        if sheet_num not in self.sheets:
            self.sheets[sheet_num] = SheetState(sheet_num=sheet_num)
        sheet = self.sheets[sheet_num]
        sheet.status = SheetStatus.SKIPPED
        sheet.completed_at = utc_now()
        if reason:
            sheet.error_message = reason

        self.current_sheet = None

        _logger.info(
            "sheet_skipped",
            job_id=self.job_id,
            sheet_num=sheet_num,
            reason=reason,
        )

    def mark_job_failed(self, error_message: str) -> None:
        """Mark the entire job as failed."""
        previous_status = self.status
        self.status = JobStatus.FAILED
        self.error_message = error_message
        self.pid = None  # Clear PID so stale PID doesn't block resume
        self.completed_at = utc_now()
        self.updated_at = utc_now()

        _logger.error(
            "job_failed",
            job_id=self.job_id,
            previous_status=previous_status.value,
            last_completed_sheet=self.last_completed_sheet,
            total_sheets=self.total_sheets,
            total_retry_count=self.total_retry_count,
            error_message=error_message[:200] if error_message else None,
        )

    def mark_job_paused(self) -> None:
        """Mark the job as paused."""
        previous_status = self.status
        self.status = JobStatus.PAUSED
        self.pid = None  # Clear PID so stale PID doesn't block resume
        self.updated_at = utc_now()

        _logger.info(
            "job_paused",
            job_id=self.job_id,
            previous_status=previous_status.value,
            last_completed_sheet=self.last_completed_sheet,
            total_sheets=self.total_sheets,
            current_sheet=self.current_sheet,
        )

    def get_progress(self) -> tuple[int, int]:
        """Get progress as (completed, total)."""
        completed = sum(
            1 for b in self.sheets.values()
            if b.status == SheetStatus.COMPLETED
        )
        return completed, self.total_sheets

    def get_progress_percent(self) -> float:
        """Get progress as percentage."""
        completed, total = self.get_progress()
        return (completed / total * 100) if total > 0 else 0.0

    def is_zombie(self) -> bool:
        """Check if this job is a zombie (RUNNING but process dead).

        A zombie state occurs when:
        1. Status is RUNNING
        2. PID is set
        3. Process with that PID is no longer alive

        Note: This only checks if the PID is dead. It does NOT use time-based
        stale detection, as jobs can legitimately run for hours or days.

        Returns:
            True if job appears to be a zombie, False otherwise.
        """
        # Only RUNNING jobs can be zombies
        if self.status != JobStatus.RUNNING:
            return False

        # If no PID recorded, can't determine - not a zombie by this check
        if self.pid is None:
            return False

        # Check if process is alive
        try:
            # os.kill with signal 0 checks if process exists without killing it
            os.kill(self.pid, 0)
            # Process exists - not a zombie
            return False
        except ProcessLookupError:
            # Process doesn't exist - definite zombie
            _logger.warning(
                "zombie_dead_pid_detected",
                job_id=self.job_id,
                pid=self.pid,
            )
            return True
        except PermissionError:
            # Can't check (different user) - assume not zombie
            return False
        except OSError:
            # Other OS error - assume not zombie to be safe
            return False

    def mark_zombie_detected(self, reason: str | None = None) -> None:
        """Mark this job as recovered from zombie state.

        Changes status from RUNNING to PAUSED, clears PID, and records
        the zombie recovery in the error message.

        Args:
            reason: Optional additional context about why zombie was detected.
        """
        previous_status = self.status
        previous_pid = self.pid

        self.status = JobStatus.PAUSED
        self.pid = None
        self.updated_at = utc_now()

        # Build zombie recovery message - this is informational, not an error
        # The job has been successfully recovered and can be resumed
        zombie_msg = (
            f"Recovered from stale running state (PID {previous_pid} no longer active). "
            "Job is now paused and ready to resume."
        )
        if reason:
            zombie_msg += f" Trigger: {reason}"

        # Only set error_message if there isn't already a real error
        # Zombie recovery is informational, not an error condition
        if not self.error_message:
            self.error_message = zombie_msg

        _logger.warning(
            "zombie_recovered",
            job_id=self.job_id,
            previous_status=previous_status.value,
            previous_pid=previous_pid,
            reason=reason,
        )

    def set_running_pid(self, pid: int | None = None) -> None:
        """Set the PID of the running orchestrator process.

        Call this when starting job execution to enable zombie detection.
        If pid is None, uses the current process PID.

        Args:
            pid: Process ID to record. Defaults to current process.
        """
        self.pid = pid if pid is not None else os.getpid()
        self.updated_at = utc_now()

        _logger.debug(
            "running_pid_set",
            job_id=self.job_id,
            pid=self.pid,
        )
