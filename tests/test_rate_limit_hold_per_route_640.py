"""A rate limit holds the route that was limited: instrument plus model (GH #640).

One harness profile can front several providers. A limit reported by one model
used to hold every model on the instrument: the dispatch gate skipped the other
model's ready sheets, a fallback chain stepped over the same harness's other
model, one timer served the whole instrument, and the operator was told the
instrument was limited.

The rule these tests pin:

- a hit that names a model holds that model on that instrument;
- a sheet that names no model is judged by its profile's default model;
- when either side's model is unknown the hold is instrument-wide, as before;
- each held route has its own timer;
- clearing an instrument clears every hold on it.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from marianne.daemon.baton.core import BatonCore
from marianne.daemon.baton.dispatch import DispatchConfig, dispatch_ready
from marianne.daemon.baton.events import RateLimitExpired, RateLimitHit
from marianne.daemon.baton.state import BatonSheetStatus, SheetExecutionState

HARNESS = "harness"
OTHER = "other-harness"
LAST = "last-harness"
MODEL_A = "provider-a-large"
MODEL_B = "provider-b-large"


class _Timer:
    """Records what the baton schedules and cancels; never fires on its own."""

    def __init__(self) -> None:
        self.scheduled: list[tuple[float, Any]] = []
        self.cancelled: list[int] = []

    def schedule(self, delay_seconds: float, event: Any) -> int:
        self.scheduled.append((delay_seconds, event))
        return len(self.scheduled) - 1

    def cancel(self, handle: int) -> bool:
        self.cancelled.append(handle)
        return True

    def live(self) -> list[Any]:
        return [
            event
            for handle, (_delay, event) in enumerate(self.scheduled)
            if handle not in self.cancelled
        ]


def _sheet(
    num: int,
    model: str | None,
    *,
    instrument: str = HARNESS,
    fallbacks: list[tuple[str, str | None]] | None = None,
) -> SheetExecutionState:
    chain = fallbacks or []
    sheet = SheetExecutionState(
        sheet_num=num,
        instrument_name=instrument,
        model=model,
        fallback_chain=[name for name, _model in chain],
        fallback_configs=[({"model": m} if m else {}) for _name, m in chain],
        max_retries=1,
        max_completion=5,
        status=BatonSheetStatus.PENDING,
    )
    sheet.remember_primary_identity()
    return sheet


def _baton(sheets: dict[int, SheetExecutionState], timer: _Timer | None = None) -> BatonCore:
    baton = BatonCore(timer=timer) if timer is not None else BatonCore()
    for name in (HARNESS, OTHER, LAST):
        baton.register_instrument(name, max_concurrent=8)
    baton.register_job("j1", sheets, {})
    return baton


def _hit(model: str | None, *, instrument: str = HARNESS, wait: float = 600.0) -> RateLimitHit:
    return RateLimitHit(
        instrument=instrument, model=model, wait_seconds=wait, job_id="j1", sheet_num=1
    )


async def _dispatch(baton: BatonCore) -> tuple[Any, list[tuple[int, str, str | None]]]:
    seen: list[tuple[int, str, str | None]] = []

    async def accept(job_id: str, sheet_num: int, sheet: SheetExecutionState) -> bool:
        seen.append((sheet_num, sheet.instrument_name or "", sheet.model))
        return True

    result = await dispatch_ready(baton, baton.build_dispatch_config(), accept)
    return result, seen


# ---------------------------------------------------------------------------
# The dispatch gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_other_model_on_the_same_instrument_dispatches() -> None:
    baton = _baton({1: _sheet(1, MODEL_A), 2: _sheet(2, MODEL_B)})

    baton._handle_rate_limit_hit(_hit(MODEL_A))
    _result, seen = await _dispatch(baton)

    assert seen == [(2, HARNESS, MODEL_B)]


@pytest.mark.asyncio
async def test_the_limited_model_is_held_and_says_which_model() -> None:
    baton = _baton({1: _sheet(1, MODEL_A)})
    sheet = baton._jobs["j1"].sheets[1]

    baton._handle_rate_limit_hit(_hit(MODEL_A))
    _result, seen = await _dispatch(baton)

    assert seen == []
    assert sheet.dispatch_blocked_reason == "rate_limited"
    assert sheet.dispatch_blocked_details == {"instrument": HARNESS, "model": MODEL_A}


@pytest.mark.asyncio
async def test_a_hit_without_a_model_holds_every_model() -> None:
    baton = _baton({1: _sheet(1, MODEL_A), 2: _sheet(2, MODEL_B), 3: _sheet(3, None)})

    baton._handle_rate_limit_hit(_hit(None))
    _result, seen = await _dispatch(baton)

    assert seen == []


@pytest.mark.asyncio
async def test_sheet_without_a_model_is_judged_by_its_profile_default() -> None:
    baton = _baton({1: _sheet(1, None)})
    baton.sync_default_models({HARNESS: MODEL_B})

    baton._handle_rate_limit_hit(_hit(MODEL_A))
    _result, seen = await _dispatch(baton)

    assert seen == [(1, HARNESS, None)], "the default model is not the limited one"


@pytest.mark.asyncio
async def test_sheet_without_a_model_is_held_when_its_default_is_the_limited_model() -> None:
    baton = _baton({1: _sheet(1, None)})
    baton.sync_default_models({HARNESS: MODEL_A})

    baton._handle_rate_limit_hit(_hit(MODEL_A))
    _result, seen = await _dispatch(baton)

    assert seen == []


@pytest.mark.asyncio
async def test_sheet_whose_model_cannot_be_resolved_is_held_by_any_hold() -> None:
    """No model on the sheet and no default known: the baton cannot tell, so it waits."""
    baton = _baton({1: _sheet(1, None)})

    baton._handle_rate_limit_hit(_hit(MODEL_A))
    _result, seen = await _dispatch(baton)

    assert seen == []


def test_dispatch_config_built_by_hand_still_holds_the_whole_instrument() -> None:
    """Callers that only name instruments keep the instrument-wide meaning."""
    config = DispatchConfig(rate_limited_instruments={HARNESS})

    assert config.route_limited(HARNESS, MODEL_A)
    assert config.route_limited(HARNESS, None)
    assert not config.route_limited(OTHER, MODEL_A)


# ---------------------------------------------------------------------------
# Sheets in flight when the limit arrives
# ---------------------------------------------------------------------------


def test_in_flight_sheet_without_a_model_follows_its_default() -> None:
    sheets = {1: _sheet(1, None), 2: _sheet(2, None, instrument=OTHER)}
    baton = _baton(sheets)
    baton.sync_default_models({HARNESS: MODEL_B, OTHER: MODEL_A})
    for sheet in sheets.values():
        sheet.status = BatonSheetStatus.DISPATCHED

    baton._handle_rate_limit_hit(_hit(MODEL_A))
    assert sheets[1].status is BatonSheetStatus.DISPATCHED, "its default is another model"

    baton._handle_rate_limit_hit(_hit(MODEL_A, instrument=OTHER))
    assert sheets[2].status is BatonSheetStatus.WAITING


# ---------------------------------------------------------------------------
# The fallback chain
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chain_reaches_the_same_instruments_other_model() -> None:
    """harness:A -> other:A -> harness:B -> last. With A spent on both, B runs."""
    sheet = _sheet(
        1,
        MODEL_A,
        fallbacks=[(OTHER, MODEL_A), (HARNESS, MODEL_B), (LAST, None)],
    )
    baton = _baton({1: sheet})
    baton._handle_rate_limit_hit(_hit(MODEL_A))
    baton._handle_rate_limit_hit(_hit(MODEL_A, instrument=OTHER))

    _result, seen = await _dispatch(baton)

    assert seen == [(1, HARNESS, MODEL_B)]


@pytest.mark.asyncio
async def test_chain_skips_the_same_instruments_other_model_when_that_is_held_too() -> None:
    sheet = _sheet(1, MODEL_A, fallbacks=[(HARNESS, MODEL_B), (LAST, None)])
    baton = _baton({1: sheet})
    baton._handle_rate_limit_hit(_hit(MODEL_A))
    baton._handle_rate_limit_hit(_hit(MODEL_B))

    _result, seen = await _dispatch(baton)

    assert seen == [(1, LAST, None)]


@pytest.mark.asyncio
async def test_sheets_moved_by_a_limit_respect_the_new_routes_capacity() -> None:
    """Three sheets leave a limited model for one with a single slot: one runs."""
    sheets = {
        n: _sheet(n, MODEL_A, fallbacks=[(HARNESS, MODEL_B)]) for n in (1, 2, 3)
    }
    baton = _baton(sheets)
    baton.set_model_concurrency(HARNESS, MODEL_B, 1)
    baton._handle_rate_limit_hit(_hit(MODEL_A))

    result, seen = await _dispatch(baton)

    assert seen == [(1, HARNESS, MODEL_B)], result


# ---------------------------------------------------------------------------
# Timers and expiry
# ---------------------------------------------------------------------------


def test_each_held_route_keeps_its_own_timer() -> None:
    timer = _Timer()
    baton = _baton({1: _sheet(1, MODEL_A), 2: _sheet(2, MODEL_B)}, timer)

    baton._handle_rate_limit_hit(_hit(MODEL_A, wait=86400.0))
    baton._handle_rate_limit_hit(_hit(MODEL_B, wait=60.0))

    assert timer.cancelled == [], "a second model's limit does not replace the first's timer"
    assert sorted((e.instrument, e.model) for e in timer.live()) == [
        (HARNESS, MODEL_A),
        (HARNESS, MODEL_B),
    ]


def test_a_repeated_hit_on_one_route_replaces_only_that_routes_timer() -> None:
    timer = _Timer()
    baton = _baton({1: _sheet(1, MODEL_A)}, timer)

    baton._handle_rate_limit_hit(_hit(MODEL_A, wait=60.0))
    baton._handle_rate_limit_hit(_hit(MODEL_B, wait=60.0))
    baton._handle_rate_limit_hit(_hit(MODEL_A, wait=120.0))

    assert timer.cancelled == [0]
    assert sorted((delay, e.model) for delay, e in timer.scheduled[1:]) == [
        (60.0, MODEL_B),
        (120.0, MODEL_A),
    ]


def test_one_models_expiry_releases_only_its_own_sheets() -> None:
    sheets = {1: _sheet(1, MODEL_A), 2: _sheet(2, MODEL_B)}
    baton = _baton(sheets)
    for sheet in sheets.values():
        sheet.status = BatonSheetStatus.DISPATCHED
    baton._handle_rate_limit_hit(_hit(MODEL_A, wait=86400.0))
    baton._handle_rate_limit_hit(_hit(MODEL_B, wait=60.0))
    assert [s.status for s in sheets.values()] == [BatonSheetStatus.WAITING] * 2

    baton._handle_rate_limit_expired(RateLimitExpired(instrument=HARNESS, model=MODEL_B))

    assert sheets[2].status is BatonSheetStatus.PENDING
    assert sheets[1].status is BatonSheetStatus.WAITING
    assert baton.route_hold_expires_at(HARNESS, MODEL_A) is not None
    assert baton.route_hold_expires_at(HARNESS, MODEL_B) is None


def test_instrument_wide_expiry_leaves_a_models_own_hold_in_place() -> None:
    sheets = {1: _sheet(1, MODEL_A), 2: _sheet(2, MODEL_B)}
    baton = _baton(sheets)
    for sheet in sheets.values():
        sheet.status = BatonSheetStatus.DISPATCHED
    baton._handle_rate_limit_hit(_hit(MODEL_A, wait=86400.0))
    baton._handle_rate_limit_hit(_hit(None, wait=60.0))

    baton._handle_rate_limit_expired(RateLimitExpired(instrument=HARNESS))

    assert sheets[2].status is BatonSheetStatus.PENDING
    assert sheets[1].status is BatonSheetStatus.WAITING


# ---------------------------------------------------------------------------
# Clearing
# ---------------------------------------------------------------------------


def test_clearing_an_instrument_clears_every_hold_on_it() -> None:
    sheets = {1: _sheet(1, MODEL_A), 2: _sheet(2, MODEL_B)}
    baton = _baton(sheets)
    for sheet in sheets.values():
        sheet.status = BatonSheetStatus.DISPATCHED
    baton._handle_rate_limit_hit(_hit(MODEL_A))
    baton._handle_rate_limit_hit(_hit(MODEL_B))

    cleared = baton.clear_instrument_rate_limit(HARNESS)

    assert cleared == 1, "the count is instruments, as before"
    assert [s.status for s in sheets.values()] == [BatonSheetStatus.PENDING] * 2
    assert baton.route_hold_expires_at(HARNESS, MODEL_A) is None
    assert baton.route_hold_expires_at(HARNESS, MODEL_B) is None


def test_clear_all_does_not_strand_a_sheet_held_by_a_model() -> None:
    sheets = {1: _sheet(1, MODEL_A)}
    baton = _baton(sheets)
    sheets[1].status = BatonSheetStatus.DISPATCHED
    baton._handle_rate_limit_hit(_hit(MODEL_A))

    baton.clear_instrument_rate_limit(None)

    assert sheets[1].status is BatonSheetStatus.PENDING


def test_stranded_sweep_leaves_a_sheet_held_by_its_model_waiting() -> None:
    sheets = {1: _sheet(1, MODEL_A), 2: _sheet(2, MODEL_B)}
    baton = _baton(sheets)
    baton._handle_rate_limit_hit(_hit(MODEL_A))
    for sheet in sheets.values():
        sheet.status = BatonSheetStatus.WAITING

    released = baton._release_stranded_waiting_sheets()

    assert released == 1
    assert sheets[1].status is BatonSheetStatus.WAITING
    assert sheets[2].status is BatonSheetStatus.PENDING


# ---------------------------------------------------------------------------
# An exhausted chain waits for the route that frees first (GH #542)
# ---------------------------------------------------------------------------


def test_exhausted_chain_waits_on_the_route_that_frees_first() -> None:
    sheet = _sheet(1, MODEL_A, fallbacks=[(HARNESS, MODEL_B)])
    baton = _baton({1: sheet})
    baton._handle_rate_limit_hit(_hit(MODEL_A, wait=7200.0))
    baton._handle_rate_limit_hit(_hit(MODEL_B, wait=600.0))
    sheet.current_instrument_index = 1
    sheet.model = MODEL_B
    sheet.normal_attempts = sheet.max_retries

    asyncio.run(baton._handle_exhaustion("j1", 1, sheet))

    assert sheet.status is BatonSheetStatus.WAITING
    assert (sheet.instrument_name, sheet.model) == (HARNESS, MODEL_B)
    baton._handle_rate_limit_expired(RateLimitExpired(instrument=HARNESS, model=MODEL_B))
    assert sheet.status is BatonSheetStatus.PENDING


def test_route_expiry_is_the_later_of_an_instrument_hold_and_a_model_hold() -> None:
    baton = _baton({1: _sheet(1, MODEL_A)})
    before = time.monotonic()
    baton._handle_rate_limit_hit(_hit(MODEL_A, wait=600.0))
    baton._handle_rate_limit_hit(_hit(None, wait=60.0))

    expiry_a = baton.route_hold_expires_at(HARNESS, MODEL_A)
    expiry_b = baton.route_hold_expires_at(HARNESS, MODEL_B)

    assert expiry_a is not None and expiry_a >= before + 600.0
    assert expiry_b is not None and before + 60.0 <= expiry_b < before + 600.0


# ---------------------------------------------------------------------------
# A late limited result after a sibling already moved the sheet
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_late_result_after_moving_to_the_instruments_other_model_stays_pending() -> None:
    """The sheet moved harness:A -> harness:B; its own late refusal names harness:A.

    Same instrument name, different route. Parking it WAITING would leave it
    idle until model A's hold ends, with nothing holding the route it is on.
    """
    sheets = {n: _sheet(n, MODEL_A, fallbacks=[(HARNESS, MODEL_B)]) for n in (1, 2)}
    baton = _baton(sheets)
    _result, seen = await _dispatch(baton)
    assert seen == [(1, HARNESS, MODEL_A), (2, HARNESS, MODEL_A)]

    await baton.handle_event(_refused(1, MODEL_A))
    await _drain(baton)
    assert [(s.model, s.status) for s in sheets.values()] == [
        (MODEL_B, BatonSheetStatus.PENDING)
    ] * 2

    await baton.handle_event(_refused(2, MODEL_A))
    await _drain(baton)

    assert (sheets[2].model, sheets[2].status) == (MODEL_B, BatonSheetStatus.PENDING)


# ---------------------------------------------------------------------------
# Found by independent review of the first version of this change
# ---------------------------------------------------------------------------


def test_exhausted_chain_can_wait_on_a_route_a_capacity_move_promoted() -> None:
    """After a capacity move the route the sheet stands on is still a candidate.

    Authored ``H:A -> O:A -> H:B -> L``; a capacity move promoted ``H:B``. The
    live layout then names ``H:B`` nowhere in ``primary_identity`` or the
    fallback list, so the wait must read the authored chain.
    """
    from marianne.daemon.baton.dispatch import _configured_chain, _reorder_chain

    sheet = _sheet(1, MODEL_A, fallbacks=[(OTHER, MODEL_A), (HARNESS, MODEL_B), (LAST, None)])
    baton = _baton({1: sheet})
    _reorder_chain(sheet, _configured_chain(sheet), 2, reason="capacity")
    assert (sheet.instrument_name, sheet.model) == (HARNESS, MODEL_B)
    baton._handle_rate_limit_hit(_hit(MODEL_B, wait=100.0))
    baton._handle_rate_limit_hit(_hit(MODEL_A, instrument=OTHER, wait=300.0))
    baton._handle_rate_limit_hit(_hit(MODEL_A, wait=900.0))
    baton._handle_rate_limit_hit(_hit(None, instrument=LAST, wait=1200.0))
    sheet.normal_attempts = sheet.max_retries

    assert baton._wait_for_earliest_rate_limit("j1", sheet) is True

    assert (sheet.instrument_name, sheet.model) == (HARNESS, MODEL_B)
    assert sheet.status is BatonSheetStatus.WAITING
    baton._handle_rate_limit_expired(RateLimitExpired(instrument=HARNESS, model=MODEL_B))
    assert sheet.status is BatonSheetStatus.PENDING


def test_clearing_one_route_by_the_name_status_shows_clears_that_model_only() -> None:
    """Status lists a held model as ``instrument:model``; that name must clear it."""
    sheets = {1: _sheet(1, MODEL_A), 2: _sheet(2, MODEL_B)}
    baton = _baton(sheets)
    for sheet in sheets.values():
        sheet.status = BatonSheetStatus.DISPATCHED
    baton._handle_rate_limit_hit(_hit(MODEL_A))
    baton._handle_rate_limit_hit(_hit(MODEL_B))

    cleared = baton.clear_instrument_rate_limit(f"{HARNESS}:{MODEL_A}")

    assert cleared == 1
    assert baton.route_hold_expires_at(HARNESS, MODEL_A) is None
    assert baton.route_hold_expires_at(HARNESS, MODEL_B) is not None
    assert sheets[1].status is BatonSheetStatus.PENDING
    assert sheets[2].status is BatonSheetStatus.WAITING


def test_clearing_a_route_that_is_not_held_clears_nothing() -> None:
    baton = _baton({1: _sheet(1, MODEL_A)})
    baton._handle_rate_limit_hit(_hit(MODEL_A))

    assert baton.clear_instrument_rate_limit(f"{HARNESS}:{MODEL_B}") == 0
    assert baton.clear_instrument_rate_limit("no-such-instrument:x") == 0
    assert baton.route_hold_expires_at(HARNESS, MODEL_A) is not None


def _refused(num: int, model_used: str | None) -> Any:
    from marianne.daemon.baton.events import SheetAttemptResult

    return SheetAttemptResult(
        job_id="j1",
        sheet_num=num,
        instrument_name=HARNESS,
        attempt=1,
        execution_success=False,
        rate_limited=True,
        rate_limit_wait_seconds=86400.0,
        model_used=model_used,
        validations_total=1,
    )


async def _drain(baton: BatonCore) -> None:
    while not baton.inbox.empty():
        await baton.handle_event(baton.inbox.get_nowait())


@pytest.mark.asyncio
async def test_hold_is_keyed_by_the_route_dispatched_not_by_the_backends_echo() -> None:
    """A backend that reports the model under another name must not open a loop.

    The baton dispatched ``harness:A``. If the hold were filed under the name
    the backend echoed, nothing would hold ``harness:A`` and the sheet would be
    dispatched into the limit again on every cycle.
    """
    baton = _baton({1: _sheet(1, MODEL_A)})
    sheet = baton._jobs["j1"].sheets[1]
    _result, seen = await _dispatch(baton)
    assert seen == [(1, HARNESS, MODEL_A)]

    await baton.handle_event(_refused(1, f"{MODEL_A}-as-the-harness-names-it"))
    await _drain(baton)

    assert baton.route_limited(HARNESS, MODEL_A)
    assert sheet.status is BatonSheetStatus.WAITING
    _result, seen_again = await _dispatch(baton)
    assert seen_again == []


@pytest.mark.asyncio
async def test_an_instrument_wide_hold_is_not_labelled_as_a_models() -> None:
    """The wait reason names a model only when the hold is that model's."""
    baton = _baton({1: _sheet(1, None)})
    baton.sync_default_models({HARNESS: MODEL_B})
    sheet = baton._jobs["j1"].sheets[1]
    baton._handle_rate_limit_hit(_hit(None))

    result, _seen = await _dispatch(baton)

    assert sheet.dispatch_blocked_details == {"instrument": HARNESS}
    assert list(result.skipped_reasons) == [f"rate_limited:{HARNESS}"]


@pytest.mark.asyncio
async def test_a_hit_with_an_empty_model_name_holds_the_whole_instrument() -> None:
    """A backend can report ``""`` for the model; that is "unknown", not a model."""
    baton = _baton({1: _sheet(1, MODEL_A), 2: _sheet(2, None)})

    baton._handle_rate_limit_hit(_hit(""))
    _result, seen = await _dispatch(baton)

    assert seen == []
    assert HARNESS in baton.get_rate_limited_instruments()
    baton._handle_rate_limit_expired(RateLimitExpired(instrument=HARNESS, model=""))
    assert HARNESS not in baton.get_rate_limited_instruments()


@pytest.mark.asyncio
async def test_default_model_sheet_is_charged_to_the_default_not_the_backends_echo() -> None:
    """The sheet names no model; the profile default is what was dispatched.

    Found by the second-round review: the dispatched route's model was read
    unresolved, so for a default-model sheet the backend's echo still won.
    """
    baton = _baton({1: _sheet(1, None)})
    baton.sync_default_models({HARNESS: MODEL_A})
    sheet = baton._jobs["j1"].sheets[1]
    _result, seen = await _dispatch(baton)
    assert seen == [(1, HARNESS, None)]

    await baton.handle_event(_refused(1, f"{MODEL_A}-as-the-harness-names-it"))
    await _drain(baton)

    assert baton.route_limited(HARNESS, None)
    assert baton.route_hold_expires_at(HARNESS, MODEL_A) is not None
    assert sheet.status is BatonSheetStatus.WAITING
    _result, seen_again = await _dispatch(baton)
    assert seen_again == []


@pytest.mark.asyncio
async def test_default_changed_mid_flight_charges_the_default_that_was_dispatched() -> None:
    baton = _baton({1: _sheet(1, None)})
    baton.sync_default_models({HARNESS: MODEL_A})
    await _dispatch(baton)
    baton.sync_default_models({HARNESS: MODEL_B})

    await baton.handle_event(_refused(1, MODEL_A))
    await _drain(baton)

    assert baton.route_hold_expires_at(HARNESS, MODEL_A) is not None
    assert baton.route_hold_expires_at(HARNESS, MODEL_B) is None


def test_an_instrument_named_with_a_colon_is_cleared_as_an_instrument() -> None:
    """``a:b`` registered as an instrument wins over model ``b`` on instrument ``a``."""
    baton = BatonCore()
    for name in ("a", "a:b"):
        baton.register_instrument(name)
    baton._handle_rate_limit_hit(_hit("b", instrument="a"))
    baton._handle_rate_limit_hit(_hit(None, instrument="a:b"))

    assert baton.clear_instrument_rate_limit("a:b") == 1

    assert "a:b" not in baton.get_rate_limited_instruments()
    assert baton.route_hold_expires_at("a", "b") is not None
