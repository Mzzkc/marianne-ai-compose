"""BatonEvent types — the vocabulary of the conductor's execution heart.

Every event the baton can receive is defined here as a frozen dataclass.
Events are the baton's sole input mechanism — it sleeps until an event
arrives, processes it, checks for dispatchable sheets, and sleeps again.

Events come from five sources:

- **Musicians** — sheet execution results (SheetAttemptResult, SheetSkipped)
- **Timer wheel** — scheduled future events (RetryDue, RateLimitExpired,
  StaleCheck, CronTick, JobTimeout, EscalationTimeout, PacingComplete)
- **External commands** — CLI/IPC/dashboard (PauseJob, ResumeJob, CancelJob,
  ConfigReloaded, EscalationResolved, ShutdownRequested)
- **Observer** — runtime monitoring (ProcessExited, ResourceAnomaly)
- **Internal** — dispatch coordination (DispatchRetry)

Design decisions:

- All events are frozen dataclasses — immutable after creation, safe to
  pass between asyncio tasks without copying.
- BatonEvent is the union type used for inbox typing.
- Events carry only the data needed for the baton to make a decision.
  They do not carry the full execution output (that's in CheckpointState).
- Events are compatible with the existing ObserverEvent TypedDict format
  via the ``to_observer_event()`` method for EventBus integration.

See: ``docs/plans/2026-03-26-baton-design.md`` for the full architecture.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from marianne.core.constants import VALIDATION_PASS_RATE_KEY
from marianne.core.prompt_receipt import PromptReceipt
from marianne.daemon.types import ObserverEvent

if TYPE_CHECKING:
    from marianne.core.config.flow import TriggerAction
    from marianne.core.expressions import FileFacts

# =============================================================================
# Musician Events — sheet execution results
# =============================================================================


#: ``SheetAttemptResult.error_classification`` for a sheet whose score declares ``memory:`` on an
#: instrument that cannot deliver it. Not retried on that instrument; the fallback chain may
#: still move the sheet to one that can. It is not an instrument-health signal.
MEMORY_UNSUPPORTED = "MEMORY_DELIVERY_UNSUPPORTED"

#: ``SheetAttemptResult.error_classification`` for a memory attachment the conductor's own
#: configuration cannot deliver (GH #572: a ``cam`` attachment naming an endpoint the conductor
#: does not have, or setting an operator-only key). Not retried and not moved along the fallback
#: chain: no instrument can deliver a misconfigured attachment. Fails the sheet at once with
#: ``E301``. It is not an instrument-health signal.
MEMORY_CONFIG_ERROR = "MEMORY_CONFIG_ERROR"


@dataclass(frozen=True)
class SheetAttemptResult:
    """A musician reports the result of a single sheet attempt.

    This is the central event in the baton's event loop. The musician plays
    once and reports in full detail. The conductor (baton) decides what
    happens next — retry, completion mode, healing, escalation, or accept.

    Rate limits are NOT failures. When ``rate_limited`` is True, the baton
    re-queues the sheet for when the instrument recovers. No retry budget
    is consumed.
    """

    job_id: str
    sheet_num: int
    instrument_name: str
    attempt: int
    # Public generation of the managed baton registration that owned this
    # execution. Direct legacy BatonCore registrations intentionally use None.
    event_generation: int | None = field(default=None, kw_only=True)
    dispatch_epoch: int | None = field(default=None, kw_only=True)

    # Execution outcome
    execution_success: bool = True
    exit_code: int | None = None
    duration_seconds: float = 0.0

    # Validation results
    validations_passed: int = 0
    validations_total: int = 0
    validation_pass_rate: float = 0.0
    """Percentage of validations that passed (0.0-100.0).

    **CRITICAL CONTRACT (F-018):** Set to 100.0 when execution succeeds
    with no validation rules OR when all validations pass. The baton treats
    the default (0.0) as "all validations failed" and will retry.

    A musician that reports ``execution_success=True`` with
    ``validations_total=0`` but leaves this at 0.0 will trigger
    unnecessary retries until max_retries is exhausted.
    """
    validation_details: dict[str, Any] | None = None

    # Error classification (from ErrorClassifier)
    error_classification: str | None = None
    error_message: str | None = None
    # Structured E0xx-E9xx code from ErrorClassifier (#195). Additive,
    # backward compatible — None for the synthetic STALE/CANCELLED/E505/
    # PROCESS_CRASH writers and the exception path that bypass _classify_error;
    # the ``MEMORY_CONFIG_ERROR`` writer (GH #572) sets ``E301``.
    error_code: str | None = None
    # Why the instrument process ended (completed/timeout/killed/error).
    # Persisted per attempt on the sheet (GH #434) so a fallen instrument's
    # stall is visible beside the winner's duration.
    exit_reason: str | None = None

    # Rate limit signal — NOT a failure
    rate_limited: bool = False
    rate_limit_wait_seconds: float | None = None
    """Parsed wait duration from the API's rate limit error message.

    When set, the baton uses this instead of the default 60s for
    scheduling the recovery timer. This is the actual duration the
    API told us to wait.
    """

    # Cost tracking — musician calculates, baton enforces limits
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    # Prompt-cache traffic, separate from input_tokens: billed at the cache
    # rate and the first number a token-efficiency measure moves.
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # #346: True when the instrument profile had no per-token pricing, so
    # cost_usd is a $0 placeholder (not a fabricated rate). The sheet is
    # flagged cost-uncertain rather than billed at invented Claude Sonnet rates.
    cost_uncertain: bool = False
    # #202: warn-only preflight notes (e.g. rendered prompt estimated near/over
    # the instrument/model context window). Advisory — never blocks dispatch
    # (the estimate is a heuristic; a wrong over-estimate must not false-reject
    # a runnable sheet). The baton folds these into SheetState.preflight_warnings.
    preflight_warnings: list[str] = field(default_factory=list)
    # GH #546: hashes and sizes of what the assembled prompt was made of (never
    # its text). None when the attempt failed before a prompt was assembled.
    prompt_receipt: PromptReceipt | None = None

    # Model that actually executed (may differ from config default)
    model_used: str | None = None

    # Truncated output for diagnostics (credential-redacted by musician)
    stdout_tail: str = ""
    stderr_tail: str = ""

    # GH #489: the validated object of a response_format sheet, credential-
    # redacted and bounded by STRUCTURED_OUTPUT_MAX_BYTES. None when the sheet
    # has no response_format; ``structured_output_omitted`` marks an object
    # that existed but was too large to keep.
    structured_output: dict[str, Any] | None = None
    structured_output_omitted: bool = False

    # Technique router classification (Stage 2a).
    # Set by the musician when a TechniqueRouter is provided and execution
    # succeeded. Values are OutputKind.value strings: "prose", "code_block",
    # "tool_call", "a2a_request". None when no router is active (backward
    # compat) or when execution failed (classification skipped). Downstream
    # stages (Stage 3 code-mode executor, Stage 5 A2A routing) act on this.
    output_kind: str | None = None
    # Structured router payloads. These are intentionally plain dicts so the
    # immutable baton event remains decoupled from router implementation types.
    # They are empty unless a router classified successful output.
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    a2a_requests: list[dict[str, Any]] = field(default_factory=list)

    # Timestamp of when the attempt completed
    timestamp: float = field(default_factory=time.time)

    model_echo_status: Literal["observed", "absent", "malformed", "empty"] | None = None
    model_observed: str | None = None
    model_requested: str | None = None


@dataclass(frozen=True)
class SheetSkipped:
    """A sheet was skipped due to skip_when condition or start_sheet override.

    The baton propagates skip state to dependents — downstream sheets that
    depend on a skipped sheet receive a skip sentinel, not empty string.
    """

    job_id: str
    sheet_num: int
    reason: str
    event_generation: int | None = field(default=None, kw_only=True)
    dispatch_epoch: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class SheetDispatched:
    """A sheet has been dispatched to a musician for execution.

    Emitted by dispatch_ready() after the dispatch callback succeeds.
    The baton sets DISPATCHED status and records the dispatch timestamp.
    """

    job_id: str
    sheet_num: int
    instrument: str
    event_generation: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.monotonic)


# =============================================================================
# Rate Limit Events — instrument-level, timer-based recovery
# =============================================================================


@dataclass(frozen=True)
class RateLimitHit:
    """An instrument hit a rate limit. NOT a failure — a tempo change.

    The baton holds the limited route and schedules a timer for recovery.
    With ``model`` set, the route is that model on the instrument and its
    other models are unaffected; with ``model`` None the provider behind the
    limit is unknown and every model on the instrument is held (GH #640).
    Other instruments are completely unaffected.
    """

    instrument: str
    wait_seconds: float
    job_id: str
    sheet_num: int
    model: str | None = None
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class RateLimitExpired:
    """Timer fired — the hold it was scheduled for has run out.

    The baton ends that hold and returns the sheets waiting on it to pending,
    unless another hold still covers their route. It does not ask the provider
    anything and schedules no further timer: a route that is still limited
    reports it on the next attempt, which starts a new hold.

    ``model`` names the one model whose hold ended; None ends the
    instrument-wide hold (GH #640).

    ``expires_at`` is the monotonic expiry of the block this timer was
    scheduled for. The timer wheel puts the event in the inbox before the
    baton reads it, so the block can be extended, or cleared and started
    again, while the event is on its way; the baton ends a hold only for the
    block the event names. None (an event built by hand) ends whatever hold
    the route has.
    """

    instrument: str
    model: str | None = None
    expires_at: float | None = None
    timestamp: float = field(default_factory=time.time)


# =============================================================================
# Timer Events — all timing flows through the timer wheel
# =============================================================================


@dataclass(frozen=True)
class RetryDue:
    """Timer fired — a previously failed sheet is ready for retry.

    The baton moves the sheet from retry-scheduled to ready state.
    The next dispatch cycle will pick it up.
    """

    job_id: str
    sheet_num: int
    event_generation: int | None = field(default=None, kw_only=True)
    dispatch_epoch: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class StaleCheck:
    """Timer fired — check if a running sheet has gone stale.

    If no output progress has been received within the configured idle
    timeout, the baton kills the stale sheet and reschedules or fails it.
    """

    job_id: str
    sheet_num: int
    event_generation: int | None = field(default=None, kw_only=True)
    dispatch_epoch: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class FermataCheck:
    """Timer fired — poll for a composer's resolution marker on a FERMATA sheet (#361).

    A sheet in FERMATA is paused awaiting a composer decision. The adapter
    polls ``{workspace}/markers/fermata/{job_id}/sheet-{N}.{decision}`` and, on
    a valid marker, emits the existing ``EscalationResolved`` event. The poll
    reschedules itself only while the sheet remains FERMATA.
    """

    job_id: str
    sheet_num: int
    event_generation: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class CronTick:
    """Timer fired — a cron-scheduled job should be submitted.

    The baton submits the configured score as a new job and schedules
    the next tick. If a previous run is still active, this tick is skipped.
    """

    entry_name: str
    score_path: str
    due_at: float | None = None
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class JobTimeout:
    """Timer fired — a job has exceeded its wall-clock time limit.

    The baton cancels all remaining sheets for this job.
    """

    job_id: str
    event_generation: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class PacingComplete:
    """Timer fired — the inter-sheet pacing delay for a job has elapsed.

    The baton clears the pacing flag, allowing the next sheet to dispatch.
    Implements ``pause_between_sheets_seconds`` from score config.
    """

    job_id: str
    event_generation: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)


# =============================================================================
# Escalation Events — fermata system
# =============================================================================


@dataclass(frozen=True)
class EscalationNeeded:
    """A sheet execution requires composer judgment — enter fermata.

    The baton pauses the job's dispatch and notifies the composer
    (human or AI) via configured channels. A timeout timer is scheduled.
    """

    job_id: str
    sheet_num: int
    reason: str
    event_generation: int | None = field(default=None, kw_only=True)
    options: list[str] = field(default_factory=list)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class EscalationResolved:
    """The composer has made a decision on a fermata.

    The baton applies the decision and resumes dispatching for the job.
    Arrives via IPC (``job.resolve_escalation`` method).
    """

    job_id: str
    sheet_num: int
    decision: str
    event_generation: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class EscalationTimeout:
    """Timer fired — no escalation response received within the deadline.

    The baton defaults to the safe action: fail the sheet (not the job)
    and resume dispatching for other sheets.
    """

    job_id: str
    sheet_num: int
    event_generation: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)


# =============================================================================
# External Command Events — CLI, IPC, dashboard
# =============================================================================


@dataclass(frozen=True)
class PauseJob:
    """Pause dispatching for a job. In-flight sheets continue to completion.

    No new sheets are dispatched until ResumeJob is received. Retry timers
    are preserved — when resumed, scheduled retries fire normally.
    """

    job_id: str
    event_generation: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class ResumeJob:
    """Resume dispatching for a paused job, optionally with new config.

    When ``new_config`` is provided, pending sheets are rebuilt from the
    new config. Completed sheets are preserved. Failed sheets being
    retried use the new config for the retry.
    """

    job_id: str
    new_config: dict[str, Any] | None = None
    event_generation: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class CancelJob:
    """Cancel all sheets for a job and deregister it from the baton.

    In-flight sheet tasks are cancelled. The job is marked as cancelled
    in CheckpointState.
    """

    job_id: str
    event_generation: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class ConfigReloaded:
    """Config has changed for a job (SIGHUP, ``mzt modify``, resume -c).

    The baton rebuilds pending sheets from the new config. Completed
    sheets are preserved. Cost limits may be reset if they changed.
    """

    job_id: str
    new_config: dict[str, Any]
    event_generation: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class ShutdownRequested:
    """The conductor is shutting down (SIGTERM, ``mzt stop``).

    When ``graceful`` is True, the baton waits for in-flight sheets
    to complete (up to the configured drain timeout) before stopping.
    When False, sheets are cancelled immediately.
    """

    graceful: bool = True
    timestamp: float = field(default_factory=time.time)


# =============================================================================
# Observer Events — runtime monitoring
# =============================================================================


@dataclass(frozen=True)
class ProcessExited:
    """Observer detected that a backend process died unexpectedly.

    The baton checks if this was a sheet's backend process and, if so,
    marks the sheet as crashed — faster than waiting for timeout.
    """

    job_id: str
    sheet_num: int
    pid: int
    exit_code: int | None = None
    event_generation: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class ResourceAnomaly:
    """Observer/monitor detected a resource pressure event.

    Critical severity triggers backpressure — the baton stops dispatching
    new sheets and lets running sheets drain.
    """

    severity: str  # "warning", "critical"
    metric: str  # "memory", "cpu", "processes"
    value: float
    timestamp: float = field(default_factory=time.time)


# =============================================================================
# Instrument Fallback Events — fallback chain transitions
# =============================================================================


@dataclass(frozen=True)
class InstrumentFallback:
    """A sheet's instrument was switched to a fallback.

    Emitted when the baton moves a sheet from one instrument to the next
    in its fallback chain. The ``reason`` field carries the classified
    cause; dispatch-time and exhaustion-time transitions use different
    vocabularies.

    Dispatch-time reason:

    - ``"unavailable"`` — instrument not installed, binary missing, or the
      circuit breaker is open. Decided at dispatch without running the
      sheet.

    Exhaustion-time reasons (derived from the last attempt recorded on the
    sheet; see ``BatonCore._derive_fallback_reason``):

    - ``"rate_limit_exhausted"`` — last attempt was rate-limited and failed.
    - ``"validation_failed"`` — execution succeeded but 0% of validations
      passed (the classic "model produced nothing useful" case).
    - ``"validation_incomplete"`` — execution succeeded with partial
      validation success; completion-mode budget was exhausted.
    - ``"execution_timeout"`` — execution failed with a TIMEOUT
      classification.
    - ``"execution_crashed"`` — execution failed with a PROCESS_CRASH
      classification.
    - ``"execution_stale"`` — execution failed with a STALE classification.
    - ``"auth_failure"`` — auth error surfaced by the exhaustion handler
      (the ``_handle_attempt_result`` path also emits this reason directly).
    - ``"execution_failed"`` — execution failed with an unknown or generic
      classification.
    - ``"exhausted"`` — defensive fallback for code paths that reach
      exhaustion without any recorded attempt. Never silently mislabelled.

    This is an INFO-level event. Fallback is the system working correctly,
    not failing. Each fallback instrument gets a fresh retry budget.
    """

    job_id: str
    sheet_num: int
    from_instrument: str
    to_instrument: str
    reason: str  # See docstring above for the canonical reason vocabulary.
    timestamp: float = field(default_factory=time.time)


# =============================================================================
# A2A Events — agent-to-agent task delegation
# =============================================================================


@dataclass(frozen=True)
class A2ATaskSubmitted:
    """An agent requests a task from another running agent.

    The conductor routes the task to the target agent's inbox, persisted
    in the target's job state. The target picks it up on their next
    A2A-enabled sheet.
    """

    job_id: str
    sheet_num: int
    target_agent: str
    task_description: str
    context: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class A2ATaskRouted:
    """The conductor has delivered a task to the target agent's inbox.

    Confirms that the task is persisted and waiting for the target agent
    to process on their next relevant sheet.
    """

    job_id: str
    sheet_num: int
    source_agent: str
    target_agent: str
    task_id: str
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class A2ATaskCompleted:
    """A delegated task has been completed with artifacts.

    Results are routed back to the requesting agent's inbox. The requester
    picks them up on their next relevant sheet.
    """

    job_id: str
    sheet_num: int
    task_id: str
    artifacts: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class A2ATaskFailed:
    """A delegated task could not be fulfilled.

    The requesting agent is notified with the reason for failure so they
    can decide whether to retry, delegate elsewhere, or handle it themselves.
    """

    job_id: str
    sheet_num: int
    task_id: str
    reason: str
    timestamp: float = field(default_factory=time.time)


# =============================================================================
# Internal Events — dispatch coordination
# =============================================================================


@dataclass(frozen=True)
class DispatchRetry:
    """Internal signal to retry dispatch after a backpressure delay.

    When the baton encounters backpressure during dispatch, it schedules
    this event via the timer wheel rather than blocking.
    """

    # Identifies a per-job stagger wake. None remains the legacy/general wake.
    stagger_job_id: str | None = None
    # Registration generation prevents an old timer from clearing a reused ID.
    # Zero identifies a legacy scalar-stagger wake; None is a general retry.
    stagger_generation: int | None = None
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class CircuitBreakerRecovery:
    """Timer fired — check if a circuit-broken instrument can accept a probe.

    When a circuit breaker trips OPEN, the baton schedules this event via
    the timer wheel. On fire, the instrument transitions from OPEN to
    HALF_OPEN, allowing one probe request through. The next dispatch cycle
    picks up any PENDING sheets blocked by the dead-ended fallback chain.

    If the probe succeeds, the breaker closes. If it fails, the breaker
    reopens and a new recovery timer is scheduled with increased backoff.

    GH#169: Without this, sheets whose entire fallback chain is circuit-broken
    stay PENDING forever — the score appears RUNNING but is dead.
    """

    instrument: str
    timestamp: float = field(default_factory=time.time)


# =============================================================================
# Union type — the baton's inbox accepts any of these
# =============================================================================


@dataclass(frozen=True)
class LoopFactsReady:
    """Bounded file facts prefetched off the baton loop for one loop boundary."""

    job_id: str
    span: str
    request_id: int
    files: dict[str, FileFacts]
    error: str | None = None
    event_generation: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class SheetTriggerFired:
    job_id: str
    sheet_num: int
    outcome: Literal["success", "fail"]
    actions: tuple[TriggerAction, ...]
    chain_id: int
    dispatch_epoch: int
    event_generation: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class GotoRequested:
    job_id: str
    from_sheet: int
    to_sheet: int
    direction: Literal["forward", "backward", "same"]
    reset_sheets: tuple[int, ...]
    skipped_sheets: tuple[int, ...]
    event_generation: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class LoopIterating:
    job_id: str
    sheets: range
    index_name: str
    iteration: int
    cost_usd: float
    cost_uncertain: bool
    event_generation: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class LoopCompleted:
    job_id: str
    sheets: range
    index_name: str
    iterations: int
    reason: str
    event_generation: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class FlowRunFinished:
    job_id: str
    chain_id: int
    cursor: int
    exit_code: int | None
    timed_out: bool
    log_path: str | None
    error: str | None = None
    supervisor_pid: int | None = None
    reparented_orphans: int = 0
    event_generation: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class FlowConcertSubmitted:
    job_id: str
    chain_id: int
    cursor: int
    accepted: bool
    child_job_id: str | None
    message: str | None
    event_generation: int | None = field(default=None, kw_only=True)
    timestamp: float = field(default_factory=time.time)

BatonEvent = (
    SheetAttemptResult
    | SheetSkipped
    | SheetDispatched
    | RateLimitHit
    | RateLimitExpired
    | RetryDue
    | StaleCheck
    | FermataCheck
    | CronTick
    | JobTimeout
    | PacingComplete
    | EscalationNeeded
    | EscalationResolved
    | EscalationTimeout
    | PauseJob
    | ResumeJob
    | CancelJob
    | ConfigReloaded
    | ShutdownRequested
    | ProcessExited
    | ResourceAnomaly
    | InstrumentFallback
    | DispatchRetry
    | CircuitBreakerRecovery
    | A2ATaskSubmitted
    | A2ATaskRouted
    | A2ATaskCompleted
    | A2ATaskFailed
    | LoopFactsReady
    | FlowRunFinished
    | FlowConcertSubmitted
    | SheetTriggerFired
    | GotoRequested
    | LoopIterating
    | LoopCompleted
)


# =============================================================================
# EventBus integration — convert baton events to ObserverEvent format
# =============================================================================


def to_observer_event(event: BatonEvent) -> ObserverEvent:
    """Convert a BatonEvent to the ObserverEvent TypedDict format.

    The baton publishes events to the EventBus so that the dashboard,
    learning hub, and notification system can consume them. Baton events
    use the ``baton.*`` namespace to distinguish from legacy runner events.

    Returns a dict matching the ObserverEvent TypedDict shape:
    ``{job_id, sheet_num, event, data, timestamp}``
    """
    match event:
        case SheetTriggerFired():
            return {
                "job_id": event.job_id, "sheet_num": event.sheet_num,
                "event": "baton.flow.trigger_fired",
                "data": {"outcome": event.outcome, "chain_id": event.chain_id,
                         "dispatch_epoch": event.dispatch_epoch,
                         "actions": [action.model_dump(by_alias=True, exclude_none=True)
                                     for action in event.actions]},
                "timestamp": event.timestamp,
            }
        case FlowConcertSubmitted():
            return {
                "job_id": event.job_id, "sheet_num": 0,
                "event": "baton.flow.concert_submitted" if event.accepted
                else "baton.flow.concert_refused",
                "data": {"chain_id": event.chain_id, "child_job_id": event.child_job_id,
                         "message": event.message},
                "timestamp": event.timestamp,
            }
        case GotoRequested():
            return {
                "job_id": event.job_id, "sheet_num": event.from_sheet,
                "event": "baton.flow.goto_requested",
                "data": {"to_sheet": event.to_sheet, "direction": event.direction,
                         "reset_sheets": list(event.reset_sheets),
                         "skipped_sheets": list(event.skipped_sheets)},
                "timestamp": event.timestamp,
            }
        case LoopIterating():
            return {
                "job_id": event.job_id, "sheet_num": event.sheets.stop - 1,
                "event": "baton.flow.loop_iterating",
                "data": {"range": [event.sheets.start, event.sheets.stop - 1],
                         "index_name": event.index_name, "iteration": event.iteration,
                         "cost_usd": event.cost_usd,
                         "cost_uncertain": event.cost_uncertain},
                "timestamp": event.timestamp,
            }
        case LoopCompleted():
            return {
                "job_id": event.job_id, "sheet_num": event.sheets.stop - 1,
                "event": "baton.flow.loop_completed",
                "data": {"range": [event.sheets.start, event.sheets.stop - 1],
                         "index_name": event.index_name,
                         "iterations": event.iterations, "reason": event.reason},
                "timestamp": event.timestamp,
            }
        case SheetAttemptResult():
            return {
                "job_id": event.job_id,
                "sheet_num": event.sheet_num,
                "event": "baton.sheet.attempt_result",
                "data": {
                    "instrument": event.instrument_name,
                    "model": event.model_used,
                    "model_echo_status": event.model_echo_status,
                    "attempt": event.attempt,
                    "event_generation": event.event_generation,
                    "success": event.execution_success,
                    VALIDATION_PASS_RATE_KEY: event.validation_pass_rate,
                    "cost_usd": event.cost_usd,
                    "rate_limited": event.rate_limited,
                    "duration_seconds": event.duration_seconds,
                },
                "timestamp": event.timestamp,
            }

        case SheetSkipped():
            return {
                "job_id": event.job_id,
                "sheet_num": event.sheet_num,
                "event": "baton.sheet.skipped",
                "data": {
                    "reason": event.reason,
                    "event_generation": event.event_generation,
                },
                "timestamp": event.timestamp,
            }

        case RateLimitHit():
            return {
                "job_id": event.job_id,
                "sheet_num": event.sheet_num,
                "event": "baton.rate_limit.active",
                "data": {
                    "instrument": event.instrument,
                    "model": event.model,
                    "estimated_seconds": event.wait_seconds,
                },
                "timestamp": event.timestamp,
            }

        case RateLimitExpired():
            return {
                "job_id": "",
                "sheet_num": 0,
                "event": "baton.rate_limit.cleared",
                "data": {"instrument": event.instrument, "model": event.model},
                "timestamp": event.timestamp,
            }

        case RetryDue():
            return {
                "job_id": event.job_id,
                "sheet_num": event.sheet_num,
                "event": "baton.sheet.retry_scheduled",
                "data": {"event_generation": event.event_generation},
                "timestamp": event.timestamp,
            }

        case StaleCheck():
            return {
                "job_id": event.job_id,
                "sheet_num": event.sheet_num,
                "event": "baton.sheet.stale_check",
                "data": {"event_generation": event.event_generation},
                "timestamp": event.timestamp,
            }

        case FermataCheck():
            return {
                "job_id": event.job_id,
                "sheet_num": event.sheet_num,
                "event": "baton.sheet.fermata_check",
                "data": {"event_generation": event.event_generation},
                "timestamp": event.timestamp,
            }

        case CronTick():
            return {
                "job_id": "",
                "sheet_num": 0,
                "event": "baton.cron.fired",
                "data": {
                    "entry_name": event.entry_name,
                    "score_path": event.score_path,
                    "due_at": event.due_at,
                },
                "timestamp": event.timestamp,
            }

        case JobTimeout():
            return {
                "job_id": event.job_id,
                "sheet_num": 0,
                "event": "baton.job.timeout",
                "data": {"event_generation": event.event_generation},
                "timestamp": event.timestamp,
            }

        case PacingComplete():
            return {
                "job_id": event.job_id,
                "sheet_num": 0,
                "event": "baton.pacing.complete",
                "data": {"event_generation": event.event_generation},
                "timestamp": event.timestamp,
            }

        case EscalationNeeded():
            return {
                "job_id": event.job_id,
                "sheet_num": event.sheet_num,
                "event": "baton.fermata",
                "data": {
                    "reason": event.reason,
                    "options": event.options,
                    "event_generation": event.event_generation,
                },
                "timestamp": event.timestamp,
            }

        case EscalationResolved():
            return {
                "job_id": event.job_id,
                "sheet_num": event.sheet_num,
                "event": "baton.fermata.resolved",
                "data": {
                    "decision": event.decision,
                    "event_generation": event.event_generation,
                },
                "timestamp": event.timestamp,
            }

        case EscalationTimeout():
            return {
                "job_id": event.job_id,
                "sheet_num": event.sheet_num,
                "event": "baton.fermata.timeout",
                "data": {"event_generation": event.event_generation},
                "timestamp": event.timestamp,
            }

        case PauseJob():
            return {
                "job_id": event.job_id,
                "sheet_num": 0,
                "event": "baton.job.paused",
                "data": {
                    "reason": "user",
                    "event_generation": event.event_generation,
                },
                "timestamp": event.timestamp,
            }

        case ResumeJob():
            return {
                "job_id": event.job_id,
                "sheet_num": 0,
                "event": "baton.job.resumed",
                "data": {
                    "config_changed": event.new_config is not None,
                    "event_generation": event.event_generation,
                },
                "timestamp": event.timestamp,
            }

        case CancelJob():
            return {
                "job_id": event.job_id,
                "sheet_num": 0,
                "event": "baton.job.cancelled",
                "data": {"event_generation": event.event_generation},
                "timestamp": event.timestamp,
            }

        case ConfigReloaded():
            return {
                "job_id": event.job_id,
                "sheet_num": 0,
                "event": "baton.config.reloaded",
                "data": {"event_generation": event.event_generation},
                "timestamp": event.timestamp,
            }

        case ShutdownRequested():
            return {
                "job_id": "",
                "sheet_num": 0,
                "event": "baton.shutdown.requested",
                "data": {"graceful": event.graceful},
                "timestamp": event.timestamp,
            }

        case ProcessExited():
            return {
                "job_id": event.job_id,
                "sheet_num": event.sheet_num,
                "event": "baton.process.exited",
                "data": {
                    "pid": event.pid,
                    "exit_code": event.exit_code,
                    "event_generation": event.event_generation,
                },
                "timestamp": event.timestamp,
            }

        case ResourceAnomaly():
            return {
                "job_id": "",
                "sheet_num": 0,
                "event": "baton.resource.anomaly",
                "data": {
                    "severity": event.severity,
                    "metric": event.metric,
                    "value": event.value,
                },
                "timestamp": event.timestamp,
            }

        case InstrumentFallback():
            return {
                "job_id": event.job_id,
                "sheet_num": event.sheet_num,
                "event": "baton.instrument.fallback",
                "data": {
                    "from_instrument": event.from_instrument,
                    "to_instrument": event.to_instrument,
                    "reason": event.reason,
                },
                "timestamp": event.timestamp,
            }

        case DispatchRetry():
            return {
                "job_id": "",
                "sheet_num": 0,
                "event": "baton.dispatch.retry",
                "data": {},
                "timestamp": event.timestamp,
            }

        case CircuitBreakerRecovery():
            return {
                "job_id": "",
                "sheet_num": 0,
                "event": "baton.circuit_breaker.recovery",
                "data": {"instrument": event.instrument},
                "timestamp": event.timestamp,
            }

        case A2ATaskSubmitted():
            return {
                "job_id": event.job_id,
                "sheet_num": event.sheet_num,
                "event": "baton.a2a.task.submitted",
                "data": {
                    "target_agent": event.target_agent,
                    "task_description": event.task_description,
                },
                "timestamp": event.timestamp,
            }

        case A2ATaskRouted():
            return {
                "job_id": event.job_id,
                "sheet_num": event.sheet_num,
                "event": "baton.a2a.task.routed",
                "data": {
                    "source_agent": event.source_agent,
                    "target_agent": event.target_agent,
                    "task_id": event.task_id,
                },
                "timestamp": event.timestamp,
            }

        case A2ATaskCompleted():
            return {
                "job_id": event.job_id,
                "sheet_num": event.sheet_num,
                "event": "baton.a2a.task.completed",
                "data": {
                    "task_id": event.task_id,
                    "artifacts": event.artifacts,
                },
                "timestamp": event.timestamp,
            }

        case A2ATaskFailed():
            return {
                "job_id": event.job_id,
                "sheet_num": event.sheet_num,
                "event": "baton.a2a.task.failed",
                "data": {
                    "task_id": event.task_id,
                    "reason": event.reason,
                },
                "timestamp": event.timestamp,
            }

    # Unreachable — the match is exhaustive over the union type.
    # If a new event type is added to BatonEvent without a case here,
    # mypy will flag it via type narrowing.
    msg = f"Unknown baton event type: {type(event).__name__}"
    raise ValueError(msg)
