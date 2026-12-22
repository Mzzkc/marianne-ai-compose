"""Baton core — event inbox, main loop, and sheet registry.

The baton core is the event-driven execution heart of the conductor.
It processes events from five sources (musicians, timers, external
commands, observer, internal dispatch), maintains per-sheet execution
state, resolves ready sheets, and coordinates dispatch.

The main loop is simple by design::

    while not shutting_down:
        event = await inbox.get()
        handle(event)        # updates state
        dispatch_ready()     # dispatches sheets if state changed
        persist()            # save if dirty

Everything else — retry logic, rate limit management, cost enforcement —
is done inside event handlers, not in separate subsystems.

See: ``docs/plans/2026-03-26-baton-design.md`` for the full architecture.
"""

from __future__ import annotations

import asyncio
import math
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from marianne.daemon.baton.dispatch import DispatchConfig

from marianne.core.config.flow import LoopConfig, SheetTriggerConfig
from marianne.core.constants import RESET_TIME_MAXIMUM_WAIT_SECONDS, SHEET_NUM_KEY
from marianne.core.errors.classifier import UNKNOWN_RESET_TIME_WAIT_SECONDS
from marianne.core.errors.codes import ErrorCode
from marianne.core.flow_state import FlowState
from marianne.core.logging import get_logger
from marianne.daemon.baton.events import (
    MEMORY_CONFIG_ERROR,
    MEMORY_UNSUPPORTED,
    BatonEvent,
    CancelJob,
    CircuitBreakerRecovery,
    ConfigReloaded,
    CronTick,
    DispatchRetry,
    EscalationNeeded,
    EscalationResolved,
    EscalationTimeout,
    FlowConcertSubmitted,
    FlowRunFinished,
    InstrumentFallback,
    JobTimeout,
    LoopFactsReady,
    PacingComplete,
    PauseJob,
    ProcessExited,
    RateLimitExpired,
    RateLimitHit,
    ResourceAnomaly,
    ResumeJob,
    RetryDue,
    SheetAttemptResult,
    SheetDispatched,
    SheetSkipped,
    ShutdownRequested,
    StaleCheck,
)
from marianne.daemon.baton.flow import FlowEngine, FlowPlan
from marianne.daemon.baton.state import (
    _DISPATCHABLE_BATON_STATUSES,
    _TERMINAL_BATON_STATUSES,
    BatonSheetStatus,
    CircuitBreakerState,
    InstrumentState,
    SheetExecutionState,
)

_logger = get_logger("daemon.baton.core")

CronHandler = Callable[[CronTick], Awaitable[None]]


class ProfileAuthority(Protocol):
    """Anything that knows which instrument profiles are loaded and usable."""

    def loaded_profile_names(self) -> frozenset[str]:
        """Every instrument name that could be acquired right now."""
        ...


@dataclass
class _JobRecord:
    """Internal tracking for a registered job."""

    job_id: str
    sheets: dict[int, SheetExecutionState]
    dependencies: dict[int, list[int]]
    paused: bool = False
    user_paused: bool = False  # Tracks user-initiated pause (PauseJob)
    escalation_enabled: bool = False  # Enter fermata on exhaustion
    self_healing_enabled: bool = False  # Try healing on exhaustion
    pacing_active: bool = False  # Inter-sheet pacing delay in progress
    pacing_seconds: float = 0.0  # pause_between_sheets_seconds from config
    # Score-owned parallel policy. ``max_concurrent=None`` is reserved for
    # legacy low-level callers that historically used only the daemon-global
    # ceiling. Score-facing serial mode is represented explicitly as ``1``.
    max_concurrent: int | None = None
    fail_fast: bool = False
    stagger_delay_ms: int = 0
    completion_threshold_percent: float = 0.0
    # Always-unique private identity used inside one BatonCore process to
    # protect await/callback/timer seams from same-job-id ABA.
    registration_token: int = 0
    # Public custody identity for adapter-managed jobs. Direct low-level
    # registrations intentionally keep None for legacy event compatibility.
    event_generation: int | None = None
    # #201: workspace + config path for building a healing ErrorContext on
    # exhaustion (the baton drives self-healing off SheetState, which lacks
    # these). Set at register time; immutable for the job's lifetime.
    workspace: Path | None = None
    config_path: Path | None = None
    flow: FlowEngine | None = None
    created_at: float = field(default_factory=time.time)



def _usable_rate_limit_wait(stated: float | None) -> float:
    """The wait to hold a route for, from what an attempt reported.

    A wait that is missing, not finite or not positive is unknown, and an
    unknown wait is ``UNKNOWN_RESET_TIME_WAIT_SECONDS``: nothing bounds how
    often a sheet may wait on a limit, so retrying at once into a provider
    that has just refused is a loop, and an infinite wait is a block that
    never ends. A stated wait is kept, up to the cap every reset time has.
    """
    if stated is None or not math.isfinite(stated) or stated <= 0:
        return UNKNOWN_RESET_TIME_WAIT_SECONDS
    return min(stated, RESET_TIME_MAXIMUM_WAIT_SECONDS)


# The longest wait repeated refusals grow to when none states a longer one.
_REFUSAL_WAIT_MAX_SECONDS = 3600.0


class BatonCore:
    """The baton's event-driven execution core.

    Manages the event inbox, processes events, tracks sheet state
    across all jobs, resolves ready sheets, and coordinates dispatch.

    The baton does NOT own backend execution — it decides WHEN to
    dispatch, not HOW. Sheet execution is delegated to the musician
    (via dispatch callbacks registered by the conductor).

    Usage::

        baton = BatonCore()
        baton.register_job("j1", sheets, deps)

        # Run the main loop (blocks until shutdown)
        await baton.run()

        # Or process events manually (for testing)
        await baton.handle_event(some_event)
    """

    _DEFAULT_INSTRUMENT_CONCURRENCY: int = 4
    """Default max concurrent sheets per instrument when not specified."""

    _DEFAULT_MAX_HEALING: int = 1
    """Default maximum healing attempts before falling through."""

    _HEALING_TIMEOUT_SECONDS: float = 5.0
    """#201: hard cap on a self-healing cycle. Current remedies are sub-10ms
    (synchronous filesystem/regex), so this never fires for them; it enforces
    "remedies stay fast" as an invariant and bounds any future remedy that
    yields. If a remedy ever needs longer, that's the trigger to move healing
    off the inline event-handler path (deferred-task re-entry, see #133)."""

    def __init__(
        self,
        *,
        timer: Any | None = None,
        inbox: asyncio.Queue[BatonEvent] | None = None,
        cron_handler: CronHandler | None = None,
    ) -> None:
        """Initialize the baton core.

        Args:
            timer: Optional TimerWheel for scheduling retry delays.
                When None, retries are set to RETRY_SCHEDULED without
                actual timer events (tests or manual event injection).
            inbox: Optional pre-created event queue. When provided, allows
                the caller to share the queue with other components (e.g.,
                TimerWheel) before BatonCore is constructed. When None,
                a new queue is created.
        """
        self._inbox: asyncio.Queue[BatonEvent] = inbox or asyncio.Queue()
        self._jobs: dict[str, _JobRecord] = {}
        self._registration_token_counter: int = 0
        # Adapter-owned physical task authority. The core keeps this as an
        # injected probe so logical state transitions (notably fallback to
        # PENDING) cannot make a still-running musician look unstarted.
        self._active_execution_probe: Callable[[str, int], bool] | None = None
        self._instruments: dict[str, InstrumentState] = {}
        self._job_cost_limits: dict[str, float] = {}
        self._sheet_cost_limits: dict[tuple[str, int], float] = {}
        self._shutting_down = False
        self._running = False
        self._state_dirty = False
        self._timer = timer
        self._cron_handler = cron_handler

        # Active rate-limit timer handles per instrument. When a new
        # RateLimitHit arrives for an instrument that already has a pending
        # timer, the old timer is cancelled before scheduling the new one.
        # Without this, stale timers fire prematurely and cause wasted
        # dispatch→rate_limit→WAITING cycles.
        # Keyed by held route, ``(instrument, model)``; model is None for an
        # instrument-wide hold (GH #640), so a second model's limit never
        # replaces the first model's timer.
        self._rate_limit_timers: dict[tuple[str, str | None], Any] = {}
        # Route -> (least wait of its last refusal, monotonic end of that wait,
        # and when the attempts of that round could first begin).
        self._route_refusals: dict[tuple[str, str | None], tuple[float, float, float]] = {}

        # Active circuit breaker recovery timer handles per instrument.
        # When a circuit breaker trips OPEN, a recovery timer is scheduled.
        # On fire, the instrument transitions OPEN→HALF_OPEN for a probe.
        # GH#169: Without this, sheets blocked by all-OPEN fallback chains
        # stay PENDING forever.
        self._circuit_breaker_timers: dict[str, Any] = {}

        # Fallback event collection — side effects of event processing.
        # The adapter drains these after each event cycle and publishes
        # them to the EventBus for observability (dashboard, learning hub).
        self._fallback_events: list[InstrumentFallback] = []
        # Canonical skip transitions use the same drain-and-publish pattern,
        # including scheduler-created dependency/fail-fast skips.
        self._skip_events: list[SheetSkipped] = []

        # Who knows which instrument profiles are loaded and usable. None until
        # the adapter binds the backend pool; direct callers and bare cores keep
        # the baton's own registration as the voucher (#607).
        self._profile_authority: ProfileAuthority | None = None

        # Per-model concurrency limits from instrument profiles.
        # Keys: "instrument:model", values: max_concurrent.
        # Populated by set_model_concurrency() from instrument profiles.
        self._model_concurrency: dict[str, int] = {}

        # The route each in-flight attempt was dispatched on. A limited result
        # is charged to this route, not to the model name a backend echoes
        # back: a hold filed under another spelling would hold nothing and the
        # sheet would be dispatched into the limit again (GH #640).
        self._dispatched_routes: dict[tuple[str, int], tuple[str, str | None]] = {}

        # Each instrument profile's default model: the model of a sheet that
        # names none. A rate limit holds a model, so the baton must know which
        # model such a sheet runs (GH #640). Populated by sync_default_models().
        self._default_models: dict[str, str] = {}

        # #201: shared self-healing remedy registry, created lazily on the first
        # healing attempt (cheap, but only needed when self_healing is enabled).
        self._healing_registry: Any = None

        # Retry backoff configuration. These match RetryConfig's field defaults;
        # the manager overrides them via configure_retry() once per job/recovery
        # so score-level `retry:` settings are honored (#196). Jitter defaults
        # OFF here (= the historical no-jitter behavior, so bare-BatonCore tests
        # stay deterministic); production turns it ON by threading
        # RetryConfig.jitter (default True). _jitter_fn is injectable for
        # deterministic boundary tests.
        self._base_retry_delay: float = 10.0
        self._retry_exponential_base: float = 2.0
        self._max_retry_delay: float = 3600.0
        self._jitter: bool = False
        self._jitter_fn: Callable[[float, float], float] = random.uniform
        # Startup-failure floor (GH #470): a fast non-zero exit did no work.
        self._startup_failure_floor: float = 120.0
        self._startup_failure_window: float = 60.0

        # DispatchRetry coalescing (#222). DispatchRetry is a pure wake signal:
        # the loop runs dispatch_ready + completion checks after EVERY event, so
        # multiple queued copies are redundant. A failure cascade that wants to
        # wake the loop N times only needs one. This flag keeps at most one
        # DispatchRetry pending; it is cleared when the loop handles it.
        self._dispatch_retry_pending: bool = False

        # #340: one owned TimerHandle per job (plus the legacy scalar key).
        # Handles are cancelled on deregistration and guarded by registration
        # generation so stale timer events cannot affect a reused job ID.
        self._stagger_wake_handles: dict[str, Any] = {}
        # Per-job stagger custody. A shared InstrumentState timestamp would let
        # one score delay another score using the same provider.
        self._job_last_dispatch_at: dict[tuple[str, str], float] = {}

        # Inbox-depth observability (#222). The inbox is intentionally UNBOUNDED
        # — dropping a baton event (a completion, rate-limit hit, retry-due,
        # control command, ...) would strand a sheet or corrupt state, and the
        # self-enqueue sites run on the consumer task so a blocking bounded put
        # would deadlock. Instead of a hard cap we track the high-water mark so
        # a consumer stall (the only way the queue grows without bound) is
        # diagnosable before it can trend toward OOM.
        self._inbox_high_water: int = 0

    @property
    def inbox(self) -> asyncio.Queue[BatonEvent]:
        """The event inbox — put events here for the baton to process."""
        return self._inbox

    def set_cron_handler(self, handler: CronHandler) -> None:
        """Configure the async callback that receives recurring score ticks."""
        self._cron_handler = handler

    def enqueue_dispatch_retry(self) -> None:
        """Wake the event loop to run a dispatch / completion cycle.

        Coalesced (#222): at most one ``DispatchRetry`` is ever pending. When
        the loop is idle (blocked on ``inbox.get()``) the flag is clear, so this
        enqueues a fresh wake; while one is already queued, additional calls are
        no-ops because the pending wake already triggers a full dispatch +
        completion pass. Bounds cascade-driven wake accumulation to O(1).
        """
        if self._dispatch_retry_pending:
            return
        self._dispatch_retry_pending = True
        self._inbox.put_nowait(DispatchRetry())

    def observe_inbox_depth(self, depth: int) -> None:
        """Record the inbox depth seen by the consumer (#222 high-water mark)."""
        if depth > self._inbox_high_water:
            self._inbox_high_water = depth

    @property
    def is_running(self) -> bool:
        """Whether the main loop is currently running."""
        return self._running

    def drain_fallback_events(self) -> list[InstrumentFallback]:
        """Return and clear collected InstrumentFallback events.

        Called by the adapter after each event cycle to publish
        fallback events to the EventBus for observability.
        """
        events = list(self._fallback_events)
        self._fallback_events.clear()
        return events

    def drain_skip_events(self) -> list[SheetSkipped]:
        """Return and clear canonical sheet-skip observer events."""
        events = list(self._skip_events)
        self._skip_events.clear()
        return events

    def drain_flow_events(self) -> list[BatonEvent]:
        """Drain flow transitions after checkpoint persistence."""
        events: list[BatonEvent] = []
        for job in self._jobs.values():
            if job.flow is not None:
                events.extend(job.flow.drain_events())
        return events

    @property
    def job_count(self) -> int:
        """Number of registered jobs."""
        return len(self._jobs)

    @property
    def running_sheet_count(self) -> int:
        """Number of sheets currently in 'dispatched' status."""
        return sum(
            1
            for job in self._jobs.values()
            for sheet in job.sheets.values()
            if sheet.status == BatonSheetStatus.DISPATCHED
        )

    # =========================================================================
    # Instrument Registry
    # =========================================================================

    def register_instrument(self, name: str, *, max_concurrent: int = 4) -> InstrumentState:
        """Register an instrument for tracking.

        If already registered, returns the existing state (idempotent).

        Args:
            name: Instrument name (matches InstrumentProfile.name).
            max_concurrent: Maximum concurrent sheets on this instrument.

        Returns:
            The InstrumentState for the instrument.
        """
        if name in self._instruments:
            return self._instruments[name]

        state = InstrumentState(name=name, max_concurrent=max_concurrent)
        self._instruments[name] = state
        _logger.debug(
            "baton.instrument_registered",
            extra={"instrument": name, "max_concurrent": max_concurrent},
        )
        return state

    def set_model_concurrency(
        self,
        instrument: str,
        model: str,
        max_concurrent: int,
    ) -> None:
        """Set per-model concurrency limit from instrument profile data.

        Called during adapter initialization from loaded InstrumentProfiles.
        """
        key = f"{instrument}:{model}"
        self._model_concurrency[key] = max_concurrent

    def sync_model_concurrency(self, caps: dict[str, int]) -> dict[str, list[str]]:
        """Atomically replace the whole per-model cap map (#408).

        Boot-time population used per-key ``set_model_concurrency``; a config
        reload needs the full lifecycle: changed caps updated AND entries for
        profiles that disappeared REMOVED. The new map is built fully and the
        reference swapped in one step — dispatch reads a per-cycle snapshot
        copy (``build_dispatch_config``), so it never iterates a dict that is
        mutating under it.

        Args:
            caps: Complete desired map ``{"instrument:model": max_concurrent}``
                from the fresh profile set. Empty dict removes all caps.

        Returns:
            Diff actually applied: ``{"added": [...], "changed": [...],
            "removed": [...]}`` of "instrument:model" keys.
        """
        added = [k for k in caps if k not in self._model_concurrency]
        changed = [
            k
            for k, v in caps.items()
            if k in self._model_concurrency and self._model_concurrency[k] != v
        ]
        removed = [k for k in self._model_concurrency if k not in caps]
        self._model_concurrency = dict(caps)
        return {"added": added, "changed": changed, "removed": removed}

    def sync_default_models(self, defaults: dict[str, str]) -> None:
        """Replace the instrument → default model map (boot and profile reload).

        A sheet that names no model runs its profile's default. Without this
        map such a sheet's model is unknown and any hold on its instrument
        holds it (GH #640).
        """
        self._default_models = {name: model for name, model in defaults.items() if model}

    def route_model(self, instrument: str, model: str | None) -> str | None:
        """The model a route runs: the one named, else the profile default, else unknown."""
        # getattr guards against __new__-constructed instances in tests.
        defaults: dict[str, str] = getattr(self, "_default_models", {})
        return model or defaults.get(instrument)

    def _limited_model(self, event: SheetAttemptResult) -> str | None:
        """The model a limited result is charged to: the one the baton dispatched.

        Falls back to the backend's own report when this attempt's dispatch
        was not recorded (direct callers, a result for another instrument).
        """
        routes: dict[tuple[str, int], tuple[str, str | None]] = getattr(
            self, "_dispatched_routes", {}
        )
        dispatched = routes.get((event.job_id, event.sheet_num))
        if dispatched is not None and dispatched[0] == event.instrument_name:
            return dispatched[1] or event.model_used
        return event.model_used

    def _refusal_wait(self, instrument: str, model: str | None, stated: float | None) -> float:
        """The wait for one more refusal on a route: the stated one, or longer.

        Nothing else bounds how often a sheet may wait on a limit, so a message
        nobody could read, or one read wrongly, would have the provider asked
        at the same short interval for days. The first refusal waits what it
        stated, or 60 s. Each one that arrives after that wait ran out, with no
        answer in between (see ``_route_answered``), waits at least twice as
        long, up to an hour. A longer stated wait stands.
        Refusals that arrive while a wait is running are reports of the same
        limit and count once. A route starts over when no refusal comes within
        an hour of its last wait's end.
        """
        wait = _usable_rate_limit_wait(stated)
        refusals = getattr(self, "_route_refusals", {})
        route = (instrument, model or None)
        now = time.monotonic()
        last = refusals.get(route)
        if last is None or now - last[1] > _REFUSAL_WAIT_MAX_SECONDS:
            refusals[route] = (min(wait, _REFUSAL_WAIT_MAX_SECONDS), now + wait, now)
            return wait
        least, until, asked_from = last
        if now >= until:
            # 0 after an answer: this refusal is a first one again.
            least = min(2 * least or wait, _REFUSAL_WAIT_MAX_SECONDS)
            wait = max(wait, least)
            asked_from = until
        refusals[route] = (least, max(until, now + wait), asked_from)
        return wait

    def _route_answered(self, instrument: str, model: str | None, duration: float) -> None:
        """A route did work: its next refusal is a first one.

        Only if the attempt began after the wait before the last refusal ran
        out: then the provider served one attempt while it refused another (a
        busy route, not a spent account). One that began earlier says nothing
        about the refusals since.
        """
        refusals = getattr(self, "_route_refusals", {})
        began = time.monotonic() - duration
        route = (instrument, model or None)
        if route in refusals and began >= refusals[route][2]:
            refusals[route] = (0.0, *refusals[route][1:])

    def _forget_refusals(self, instrument: str, model: str | None = None) -> None:
        """Start over on a route an operator cleared, or on all of an instrument's."""
        refusals = getattr(self, "_route_refusals", {})
        for route in [r for r in refusals if r[0] == instrument and model in (None, r[1])]:
            del refusals[route]

    def _models_differ(self, instrument: str, one: str | None, other: str | None) -> bool:
        """Whether two routes on one instrument are known to run different models."""
        first = self.route_model(instrument, one)
        second = self.route_model(instrument, other)
        return first is not None and second is not None and first != second

    def route_limited(self, instrument: str, model: str | None) -> bool:
        """Whether a rate limit holds this route right now (GH #640)."""
        inst = self._instruments.get(instrument)
        return inst is not None and inst.route_limited(self.route_model(instrument, model))

    def route_hold_expires_at(self, instrument: str, model: str | None) -> float | None:
        """Monotonic time the route's rate-limit hold ends; None when nothing holds it."""
        inst = self._instruments.get(instrument)
        if inst is None:
            return None
        return inst.route_hold_expires_at(self.route_model(instrument, model))

    def model_concurrency_snapshot(self) -> dict[str, int]:
        """Copy of the live per-model cap map (for status exposure, #408)."""
        return dict(self._model_concurrency)

    def get_instrument_state(self, name: str) -> InstrumentState | None:
        """Get the tracking state for a specific instrument."""
        return self._instruments.get(name)

    def set_active_execution_probe(
        self,
        probe: Callable[[str, int], bool] | None,
    ) -> None:
        """Set the physical musician-liveness authority used by transitions."""
        self._active_execution_probe = probe

    def get_job_generation(self, job_id: str) -> int | None:
        """Return the public event generation for a live managed job."""
        job = self._jobs.get(job_id)
        return job.event_generation if job is not None else None

    def get_job_registration_token(self, job_id: str) -> int | None:
        """Return the always-unique private identity of a live registration."""
        job = self._jobs.get(job_id)
        return job.registration_token if job is not None else None

    def is_job_registration_current(self, job_id: str, token: int) -> bool:
        """Whether ``job_id`` still denotes the captured private identity."""
        job = self._jobs.get(job_id)
        return job is not None and job.registration_token == token

    def _event_generation_is_current(
        self,
        job_id: str,
        event_generation: int | None,
        *,
        event_type: str,
    ) -> bool:
        """Whether a delayed/result event owns the live registration.

        Managed adapter registrations always have an integer public generation
        and require an exact match. Direct legacy registrations have no public
        generation and accept generation-less events while that record is live.
        """
        job = self._jobs.get(job_id)
        if job is None:
            return False
        current = event_generation == job.event_generation
        if not current:
            _logger.warning(
                "baton.event.stale_registration",
                extra={
                    "event_type": event_type,
                    "job_id": job_id,
                    "event_generation": event_generation,
                    "current_generation": job.event_generation,
                },
            )
        return current

    def set_profile_authority(self, authority: ProfileAuthority | None) -> None:
        """Bind (or unbind) the source of truth for which profiles are loaded.

        The backend pool refuses an instrument its registry does not hold, so a
        fallback is only worth choosing while the pool could acquire it (#607).
        """
        self._profile_authority = authority

    def build_dispatch_config(
        self,
        *,
        max_concurrent_sheets: int = 10,
        stagger_delay_ms: int = 0,
        active_executions: dict[tuple[str, int], tuple[str, str | None]] | None = None,
    ) -> DispatchConfig:
        """Build a DispatchConfig from the current instrument state.

        This bridges the gap between the baton's instrument tracking
        and the dispatch logic's configuration needs. Called before
        each dispatch cycle.

        Args:
            max_concurrent_sheets: Global concurrency ceiling.

        Returns:
            DispatchConfig with rate-limited instruments, open circuit
            breakers, and per-instrument concurrency limits derived
            from the current InstrumentState.
        """
        # Deferred import to break circular dependency
        # (dispatch.py imports BatonCore at runtime)
        from marianne.daemon.baton.dispatch import DispatchConfig  # noqa: N814

        rate_limited: set[str] = set()
        limited_models: dict[str, frozenset[str]] = {}
        open_breakers: set[str] = set()
        concurrency: dict[str, int] = {}

        for name, inst in self._instruments.items():
            if inst.rate_limited:
                rate_limited.add(name)
            if inst.model_holds:
                limited_models[name] = frozenset(inst.model_holds)
            if inst.circuit_breaker == CircuitBreakerState.OPEN:
                open_breakers.add(name)
            concurrency[name] = inst.max_concurrent

        return DispatchConfig(
            max_concurrent_sheets=max_concurrent_sheets,
            profile_loaded=(
                self._profile_authority.loaded_profile_names()
                if self._profile_authority is not None
                else None
            ),
            instrument_concurrency=concurrency,
            model_concurrency=dict(self._model_concurrency),
            rate_limited_instruments=rate_limited,
            rate_limited_models=limited_models,
            default_models=dict(self._default_models),
            open_circuit_breakers=open_breakers,
            stagger_delay_ms=stagger_delay_ms,
            active_executions=active_executions,
            job_max_concurrent={
                job_id: job.max_concurrent
                for job_id, job in self._jobs.items()
                if job.max_concurrent is not None
            },
            job_stagger_delay_ms={
                job_id: job.stagger_delay_ms
                for job_id, job in self._jobs.items()
                if job.stagger_delay_ms > 0
            },
        )

    def set_job_cost_limit(self, job_id: str, max_cost_usd: float) -> None:
        """Set a per-job cost limit. The baton pauses the job when exceeded.

        Args:
            job_id: The job to set the limit for.
            max_cost_usd: Maximum total cost in USD.
        """
        self._job_cost_limits[job_id] = max_cost_usd

    def get_job_pause_reason(self, job_id: str) -> str:
        """Return a human-readable reason why a job is paused.

        Returns "not_paused" if the job isn't paused or isn't registered.
        """
        job = self._jobs.get(job_id)
        if job is None or not job.paused:
            return "not_paused"
        if job.user_paused:
            return "user_initiated"
        limit = self._job_cost_limits.get(job_id)
        if limit is not None:
            total_cost = sum(s.total_cost_usd for s in job.sheets.values())
            if total_cost >= limit:
                return "cost_limit_exceeded"
        if any(s.status == BatonSheetStatus.FERMATA for s in job.sheets.values()):
            return "escalation_needed"
        return "internal"

    def get_rate_limited_instruments(self) -> set[str]:
        """Get the names of instruments held as a whole by a rate limit.

        An instrument with a hold on one of its models is not in this set: its
        other models still run. ``route_limited`` answers for a route.
        """
        return {name for name, inst in self._instruments.items() if inst.rate_limited}

    def clear_instrument_rate_limit(
        self,
        instrument: str | None = None,
    ) -> int:
        """Clear rate limit state on one or all instruments.

        Resets ``rate_limited`` to ``False`` and ``rate_limit_expires_at``
        to ``None``, and drops every hold on one of the instrument's models
        (GH #640).  Also moves any WAITING sheets on the cleared
        instrument(s) back to PENDING so they can be re-dispatched.

        Args:
            instrument: Instrument name to clear (every hold on it), an
                ``instrument:model`` route to clear that one model's hold, or
                ``None`` for all.

        Returns:
            Number of instruments (or single routes) whose rate limit was cleared.
        """
        cleared = 0
        if instrument is not None and instrument not in self._instruments:
            # ``instrument:model``, the name status shows for a held model
            # (GH #640): clear that one hold and leave the instrument's others.
            # A registered instrument whose own name has a colon never gets
            # here: its name is tried as an instrument first.
            return self._clear_route_hold(instrument)
        if instrument is not None:
            # Specific instrument — look it up. If not found, targets is
            # empty (return 0). Previously, missing instruments fell through
            # to clear-all — F-200 bug found by Breakpoint M3.
            # Uses `is not None` (not truthiness) to prevent empty string
            # from falling through to clear-all — F-201 (same bug class).
            inst = self._instruments.get(instrument)
            targets = [inst] if inst is not None else []
        else:
            # None → clear all instruments
            targets = list(self._instruments.values())
        for inst in targets:
            self._cancel_rate_limit_timers(inst.name)
            self._forget_refusals(inst.name)
            if inst.rate_limited or inst.model_holds:
                inst.rate_limited = False
                inst.rate_limit_expires_at = None
                inst.model_holds.clear()
                cleared += 1
                # Move WAITING sheets on this instrument back to PENDING
                for job in self._jobs.values():
                    for sheet in job.sheets.values():
                        if (
                            sheet.status == BatonSheetStatus.WAITING
                            and sheet.instrument_name == inst.name
                        ):
                            sheet.status = BatonSheetStatus.PENDING
        if cleared > 0:
            self._state_dirty = True
        # An operator clearing ALL limits expects every rate-limit WAITING
        # sheet to move, including one stranded on a never-limited instrument
        # by an older conductor's fallback race.
        if instrument is None:
            self._release_stranded_waiting_sheets()
        return cleared

    def _cancel_rate_limit_timers(self, instrument: str, model: str | None = None) -> None:
        """Cancel the expiry timers of holds an operator has just cleared.

        Every timer on ``instrument``, or with ``model`` that one model's. A
        timer left behind would fire into whatever block the route holds next.
        """
        # getattr guards against __new__-constructed instances in tests.
        timers = getattr(self, "_rate_limit_timers", None)
        if not timers:
            return
        timer = getattr(self, "_timer", None)
        for key in [k for k in timers if k[0] == instrument and model in (None, k[1])]:
            handle = timers.pop(key)
            if timer is not None:
                timer.cancel(handle)

    def _clear_route_hold(self, route: str) -> int:
        """Clear the hold on one model, named ``instrument:model``. Returns 0 or 1.

        Instrument and model names may both contain colons, so every split of
        the label is tried against the registered instruments.
        """
        for cut in [i for i, ch in enumerate(route) if ch == ":"]:
            inst = self._instruments.get(route[:cut])
            model = route[cut + 1:]
            if inst is None or model not in inst.model_holds:
                continue
            del inst.model_holds[model]
            self._cancel_rate_limit_timers(inst.name, model)
            self._forget_refusals(inst.name, model)
            for job in self._jobs.values():
                for sheet in job.sheets.values():
                    if (
                        sheet.status == BatonSheetStatus.WAITING
                        and sheet.instrument_name == inst.name
                        and not self.route_limited(inst.name, sheet.model)
                    ):
                        sheet.status = BatonSheetStatus.PENDING
            self._state_dirty = True
            return 1
        return 0

    def get_open_circuit_breakers(self) -> set[str]:
        """Get the set of instruments with open circuit breakers.

        Used by dispatch logic to skip unhealthy instruments.
        """
        return {
            name
            for name, inst in self._instruments.items()
            if inst.circuit_breaker == CircuitBreakerState.OPEN
        }

    def _auto_register_instruments(self, sheets: dict[int, SheetExecutionState]) -> None:
        """Auto-register instruments for any sheets using untracked instruments.

        Registers both primary instruments and all fallback chain instruments
        upfront so they are available when a sheet falls back at runtime.
        Without this, fallback advancement changes the sheet's instrument_name
        but the baton never registers the new instrument, leaving the sheet
        permanently undispatchable (GH#170).
        """
        for sheet in sheets.values():
            name = sheet.instrument_name or ""
            if name and name not in self._instruments:
                self.register_instrument(
                    name,
                    max_concurrent=self._DEFAULT_INSTRUMENT_CONCURRENCY,
                )
            for fb in sheet.fallback_chain:
                if fb and fb not in self._instruments:
                    self.register_instrument(
                        fb,
                        max_concurrent=self._DEFAULT_INSTRUMENT_CONCURRENCY,
                    )

    def _ensure_instrument_registered(self, name: str) -> None:
        """Register an instrument if not already tracked.

        Safety net for any code path that advances an instrument fallback
        at runtime without going through job registration.
        """
        if name and name not in self._instruments:
            self.register_instrument(
                name,
                max_concurrent=self._DEFAULT_INSTRUMENT_CONCURRENCY,
            )

    def _update_instrument_on_success(self, instrument_name: str) -> None:
        """Record a successful execution on an instrument."""
        inst = self._instruments.get(instrument_name)
        if inst is not None:
            inst.record_success()

    def _update_instrument_on_failure(self, instrument_name: str) -> None:
        """Record a failed execution on an instrument.

        If the failure trips the circuit breaker (CLOSED→OPEN or
        HALF_OPEN→OPEN), schedules a recovery timer so the breaker
        can probe again after a backoff delay. GH#169.
        """
        inst = self._instruments.get(instrument_name)
        if inst is not None:
            was_not_open = inst.circuit_breaker != CircuitBreakerState.OPEN
            inst.record_failure()
            if was_not_open and inst.circuit_breaker == CircuitBreakerState.OPEN:
                self._schedule_circuit_breaker_recovery(instrument_name, inst)

    @staticmethod
    def _is_instrument_failure(event: SheetAttemptResult) -> bool:
        """Whether a failed attempt is charged to the instrument it was dispatched to.

        A memory configuration refusal (GH #572) is not: the instrument never ran and no
        other instrument could deliver the attachment, so it is a fact about the score
        and the conductor's configuration, not a health signal. The paths that end an
        attempt before the terminal ``MEMORY_CONFIG_ERROR`` branch (a queued skip,
        ``on_fail``) ask this first; so must any path added above that branch.
        """
        return not event.execution_success and event.error_classification != MEMORY_CONFIG_ERROR

    def _schedule_circuit_breaker_recovery(
        self, instrument_name: str, inst: InstrumentState
    ) -> None:
        """Schedule a timer to probe a circuit-broken instrument.

        Uses exponential backoff: 30s base, doubles per failure beyond
        the threshold, capped at 300s. Mirrors the rate limit timer
        pattern (schedule → fire → recover → dispatch).

        GH#169: Without this, an instrument stuck in OPEN blocks all
        sheets targeting it forever.
        """
        excess = max(0, inst.consecutive_failures - inst.circuit_breaker_threshold)
        delay = min(30.0 * (2**excess), 300.0)
        inst.circuit_breaker_recovery_at = time.monotonic() + delay

        if self._timer is not None:
            # Cancel any existing recovery timer for this instrument
            old_handle = self._circuit_breaker_timers.pop(instrument_name, None)
            if old_handle is not None:
                self._timer.cancel(old_handle)

            event = CircuitBreakerRecovery(instrument=instrument_name)
            handle = self._timer.schedule(delay, event)
            self._circuit_breaker_timers[instrument_name] = handle
            _logger.info(
                "baton.circuit_breaker.recovery_scheduled",
                extra={
                    "instrument": instrument_name,
                    "delay_seconds": delay,
                    "consecutive_failures": inst.consecutive_failures,
                },
            )

    def _handle_circuit_breaker_recovery(self, event: CircuitBreakerRecovery) -> None:
        """Timer fired — transition instrument from OPEN to HALF_OPEN.

        HALF_OPEN allows one probe request through. If it succeeds,
        the breaker closes. If it fails, it reopens with a longer
        backoff (handled by _update_instrument_on_failure).

        The dispatch cycle runs after every event, so PENDING sheets
        blocked by this instrument will be picked up automatically.
        """
        # Clean up timer handle
        self._circuit_breaker_timers.pop(event.instrument, None)

        inst = self._instruments.get(event.instrument)
        if inst is None:
            return

        if inst.circuit_breaker != CircuitBreakerState.OPEN:
            return  # Already recovered via another path

        inst.circuit_breaker = CircuitBreakerState.HALF_OPEN
        inst.circuit_breaker_recovery_at = None
        self._state_dirty = True
        _logger.info(
            "baton.circuit_breaker.half_open",
            extra={
                "instrument": event.instrument,
                "consecutive_failures": inst.consecutive_failures,
            },
        )

    def _check_job_cost_limit(self, job_id: str) -> None:
        """Check if a job has exceeded its cost limit and pause if so."""
        limit = self._job_cost_limits.get(job_id)
        if limit is None:
            return

        job = self._jobs.get(job_id)
        if job is None:
            return

        total_cost = sum(s.total_cost_usd for s in job.sheets.values())
        if total_cost > limit:
            job.paused = True
            self._state_dirty = True
            _logger.warning(
                "baton.job.cost_limit_exceeded",
                extra={
                    "job_id": job_id,
                    "total_cost": total_cost,
                    "limit": limit,
                },
            )

    def set_sheet_cost_limit(self, job_id: str, sheet_num: int, max_cost_usd: float) -> None:
        """Set a per-sheet cost limit. The baton fails the sheet when exceeded.

        Args:
            job_id: The job containing the sheet.
            sheet_num: The sheet number.
            max_cost_usd: Maximum cost in USD for this sheet.
        """
        self._sheet_cost_limits[(job_id, sheet_num)] = max_cost_usd

    def _check_sheet_cost_limit(
        self, job_id: str, sheet_num: int, sheet: SheetExecutionState
    ) -> bool:
        """Check if a sheet has exceeded its cost limit.

        Returns:
            True if the sheet exceeded its cost limit and was failed.
        """
        limit = self._sheet_cost_limits.get((job_id, sheet_num))
        if limit is None:
            return False

        if sheet.total_cost_usd > limit:
            self._fail_sheet(
                job_id,
                sheet,
                sheet.error_code or ErrorCode.UNKNOWN.value,
                sheet.error_message
                or f"Sheet cost ${sheet.total_cost_usd:.2f} exceeded limit ${limit:.2f}",
            )
            self._state_dirty = True
            _logger.warning(
                "baton.sheet.cost_limit_exceeded",
                extra={
                    "job_id": job_id,
                    SHEET_NUM_KEY: sheet_num,
                    "total_cost": sheet.total_cost_usd,
                    "limit": limit,
                },
            )
            return True
        return False

    def configure_retry(
        self,
        *,
        base_delay: float | None = None,
        exponential_base: float | None = None,
        max_delay: float | None = None,
        jitter: bool | None = None,
        jitter_fn: Callable[[float, float], float] | None = None,
        startup_failure_floor: float | None = None,
        startup_failure_window: float | None = None,
    ) -> None:
        """Configure per-job retry backoff (#196).

        Threaded once from the manager out of the score's ``RetryConfig`` (at
        registration and recovery) so score-level ``retry:`` settings reach the
        scheduler instead of the hardcoded defaults. Backoff params are
        BatonCore-level (one set per active job) — distinct from the per-sheet
        ``max_retries``. Only non-None args override, so partial reconfiguration
        and the constructor defaults both work. ``jitter_fn`` is injectable for
        deterministic boundary tests; production uses ``random.uniform``.
        """
        if base_delay is not None:
            self._base_retry_delay = base_delay
        if exponential_base is not None:
            self._retry_exponential_base = exponential_base
        if max_delay is not None:
            self._max_retry_delay = max_delay
        if jitter is not None:
            self._jitter = jitter
        if jitter_fn is not None:
            self._jitter_fn = jitter_fn
        if startup_failure_floor is not None:
            self._startup_failure_floor = startup_failure_floor
        if startup_failure_window is not None:
            self._startup_failure_window = startup_failure_window

    def _last_attempt_was_startup_failure(self, sheet: SheetExecutionState) -> bool:
        """Did the most recent attempt exit non-zero without doing any work?

        True when the last recorded attempt failed, was not a timeout, signal
        kill or rate limit, and lasted no longer than the startup window. A
        harness that cannot boot (locked local store, session not found,
        provider refused at launch) looks exactly like this, and retrying it
        every thirty seconds only burns the budget inside the outage.
        """
        history = getattr(sheet, "attempt_history", None) or []
        if not history:
            return False
        last = history[-1]
        if last.get("success"):
            return False
        if last.get("exit_reason") in ("timeout", "signal"):
            return False
        if last.get("error_classification") in ("RATE_LIMITED", "INSTRUMENT_UNAVAILABLE"):
            return False
        try:
            duration = float(last.get("duration_seconds") or 0.0)
        except (TypeError, ValueError):
            return False
        return duration <= self._startup_failure_window

    def calculate_retry_delay(self, attempt: int) -> float:
        """Calculate retry delay using exponential backoff (#196: optional jitter).

        Args:
            attempt: 0-based attempt index (0 = first retry).

        Returns:
            Delay in seconds, clamped to ``_max_retry_delay``. When jitter is
            enabled, EQUAL jitter is applied: ``raw/2 + U(0, raw/2)`` — the floor
            of ``raw/2`` preserves at least half the exponential backoff (unlike
            full jitter, which can collapse to ~0 and hammer a recovering API),
            while the spread across ``[raw/2, raw]`` desynchronizes a thundering
            herd of simultaneously-failing fan-out sheets. This is the ONLY
            backoff path; authoritative rate-limit waits are scheduled
            separately and never jittered.
        """
        delay = self._base_retry_delay * (self._retry_exponential_base**attempt)
        delay = min(delay, self._max_retry_delay)
        if self._jitter:
            half = delay / 2
            delay = half + self._jitter_fn(0, half)
        return delay

    def _schedule_retry(self, job_id: str, sheet_num: int, sheet: SheetExecutionState) -> None:
        """Schedule a retry via the timer wheel with backoff delay.

        Sets the sheet to RETRY_SCHEDULED. If a timer wheel is available,
        schedules a RetryDue event. Otherwise, the sheet sits in
        RETRY_SCHEDULED until a RetryDue is manually injected.

        The backoff delay is based on the number of normal attempts so far.
        """
        sheet.status = BatonSheetStatus.RETRY_SCHEDULED
        self._state_dirty = True

        attempt_index = max(0, sheet.normal_attempts - 1)
        delay = self.calculate_retry_delay(attempt_index)
        startup_failure = self._last_attempt_was_startup_failure(sheet)
        if startup_failure and delay < self._startup_failure_floor:
            delay = self._startup_failure_floor

        if self._timer is not None:
            job = self._jobs.get(job_id)
            if job is None:
                return
            event = RetryDue(
                job_id=job_id,
                sheet_num=sheet_num,
                event_generation=job.event_generation,
                dispatch_epoch=sheet.dispatch_epoch,
            )
            self._timer.schedule(delay, event)
            sheet.next_retry_at = time.monotonic() + delay
            _logger.info(
                "baton.retry.scheduled",
                extra={
                    "job_id": job_id,
                    SHEET_NUM_KEY: sheet_num,
                    "delay_seconds": delay,
                    "attempt": sheet.normal_attempts,
                    "startup_failure": startup_failure,
                },
            )

    async def _run_healing(
        self, sheet_num: int, sheet: SheetExecutionState, job: _JobRecord
    ) -> Any:
        """#201: run the self-healing coordinator for an exhausted sheet.

        Returns the ``HealingReport``, or ``None`` on timeout/error — the caller
        treats ``None`` as "not healed" and falls through to escalation
        (fail-safe: a healing failure must never silently schedule a retry).
        """
        if self._healing_registry is None:
            from marianne.healing.registry import create_default_registry

            self._healing_registry = create_default_registry()

        from marianne.healing.context import ErrorContext
        from marianne.healing.coordinator import SelfHealingCoordinator

        ctx = ErrorContext.from_sheet_state(
            sheet,
            sheet_num,
            workspace=job.workspace,
            config_path=job.config_path,
        )
        # Fresh coordinator per heal: the baton's sheet.healing_attempts is the
        # authoritative cap, so a fresh instance sidesteps the coordinator's
        # per-instance counter colliding across sheets. auto_confirm=False keeps
        # SUGGESTED remedies skipped in the headless daemon; AUTOMATIC remedies
        # are diagnosis-gated.
        coordinator = SelfHealingCoordinator(self._healing_registry)
        try:
            return await asyncio.wait_for(coordinator.heal(ctx), self._HEALING_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001 — fail-safe: any heal failure → no retry
            _logger.warning(
                "baton.healing.error",
                extra={SHEET_NUM_KEY: sheet_num, "error": str(exc)},
            )
            return None

    def _wait_for_earliest_rate_limit(self, job_id: str, sheet: SheetExecutionState) -> bool:
        """Park an exhausted sheet WAITING on the chain entry that frees first (GH #542).

        Considers every entry of the sheet's chain (the primary, each
        fallback, and the current instrument). Entries whose instrument is
        rate-limited with a future expiry are candidates; the earliest wins.
        The sheet is rebound to it with a fresh budget, so the
        ``RateLimitExpired`` timer already scheduled for that instrument
        returns it to PENDING on the right entry.

        Returns True when the sheet was parked, False when no entry is
        waitable (the caller then continues its ordinary exhaustion path).
        """
        now = time.monotonic()
        # Each entry is a route: the hold on one model of an instrument says
        # nothing about the instrument's other models (GH #640).
        entries: list[tuple[str, str | None]] = []
        if sheet.primary_identity is not None and sheet.primary_identity.name:
            entries.append((sheet.primary_identity.name, sheet.primary_identity.model))
        for idx, name in enumerate(sheet.fallback_chain):
            entry_model = (
                sheet.fallback_configs[idx].get("model")
                if idx < len(sheet.fallback_configs)
                else None
            )
            entries.append((name, str(entry_model) if entry_model is not None else None))
        # A capacity or balance move promotes an authored entry to the head of
        # the live layout, where neither list above names it. Instrument names
        # used to cover that; routes do not, so the route the sheet stands on
        # is a candidate in its own right.
        standing = (sheet.instrument_name or "", sheet.model)
        stands_apart = bool(standing[0]) and standing not in entries
        if stands_apart:
            expiry = self.route_hold_expires_at(*standing)
            if expiry is not None and expiry > now and all(
                (other := self.route_hold_expires_at(name, entry_model)) is None
                or other <= now
                or expiry <= other
                for name, entry_model in entries
            ):
                from_instrument = sheet.instrument_name or ""
                sheet.normal_attempts = 0
                sheet.completion_attempts = 0
                sheet.status = BatonSheetStatus.WAITING
                sheet.clear_dispatch_block()
                self._state_dirty = True
                _logger.warning(
                    "baton.sheet.waiting_for_stated_reset",
                    extra={
                        "job_id": job_id,
                        SHEET_NUM_KEY: sheet.sheet_num,
                        "from_instrument": from_instrument,
                        "instrument": from_instrument,
                        "model": sheet.model,
                        "wait_seconds": round(expiry - now, 1),
                    },
                )
                return True
        best_pos: int | None = None
        best_name = ""
        best_expiry = 0.0
        for pos, (name, entry_model) in enumerate(entries):
            expiry = self.route_hold_expires_at(name, entry_model)
            if expiry is None or expiry <= now:
                continue
            if best_pos is None or expiry < best_expiry:
                best_pos, best_name, best_expiry = pos, name, expiry
        if best_pos is None:
            return False

        has_primary = sheet.primary_identity is not None and bool(sheet.primary_identity.name)
        from_instrument = sheet.instrument_name or ""
        if has_primary and best_pos == 0:
            sheet.current_instrument_index = 0
            sheet.restore_primary_identity()
        else:
            chain_pos = best_pos - 1 if has_primary else best_pos
            sheet.current_instrument_index = chain_pos + 1
            sheet.instrument_name = best_name
            sheet.model = (
                sheet.fallback_configs[chain_pos].get("model")
                if chain_pos < len(sheet.fallback_configs)
                else None
            )
            sheet.instrument_model = sheet.model
        sheet.normal_attempts = 0
        sheet.completion_attempts = 0
        sheet.status = BatonSheetStatus.WAITING
        sheet.clear_dispatch_block()
        self._state_dirty = True
        _logger.warning(
            "baton.sheet.waiting_for_stated_reset",
            extra={
                "job_id": job_id,
                SHEET_NUM_KEY: sheet.sheet_num,
                "from_instrument": from_instrument,
                "instrument": best_name,
                "wait_seconds": round(best_expiry - now, 1),
            },
        )
        return True

    async def _handle_exhaustion(
        self, job_id: str, sheet_num: int, sheet: SheetExecutionState
    ) -> None:
        """Handle retry/completion budget exhaustion.

        The decision tree when a budget is exhausted:
        1. Instrument fallback available → advance to next instrument
        2. Self-healing enabled → schedule a healing attempt
        3. Escalation enabled → enter FERMATA (pause job, await decision)
        4. Normal retries still available → schedule a normal retry (last resort)
        5. Neither → FAILED (propagate to dependents)

        Path 4 matters when completion budget exhausts but normal retries
        remain. Targeted recovery (fallback, healing, escalation) is tried
        first because a fresh retry on the same instrument after completion
        exhaustion usually produces the same partial output. The composer's
        max_retries budget is honored as a safety net after targeted paths
        are exhausted.
        """
        job = self._jobs.get(job_id)
        if job is None:
            self._set_sheet_terminal_status(job_id, sheet, BatonSheetStatus.FAILED)
            sheet.clear_dispatch_block()
            sheet.error_message = f"Job '{job_id}' not found during exhaustion handling"
            sheet.error_code = ErrorCode.UNKNOWN.value
            self._state_dirty = True
            return

        # Path 1: Instrument fallback — try the next instrument in the chain.
        # Each fallback instrument gets a fresh retry budget.
        if sheet.has_fallback_available:
            from_instrument = sheet.instrument_name or ""
            reason = self._derive_fallback_reason(sheet)
            to_instrument = sheet.advance_fallback(reason)
            if to_instrument is not None:
                self._ensure_instrument_registered(to_instrument)
                sheet.status = BatonSheetStatus.PENDING
                self._state_dirty = True
                self._fallback_events.append(
                    InstrumentFallback(
                        job_id=job_id,
                        sheet_num=sheet_num,
                        from_instrument=from_instrument,
                        to_instrument=to_instrument,
                        reason=reason,
                    )
                )
                _logger.info(
                    "baton.sheet.instrument_fallback",
                    extra={
                        "job_id": job_id,
                        SHEET_NUM_KEY: sheet_num,
                        "from_instrument": from_instrument,
                        "to_instrument": to_instrument,
                        "reason": reason,
                    },
                )
                return

        # Path 1b (GH #542): a wall that announces when it ends must not cost
        # the job. If any entry of this sheet's chain is rate-limited with a
        # future expiry, wait for the earliest one rather than heal, escalate
        # or fail. The existing RateLimitExpired timer redispatches the sheet.
        # No ceiling: each wait is bound to a provider-stated expiry already
        # clamped to RESET_TIME_MAXIMUM_WAIT_SECONDS, and an entry that fails
        # for any other reason after its wait takes the ordinary exhaustion
        # path (or waits on a different still-limited entry).
        if self._wait_for_earliest_rate_limit(job_id, sheet):
            return

        # Path 2: Self-healing (#201). Schedule one targeted, *enriched* retry.
        #
        # The real healing for an agentic failure is not an environment fix — it
        # is feeding the agent what specifically went wrong so the next attempt
        # self-corrects. That enrichment happens at dispatch (the retry prompt
        # carries the prior attempt's failure evidence; see
        # BatonAdapter._build_healing_context). So healing ALWAYS schedules a
        # retry when the healing budget allows: an enriched retry always beats a
        # blind one, and gating on a remedy "succeeding" made healing a no-op for
        # the dominant validation-failure case.
        #
        # The coordinator still runs as a complementary, NON-GATING
        # environment-fix pass (e.g. recreate a missing workspace dir); its
        # result is logged but does not decide whether we retry. Its agentic
        # remedies rarely apply post-execution — relocating it to preflight is
        # #202's scope.
        if job.self_healing_enabled and sheet.healing_attempts < self._DEFAULT_MAX_HEALING:
            sheet.healing_attempts += 1
            report = await self._run_healing(sheet_num, sheet, job)
            if (
                not self.is_job_registration_current(job_id, job.registration_token)
                or self.get_sheet_state(job_id, sheet_num) is not sheet
            ):
                return
            # Lifecycle re-check: a non-yielding heal can't be interrupted, but
            # stay defensive against a future yielding remedy + concurrent
            # pause/cancel.
            if sheet.status not in _TERMINAL_BATON_STATUSES and not job.paused:
                self._schedule_retry(job_id, sheet_num, sheet)
                _logger.info(
                    "baton.sheet.healing_retry",
                    extra={
                        "job_id": job_id,
                        SHEET_NUM_KEY: sheet_num,
                        "healing_attempt": sheet.healing_attempts,
                        "env_remedy_applied": bool(report and report.should_retry),
                    },
                )
                return
            # Lifecycle changed mid-heal (cancelled/paused) → fall through to
            # escalation (Path 3) / normal retries (Path 4).

        # Path 3: Escalation — pause for composer decision
        if job.escalation_enabled:
            sheet.status = BatonSheetStatus.FERMATA
            # #361: record entry time + reason so FERMATA survives restart and
            # `mzt status` can show wait duration + why. The adapter detects the
            # FERMATA transition, publishes EscalationNeeded, and starts polling
            # for a resolution marker (the non-gated resolve producer).
            sheet.fermata_entered_at = time.time()
            sheet.fermata_reason = (
                f"retry budget exhausted after {sheet.normal_attempts} attempt(s)"
                + (
                    f", {sheet.healing_attempts} healing attempt(s)"
                    if sheet.healing_attempts
                    else ""
                )
            )
            job.paused = True
            self._state_dirty = True
            _logger.info(
                "baton.sheet.escalated",
                extra={
                    "job_id": job_id,
                    SHEET_NUM_KEY: sheet_num,
                    "normal_attempts": sheet.normal_attempts,
                    "healing_attempts": sheet.healing_attempts,
                },
            )
            return

        # Path 4: Normal retries still available (last resort).
        # When completion mode exhausts, fall back to normal retries
        # before giving up. Increment normal_attempts to consume the
        # retry budget. Without this, the retry succeeds with partial
        # validation, re-enters completion mode, exhausts again, and
        # Path 4 fires forever because normal_attempts never increments.
        if sheet.can_retry:
            sheet.normal_attempts += 1
            self._schedule_retry(job_id, sheet_num, sheet)
            _logger.info(
                "baton.sheet.exhaustion_retry_available",
                extra={
                    "job_id": job_id,
                    SHEET_NUM_KEY: sheet_num,
                    "normal_attempts": sheet.normal_attempts,
                    "max_retries": sheet.max_retries,
                },
            )
            return

        # Path 5: No recovery — fail
        # Preserve the error from the last attempt — it describes the actual
        # failure (validation details, execution error, etc.). Only set a
        # generic message if no attempt has left one.
        sheet.clear_dispatch_block()
        if not sheet.error_message:
            last = sheet.attempt_results[-1] if sheet.attempt_results else None
            if last and last.error_message:
                sheet.error_message = last.error_message
            elif last and last.validation_pass_rate < 100.0:
                sheet.error_message = (
                    f"Validation failed ({last.validation_pass_rate:.0f}% pass rate) "
                    f"after {sheet.normal_attempts + sheet.completion_attempts} attempts"
                )
            else:
                sheet.error_message = (
                    f"Retries exhausted "
                    f"(normal={sheet.normal_attempts}/{sheet.max_retries}, "
                    f"completion={sheet.completion_attempts}/{sheet.max_completion})"
                )
        if not sheet.error_code:
            sheet.error_code = ErrorCode.UNKNOWN.value
        self._fail_sheet(
            job_id,
            sheet,
            sheet.error_code or ErrorCode.UNKNOWN.value,
            sheet.error_message or "Retries exhausted",
        )
        self._state_dirty = True
        _logger.warning(
            "baton.sheet.retries_exhausted",
            extra={
                "job_id": job_id,
                SHEET_NUM_KEY: sheet_num,
                "attempts": sheet.normal_attempts,
            },
        )

    @staticmethod
    def _derive_fallback_reason(sheet: SheetExecutionState) -> str:
        """Classify *why* a sheet's budget was exhausted, for fallback diagnostics.

        The baton advances to the next instrument in the fallback chain once
        the current instrument has exhausted its retry or completion budget.
        The reason string attached to that transition ends up on the
        ``InstrumentFallback`` event, in structured logs, and in the
        ``mzt status`` UI. Historically this was hardcoded to
        ``"rate_limit_exhausted"`` regardless of cause, which surfaced
        misleading diagnostics whenever the real cause was something else
        (validation failure, execution error, timeout, ...).

        The classification reads the most recent attempt recorded on the
        sheet and returns a stable label. See
        ``tests/test_baton_fallback_reason_derivation.py`` for the full
        contract; the short form is:

        - Last attempt rate-limited                → ``"rate_limit_exhausted"``
        - Last attempt succeeded, 0% validation    → ``"validation_failed"``
        - Last attempt succeeded, partial pass     → ``"validation_incomplete"``
        - Last attempt failed, TIMEOUT class       → ``"execution_timeout"``
        - Last attempt failed, CRASH class         → ``"execution_crashed"``
        - Last attempt failed, STALE class         → ``"execution_stale"``
        - Last attempt failed, AUTH class          → ``"auth_failure"``
        - Last attempt failed, other/unknown class → ``"execution_failed"``
        - No attempts recorded                     → ``"exhausted"`` (generic)
        """
        if not sheet.attempt_results:
            return "exhausted"
        last = sheet.attempt_results[-1]
        if last.rate_limited:
            return "rate_limit_exhausted"
        if last.execution_success:
            if last.validation_pass_rate <= 0.0:
                return "validation_failed"
            if last.validation_pass_rate < 100.0:
                return "validation_incomplete"
            # 100% pass with success shouldn't reach exhaustion, but keep a
            # stable label if it somehow does.
            return "exhausted"
        classification = (last.error_classification or "").upper()
        if "TIMEOUT" in classification:
            return "execution_timeout"
        if "CRASH" in classification:
            return "execution_crashed"
        if "STALE" in classification:
            return "execution_stale"
        if "AUTH" in classification:
            return "auth_failure"
        if "UNAVAILABLE" in classification:
            return "unavailable"
        return "execution_failed"

    def _advance_fallback_at_dispatch(
        self,
        sheet: SheetExecutionState,
        job_id: str,
        reason: str,
    ) -> str | None:
        """Move a ready sheet one entry along its fallback chain at dispatch.

        One step, unconditionally: the caller (``dispatch._walk_to_available_route``)
        has already decided that the entry stepped onto, and every entry stepped
        over, are the right ones, so a chain is never spent on a guess. ``reason``
        is why the entry being LEFT cannot run: ``rate_limit`` (GH #521) or
        ``unavailable``. Returns the entry moved to, or None when the chain is spent.
        """
        from_instrument = sheet.instrument_name or ""
        to_instrument = sheet.advance_fallback(reason)
        if to_instrument is None:
            return None
        self._ensure_instrument_registered(to_instrument)
        sheet.status = BatonSheetStatus.PENDING
        self._state_dirty = True
        self._fallback_events.append(
            InstrumentFallback(
                job_id=job_id,
                sheet_num=sheet.sheet_num,
                from_instrument=from_instrument,
                to_instrument=to_instrument,
                reason=reason,
            )
        )
        if reason == "rate_limit":
            _logger.info(
                "baton.rate_limit.fallback_advanced",
                extra={
                    "job_id": job_id,
                    SHEET_NUM_KEY: sheet.sheet_num,
                    "from_instrument": from_instrument,
                    "fallback_instrument": to_instrument,
                    "at": "dispatch",
                },
            )
        else:
            _logger.info(
                "baton.sheet.instrument_fallback",
                extra={
                    "job_id": job_id,
                    SHEET_NUM_KEY: sheet.sheet_num,
                    "from_instrument": from_instrument,
                    "to_instrument": to_instrument,
                    "reason": reason,
                    "at": "dispatch",
                },
            )
        return to_instrument

    def _check_and_fallback_unavailable(self, sheet: SheetExecutionState, job_id: str) -> bool:
        """Check if the sheet's current instrument is unavailable.

        If the instrument is unavailable (circuit breaker OPEN, rate limited)
        and a fallback is available, advance to the next instrument.

        Returns True if a fallback occurred (sheet was re-queued), False
        if no fallback was needed or the chain is exhausted.
        """
        inst = self._instruments.get(sheet.instrument_name or "")
        if inst is None:
            # Instrument not registered at all — try fallback
            if sheet.has_fallback_available:
                from_instrument = sheet.instrument_name or ""
                to_instrument = sheet.advance_fallback("unavailable")
                if to_instrument is not None:
                    self._ensure_instrument_registered(to_instrument)
                    sheet.status = BatonSheetStatus.PENDING
                    self._state_dirty = True
                    self._fallback_events.append(
                        InstrumentFallback(
                            job_id=job_id,
                            sheet_num=sheet.sheet_num,
                            from_instrument=from_instrument,
                            to_instrument=to_instrument,
                            reason="unavailable",
                        )
                    )
                    _logger.info(
                        "baton.sheet.instrument_fallback",
                        extra={
                            "job_id": job_id,
                            SHEET_NUM_KEY: sheet.sheet_num,
                            "from_instrument": from_instrument,
                            "to_instrument": to_instrument,
                            "reason": "unavailable",
                        },
                    )
                    return True
            return False

        if inst.is_available:
            return False  # Instrument is fine, no fallback needed

        # Instrument is unavailable — try fallback
        if sheet.has_fallback_available:
            from_instrument = sheet.instrument_name or ""
            to_instrument = sheet.advance_fallback("unavailable")
            if to_instrument is not None:
                self._ensure_instrument_registered(to_instrument)
                sheet.status = BatonSheetStatus.PENDING
                self._state_dirty = True
                self._fallback_events.append(
                    InstrumentFallback(
                        job_id=job_id,
                        sheet_num=sheet.sheet_num,
                        from_instrument=from_instrument,
                        to_instrument=to_instrument,
                        reason="unavailable",
                    )
                )
                _logger.info(
                    "baton.sheet.instrument_fallback",
                    extra={
                        "job_id": job_id,
                        SHEET_NUM_KEY: sheet.sheet_num,
                        "from_instrument": from_instrument,
                        "to_instrument": to_instrument,
                        "reason": "unavailable",
                    },
                )
                return True

        return False

    # =========================================================================
    # Sheet Registry
    # =========================================================================

    def register_job(
        self,
        job_id: str,
        sheets: dict[int, SheetExecutionState],
        dependencies: dict[int, list[int]],
        *,
        escalation_enabled: bool = False,
        self_healing_enabled: bool = False,
        pacing_seconds: float = 0.0,
        max_concurrent: int | None = None,
        fail_fast: bool = False,
        stagger_delay_ms: int = 0,
        completion_threshold_percent: float = 0.0,
        event_generation: int | None = None,
        workspace: Path | None = None,
        config_path: Path | None = None,
        loops: dict[str, LoopConfig] | None = None,
        triggers: dict[str, SheetTriggerConfig] | None = None,
        flow_state: FlowState | None = None,
        flow_variables: dict[str, Any] | None = None,
    ) -> None:
        """Register a job's sheets with the baton for scheduling.

        Args:
            job_id: Unique job identifier.
            sheets: Map of sheet_num → SheetExecutionState.
            dependencies: Map of sheet_num → list of dependency sheet_nums.
                Sheets not in this map have no dependencies.
            escalation_enabled: Whether to enter fermata on exhaustion.
            self_healing_enabled: Whether to try healing on exhaustion.
            pacing_seconds: Inter-sheet delay after each completion (from
                ``pause_between_sheets_seconds``). 0 = no delay.
            max_concurrent: Per-job ceiling, or None for serial/legacy jobs.
            fail_fast: Terminalize unstarted work after the first failure.
            stagger_delay_ms: Per-job spacing between same-instrument launches.
            event_generation: Public custody identity for adapter-managed jobs.
                Direct low-level callers omit it for legacy events.
        """
        if job_id in self._jobs:
            _logger.warning(
                "baton.register_job.duplicate",
                extra={"job_id": job_id},
            )
            return

        # Auto-register any instruments used by the job's sheets
        self._auto_register_instruments(sheets)

        self._registration_token_counter = getattr(self, "_registration_token_counter", 0) + 1
        flow = (
            FlowEngine(
                job_id,
                FlowPlan(loops or {}, triggers or {}, flow_variables or {}),
                flow_state if flow_state is not None else FlowState(),
                event_generation=event_generation,
            )
            if loops or triggers
            else None
        )
        if flow is not None and flow.state.pause_reason and not flow.state.escalation_pause_owners:
            # A checkpoint from before escalation ownership was persisted still
            # carries FERMATA sheets and a flow pause reason.
            flow.state.escalation_pause_owners.update(
                num
                for num, sheet in sheets.items()
                if sheet.status == BatonSheetStatus.FERMATA and sheet.fermata_reason
            )
            if (
                not flow.state.escalation_pause_owners
                and flow.state.trigger_pause_reason is None
            ):
                # No FERMATA sheet owns it: the pre-field checkpoint's pause
                # was a trigger `pause`. Re-own it so a later escalation
                # release cannot clear it.
                flow.state.trigger_pause_reason = flow.state.pause_reason
        self._jobs[job_id] = _JobRecord(
            job_id=job_id,
            sheets=sheets,
            dependencies=dependencies,
            escalation_enabled=escalation_enabled,
            self_healing_enabled=self_healing_enabled,
            workspace=workspace,
            config_path=config_path,
            pacing_seconds=pacing_seconds,
            max_concurrent=max_concurrent,
            fail_fast=fail_fast,
            stagger_delay_ms=stagger_delay_ms,
            completion_threshold_percent=completion_threshold_percent,
            registration_token=self._registration_token_counter,
            event_generation=event_generation,
            flow=flow,
        )
        if flow is not None and flow.state.pause_reason is not None:
            self._jobs[job_id].paused = True
        if any(sheet.status == BatonSheetStatus.FERMATA for sheet in sheets.values()):
            # A sheet waiting for a composer's decision holds the whole job
            # while the job is live (``job.paused``, set where the sheet
            # enters FERMATA). The checkpoint persists the sheet's FERMATA but
            # no job-level pause, so a job rebuilt from it must close the gate
            # again, or a sibling sheet dispatches under an owed decision. The
            # resolve and timeout handlers open it once no sheet is held.
            self._jobs[job_id].paused = True
        self._state_dirty = True

        # F-440: Re-propagate failure for any sheet that's already FAILED.
        # During normal execution, _propagate_failure_to_dependents() cascades
        # failure to downstream sheets. But _sync_sheet_status() only fires
        # for SheetAttemptResult/SheetSkipped events, so cascaded failures
        # are NOT synced to the checkpoint. On restart recovery, dependents
        # revert to PENDING while their upstream is FAILED → zombie job.
        # Re-running propagation here is idempotent (only touches non-terminal
        # sheets) and fixes the sync gap for both fresh registration and
        # recovery.
        for sheet_num, sheet in sheets.items():
            if sheet.status == BatonSheetStatus.FAILED and not (flow and flow.state.chains):
                self._propagate_failure_to_dependents(job_id, sheet_num)

        if flow is not None and flow.settle(sheets):
            self._state_dirty = True

        _logger.info(
            "baton.job_registered",
            extra={
                "job_id": job_id,
                "sheet_count": len(sheets),
                "dependency_count": len(dependencies),
            },
        )

    def _on_sheet_terminal(
        self,
        job_id: str,
        sheet_num: int,
        outcome: Literal["success", "fail"] | None = None,
    ) -> None:
        job = self._jobs.get(job_id)
        if job is None or job.flow is None:
            return
        if job.flow.on_terminal(job.sheets, sheet_num, outcome):
            self._state_dirty = True
            self.enqueue_dispatch_retry()
        if job.flow.state.pause_reason is not None:
            job.paused = True
            self._state_dirty = True
        if job.sheets[sheet_num].status == BatonSheetStatus.FAILED and not job.flow.busy():
            self._propagate_failure_to_dependents(job_id, sheet_num)

    def _set_sheet_terminal_status(
        self,
        job_id: str,
        sheet: SheetExecutionState,
        status: BatonSheetStatus,
        outcome: Literal["success", "fail"] | None = None,
    ) -> None:
        """The sole core writer of terminal status and its flow notification."""
        if sheet.status == BatonSheetStatus.FERMATA:
            # GH #424: a terminal write over an escalated sheet (job timeout,
            # cancel, non-graceful shutdown) must release that sheet's
            # escalation ownership, or the flow pause outlives every sheet and
            # `is_job_complete` never turns true. Resolve/timeout handlers
            # release explicitly before they write; this is the funnel's
            # guarantee for every other writer.
            job = self._jobs.get(job_id)
            if job is not None:
                self._release_escalation_pause(job, sheet.sheet_num)
        sheet.status = status
        self._state_dirty = True
        self._on_sheet_terminal(job_id, sheet.sheet_num, outcome)

    def _fail_sheet(
        self,
        job_id: str,
        sheet: SheetExecutionState,
        code: str,
        message: str,
    ) -> None:
        """Set failure detail before flow can turn the failure into a queued skip."""
        sheet.error_code = code
        sheet.error_message = message
        self._set_sheet_terminal_status(job_id, sheet, BatonSheetStatus.FAILED)
        sheet.clear_dispatch_block()
        if sheet.status == BatonSheetStatus.FAILED:
            self._propagate_failure_to_dependents(job_id, sheet.sheet_num)

    def _release_escalation_pause(self, job: _JobRecord, sheet_num: int) -> None:
        """Release one escalation owner without erasing an operator or trigger pause."""
        if job.flow is None:
            return
        owners = job.flow.state.escalation_pause_owners
        if sheet_num not in owners:
            return
        owners.remove(sheet_num)
        if owners:
            owner = max(owners)
            job.flow.state.pause_reason = job.sheets[owner].fermata_reason
        else:
            # The last escalation is released; a trigger `pause` in the same
            # chain still holds the job until an explicit operator resume.
            job.flow.state.pause_reason = job.flow.state.trigger_pause_reason

    def _settle_flow(self, job_id: str) -> None:
        job = self._jobs.get(job_id)
        if job is None or job.flow is None:
            return
        if job.flow.settle(job.sheets):
            self._state_dirty = True
            self.enqueue_dispatch_retry()
        if job.flow.state.pause_reason is not None:
            job.paused = True
            self._state_dirty = True
        if not job.flow.busy():
            for sheet_num, sheet in job.sheets.items():
                if sheet.status == BatonSheetStatus.FAILED:
                    self._propagate_failure_to_dependents(job_id, sheet_num)

    def deregister_job(self, job_id: str) -> None:
        """Remove a job from the baton's tracking.

        Cleans up all per-job state including cost limit entries to
        prevent memory leaks in long-running conductors (F-062).
        """
        if job_id in self._jobs:
            del self._jobs[job_id]
            # F-062: Clean up cost limit dicts to prevent memory leaks
            self._job_cost_limits.pop(job_id, None)
            # Remove sheet cost limits for this job
            sheet_keys_to_remove = [key for key in self._sheet_cost_limits if key[0] == job_id]
            for key in sheet_keys_to_remove:
                del self._sheet_cost_limits[key]
            for dispatch_key in [key for key in self._job_last_dispatch_at if key[0] == job_id]:
                del self._job_last_dispatch_at[dispatch_key]
            stagger_handle = self._stagger_wake_handles.pop(job_id, None)
            if stagger_handle is not None and self._timer is not None:
                self._timer.cancel(stagger_handle)
            self._skip_events = [event for event in self._skip_events if event.job_id != job_id]
            for route_key in [key for key in self._dispatched_routes if key[0] == job_id]:
                del self._dispatched_routes[route_key]
            self._state_dirty = True
            _logger.info("baton.job_deregistered", extra={"job_id": job_id})

    def get_sheet_state(self, job_id: str, sheet_num: int) -> SheetExecutionState | None:
        """Get the scheduling state for a specific sheet."""
        job = self._jobs.get(job_id)
        if job is None:
            return None
        return job.sheets.get(sheet_num)

    def is_job_paused(self, job_id: str) -> bool:
        """Check if a job's dispatch is paused."""
        job = self._jobs.get(job_id)
        return job.paused if job is not None else False

    def is_job_held_by_rate_limit(self, job_id: str) -> bool:
        """Whether a job can do nothing until a rate limit ends (GH #641).

        True when nothing of the job's is in flight or due on a timer of its
        own, and every sheet it could run next is held by a rate limit: a
        WAITING sheet, or a ready sheet whose route is limited. The conductor
        does not charge such a job's RUNNING budget. "In flight" is read from
        sheet status and from the adapter's task authority, since a musician
        can outlive its sheet's relabelling.

        Anything else that might move the job keeps it charged: a paused or
        pacing job (accounted for elsewhere), a busy flow, a scheduled retry,
        a ready sheet on a free route.
        """
        job = self._jobs.get(job_id)
        if job is None or job.paused or job.pacing_active:
            return False
        if job.flow is not None and job.flow.busy():
            return False
        moving = (
            BatonSheetStatus.DISPATCHED,
            BatonSheetStatus.IN_PROGRESS,
            BatonSheetStatus.RETRY_SCHEDULED,
            BatonSheetStatus.FERMATA,
        )
        if any(sheet.status in moving for sheet in job.sheets.values()):
            return False
        # Task authority, not the label: a rate limit relabels in-flight
        # sheets WAITING while their musicians may still be running.
        probe = self._active_execution_probe
        if probe is not None and any(probe(job_id, num) for num in job.sheets):
            return False
        candidates = [
            sheet for sheet in job.sheets.values() if sheet.status == BatonSheetStatus.WAITING
        ]
        candidates.extend(self.get_ready_sheets(job_id))
        return bool(candidates) and all(
            self.route_limited(sheet.instrument_name or "", sheet.model)
            for sheet in candidates
        )

    def is_job_held_for_composer(self, job_id: str) -> bool:
        """Whether the job can do nothing until a composer decides (GH #504).

        True when the job's dispatch gate is closed by a sheet waiting at
        FERMATA, and nothing of the job's is in flight or due on a timer of
        its own. The conductor does not charge such a job's RUNNING budget:
        the wait is a person's, not the job's. "In flight" is read from sheet
        status and from the adapter's task authority, as for a rate-limit
        hold. A pause the operator asked for is not this hold: it has its own
        job status, and the budget is not charged there either.
        """
        job = self._jobs.get(job_id)
        if job is None or not job.paused or job.user_paused:
            return False
        if job.flow is not None and job.flow.busy():
            return False
        if not any(sheet.status == BatonSheetStatus.FERMATA for sheet in job.sheets.values()):
            return False
        moving = (
            BatonSheetStatus.DISPATCHED,
            BatonSheetStatus.IN_PROGRESS,
            BatonSheetStatus.RETRY_SCHEDULED,
        )
        if any(sheet.status in moving for sheet in job.sheets.values()):
            return False
        probe = self._active_execution_probe
        return not (probe is not None and any(probe(job_id, num) for num in job.sheets))

    def is_job_complete(self, job_id: str) -> bool:
        """Check if all sheets in a job are in terminal state."""
        job = self._jobs.get(job_id)
        if job is None:
            return False
        if job.user_paused:
            return False
        if job.flow is not None and (
            job.flow.busy()
            or job.flow.boundary_pending(job.sheets)
            or job.flow.state.pause_reason is not None
        ):
            return False
        return all(sheet.status in _TERMINAL_BATON_STATUSES for sheet in job.sheets.values())

    def has_job(self, job_id: str) -> bool:
        """Whether the baton is currently tracking this job.

        The presence predicate for jobs running in the baton event loop,
        including auto-recovered jobs that have no manager wrapper task. Used
        by cancel/pause to tell a genuinely-stale "running" status (no live
        work anywhere) from a live baton job.
        """
        return job_id in self._jobs

    # =========================================================================
    # Ready Sheet Resolution
    # =========================================================================

    def get_ready_sheets(self, job_id: str) -> list[SheetExecutionState]:
        """Find sheets that are ready to dispatch.

        A sheet is ready when:
        1. Status is 'pending' or 'ready'
        2. All dependencies are satisfied (completed or skipped)
        3. The job is not paused
        """
        job = self._jobs.get(job_id)
        if job is None or job.paused or job.pacing_active:
            return []
        if job.flow is not None and job.flow.busy():
            return []

        ready: list[SheetExecutionState] = []
        for sheet_num, sheet in job.sheets.items():
            if sheet.status not in _DISPATCHABLE_BATON_STATUSES:
                continue

            # Check dependencies
            deps = job.dependencies.get(sheet_num, [])
            deps_satisfied = (
                job.flow is not None and sheet_num in job.flow.state.goto_bypass
            ) or all(self._is_dependency_satisfied(job, dep) for dep in deps)
            if deps_satisfied:
                ready.append(sheet)

        return ready

    @staticmethod
    def _is_dep_satisfied(dep_sheet: SheetExecutionState) -> bool:
        """Check if a dependency sheet provides usable output.

        A dep satisfies downstream if:
        - COMPLETED: work was done, output is available
        - SKIPPED without error_code: user intentionally skipped (skip_when),
          downstream can proceed per the user's design

        A dep does NOT satisfy if:
        - FAILED: work attempted and failed
        - CANCELLED: work aborted
        - SKIPPED with error_code: cascade-blocked, work was never done
        """
        if dep_sheet.status == BatonSheetStatus.COMPLETED:
            return True
        return dep_sheet.status == BatonSheetStatus.SKIPPED and dep_sheet.error_code is None

    def _is_dependency_satisfied(self, job: _JobRecord, dep_num: int) -> bool:
        """Check if a dependency sheet is in a satisfied state.

        Used by get_ready_sheets to determine if a sheet can be dispatched.
        """
        dep_sheet = job.sheets.get(dep_num)
        if dep_sheet is None:
            # Missing dependency — treat as satisfied (defensive)
            _logger.warning(
                "baton.missing_dependency",
                extra={"job_id": job.job_id, "dep_num": dep_num},
            )
            return True
        return self._is_dep_satisfied(dep_sheet)

    # =========================================================================
    # Event Handling
    # =========================================================================

    async def handle_event(self, event: BatonEvent) -> None:
        """Process a single event. Updates state but does NOT dispatch.

        This is the core decision-making method. Each event type has
        a specific handler that updates sheet state.

        Per the baton spec: handler exceptions are logged, not re-raised.
        The baton continues processing subsequent events.
        """
        try:
            # Per-job async mutators bind the public generation of their
            # intended managed registration. Direct-core legacy records use
            # None and continue accepting generation-less events while live.
            if hasattr(event, "event_generation"):
                event_job_id = getattr(event, "job_id", None)
                if event_job_id is None or not self._event_generation_is_current(
                    event_job_id,
                    event.event_generation,
                    event_type=type(event).__name__,
                ):
                    return
            match event:
                # === Musician events ===
                case SheetAttemptResult():
                    await self._handle_attempt_result(event)

                case SheetSkipped():
                    self._handle_sheet_skipped(event)

                case SheetDispatched():
                    self._handle_sheet_dispatched(event)

                # === Rate limit events ===
                case RateLimitHit():
                    self._handle_rate_limit_hit(event)

                case RateLimitExpired():
                    self._handle_rate_limit_expired(event)

                # === Timer events ===
                case RetryDue():
                    self._handle_retry_due(event)

                case StaleCheck():
                    self._handle_stale_check(event)

                case LoopFactsReady():
                    job = self._jobs.get(event.job_id)
                    if job is not None and job.flow is not None:
                        if job.flow.facts_ready(
                            job.sheets,
                            event.span,
                            event.request_id,
                            event.files,
                            event.error,
                        ):
                            self._state_dirty = True

                case FlowRunFinished():
                    job = self._jobs.get(event.job_id)
                    if job is not None and job.flow is not None:
                        if job.flow.action_finished(
                            job.sheets,
                            event.chain_id,
                            event.cursor,
                            {
                                "exit_code": event.exit_code,
                                "timed_out": event.timed_out,
                                "log_path": event.log_path,
                                "error": event.error,
                            },
                        ):
                            if event.supervisor_pid is not None:
                                job.flow.state.run_cleanup.append({
                                    "supervisor_pid": event.supervisor_pid,
                                    "reparented_orphans": event.reparented_orphans,
                                })
                            self._state_dirty = True

                case FlowConcertSubmitted():
                    job = self._jobs.get(event.job_id)
                    if job is not None and job.flow is not None:
                        if job.flow.action_finished(
                            job.sheets,
                            event.chain_id,
                            event.cursor,
                            {
                                "accepted": event.accepted,
                                "child_job_id": event.child_job_id,
                                "message": event.message,
                            },
                        ):
                            self._state_dirty = True

                case CronTick():
                    if self._cron_handler is None:
                        _logger.error(
                            "baton.cron_handler_missing",
                            extra={
                                "entry_name": event.entry_name,
                                "score_path": event.score_path,
                                "due_at": event.due_at,
                            },
                        )
                    else:
                        await self._cron_handler(event)

                case JobTimeout():
                    self._handle_job_timeout(event)

                case PacingComplete():
                    self._handle_pacing_complete(event)

                # === Escalation events ===
                case EscalationNeeded():
                    self._handle_escalation_needed(event)

                case EscalationResolved():
                    self._handle_escalation_resolved(event)

                case EscalationTimeout():
                    self._handle_escalation_timeout(event)

                # === External command events ===
                case PauseJob():
                    self._handle_pause_job(event)

                case ResumeJob():
                    self._handle_resume_job(event)

                case CancelJob():
                    self._handle_cancel_job(event)

                case ConfigReloaded():
                    _logger.warning(
                        "baton.event.unimplemented",
                        extra={"event_type": "ConfigReloaded"},
                    )

                case ShutdownRequested():
                    self._handle_shutdown(event)

                # === Observer events ===
                case ProcessExited():
                    await self._handle_process_exited(event)

                case ResourceAnomaly():
                    self._handle_resource_anomaly(event)

                # === Instrument fallback events ===
                case InstrumentFallback():
                    # InstrumentFallback events are emitted by the baton
                    # itself, not received from external sources. They pass
                    # through the event bus for observability (dashboard,
                    # learning hub, notifications). No handler needed.
                    pass

                # === Internal events ===
                case DispatchRetry():
                    # Wake signal consumed — clear the coalescing flag so the
                    # next cascade can enqueue a fresh wake (#222). Dispatch and
                    # completion checks run in the adapter loop after this.
                    self._dispatch_retry_pending = False
                    # #340: release only the handle belonging to the same job
                    # registration. Stale events from a cancelled/replaced
                    # timer cannot clear a reused job ID's live handle.
                    if event.stagger_job_id is not None:
                        job = self._jobs.get(event.stagger_job_id)
                        if job is not None and event.stagger_generation == job.registration_token:
                            self._stagger_wake_handles.pop(event.stagger_job_id, None)
                    elif event.stagger_generation == 0:
                        self._stagger_wake_handles.pop("__legacy__", None)

                case CircuitBreakerRecovery():
                    self._handle_circuit_breaker_recovery(event)

                case _:
                    _logger.warning(
                        "baton.unknown_event",
                        extra={"event_type": type(event).__name__},
                    )

            event_job_id = getattr(event, "job_id", None)
            if isinstance(event_job_id, str):
                self._settle_flow(event_job_id)

        except Exception:
            # #317: include the job/sheet context (when the event carries it)
            # so a handler traceback can be correlated to a specific job in a
            # multi-job conductor without timestamp-based log grepping.
            _logger.error(
                "baton.event_handler_failed",
                extra={
                    "event_type": type(event).__name__,
                    "job_id": getattr(event, "job_id", None),
                    "sheet_num": getattr(event, "sheet_num", None),
                },
                exc_info=True,
            )

    # =========================================================================
    # Event Handlers — private
    # =========================================================================

    def _settle_queued_skip_on_attempt_end(
        self, job: _JobRecord, sheet: SheetExecutionState, event: SheetAttemptResult
    ) -> bool:
        """GH #428: apply a queued in-flight skip when a non-success attempt ends.

        A trigger `skip`/forward `goto` queued against this sheet while it was
        in flight means "do not run this sheet again". If the attempt did not
        fully succeed, settle it as a clean SKIPPED now, before retry /
        completion / fallback / healing can re-dispatch it. A fully successful
        attempt still drops the skip (on_terminal). Shared by the attempt-result
        path and the process-crash path (GH #430), so a crash with a queued
        skip cannot re-dispatch the sheet either. Returns True when settled.
        """
        if job.flow is None or event.sheet_num not in job.flow.state.queued_skips:
            return False
        if event.execution_success and (
            event.validations_total == 0 or event.validation_pass_rate >= 100.0
        ):
            return False
        if self._is_instrument_failure(event):
            self._update_instrument_on_failure(event.instrument_name)
        # Funnel as a non-attempt terminal: on_terminal consumes the
        # queued skip and converts the sheet to SKIPPED (error_code None).
        self._set_sheet_terminal_status(event.job_id, sheet, BatonSheetStatus.SKIPPED)
        sheet.clear_dispatch_block()
        _logger.info(
            "baton.sheet.queued_skip_applied_on_attempt_end",
            extra={
                "job_id": event.job_id,
                SHEET_NUM_KEY: event.sheet_num,
                "attempt": event.attempt,
            },
        )
        self._check_job_cost_limit(event.job_id)
        return True

    async def _handle_attempt_result(self, event: SheetAttemptResult) -> None:
        """Process a musician's execution report."""
        job = self._jobs.get(event.job_id)
        if job is None:
            _logger.warning(
                "baton.attempt_result.unknown_job",
                extra={"job_id": event.job_id, SHEET_NUM_KEY: event.sheet_num},
            )
            return

        if not self._event_generation_is_current(
            event.job_id,
            event.event_generation,
            event_type=type(event).__name__,
        ):
            return
        registration_token = job.registration_token

        sheet = job.sheets.get(event.sheet_num)
        if sheet is None:
            _logger.warning(
                "baton.attempt_result.unknown_sheet",
                extra={"job_id": event.job_id, SHEET_NUM_KEY: event.sheet_num},
            )
            return

        if event.dispatch_epoch is not None and event.dispatch_epoch != sheet.dispatch_epoch:
            # An old attempt cannot decide the new iteration, but the money
            # was spent and must still count against the job backstop.
            sheet.total_cost_usd += event.cost_usd
            sheet.cost_uncertain = sheet.cost_uncertain or event.cost_uncertain
            self._state_dirty = True
            _logger.info(
                "baton.attempt_result.stale_epoch",
                extra={
                    "job_id": event.job_id,
                    SHEET_NUM_KEY: event.sheet_num,
                    "event_epoch": event.dispatch_epoch,
                    "current_epoch": sheet.dispatch_epoch,
                },
            )
            self._check_job_cost_limit(event.job_id)
            return

        # Terminal guard: once a sheet reaches a terminal state, no event
        # can change it. Late-arriving results (e.g., from cancelled tasks)
        # are safely ignored.
        if sheet.status in _TERMINAL_BATON_STATUSES:
            _logger.debug(
                "baton.attempt_result.terminal_noop",
                extra={
                    "job_id": event.job_id,
                    SHEET_NUM_KEY: event.sheet_num,
                    "status": sheet.status.value,
                },
            )
            return

        # Record the attempt (tracks cost, duration, and increments
        # normal_attempts for non-rate-limited results).
        sheet.record_attempt(event)

        # Every attempt spends its sheet budget, including a perfect pass or
        # a queued skip. Check before any outcome can terminalize the sheet.
        if self._check_sheet_cost_limit(event.job_id, event.sheet_num, sheet):
            self._check_job_cost_limit(event.job_id)
            return

        if self._settle_queued_skip_on_attempt_end(job, sheet, event):
            return

        # A reviewed guarded request is one bounded attempt. Neither an HTTP
        # failure nor partial validation may silently spend another attempt,
        # enter healing, or borrow the instrument's rate-limit retry path.
        if sheet.expected_route is not None and not (
            event.execution_success
            and (event.validations_total == 0 or event.validation_pass_rate >= 100.0)
        ):
            self._set_sheet_terminal_status(event.job_id, sheet, BatonSheetStatus.FAILED)
            sheet.clear_dispatch_block()
            self._state_dirty = True
            self._propagate_failure_to_dependents(event.job_id, event.sheet_num)
            self._check_job_cost_limit(event.job_id)
            return

        # A result that carries a limit is no answer, even when it exited 0.
        if event.execution_success and not event.rate_limited:
            model = self._limited_model(event)
            self._route_answered(event.instrument_name, model, event.duration_seconds)
            # The backend may name the model only when it succeeds; the refusals
            # of a sheet that was sent out with none are then under None. A sheet
            # that asked for a model says nothing about them.
            sent = getattr(self, "_dispatched_routes", {}).get((event.job_id, event.sheet_num))
            asked_model = (
                sent[1] if sent is not None and sent[0] == event.instrument_name else sheet.model
            )
            if model and not asked_model:
                self._route_answered(event.instrument_name, None, event.duration_seconds)

        if event.rate_limited and not event.execution_success:
            # Rate limit AND failed — genuine rate limit that prevented
            # execution. Handle as rate limit: wait and retry.
            #
            # A sibling sheet's RateLimitHit may already have advanced this
            # sheet's fallback while its musician was still exiting (the
            # handler relabels every in-flight sheet on the limited
            # instrument). Then this late result names the OLD instrument.
            # Parking the sheet WAITING on the NEW instrument strands it: no
            # RateLimitExpired or clear-rate-limits ever matches an
            # instrument that is not rate-limited (orchestra-memory-rev4,
            # 2026-11-08: three sheets sat WAITING for hours). The sheet is
            # dispatchable on its advanced instrument — make it PENDING.
            #
            # The route is instrument plus model (GH #640): a sheet moved to
            # the same instrument's other model has advanced past the limited
            # route just the same.
            limited_model = self._limited_model(event)
            advanced_past = sheet.instrument_name is not None and (
                sheet.instrument_name != event.instrument_name
                or self._models_differ(event.instrument_name, limited_model, sheet.model)
            )
            if advanced_past:
                sheet.status = BatonSheetStatus.PENDING
            else:
                sheet.status = BatonSheetStatus.WAITING
            self._state_dirty = True
            _logger.info(
                "baton.sheet.rate_limited",
                extra={
                    "job_id": event.job_id,
                    SHEET_NUM_KEY: event.sheet_num,
                    "instrument": event.instrument_name,
                    "current_instrument": sheet.instrument_name,
                    "redispatch_on_fallback": advanced_past,
                },
            )
            # Inject RateLimitHit so the instrument-level rate limit
            # handling fires: marks instrument as rate-limited, schedules
            # recovery timer, moves ALL dispatched sheets on this
            # instrument to WAITING. Without this, the sheet sits in
            # WAITING forever with no timer to recover it.
            self._inbox.put_nowait(
                RateLimitHit(
                    instrument=event.instrument_name,
                    wait_seconds=self._refusal_wait(
                        event.instrument_name, limited_model, event.rate_limit_wait_seconds,
                    ),
                    job_id=event.job_id,
                    sheet_num=event.sheet_num,
                    model=limited_model,
                )
            )
            return

        if event.rate_limited and event.execution_success:
            # B5 fix: rate limit detected in stderr but execution succeeded.
            # The instrument handled the rate limit internally (e.g.,
            # gemini-cli retries 429s). Do NOT discard the successful work
            # by treating this as a rate limit. Fall through to the normal
            # success/failure handling below.
            _logger.info(
                "baton.sheet.rate_limit_but_succeeded",
                extra={
                    "job_id": event.job_id,
                    SHEET_NUM_KEY: event.sheet_num,
                    "instrument": event.instrument_name,
                },
            )

        # F-018 guard: when execution succeeds with no validations,
        # treat as 100% pass rate regardless of the default value.
        # A musician that reports execution_success=True with
        # validations_total=0 should not trigger unnecessary retries.
        effective_pass_rate = event.validation_pass_rate
        if event.execution_success and event.validations_total == 0 and effective_pass_rate < 100.0:
            effective_pass_rate = 100.0
        enters_completion = (
            event.execution_success
            and 0.0 < effective_pass_rate < 100.0
            and effective_pass_rate > job.completion_threshold_percent
        )

        if (
            job.flow is not None
            and sheet.expected_route is None
            and job.flow.has_on_fail(event.sheet_num)
            and not (event.execution_success and effective_pass_rate >= 100.0)
            # GH #429 (+ D-I2, Blueprint classes Integration): availability
            # and credentials are per ROUTE, not outcomes of the sheet's
            # work. An unreachable or logged-out instrument with a chain
            # entry left takes its fallback branch below; on_fail fires only
            # once the chain is exhausted. (Accepted design S-14 bypasses
            # retry/fallback for the WORK's failure; it predates #418 and
            # capability classes.)
            and not (
                event.error_classification
                in ("INSTRUMENT_UNAVAILABLE", "AUTH_FAILURE", MEMORY_UNSUPPORTED)
                and sheet.has_fallback_available
            )
        ):
            # Instrument-HEALTH semantics, not budget: any executed non-zero
            # pass credits the instrument (it can do the work), and zero-pass
            # success gives no health signal. The completion BUDGET is decided
            # by `enters_completion` alone, which both sites below share
            # (~1950 gate and the F-065 charge at ~2147).
            if event.execution_success and effective_pass_rate > 0:
                self._update_instrument_on_success(event.instrument_name)
            elif self._is_instrument_failure(event):
                self._update_instrument_on_failure(event.instrument_name)
            if self._check_sheet_cost_limit(event.job_id, event.sheet_num, sheet):
                return
            self._set_sheet_terminal_status(
                event.job_id,
                sheet,
                BatonSheetStatus.FAILED,
                "fail",
            )
            sheet.clear_dispatch_block()
            self._state_dirty = True
            self._check_job_cost_limit(event.job_id)
            return

        if event.execution_success and effective_pass_rate >= 100.0:
            # Perfect execution — mark complete
            self._set_sheet_terminal_status(
                event.job_id,
                sheet,
                BatonSheetStatus.COMPLETED,
                None if sheet.expected_route is not None else "success",
            )
            sheet.clear_dispatch_block()
            self._update_instrument_on_success(event.instrument_name)
            self._state_dirty = True
            _logger.info(
                "baton.sheet.completed",
                extra={
                    "job_id": event.job_id,
                    SHEET_NUM_KEY: event.sheet_num,
                    "attempt": event.attempt,
                    "cost_usd": event.cost_usd,
                },
            )
            # Schedule inter-sheet pacing delay if configured
            self._schedule_pacing(event.job_id)
            # Cost enforcement: even on success, check if job cost exceeded
            self._check_job_cost_limit(event.job_id)
            return

        if enters_completion:
            # Partial validation pass — completion mode
            # The musician succeeded in execution but some validations failed.
            # Try re-dispatching with "finish your work" context.
            self._update_instrument_on_success(event.instrument_name)
            sheet.completion_attempts += 1
            if sheet.can_complete:
                # Schedule completion retry with backoff instead of
                # setting PENDING directly. Without backoff, partial
                # validation failures retry in a tight loop, hammering
                # the backend with no delay between attempts.
                self._schedule_retry(event.job_id, event.sheet_num, sheet)
                _logger.info(
                    "baton.sheet.completion_mode",
                    extra={
                        "job_id": event.job_id,
                        SHEET_NUM_KEY: event.sheet_num,
                        "pass_rate": effective_pass_rate,
                        "completion_attempt": sheet.completion_attempts,
                        "max_completion": sheet.max_completion,
                    },
                )
            else:
                # Completion budget exhausted — escalate, heal, or fail
                _logger.warning(
                    "baton.sheet.completion_exhausted",
                    extra={
                        "job_id": event.job_id,
                        SHEET_NUM_KEY: event.sheet_num,
                        "completion_attempts": sheet.completion_attempts,
                    },
                )
                await self._handle_exhaustion(event.job_id, event.sheet_num, sheet)
                if not self.is_job_registration_current(event.job_id, registration_token):
                    return
            self._check_job_cost_limit(event.job_id)
            return

        if not event.execution_success and event.error_classification == MEMORY_CONFIG_ERROR:
            # A misconfigured attachment is a fact about the score and the conductor's
            # config: no instrument can deliver it. Fail now; charge no retry, move no
            # fallback, and record nothing against the instrument (it never ran).
            # ``record_attempt`` above already charged exactly one attempt and copied the
            # code and message onto the sheet.
            self._fail_sheet(
                event.job_id,
                sheet,
                event.error_code or ErrorCode.CONFIG_INVALID.value,
                event.error_message or "memory configuration refused",
            )
            self._state_dirty = True
            self._check_job_cost_limit(event.job_id)
            return

        if not event.execution_success and event.error_classification == MEMORY_UNSUPPORTED:
            # The score asks for memory this instrument cannot deliver. That is a fact about
            # the (score, instrument) pair: retrying the same instrument cannot change it, and
            # it says nothing about the instrument's health for other jobs. Another instrument
            # in the chain may deliver; with none left the sheet fails now.
            if sheet.has_fallback_available:
                from_instrument = sheet.instrument_name or ""
                to_instrument = sheet.advance_fallback("unavailable")
                if to_instrument is not None:
                    self._ensure_instrument_registered(to_instrument)
                    sheet.normal_attempts = max(0, sheet.normal_attempts - 1)
                    sheet.status = BatonSheetStatus.PENDING
                    self._state_dirty = True
                    self._fallback_events.append(
                        InstrumentFallback(
                            job_id=event.job_id,
                            sheet_num=event.sheet_num,
                            from_instrument=from_instrument,
                            to_instrument=to_instrument,
                            reason="unavailable",
                        )
                    )
                    self._check_job_cost_limit(event.job_id)
                    return
            self._fail_sheet(
                event.job_id,
                sheet,
                ErrorCode.BACKEND_NOT_FOUND.value,
                event.error_message or "memory delivery unsupported",
            )
            self._state_dirty = True
            self._check_job_cost_limit(event.job_id)
            return

        if not event.execution_success:
            # Execution failed — update instrument failure tracking
            self._update_instrument_on_failure(event.instrument_name)

            if event.error_classification == "INSTRUMENT_UNAVAILABLE":
                # GH #418: the instrument cannot be reached at all (binary not
                # on PATH, endpoint refusing connections, or the harness's own
                # "no provider configured" refusal, GH #389). Retrying it is
                # waste; advance the chain NOW without charging a retry. With
                # no chain left, fall through to the ordinary retry/exhaustion
                # path so the failure is still recorded and bounded.
                if sheet.has_fallback_available:
                    from_instrument = sheet.instrument_name or ""
                    to_instrument = sheet.advance_fallback("unavailable")
                    if to_instrument is not None:
                        self._ensure_instrument_registered(to_instrument)
                        sheet.normal_attempts = max(0, sheet.normal_attempts - 1)
                        sheet.status = BatonSheetStatus.PENDING
                        self._state_dirty = True
                        self._fallback_events.append(
                            InstrumentFallback(
                                job_id=event.job_id,
                                sheet_num=event.sheet_num,
                                from_instrument=from_instrument,
                                to_instrument=to_instrument,
                                reason="unavailable",
                            )
                        )
                        _logger.warning(
                            "baton.sheet.instrument_unavailable_fallback",
                            extra={
                                "job_id": event.job_id,
                                SHEET_NUM_KEY: event.sheet_num,
                                "from_instrument": from_instrument,
                                "to_instrument": to_instrument,
                                "error_message": event.error_message,
                            },
                        )
                        self._check_job_cost_limit(event.job_id)
                        return

            if event.error_classification == "AUTH_FAILURE":
                # Auth failure on THIS instrument — try fallback chain before
                # giving up.  Auth is per-instrument (different credentials),
                # so the next instrument in the chain may succeed.
                if sheet.has_fallback_available:
                    from_instrument = sheet.instrument_name or ""
                    to_instrument = sheet.advance_fallback("auth_failure")
                    if to_instrument is not None:
                        self._ensure_instrument_registered(to_instrument)
                        sheet.status = BatonSheetStatus.PENDING
                        self._state_dirty = True
                        self._fallback_events.append(
                            InstrumentFallback(
                                job_id=event.job_id,
                                sheet_num=event.sheet_num,
                                from_instrument=from_instrument,
                                to_instrument=to_instrument,
                                reason="auth_failure",
                            )
                        )
                        _logger.warning(
                            "baton.sheet.auth_fallback",
                            extra={
                                "job_id": event.job_id,
                                SHEET_NUM_KEY: event.sheet_num,
                                "from_instrument": from_instrument,
                                "to_instrument": to_instrument,
                            },
                        )
                        self._check_job_cost_limit(event.job_id)
                        return

                # No fallback available — fail permanently
                self._fail_sheet(
                    event.job_id,
                    sheet,
                    ErrorCode.BACKEND_AUTH.value,
                    event.error_message or "Authentication failure",
                )
                self._state_dirty = True
                _logger.error(
                    "baton.sheet.auth_failure",
                    extra={
                        "job_id": event.job_id,
                        SHEET_NUM_KEY: event.sheet_num,
                    },
                )
                self._check_job_cost_limit(event.job_id)
                return

        # F-065 generalized: execution successes below the completion gate
        # still consume normal retries. Full success and completion mode
        # returned above; record_attempt() counts only execution failures.
        if event.execution_success and not enters_completion:
            sheet.normal_attempts += 1

        # Per-sheet cost enforcement — fail before retrying if over budget
        if self._check_sheet_cost_limit(event.job_id, event.sheet_num, sheet):
            self._check_job_cost_limit(event.job_id)
            return

        # Validation failure (pass_rate == 0) or execution failure
        # Check if retries exhausted (record_attempt already incremented)
        if not sheet.can_retry:
            await self._handle_exhaustion(event.job_id, event.sheet_num, sheet)
            if not self.is_job_registration_current(event.job_id, registration_token):
                return
        else:
            # Schedule retry via timer wheel with backoff
            self._schedule_retry(event.job_id, event.sheet_num, sheet)

        self._check_job_cost_limit(event.job_id)

    def _handle_sheet_skipped(self, event: SheetSkipped) -> None:
        """Mark a sheet as skipped.

        Terminal guard: completed, failed, skipped, or cancelled sheets
        cannot be re-marked as skipped by a late event.
        """
        job = self._jobs.get(event.job_id)
        if job is None:
            return
        sheet = job.sheets.get(event.sheet_num)
        if sheet is None:
            return
        if event.dispatch_epoch is not None and event.dispatch_epoch != sheet.dispatch_epoch:
            return
        if sheet.status in _TERMINAL_BATON_STATUSES:
            _logger.debug(
                "baton.sheet_skipped.terminal_noop",
                extra={
                    "job_id": event.job_id,
                    SHEET_NUM_KEY: event.sheet_num,
                    "status": sheet.status.value,
                },
            )
            return
        self._set_sheet_terminal_status(event.job_id, sheet, BatonSheetStatus.SKIPPED)
        sheet.clear_dispatch_block()
        self._skip_events.append(event)
        self._state_dirty = True
        _logger.info(
            "baton.sheet.skipped",
            extra={
                "job_id": event.job_id,
                SHEET_NUM_KEY: event.sheet_num,
                "reason": event.reason,
            },
        )

    def _handle_sheet_dispatched(self, event: SheetDispatched) -> None:
        """Mark sheet as dispatched to a musician."""
        job = self._jobs.get(event.job_id)
        if job is None:
            return
        sheet = job.sheets.get(event.sheet_num)
        if sheet is None:
            return
        if sheet.status in _TERMINAL_BATON_STATUSES:
            return
        sheet.status = BatonSheetStatus.DISPATCHED
        sheet.clear_dispatch_block()
        sheet.dispatched_at = event.timestamp
        # getattr guards against __new__-constructed instances in tests.
        routes = getattr(self, "_dispatched_routes", None)
        if routes is not None:
            # Resolved now: a sheet that names no model runs the default the
            # profile has at dispatch, whatever a reload makes it later.
            routes[(event.job_id, event.sheet_num)] = (
                event.instrument,
                self.route_model(event.instrument, sheet.model),
            )
        self._state_dirty = True

    def _handle_rate_limit_hit(self, event: RateLimitHit) -> None:
        """Mark instrument as rate-limited. NOT a sheet failure.

        Updates both the per-sheet status (to WAITING for dispatched/running
        sheets) and the per-instrument state (rate_limited=True). This ensures
        the dispatch logic knows to skip this instrument for all jobs.

        The hold is on the route that was limited (GH #640). When
        ``event.model`` is set, that model on the instrument is held: its
        ready sheets are skipped, its in-flight sheets wait, and the
        instrument's other models run. When ``model`` is None the provider
        behind the limit is unknown, so every model on the instrument is held.
        A sheet that names no model is judged by its profile's default model.

        Sheets with fallback instruments advance to their fallback instead
        of waiting.
        """
        # One limit can be reported several times, by every sheet that was in
        # flight on the route, each with the wait its own output stated. The
        # block in force is the later of the one held and the one asked for:
        # a later, shorter report never shortens it. The daemon's mirror
        # (``RateLimitCoordinator.report_rate_limit``) keeps the same rule and
        # the same clamp, so the two agree.
        wait_seconds = event.wait_seconds
        if not math.isfinite(wait_seconds):
            wait_seconds = 0.0
        wait_seconds = max(0.0, min(wait_seconds, RESET_TIME_MAXIMUM_WAIT_SECONDS))
        now = time.monotonic()
        expires_at = now + wait_seconds
        extended = True
        inst = self._instruments.get(event.instrument)
        if inst is not None:
            if not event.model:
                held = inst.rate_limit_expires_at if inst.rate_limited else None
            else:
                held = inst.model_holds.get(event.model)
            # A block whose time has run out is over, fired timer or not.
            if held is not None and held > now and held >= expires_at:
                extended = False
                expires_at = held
            elif not event.model:
                inst.rate_limited = True
                inst.rate_limit_expires_at = expires_at
            else:
                inst.model_holds[event.model] = expires_at

        # Schedule a timer to auto-clear the rate limit when it expires.
        # Without this, WAITING sheets stay blocked forever unless manually
        # cleared via `mzt clear-rate-limits`. (F-112)
        if self._timer is not None:
            # getattr guards against __new__-constructed instances in tests.
            timers = getattr(self, "_rate_limit_timers", {})
            timer_key = (event.instrument, event.model or None)
            # The route's timer is replaced only when the block moved. A block
            # left as it was keeps its timer; if that timer is gone the route
            # gets one for the time the block has left, never for the new wait.
            # Another model's timer on the same instrument is left alone.
            if extended or timer_key not in timers:
                old_handle = timers.pop(timer_key, None)
                if old_handle is not None:
                    self._timer.cancel(old_handle)

                delay = wait_seconds if extended else max(0.0, expires_at - now)
                expiry_event = RateLimitExpired(
                    instrument=event.instrument,
                    model=event.model or None,
                    expires_at=expires_at if inst is not None else None,
                )
                handle = self._timer.schedule(delay, expiry_event)
                timers[timer_key] = handle
                _logger.info(
                    "baton.rate_limit.timer_scheduled",
                    extra={
                        "instrument": event.instrument,
                        "model": event.model,
                        "wait_seconds": delay,
                    },
                )
            else:
                _logger.info(
                    "baton.rate_limit.block_kept",
                    extra={
                        "instrument": event.instrument,
                        "model": event.model,
                        "asked_seconds": wait_seconds,
                        "remaining_seconds": max(0.0, expires_at - now),
                    },
                )

        # Update sheet-level state — dispatched/running sheets on this
        # instrument across ALL jobs.  When model is specified, only
        # sheets using that model are affected (per-model granularity).
        for job in self._jobs.values():
            for sheet in job.sheets.values():
                if sheet.instrument_name == event.instrument and sheet.status in (
                    BatonSheetStatus.DISPATCHED,
                    BatonSheetStatus.IN_PROGRESS,
                    BatonSheetStatus.WAITING,
                ):
                    # Per-model filtering: skip sheets using a different model.
                    # A sheet that names none runs its profile's default.
                    if event.model:
                        sheet_model = self.route_model(event.instrument, sheet.model)
                        if sheet_model is not None and sheet_model != event.model:
                            continue
                    # If the sheet has fallback instruments, advance to fallback
                    if sheet.has_fallback_available:
                        from_instrument = sheet.instrument_name or ""
                        fallback_name = sheet.advance_fallback(
                            reason="rate_limit",
                        )
                        if fallback_name is not None:
                            self._ensure_instrument_registered(fallback_name)
                            sheet.status = BatonSheetStatus.PENDING
                            # The moved sheet's own job: the sheets of several
                            # jobs share the instrument that reported the limit.
                            _logger.info(
                                "baton.rate_limit.fallback_advanced",
                                extra={
                                    "job_id": job.job_id,
                                    SHEET_NUM_KEY: sheet.sheet_num,
                                    "from_instrument": from_instrument,
                                    "fallback_instrument": fallback_name,
                                },
                            )
                        else:
                            sheet.status = BatonSheetStatus.WAITING
                    else:
                        sheet.status = BatonSheetStatus.WAITING
        self._state_dirty = True

    def _handle_rate_limit_expired(self, event: RateLimitExpired) -> None:
        """Rate limit cleared — unmark instrument and move waiting sheets back to pending.

        Ends one hold: the instrument-wide one when ``event.model`` is None,
        else that model's (GH #640). Waiting sheets on the instrument return to
        pending unless another hold still covers their route.
        """
        inst = self._instruments.get(event.instrument)
        # getattr guards against __new__-constructed instances in tests
        # that bypass __init__ and don't set _rate_limit_timers.
        timers = getattr(self, "_rate_limit_timers", None)
        timer_key = (event.instrument, event.model or None)
        if inst is not None and event.expires_at is not None:
            if not event.model:
                held = inst.rate_limit_expires_at if inst.rate_limited else None
            else:
                held = inst.model_holds.get(event.model)
            if held is not None and held != event.expires_at:
                # The block this timer was for is gone: extended, or cleared
                # and started again, while the event was on its way. The
                # block in force has its own timer; if that is missing, give
                # it one, so that refusing this event strands nothing.
                if (
                    self._timer is not None
                    and timers is not None
                    and timer_key not in timers
                ):
                    timers[timer_key] = self._timer.schedule(
                        max(0.0, held - time.monotonic()),
                        RateLimitExpired(
                            instrument=event.instrument,
                            model=event.model or None,
                            expires_at=held,
                        ),
                    )
                _logger.info(
                    "baton.rate_limit.stale_expiry_ignored",
                    extra={"instrument": event.instrument, "model": event.model},
                )
                return

        # Clear the hold this timer was for
        if inst is not None:
            if not event.model:
                inst.rate_limited = False
                inst.rate_limit_expires_at = None
            else:
                inst.model_holds.pop(event.model, None)

        # Clean up timer handle — timer already fired.
        if timers is not None:
            timers.pop(timer_key, None)

        # Move waiting sheets back to pending, except those another hold on
        # the instrument still covers: the instrument-wide one, or the hold on
        # the sheet's own model.
        still_wide = inst is not None and inst.rate_limited
        still_held = frozenset(inst.model_holds) if inst is not None else frozenset()
        for job in self._jobs.values():
            for sheet in job.sheets.values():
                if (
                    sheet.status == BatonSheetStatus.WAITING
                    and sheet.instrument_name == event.instrument
                ):
                    if still_wide:
                        continue
                    if still_held:
                        sheet_model = self.route_model(event.instrument, sheet.model)
                        if sheet_model is None or sheet_model in still_held:
                            continue
                    sheet.status = BatonSheetStatus.PENDING
        self._state_dirty = True

    def _release_stranded_waiting_sheets(self) -> int:
        """Return WAITING sheets whose current instrument is not rate-limited to PENDING.

        WAITING means "my route is rate-limited; a RateLimitExpired will
        wake me". A sheet WAITING on a route that no hold covers has no such
        timer and would wait forever. Swept only by an operator's
        clear-all (``mzt clear-rate-limits`` with no instrument): a single
        instrument's expiry or clear touches only that instrument's sheets,
        which five suites pin as the contract.
        """
        released = 0
        for job in self._jobs.values():
            for sheet in job.sheets.values():
                if sheet.status != BatonSheetStatus.WAITING:
                    continue
                if self.route_limited(sheet.instrument_name or "", sheet.model):
                    continue
                sheet.status = BatonSheetStatus.PENDING
                released += 1
                _logger.warning(
                    "baton.sheet.waiting_released",
                    extra={
                        "job_id": job.job_id,
                        SHEET_NUM_KEY: sheet.sheet_num,
                        "instrument": sheet.instrument_name,
                    },
                )
        if released:
            self._state_dirty = True
        return released

    def _handle_retry_due(self, event: RetryDue) -> None:
        """Timer fired — sheet is ready for retry."""
        job = self._jobs.get(event.job_id)
        if job is None:
            return
        if not self._event_generation_is_current(
            event.job_id,
            event.event_generation,
            event_type=type(event).__name__,
        ):
            return
        sheet = job.sheets.get(event.sheet_num)
        if (
            sheet is not None
            and event.dispatch_epoch is not None
            and event.dispatch_epoch != sheet.dispatch_epoch
        ):
            return
        if sheet is not None and sheet.status == BatonSheetStatus.RETRY_SCHEDULED:
            sheet.status = BatonSheetStatus.PENDING
            self._state_dirty = True

    def _handle_job_timeout(self, event: JobTimeout) -> None:
        """Job wall-clock timeout — cancel remaining sheets."""
        job = self._jobs.get(event.job_id)
        if job is None:
            return
        for sheet in job.sheets.values():
            if sheet.status not in _TERMINAL_BATON_STATUSES:
                self._set_sheet_terminal_status(event.job_id, sheet, BatonSheetStatus.CANCELLED)
                sheet.clear_dispatch_block()
        self._state_dirty = True
        _logger.warning(
            "baton.job.timeout",
            extra={"job_id": event.job_id},
        )

    def _handle_escalation_needed(self, event: EscalationNeeded) -> None:
        """Enter fermata — pause job, await composer decision.

        Terminal sheets are not affected — a completed/failed/skipped sheet
        cannot enter fermata. The job is still paused to await the composer's
        decision about the escalation context.
        """
        job = self._jobs.get(event.job_id)
        if job is None:
            return
        sheet = job.sheets.get(event.sheet_num)
        if sheet is not None and sheet.status not in _TERMINAL_BATON_STATUSES:
            sheet.status = BatonSheetStatus.FERMATA
        job.paused = True
        self._state_dirty = True
        _logger.info(
            "baton.job.paused.escalation_needed",
            extra={
                "job_id": event.job_id,
                "sheet_num": event.sheet_num,
                "reason": "escalation_needed",
            },
        )

    def _handle_escalation_resolved(self, event: EscalationResolved) -> None:
        """Composer made a decision on a fermata.

        Only unpauses the job if:
        1. The user didn't also pause it (user_paused)
        2. No other sheets are still in FERMATA (F-066)
        3. Cost limits aren't exceeded (F-067)
        """
        job = self._jobs.get(event.job_id)
        if job is None:
            return
        sheet = job.sheets.get(event.sheet_num)
        if sheet is not None and sheet.status == BatonSheetStatus.FERMATA:
            # Apply decision
            if event.decision == "retry":
                sheet.status = BatonSheetStatus.PENDING
            elif event.decision == "skip":
                self._set_sheet_terminal_status(event.job_id, sheet, BatonSheetStatus.SKIPPED)
                sheet.clear_dispatch_block()
            elif event.decision == "accept":
                self._set_sheet_terminal_status(event.job_id, sheet, BatonSheetStatus.COMPLETED)
                sheet.clear_dispatch_block()
            else:
                self._fail_sheet(
                    event.job_id,
                    sheet,
                    ErrorCode.UNKNOWN.value,
                    f"Escalation resolved with decision: {event.decision}",
                )
        # F-066: Only unpause if no sheets are still in FERMATA.
        # F-067: Re-check cost limits after unpausing.
        any_fermata = any(s.status == BatonSheetStatus.FERMATA for s in job.sheets.values())
        if sheet is not None:
            self._release_escalation_pause(job, event.sheet_num)
        if not job.user_paused:
            if not any_fermata and (job.flow is None or job.flow.state.pause_reason is None):
                job.paused = False
                # F-067: re-check cost limits — may re-pause
                self._check_job_cost_limit(event.job_id)
        self._state_dirty = True

    def _handle_escalation_timeout(self, event: EscalationTimeout) -> None:
        """No escalation response — default to safe action (fail sheet).

        Only unpauses if:
        1. The user didn't also pause it (user_paused)
        2. No other sheets are still in FERMATA (F-066)
        3. Cost limits aren't exceeded (F-067)
        """
        job = self._jobs.get(event.job_id)
        if job is None:
            return
        sheet = job.sheets.get(event.sheet_num)
        if sheet is not None and sheet.status == BatonSheetStatus.FERMATA:
            self._fail_sheet(
                event.job_id,
                sheet,
                ErrorCode.UNKNOWN.value,
                "Escalation timed out with no response",
            )
        # F-066: Only unpause if no sheets are still in FERMATA.
        # F-067: Re-check cost limits after unpausing.
        any_fermata = any(s.status == BatonSheetStatus.FERMATA for s in job.sheets.values())
        if sheet is not None:
            self._release_escalation_pause(job, event.sheet_num)
        if not job.user_paused:
            if not any_fermata and (job.flow is None or job.flow.state.pause_reason is None):
                job.paused = False
                # F-067: re-check cost limits — may re-pause
                self._check_job_cost_limit(event.job_id)
        self._state_dirty = True

    def request_pause(self, job_id: str) -> bool:
        """Eagerly close the dispatch gate for a job, synchronously (#184).

        Called from the producer side (``JobManager.pause_job``) BEFORE the
        ``PauseJob`` event is enqueued. ``dispatch_ready`` gates on ``job.paused``,
        but that flag was previously set only when the ``PauseJob`` event was
        *processed* — so a sheet completion queued ahead of the pause would
        dispatch the next sheet before the pause was seen. Setting the gate here,
        synchronously, closes the race: on the single-threaded event loop no
        dispatch can run between this call and the caller's next ``await``.

        Sets ``user_paused`` too (not just ``paused``): otherwise an escalation
        timeout — which clears ``paused`` only ``if not user_paused`` — could
        unpause a user-paused job in the window before the ``PauseJob`` event
        lands (#326). ``_handle_pause_job`` then becomes an idempotent re-set.

        Returns True if the job exists in the baton, False otherwise.
        """
        job = self._jobs.get(job_id)
        if job is None:
            return False
        job.paused = True
        job.user_paused = True
        self._state_dirty = True
        return True

    def _handle_pause_job(self, event: PauseJob) -> None:
        """Pause dispatching for a job (user-initiated)."""
        job = self._jobs.get(event.job_id)
        if job is not None:
            job.paused = True
            job.user_paused = True
            self._state_dirty = True
            _logger.info(
                "baton.job.paused.user_initiated",
                extra={"job_id": event.job_id, "reason": "user_initiated"},
            )

    def _handle_resume_job(self, event: ResumeJob) -> None:
        """Resume dispatching for a paused job (user-initiated).

        After clearing the user pause, re-checks cost limits (F-140).
        Without this, a cost-paused job would resume and dispatch sheets
        before the next attempt result triggers a cost re-check. This is
        the same pattern as F-067 (escalation unpause overrides cost pause).
        """
        job = self._jobs.get(event.job_id)
        if job is not None:
            job.paused = False
            job.user_paused = False
            # F-140: Re-check cost limits — may re-pause if cost exceeded.
            # Without this, one dispatch cycle can bypass cost enforcement.
            self._check_job_cost_limit(event.job_id)
            self._state_dirty = True

    def _handle_cancel_job(self, event: CancelJob) -> None:
        """Cancel all sheets and deregister the job."""
        job = self._jobs.get(event.job_id)
        if job is not None:
            for sheet in job.sheets.values():
                if sheet.status not in _TERMINAL_BATON_STATUSES:
                    self._set_sheet_terminal_status(event.job_id, sheet, BatonSheetStatus.CANCELLED)
                    sheet.clear_dispatch_block()
            self.deregister_job(event.job_id)
            _logger.info(
                "baton.job.cancelled",
                extra={"job_id": event.job_id},
            )

    def _handle_shutdown(self, event: ShutdownRequested) -> None:
        """Begin shutdown."""
        self._shutting_down = True
        if not event.graceful:
            # Cancel all non-terminal sheets
            for job in self._jobs.values():
                for sheet in job.sheets.values():
                    if sheet.status not in _TERMINAL_BATON_STATUSES:
                        self._set_sheet_terminal_status(
                            job.job_id,
                            sheet,
                            BatonSheetStatus.CANCELLED,
                        )
                        sheet.clear_dispatch_block()
        _logger.info(
            "baton.shutdown",
            extra={"graceful": event.graceful},
        )

    async def _handle_process_exited(self, event: ProcessExited) -> None:
        """Backend process died — mark sheet as crashed if running.

        Process crashes are treated like execution failures: they consume
        retry budget and route through the same exhaustion/healing/escalation
        paths as regular failures.

        F-063: Uses record_attempt() to maintain the single-point-of-accounting
        invariant. A synthetic SheetAttemptResult preserves cost/duration tracking
        and ensures crash attempts appear in the attempt history.
        """
        job = self._jobs.get(event.job_id)
        if job is None:
            return
        registration_token = job.registration_token
        sheet = job.sheets.get(event.sheet_num)
        if sheet is not None and sheet.status == BatonSheetStatus.DISPATCHED:
            # F-063: Create a synthetic attempt result for the crash.
            # record_attempt() handles cost, duration, and attempt counting.
            crash_result = SheetAttemptResult(
                job_id=event.job_id,
                sheet_num=event.sheet_num,
                instrument_name=sheet.instrument_name or "",
                attempt=sheet.normal_attempts + 1,
                event_generation=job.event_generation,
                execution_success=False,
                exit_code=event.exit_code,
                duration_seconds=0.0,
                cost_usd=0.0,
                error_classification="PROCESS_CRASH",
                error_message=f"Backend process {event.pid} exited unexpectedly"
                + (f" with code {event.exit_code}" if event.exit_code is not None else ""),
            )
            sheet.record_attempt(crash_result)
            if self._settle_queued_skip_on_attempt_end(job, sheet, crash_result):
                return
            self._update_instrument_on_failure(sheet.instrument_name or "")
            if not sheet.can_retry:
                await self._handle_exhaustion(event.job_id, event.sheet_num, sheet)
                if not self.is_job_registration_current(event.job_id, registration_token):
                    return
            else:
                self._schedule_retry(event.job_id, event.sheet_num, sheet)
            self._state_dirty = True

    def _handle_stale_check(self, event: StaleCheck) -> None:
        """Check if a dispatched sheet has gone stale (task dead, no result).

        StaleCheck is a safety net for when a musician task exits without
        reporting. It fires AFTER timeout + buffer. It does NOT enforce
        the timeout — the backend does that. StaleCheck only intervenes
        when the sheet is still DISPATCHED after the timeout, meaning the
        musician died silently.

        The actual liveness check (is the asyncio Task alive?) happens in
        the adapter, which has access to _active_tasks. The core handler
        just logs — the adapter intercepts StaleCheck events before they
        reach here and handles liveness-aware recovery.
        """
        job = self._jobs.get(event.job_id)
        if job is None:
            return
        sheet = job.sheets.get(event.sheet_num)
        if sheet is None:
            return
        if sheet.status != BatonSheetStatus.DISPATCHED:
            return  # Already completed/failed — not stale

        # Log for observability. The adapter handles the actual recovery
        # decision based on whether the musician task is still alive.
        _logger.info(
            "baton.stale_check.dispatched",
            extra={
                "job_id": event.job_id,
                SHEET_NUM_KEY: event.sheet_num,
                "instrument": sheet.instrument_name,
            },
        )

    def _handle_resource_anomaly(self, event: ResourceAnomaly) -> None:
        """Handle resource pressure events from the monitor.

        When severity is "critical", stop dispatching new sheets by setting
        _shutting_down. Running sheets continue to completion. When the
        pressure clears (a subsequent non-critical event), dispatching resumes.
        """
        if event.severity == "critical":
            # Don't set _shutting_down — that's permanent. Instead, pause
            # all jobs. They'll resume when pressure clears.
            paused_count = 0
            for job in self._jobs.values():
                if not job.paused:
                    job.paused = True
                    paused_count += 1
            if paused_count:
                self._state_dirty = True
            _logger.warning(
                "baton.resource.critical_backpressure",
                extra={
                    "metric": event.metric,
                    "value": event.value,
                    "jobs_paused": paused_count,
                },
            )
        else:
            # Non-critical: unpause jobs that were paused by backpressure
            # (but not user-paused jobs)
            unpaused_count = 0
            for job in self._jobs.values():
                if job.paused and not job.user_paused:
                    job.paused = False
                    unpaused_count += 1
            if unpaused_count:
                self._state_dirty = True
            _logger.info(
                "baton.resource.pressure_eased",
                extra={
                    "metric": event.metric,
                    "value": event.value,
                    "jobs_unpaused": unpaused_count,
                },
            )

    def _handle_pacing_complete(self, event: PacingComplete) -> None:
        """Inter-sheet pacing delay elapsed — allow dispatch for this job."""
        job = self._jobs.get(event.job_id)
        if job is not None and self._event_generation_is_current(
            event.job_id,
            event.event_generation,
            event_type=type(event).__name__,
        ):
            job.pacing_active = False
            self._state_dirty = True
            _logger.debug(
                "baton.pacing.complete",
                extra={"job_id": event.job_id},
            )

    def _schedule_pacing(self, job_id: str) -> None:
        """Schedule an inter-sheet pacing delay after a sheet completes.

        Called after a sheet reaches COMPLETED. If the job has
        pacing_seconds > 0, sets pacing_active=True and schedules a
        PacingComplete timer. Dispatch skips pacing-active jobs.

        GH#167: Skip pacing when other sheets are still DISPATCHED.
        Pacing exists to prevent rapid-fire sequential dispatch from
        hammering backends. When a parallel wave is in progress (other
        sheets still running), pacing would block independent sheets
        from dispatching — defeating the purpose of parallel execution.
        Only pace when the completing sheet is the last running sheet.
        """
        job = self._jobs.get(job_id)
        if job is None or job.pacing_seconds <= 0:
            return

        # Count sheets still in DISPATCHED status for this job
        still_dispatched = sum(
            1 for s in job.sheets.values() if s.status == BatonSheetStatus.DISPATCHED
        )
        if still_dispatched > 0:
            _logger.debug(
                "baton.pacing.skipped_parallel_wave",
                extra={
                    "job_id": job_id,
                    "still_dispatched": still_dispatched,
                },
            )
            return

        job.pacing_active = True
        self._state_dirty = True
        if self._timer is not None:
            self._timer.schedule(
                job.pacing_seconds,
                PacingComplete(
                    job_id=job_id,
                    event_generation=job.event_generation,
                ),
            )
            _logger.debug(
                "baton.pacing.scheduled",
                extra={
                    "job_id": job_id,
                    "delay_seconds": job.pacing_seconds,
                },
            )

    # =========================================================================
    # Dependency Failure Propagation
    # =========================================================================

    def _propagate_failure_to_dependents(self, job_id: str, failed_sheet_num: int) -> None:
        """Mark downstream sheets as SKIPPED when their dependencies are
        unsatisfiable AND all sibling dependencies are terminal.

        This mirrors the legacy runner's approach: a single sheet failure
        does NOT cascade instantly. Downstream sheets simply never become
        "ready" (get_ready_sheets checks _is_dependency_satisfied, which
        requires COMPLETED or SKIPPED). They sit in PENDING until all
        their dependencies reach terminal state.

        When ALL dependencies of a downstream sheet are terminal and at
        least one is FAILED, that sheet is marked SKIPPED (not FAILED —
        the work was never attempted, it was blocked). This prevents
        premature cascade in fan-out stages: 1 of 18 voices failing
        doesn't kill the other 17 or their downstream.
        """
        job = self._jobs.get(job_id)
        if job is None:
            return

        fail_fast_skipped = False
        if job.fail_fast:
            for sheet_num, fail_fast_sheet in job.sheets.items():
                if fail_fast_sheet.status not in _DISPATCHABLE_BATON_STATUSES:
                    continue
                if self._active_execution_probe is not None and self._active_execution_probe(
                    job_id, sheet_num
                ):
                    continue
                reason = f"Fail-fast after sheet {failed_sheet_num} failed"
                # Reuse the canonical skip transition so terminal guards,
                # dirty-state persistence, and logging stay on one path.
                self._handle_sheet_skipped(
                    SheetSkipped(
                        job_id=job_id,
                        sheet_num=sheet_num,
                        reason=reason,
                        event_generation=job.event_generation,
                    )
                )
                if fail_fast_sheet.status == BatonSheetStatus.SKIPPED:
                    fail_fast_sheet.error_message = reason
                    fail_fast_sheet.error_code = ErrorCode.UNKNOWN.value
                    fail_fast_skipped = True

        # Build a reverse dependency map: sheet_num → list of sheets
        # that depend on it
        dependents: dict[int, list[int]] = {}
        for sheet_num, deps in job.dependencies.items():
            for dep in deps:
                if dep not in dependents:
                    dependents[dep] = []
                dependents[dep].append(sheet_num)

        # Walk downstream from the failed sheet. Only mark sheets whose
        # dependencies are ALL terminal with at least one FAILED.
        queue = list(dependents.get(failed_sheet_num, []))
        visited: set[int] = set()

        while queue:
            current = queue.pop(0)
            if current in visited:
                continue
            visited.add(current)

            sheet = job.sheets.get(current)
            if sheet is None:
                continue

            if sheet.status in _TERMINAL_BATON_STATUSES:
                # Don't modify this sheet (terminal is absorbing), but
                # still walk through to check its downstream dependents.
                # Without this, sheets downstream of already-cancelled or
                # already-failed intermediates are never visited and become
                # zombies (stuck in PENDING with unsatisfiable deps).
                for downstream in dependents.get(current, []):
                    if downstream not in visited:
                        queue.append(downstream)
                continue

            # Check if ANY dependency is terminal and unsatisfied
            # (FAILED, CANCELLED, or cascade-SKIPPED with error_code).
            # A single unsatisfied terminal dep is enough to block the
            # sheet permanently — it can never run because ALL deps must
            # be satisfied for dispatch.
            deps = job.dependencies.get(current, [])
            any_unsatisfied = False
            blocking_dep = failed_sheet_num  # Default for error msg
            for dep_num in deps:
                dep_sheet = job.sheets.get(dep_num)
                if dep_sheet is None:
                    continue
                if dep_sheet.status in _TERMINAL_BATON_STATUSES and not self._is_dep_satisfied(
                    dep_sheet
                ):
                    any_unsatisfied = True
                    blocking_dep = dep_num
                    break

            if not any_unsatisfied:
                # No terminal-unsatisfied dependency — this sheet may
                # still become runnable once its deps complete.
                continue

            # At least one dep is terminal and unsatisfied → SKIPPED
            # (not FAILED — the sheet was never attempted, just blocked)
            reason = f"Blocked by failed dependency: sheet {blocking_dep}"
            self._handle_sheet_skipped(
                SheetSkipped(
                    job_id=job_id,
                    sheet_num=current,
                    reason=reason,
                    event_generation=job.event_generation,
                )
            )
            sheet.error_message = reason
            sheet.error_code = ErrorCode.UNKNOWN.value
            _logger.info(
                "baton.sheet.dependency_blocked",
                extra={
                    "job_id": job_id,
                    SHEET_NUM_KEY: current,
                    "failed_dependency": failed_sheet_num,
                },
            )

            # Continue propagation to this sheet's dependents
            for downstream in dependents.get(current, []):
                if downstream not in visited:
                    queue.append(downstream)

        if visited or fail_fast_skipped:
            self._state_dirty = True
            # Wake the event loop so _check_completions runs. Without this,
            # if failure propagation made all remaining sheets terminal, the
            # loop blocks on inbox.get() and the job hangs until an unrelated
            # event arrives. The DispatchRetry is a no-op for dispatch (nothing
            # to dispatch) but triggers the completion check in the adapter.
            # Coalesced so a wide fan-in cascade can't queue N redundant wakes.
            self.enqueue_dispatch_retry()

    # =========================================================================
    # Main Loop
    # =========================================================================

    async def run(self) -> None:
        """The baton's main event loop.

        Processes events from the inbox, updates state, and dispatches
        ready sheets. Runs until a ShutdownRequested event is received.
        """
        self._running = True
        _logger.info("baton.started")

        try:
            while not self._shutting_down:
                event = await self._inbox.get()
                await self.handle_event(event)
                # dispatch_ready() would be called here when wired to
                # conductor
        except asyncio.CancelledError:
            _logger.info("baton.cancelled")
            raise
        finally:
            self._running = False
            _logger.info("baton.stopped")

    # =========================================================================
    # Diagnostics
    # =========================================================================

    def get_diagnostics(self, job_id: str) -> dict[str, Any] | None:
        """Get diagnostic information for a job.

        Returns a dict with sheet counts by status, instrument state,
        and other debugging information. Returns None if job not found.
        """
        job = self._jobs.get(job_id)
        if job is None:
            return None

        status_counts: dict[str, int] = {}
        instruments_used: set[str] = set()
        for sheet in job.sheets.values():
            status_key = sheet.status.value
            status_counts[status_key] = status_counts.get(status_key, 0) + 1
            if sheet.instrument_name:
                instruments_used.add(sheet.instrument_name)

        return {
            "job_id": job_id,
            "paused": job.paused,
            "sheets": {
                "total": len(job.sheets),
                **status_counts,
            },
            "instruments_used": sorted(instruments_used),
            "parallel_policy": {
                "max_concurrent": job.max_concurrent,
                "fail_fast": job.fail_fast,
                "stagger_delay_ms": job.stagger_delay_ms,
            },
            # Inbox depth observability (#222) — the inbox is process-wide, not
            # per-job, but surfacing it here makes a consumer stall visible via
            # `mzt diagnose` without a log grep.
            "inbox_depth": self._inbox.qsize(),
            "inbox_high_water": self._inbox_high_water,
        }
