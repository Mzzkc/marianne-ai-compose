"""Baton dispatch logic — ready sheet resolution and dispatch.

Called after every event in the baton's main loop. Finds sheets that
are ready to execute and dispatches them via a callback, respecting:

- Global concurrency limit (max_concurrent_sheets)
- Per-instrument concurrency limits
- Instrument rate limit state
- Circuit breaker state
- Cost limits (future — checked but not enforced here)
- Backpressure (checked via baton._shutting_down)

The dispatch function is stateless — it reads baton state, makes
decisions, and calls the dispatch callback. It does not own any
state of its own.

Design notes:
- dispatch_ready() is a free function, not a method on BatonCore.
  This keeps the core focused on state management and event handling.
  The conductor calls dispatch_ready() after the baton processes each event.
- The dispatch callback is async to allow backend acquisition and task creation.
- Sheets are marked as 'dispatched' by the callback, not by dispatch_ready().
  This ensures that only actually-dispatched sheets consume concurrency slots.

See: ``docs/plans/2026-03-26-baton-design.md`` — Dispatch Logic section
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from marianne.core.constants import SHEET_NUM_KEY
from marianne.core.logging import get_logger
from marianne.daemon.baton.core import BatonCore
from marianne.daemon.baton.events import DispatchRetry, SheetDispatched
from marianne.daemon.baton.state import (
    _DISPATCHABLE_BATON_STATUSES,
    BatonSheetStatus,
    SheetExecutionState,
    route_label,
)

_logger = get_logger("daemon.baton.dispatch")

# Type alias for the dispatch callback.
# ``False`` means the registration became stale before physical dispatch.
# ``None`` remains success for compatibility with legacy/direct callbacks.
DispatchCallback = Callable[
    [str, int, SheetExecutionState],
    Awaitable[bool | None],
]


@dataclass
class DispatchConfig:
    """Configuration for the dispatch logic.

    Attributes:
        max_concurrent_sheets: Global ceiling on concurrent sheet tasks.
        instrument_concurrency: Per-instrument concurrency limits (fallback
            when no model-specific limit exists).
        model_concurrency: Per-(instrument, model) concurrency limits.
            Keys are ``"instrument:model"`` strings. Takes priority over
            instrument_concurrency when the sheet has a known model.
        rate_limited_instruments: Instrument names held as a whole by a rate
            limit whose model is unknown.
        rate_limited_models: Instrument name → the models on it held by a rate
            limit that named them (GH #640). The instrument's other models run.
        default_models: Instrument name → its profile's default model, which is
            the model of a sheet that names none.
        open_circuit_breakers: Set of instrument names with open circuit breakers.
        stagger_delay_ms: Minimum spacing (ms) between dispatches of sheets
            sharing an instrument (#340). 0 = no stagger (all same-instrument
            ready sheets dispatch in one cycle, the historical behavior).
        time_fn: Monotonic clock source for the stagger gate. Injectable for
            deterministic tests; defaults to ``time.monotonic``.
        job_max_concurrent: Per-job ceilings for parallel-enabled jobs only.
        job_stagger_delay_ms: Per-job same-instrument stagger policy.
        profile_loaded: Names of the instrument profiles the backend pool can
            acquire, or None when nothing vouches for the pool (bare cores and
            direct callers), in which case the baton's own registration decides.
            A fallback is eligible only while it is in this set (#607).
        active_executions: Physical musician occupancy keyed by job/sheet, with
            the actual instrument/model acquired for that task. None preserves
            state-based behavior for direct and legacy callers.
    """

    max_concurrent_sheets: int = 10
    instrument_concurrency: dict[str, int] = field(default_factory=dict)
    model_concurrency: dict[str, int] = field(default_factory=dict)
    rate_limited_instruments: set[str] = field(default_factory=set)
    rate_limited_models: dict[str, frozenset[str]] = field(default_factory=dict)
    default_models: dict[str, str] = field(default_factory=dict)
    open_circuit_breakers: set[str] = field(default_factory=set)
    stagger_delay_ms: int = 0
    job_max_concurrent: dict[str, int] = field(default_factory=dict)
    job_stagger_delay_ms: dict[str, int] = field(default_factory=dict)
    profile_loaded: frozenset[str] | None = None
    active_executions: dict[
        tuple[str, int], tuple[str, str | None]
    ] | None = None
    time_fn: Callable[[], float] = time.monotonic

    def route_model(self, instrument: str, model: str | None) -> str | None:
        """The model a route runs: the one named, else the profile's default, else unknown."""
        return model or self.default_models.get(instrument)

    def route_limited(self, instrument: str, model: str | None) -> bool:
        """Whether a rate limit holds this route (GH #640).

        An instrument-wide hold holds every route on the instrument. A model
        hold holds its own model; a route whose model is unknown cannot be told
        apart from the held one, so any model hold on the instrument holds it.
        """
        if instrument in self.rate_limited_instruments:
            return True
        held = self.rate_limited_models.get(instrument)
        if not held:
            return False
        resolved = self.route_model(instrument, model)
        return resolved is None or resolved in held

    def held_model(self, instrument: str, model: str | None) -> str | None:
        """The model whose own hold holds this route, or None.

        None when the hold is instrument-wide, or the route's model is
        unknown: then no single model is the reason and none is named.
        """
        if instrument in self.rate_limited_instruments:
            return None
        resolved = self.route_model(instrument, model)
        if resolved is not None and resolved in self.rate_limited_models.get(instrument, ()):
            return resolved
        return None

    def limited_routes(self) -> list[str]:
        """Every held route as people read it: ``instrument`` or ``instrument:model``."""
        routes = sorted(self.rate_limited_instruments)
        for instrument, models in sorted(self.rate_limited_models.items()):
            routes.extend(route_label(instrument, model) for model in sorted(models))
        return routes


@dataclass
class DispatchResult:
    """Result of a dispatch_ready() call.

    Provides feedback on what happened: how many sheets were dispatched,
    which ones, and why others were skipped.
    """

    dispatched_count: int = 0
    dispatched_sheets: list[tuple[str, int]] = field(default_factory=list)
    blocked_sheets: list[tuple[str, int]] = field(default_factory=list)
    skipped_reasons: dict[str, int] = field(default_factory=dict)

    def record_dispatch(self, job_id: str, sheet_num: int) -> None:
        """Record a successful dispatch."""
        self.dispatched_count += 1
        self.dispatched_sheets.append((job_id, sheet_num))

    def record_skip(
        self,
        reason: str,
        *,
        job_id: str | None = None,
        sheet_num: int | None = None,
        blocked_changed: bool = False,
    ) -> None:
        """Record a skipped sheet with reason."""
        self.skipped_reasons[reason] = self.skipped_reasons.get(reason, 0) + 1
        if blocked_changed and job_id is not None and sheet_num is not None:
            self.blocked_sheets.append((job_id, sheet_num))


def _load_ratio(
    instrument: str,
    model: str | None,
    config: DispatchConfig,
    model_running: dict[str, int],
) -> float:
    """Live occupancy of one route as a fraction of its cap (0.0 = idle).

    Unknown cap reads as the per-instrument default the baton registers (4),
    so an entry with no profile-declared cap is still comparable.
    """
    key = f"{instrument}:{model}" if model else instrument
    running = model_running.get(key, 0)
    cap = config.model_concurrency.get(key)
    if cap is None:
        cap = config.instrument_concurrency.get(instrument)
    if cap is None or cap <= 0:
        cap = 4
    return running / cap


def _route_key(instrument: str, model: str | None) -> str:
    """The concurrency key of a route: ``instrument:model``, or the bare instrument."""
    return route_label(instrument, model)


def _entry_model(entry_config: dict[str, Any]) -> str | None:
    """The model a chain entry's config names, or None for its profile default."""
    raw = entry_config.get("model")
    return str(raw) if raw is not None else None


def _configured_chain(sheet: SheetExecutionState) -> list[tuple[str, dict[str, Any]]]:
    """The sheet's chain in AUTHORED order, each route paired with its config.

    The persisted authored chain is the one source of truth, so a second move
    still promotes one authored entry and leaves the rest in the order the
    author wrote them. A state without one (older checkpoints, hand-built
    states) reads its live layout, including a missing config.
    """
    if sheet.authored_chain:
        return [(entry.name, dict(entry.config)) for entry in sheet.authored_chain]
    primary_name = sheet.instrument_name or ""
    primary_config: dict[str, Any] = (
        dict(sheet.primary_config) if sheet.primary_config is not None
        else ({"model": sheet.model} if sheet.model else {})
    )
    chain: list[tuple[str, dict[str, Any]]] = [(primary_name, primary_config)]
    for idx, name in enumerate(sheet.fallback_chain):
        entry_config = (
            dict(sheet.fallback_configs[idx]) if idx < len(sheet.fallback_configs) else {}
        )
        chain.append((name, entry_config))
    return chain


def _reorder_chain(
    sheet: SheetExecutionState,
    chain: list[tuple[str, dict[str, Any]]],
    chosen_index: int,
    *,
    reason: str,
) -> None:
    """Promote one authored entry; the rest follow in authored order.

    Route, model and config move together, and the move is recorded through the
    bounded history helper.
    """
    import datetime as _dt

    primary_name = sheet.instrument_name or ""
    best_inst, best_config = chain[chosen_index]
    best_model = _entry_model(best_config)
    reordered = [chain[chosen_index]] + [c for i, c in enumerate(chain) if i != chosen_index]
    sheet.instrument_name = best_inst
    sheet.model = best_model
    sheet.instrument_model = best_model
    sheet.primary_config = best_config
    sheet.fallback_chain = [inst for inst, _ in reordered[1:]]
    sheet.fallback_configs = [cfg for _, cfg in reordered[1:]]
    sheet.add_fallback_to_history({
        "from": primary_name,
        "to": best_inst,
        "reason": reason,
        "timestamp": _dt.datetime.now(tz=_dt.UTC).isoformat(),
    })
    _logger.info(
        f"dispatch.{reason}",
        extra={
            "sheet_num": sheet.sheet_num,
            "from": primary_name,
            "to": best_inst,
            "model": best_model,
        },
    )


def _held_route(config: DispatchConfig, instrument: str, model: str | None) -> dict[str, object]:
    """What a rate-limit skip records: the instrument, and the model when it is known."""
    held: dict[str, object] = {"instrument": instrument}
    resolved = config.held_model(instrument, model)
    if resolved is not None:
        held["model"] = resolved
    return held


def _route_available(
    baton: BatonCore,
    instrument: str,
    model: str | None,
    config: DispatchConfig,
) -> bool:
    """Whether a fallback route may be chosen at all: loaded, usable, healthy.

    One predicate for every dispatch-time mover. With a profile authority bound,
    the profile must be loaded (an auto-registered name is not an installed
    one); without one, the baton's own registration vouches.
    """
    if config.profile_loaded is not None:
        if instrument not in config.profile_loaded:
            return False
    elif instrument not in baton._instruments:
        return False
    return (
        not config.route_limited(instrument, model)
        and instrument not in config.open_circuit_breakers
    )


def _route_blocker(
    baton: BatonCore,
    instrument: str,
    model: str | None,
    config: DispatchConfig,
) -> str | None:
    """Why a sheet's CURRENT route cannot be dispatched on: its skip reason, or None.

    ``rate_limited`` when a hold covers the route (instrument plus model, GH #640);
    ``circuit_breaker`` when the breaker is open or the instrument is not
    registered. The hold is named first when both apply, as it always was.

    This is not ``_route_available`` turned around. That predicate also asks
    whether a profile is loaded, which decides where a sheet may MOVE; a sheet
    already on a registered instrument whose profile is not loaded is not
    stopped here, and fails where it is dispatched, as before.
    """
    if config.route_limited(instrument, model):
        return "rate_limited"
    if instrument in config.open_circuit_breakers or instrument not in baton._instruments:
        return "circuit_breaker"
    return None


def _walk_to_available_route(
    baton: BatonCore,
    sheet: SheetExecutionState,
    job_id: str,
    config: DispatchConfig,
) -> bool:
    """Move a sheet to the first later chain entry that can run right now.

    The one walk behind both dispatch-time reasons (a held route, GH #521; an
    open breaker or unregistered instrument, #170). It looks ahead with
    ``_route_available``, which asks of every entry the same three things
    (profile loaded, not rate-limited for its route, breaker closed), and only
    then moves: entries that cannot run are stepped over, each recorded with why
    the entry it leaves cannot run. When no entry can run the sheet is not
    touched, so its chain is whole for whichever entry becomes available first.
    Stepping onto a route that cannot run also granted a fresh retry budget
    (``advance_fallback`` resets it); a walk that never lands there cannot.

    Returns True when the sheet moved.
    """
    start = sheet.current_instrument_index
    target: int | None = None
    for idx in range(start, len(sheet.fallback_chain)):
        entry_config = sheet.fallback_configs[idx] if idx < len(sheet.fallback_configs) else {}
        if _route_available(
            baton, sheet.fallback_chain[idx], _entry_model(entry_config), config
        ):
            target = idx
            break
    if target is None:
        return False
    for _ in range(start, target + 1):
        reason = (
            "rate_limit"
            if config.route_limited(sheet.instrument_name or "", sheet.model)
            else "unavailable"
        )
        baton._advance_fallback_at_dispatch(sheet, job_id, reason)
    return True


def _route_full(
    instrument: str,
    model: str | None,
    config: DispatchConfig,
    model_running: dict[str, int],
) -> bool:
    """Whether a route has no free slot. A model cap outranks the instrument cap."""
    key = f"{instrument}:{model}" if model else instrument
    limit = config.model_concurrency.get(key)
    if limit is None:
        limit = config.instrument_concurrency.get(instrument)
    return limit is not None and model_running.get(key, 0) >= limit


def _running_index(sheet: SheetExecutionState, chain: list[tuple[str, dict[str, Any]]]) -> int:
    """Position, in the authored chain, of the route the sheet currently stands on."""
    running = (sheet.instrument_name or "", sheet.model)
    for index, (name, entry_config) in enumerate(chain):
        if (name, _entry_model(entry_config)) == running:
            return index
    return 0


def _is_fresh(sheet: SheetExecutionState) -> bool:
    """A sheet may still be moved before its first attempt of the current epoch.

    A reopened loop member is fresh again: its authored route comes back with
    the reopen, and history from an earlier epoch does not pin it to the route
    it happened to run on then. A sheet that already ran in this epoch, or sits
    beyond position 0, keeps its route.
    """
    return sheet.current_instrument_index == 0 and not sheet.attempted_in_epoch()


class _PrimaryDemand:
    """Which routes some ready sheet is waiting on as its OWN authored primary.

    Borrowing is bounded (#607): a sheet may take a route that is not its
    primary only while no other ready sheet has that route as its primary.
    Without the bound, a fan-out takes every fallback route's free slots in one
    pass and a later job whose primary a route is gets nothing until the
    fan-out drains.

    Built lazily, once per dispatch pass, and only when some sheet actually
    needs a move, so a pass where nothing moves pays nothing. Membership is
    re-read at query time: a sheet that has been seated no longer reserves.
    Same-job sheets count too, so an early fan-out cannot starve its own later
    sheet. A job already at its own concurrency ceiling reserves nothing: its
    sheets could not use the slot.
    """

    def __init__(
        self,
        baton: BatonCore,
        config: DispatchConfig,
        job_running: dict[str, int],
        occupied: dict[tuple[str, int], tuple[str, str | None]],
    ) -> None:
        self._baton = baton
        self._config = config
        self._job_running = job_running
        self._occupied = occupied
        self._by_route: dict[str, list[SheetExecutionState]] | None = None

    def _build(self) -> dict[str, list[SheetExecutionState]]:
        by_route: dict[str, list[SheetExecutionState]] = {}
        for job_id, job in self._baton._jobs.items():
            if job.paused:
                continue
            limit = self._config.job_max_concurrent.get(job_id)
            if limit is not None and self._job_running.get(job_id, 0) >= limit:
                continue
            for waiting in self._baton.get_ready_sheets(job_id):
                if (job_id, waiting.sheet_num) in self._occupied:
                    continue  # a musician still holds it; it cannot use a slot
                head_name, head_config = _configured_chain(waiting)[0]
                by_route.setdefault(
                    _route_key(head_name, _entry_model(head_config)), []
                ).append(waiting)
        return by_route

    def reserved_against(
        self, mover: SheetExecutionState, instrument: str, model: str | None,
    ) -> bool:
        """Whether another ready sheet has this route as its authored primary."""
        if self._by_route is None:
            self._by_route = self._build()
        head_name, head_config = _configured_chain(mover)[0]
        key = _route_key(instrument, model)
        if key == _route_key(head_name, _entry_model(head_config)):
            return False  # the mover's own primary is never someone else's to guard
        return any(
            other is not mover and other.status in _DISPATCHABLE_BATON_STATUSES
            for other in self._by_route.get(key, ())
        )


def _capacity_fallback(
    baton: BatonCore,
    sheet: SheetExecutionState,
    config: DispatchConfig,
    model_running: dict[str, int],
    demand: _PrimaryDemand,
) -> bool:
    """Choose the first healthy authored fallback with an available slot."""
    if not _is_fresh(sheet) or not sheet.fallback_chain:
        return False
    chain = _configured_chain(sheet)
    running_index = _running_index(sheet, chain)
    for index, (instrument, entry_config) in enumerate(chain):
        if index == running_index:
            continue
        if not _route_available(baton, instrument, _entry_model(entry_config), config):
            continue
        if _route_full(instrument, _entry_model(entry_config), config, model_running):
            continue
        if demand.reserved_against(sheet, instrument, _entry_model(entry_config)):
            continue
        _reorder_chain(sheet, chain, index, reason="capacity")
        return True
    return False


def _balance_chain(
    baton: BatonCore,
    sheet: SheetExecutionState,
    config: DispatchConfig,
    model_running: dict[str, int],
    demand: _PrimaryDemand,
) -> None:
    """Rotate the sheet's chain so the least-loaded entry is its primary.

    Candidates are the current primary plus every fallback entry that is
    registered and neither rate-limited nor circuit-open. The lowest load
    ratio wins; ties keep the authored order, so an idle chain is unchanged.
    The rotation is a plain re-ordering of the chain (the displaced primary
    becomes a fallback), which keeps every later fallback advance correct.
    Each entry's whole config travels with it: the chosen entry's config
    becomes ``primary_config`` (what the adapter reads at position 0) and
    the displaced primary's config becomes its fallback config, so the
    entry that runs is always the entry whose config is read.
    """
    chain = _configured_chain(sheet)
    running_index = _running_index(sheet, chain)
    usable = [
        (i, inst, cfg) for i, (inst, cfg) in enumerate(chain)
        if i == running_index or (
            _route_available(baton, inst, _entry_model(cfg), config)
            and not demand.reserved_against(sheet, inst, _entry_model(cfg))
        )
    ]
    best_i, _, _ = min(
        usable,
        key=lambda t: (_load_ratio(t[1], _entry_model(t[2]), config, model_running), t[0]),
    )
    if best_i == running_index:
        return
    _reorder_chain(sheet, chain, best_i, reason="balance")


def _record_dispatch_block(
    result: DispatchResult,
    *,
    job_id: str,
    sheet: SheetExecutionState,
    reason: str,
    skip_key: str,
    details: dict[str, object] | None = None,
) -> None:
    """Record a scheduler skip and persistable per-sheet wait reason."""
    changed = sheet.mark_dispatch_blocked(reason, details)
    result.record_skip(
        skip_key,
        job_id=job_id,
        sheet_num=sheet.sheet_num,
        blocked_changed=changed,
    )


async def dispatch_ready(
    baton: BatonCore,
    config: DispatchConfig,
    callback: DispatchCallback,
) -> DispatchResult:
    """Find and dispatch all sheets that are ready to execute.

    Called after every event in the baton's main loop. This is the
    only place where sheets move from 'pending'/'ready' to 'dispatched'.

    Args:
        baton: The baton core (provides sheet state and job registry).
        config: Dispatch configuration (concurrency limits, etc.).
        callback: Async function called for each sheet to dispatch.
            Receives (job_id, sheet_num, sheet_state).

    Returns:
        DispatchResult with counts of dispatched and skipped sheets.
    """
    result = DispatchResult()

    # Don't dispatch during shutdown
    if baton._shutting_down:
        return result

    # #340: dispatch stagger — `now` and the skip flag drive the per-instrument
    # last-dispatch-time gate below.
    now = config.time_fn()
    # Wake requests retain the generation that encountered the gate because a
    # later callback can deregister or replace the job before timer scheduling.
    stagger_wake_delays: dict[str, tuple[float, int]] = {}

    # Track running counts per model key (instrument:model or just instrument)
    occupied = _occupied_executions(baton, config)
    model_running = _count_occupied_per_model(occupied)
    job_running = _count_occupied_per_job(occupied)
    global_running = len(occupied)
    demand = _PrimaryDemand(baton, config, job_running, occupied)

    for job_id in list(baton._jobs.keys()):
        job = baton._jobs.get(job_id)
        if job is None:
            continue

        if job.paused:
            continue

        ready = baton.get_ready_sheets(job_id)
        if ready:
            _logger.info(
                "dispatch.ready_sheets",
                extra={
                    "job_id": job_id,
                    "ready_count": len(ready),
                    "global_running": global_running,
                    "max_concurrent": config.max_concurrent_sheets,
                    "rate_limited": config.limited_routes(),
                },
            )
        for sheet in ready:
            registration_token = job.registration_token
            event_generation = job.event_generation
            # A rate-limit/fallback transition may relabel a sheet PENDING while
            # its original musician is still exiting. Never dispatch the same
            # sheet again until physical task authority is released.
            if (job_id, sheet.sheet_num) in occupied:
                _record_dispatch_block(
                    result,
                    job_id=job_id,
                    sheet=sheet,
                    reason="active_execution",
                    skip_key="active_execution",
                )
                continue

            # Check global concurrency
            if global_running >= config.max_concurrent_sheets:
                _logger.debug(
                    "dispatch.skip.global_concurrency",
                    extra={
                        "job_id": job_id,
                        "sheet_num": sheet.sheet_num,
                        "global_running": global_running,
                        "limit": config.max_concurrent_sheets,
                    },
                )
                _record_dispatch_block(
                    result,
                    job_id=job_id,
                    sheet=sheet,
                    reason="global_concurrency",
                    skip_key="global_concurrency",
                    details={
                        "global_running": global_running,
                        "limit": config.max_concurrent_sheets,
                    },
                )
                return result  # Hard stop — can't dispatch more

            # A score may use fewer slots than the daemon's global ceiling.
            # Continue to the next job when this one is full so it cannot
            # consume or strand another job's capacity.
            job_limit = config.job_max_concurrent.get(job_id)
            current_job_running = job_running.get(job_id, 0)
            if job_limit is not None and current_job_running >= job_limit:
                _record_dispatch_block(
                    result,
                    job_id=job_id,
                    sheet=sheet,
                    reason="job_concurrency",
                    skip_key=f"job_concurrency:{job_id}",
                    details={
                        "job_running": current_job_running,
                        "limit": job_limit,
                    },
                )
                continue

            # `balance` alias modifier (#473): before the capacity checks, start
            # this sheet on whichever chain entry carries the least live load,
            # measured as occupied slots over that entry's cap. Only a sheet
            # still on its primary with no attempt yet is rebalanced, so a
            # sheet that already ran (or fell back) keeps its route; the
            # choice is recorded in the fallback history as "balance".
            if sheet.balance_chain and _is_fresh(sheet) and sheet.fallback_chain:
                _balance_chain(baton, sheet, config, model_running, demand)

            # Check per-model concurrency (falls back to per-instrument)
            instrument = sheet.instrument_name or ""
            model_key = f"{instrument}:{sheet.model}" if sheet.model else instrument
            model_limit = config.model_concurrency.get(model_key)
            if model_limit is None:
                model_limit = config.instrument_concurrency.get(instrument)
            model_count = model_running.get(model_key, 0)
            if model_limit is not None and model_count >= model_limit:
                # Capacity is unavailability too (#607). A fresh sheet may use
                # its first eligible fallback; route and config move together.
                if _capacity_fallback(baton, sheet, config, model_running, demand):
                    instrument = sheet.instrument_name or ""
                    model_key = f"{instrument}:{sheet.model}" if sheet.model else instrument
                    model_limit = config.model_concurrency.get(model_key)
                    if model_limit is None:
                        model_limit = config.instrument_concurrency.get(instrument)
                    model_count = model_running.get(model_key, 0)
            if model_limit is not None and model_count >= model_limit:
                _logger.info(
                    "dispatch.skip.model_concurrency",
                    extra={
                        "job_id": job_id,
                        "sheet_num": sheet.sheet_num,
                        "model_key": model_key,
                        "model_count": model_count,
                        "model_limit": model_limit,
                    },
                )
                _record_dispatch_block(
                    result,
                    job_id=job_id,
                    sheet=sheet,
                    reason="model_concurrency",
                    skip_key=f"model_concurrency:{model_key}",
                    details={
                        "instrument": instrument,
                        "model_key": model_key,
                        "model_count": model_count,
                        "model_limit": model_limit,
                    },
                )
                continue

            # Check the sheet's route: held by a rate limit, breaker open, or
            # instrument not registered. A limit is transient, so a sheet with
            # no runnable fallback waits for RateLimitExpired; a sheet WITH one
            # moves to it here, the same transition _handle_rate_limit_hit
            # makes for an in-flight sheet: a reopened loop member comes back
            # on its primary (reset_for_flow rewinds the chain) and would
            # otherwise wait out the whole limit while its fallbacks sit idle
            # (GH #521: a day-long quota timer, three idle seats).
            #
            # One walk serves both reasons and moves only onto a route that
            # can run now (_route_available), so a chain that cannot run is not
            # consumed and the skip names the route that blocked the sheet.
            # The hold is on the route, instrument plus model (GH #640): another
            # model on the same instrument is a different route, and a chain may
            # name it as its next entry.
            capacity_checked_route = model_key
            blocker = _route_blocker(baton, instrument, sheet.model, config)
            if blocker is not None:
                if _walk_to_available_route(baton, sheet, job_id, config):
                    instrument = sheet.instrument_name or ""
                elif blocker == "rate_limited":
                    _logger.info(
                        "dispatch.skip.rate_limited",
                        extra={
                            "job_id": job_id,
                            "sheet_num": sheet.sheet_num,
                            **_held_route(config, instrument, sheet.model),
                        },
                    )
                    _record_dispatch_block(
                        result,
                        job_id=job_id,
                        sheet=sheet,
                        reason="rate_limited",
                        skip_key="rate_limited:" + route_label(
                            instrument, config.held_model(instrument, sheet.model)
                        ),
                        details=_held_route(config, instrument, sheet.model),
                    )
                    continue
                else:
                    _record_dispatch_block(
                        result,
                        job_id=job_id,
                        sheet=sheet,
                        reason="circuit_breaker",
                        skip_key=f"circuit_breaker:{instrument}",
                        details={"instrument": instrument},
                    )
                    _logger.warning(
                        "baton.dispatch.all_instruments_circuit_broken",
                        extra={
                            "job_id": job_id,
                            SHEET_NUM_KEY: sheet.sheet_num,
                            "instrument": instrument,
                        },
                    )
                    continue
            # The sheet may have moved, past a rate limit or an open breaker.
            # Its new route's capacity was never checked, and the slot it takes
            # must be counted against the route it runs on.
            if _route_key(instrument, sheet.model) != capacity_checked_route:
                model_key = f"{instrument}:{sheet.model}" if sheet.model else instrument
                model_limit = config.model_concurrency.get(model_key)
                if model_limit is None:
                    model_limit = config.instrument_concurrency.get(instrument)
                model_count = model_running.get(model_key, 0)
                if model_limit is not None and model_count >= model_limit:
                    _logger.info(
                        "dispatch.skip.model_concurrency",
                        extra={
                            "job_id": job_id,
                            "sheet_num": sheet.sheet_num,
                            "model_key": model_key,
                            "model_count": model_count,
                            "model_limit": model_limit,
                        },
                    )
                    _record_dispatch_block(
                        result,
                        job_id=job_id,
                        sheet=sheet,
                        reason="model_concurrency",
                        skip_key=f"model_concurrency:{model_key}",
                        details={
                            "instrument": instrument,
                            "model_key": model_key,
                            "model_count": model_count,
                            "model_limit": model_limit,
                        },
                    )
                    continue

            # #340: stagger gate — skip if a sheet on this instrument was
            # dispatched within the stagger window. Spreads a burst of
            # simultaneously-ready same-instrument sheets to avoid a
            # same-provider API burst. A sheet arriving more than stagger_delay
            # after the previous dispatch passes immediately (collision-only).
            has_job_stagger = job_id in config.job_stagger_delay_ms
            stagger_delay_ms = config.job_stagger_delay_ms.get(
                job_id, config.stagger_delay_ms
            )
            if stagger_delay_ms > 0:
                if has_job_stagger:
                    last_dispatch_at = baton._job_last_dispatch_at.get(
                        (job_id, instrument), 0.0
                    )
                else:
                    inst_state = baton.get_instrument_state(instrument)
                    last_dispatch_at = inst_state.last_dispatch_at if inst_state else 0.0
                elapsed = now - last_dispatch_at
                if elapsed < stagger_delay_ms / 1000.0:
                    remaining_ms = max(
                        0,
                        int(
                            stagger_delay_ms
                            - elapsed * 1000.0
                        ),
                    )
                    _record_dispatch_block(
                        result,
                        job_id=job_id,
                        sheet=sheet,
                        reason="stagger",
                        skip_key=f"stagger:{instrument}",
                        details={
                            "instrument": instrument,
                            "stagger_delay_ms": stagger_delay_ms,
                            "remaining_ms": remaining_ms,
                        },
                    )
                    remaining_seconds = max(0.0, stagger_delay_ms / 1000.0 - elapsed)
                    wake_key = job_id if has_job_stagger else "__legacy__"
                    wake_generation = registration_token if has_job_stagger else 0
                    previous = stagger_wake_delays.get(wake_key)
                    if previous is None or remaining_seconds < previous[0]:
                        stagger_wake_delays[wake_key] = (
                            remaining_seconds,
                            wake_generation,
                        )
                    continue

            # Dispatch!
            try:
                dispatch_accepted = await callback(job_id, sheet.sheet_num, sheet)
                # The callback may await backend acquisition or cleanup.
                # Validate before every outcome branch: if this job ID was
                # reused, the remainder of the old ready snapshot is invalid.
                if not baton.is_job_registration_current(
                    job_id, registration_token
                ):
                    break
                if dispatch_accepted is False:
                    continue
                if baton.get_sheet_state(job_id, sheet.sheet_num) is not sheet:
                    continue
                sheet.clear_dispatch_block()
                # Status set through event handler for traceability.
                # Called synchronously so concurrency counting works
                # within this dispatch cycle.
                baton._handle_sheet_dispatched(SheetDispatched(
                    job_id=job_id,
                    sheet_num=sheet.sheet_num,
                    instrument=instrument,
                    event_generation=event_generation,
                ))
                result.record_dispatch(job_id, sheet.sheet_num)
                global_running += 1
                job_running[job_id] = current_job_running + 1
                model_running[model_key] = model_count + 1
                # Job-configured stagger is isolated. Direct callers that only
                # use DispatchConfig.stagger_delay_ms retain the historical
                # shared-instrument behavior.
                if has_job_stagger:
                    baton._job_last_dispatch_at[(job_id, instrument)] = now
                else:
                    inst_state = baton.get_instrument_state(instrument)
                    if inst_state is not None:
                        inst_state.last_dispatch_at = now
            except Exception:
                # Exception is another post-await continuation. Stop the old
                # snapshot before logging/continuing if the callback reused ID.
                if not baton.is_job_registration_current(
                    job_id, registration_token
                ):
                    break
                _logger.error(
                    "baton.dispatch.callback_failed",
                    extra={
                        "job_id": job_id,
                        SHEET_NUM_KEY: sheet.sheet_num,
                        "instrument": instrument,
                    },
                    exc_info=True,
                )

            # Recheck global limit after each dispatch
            if global_running >= config.max_concurrent_sheets:
                return result

    # #340: if any sheet was held back purely by the stagger gate, schedule a
    # one delayed wake per affected job so the loop re-evaluates after each
    # job's own window elapses
    # (liveness — no other event may arrive in an idle system). The gate keeps
    # all sheets in the ready pool (no deferred state), so the wake just re-runs
    # a normal dispatch cycle. Guarded so repeated cycles within a window don't
    # accumulate timers; each job key clears when its DispatchRetry is handled.
    if baton._timer is not None:
        for wake_key, (delay_seconds, generation) in stagger_wake_delays.items():
            if wake_key in baton._stagger_wake_handles:
                continue
            event_job_id = None if wake_key == "__legacy__" else wake_key
            if (
                event_job_id is not None
                and not baton.is_job_registration_current(event_job_id, generation)
            ):
                continue
            handle = baton._timer.schedule(
                delay_seconds,
                DispatchRetry(
                    stagger_job_id=event_job_id,
                    stagger_generation=generation,
                ),
            )
            baton._stagger_wake_handles[wake_key] = handle

    if result.dispatched_count > 0:
        _logger.info(
            "baton.dispatch.cycle_complete",
            extra={
                "dispatched": result.dispatched_count,
                "skipped": sum(result.skipped_reasons.values()),
            },
        )

    return result


def _occupied_executions(
    baton: BatonCore,
    config: DispatchConfig,
) -> dict[tuple[str, int], tuple[str, str | None]]:
    """Return physical occupancy plus transient state-only dispatches.

    The adapter supplies live musician task authority. State-only entries are
    unioned in because a dispatch may be marked before its failure/result event
    is consumed. Direct callers retain the historical state-derived behavior.
    """
    occupied = dict(config.active_executions or {})
    for job_id, job in baton._jobs.items():
        for sheet_num, sheet in job.sheets.items():
            key = (job_id, sheet_num)
            if key in occupied:
                continue
            if sheet.status in (
                BatonSheetStatus.DISPATCHED,
                BatonSheetStatus.IN_PROGRESS,
            ):
                occupied[key] = (sheet.instrument_name or "", sheet.model)
    return occupied


def _count_occupied_per_model(
    occupied: dict[tuple[str, int], tuple[str, str | None]],
) -> dict[str, int]:
    """Count physically occupied slots per acquired model key.

    Keys are ``"instrument:model"`` when model is known, or just
    ``"instrument"`` when no model is set. This supports per-model
    concurrency without losing tasks whose sheet state moved to WAITING or
    advanced to a fallback while the original musician exits.
    """
    counts: dict[str, int] = {}
    for instrument, model in occupied.values():
        key = f"{instrument}:{model}" if model else instrument
        counts[key] = counts.get(key, 0) + 1
    return counts


def _count_occupied_per_job(
    occupied: dict[tuple[str, int], tuple[str, str | None]],
) -> dict[str, int]:
    """Count physically occupied slots independently for each job."""
    counts: dict[str, int] = {}
    for job_id, _sheet_num in occupied:
        counts[job_id] = counts.get(job_id, 0) + 1
    return counts
