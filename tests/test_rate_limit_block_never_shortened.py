"""A rate-limit block is never shortened by a later hit.

Several sheets can be in flight on one route when its provider starts refusing.
Each reports the limit with the wait its own output stated: one read the
provider's reset time, another saw only a generic refusal and reports the
default for an unknown wait. Those are observations of ONE limit. The baton
used to let the latest report win ("a new rate limit hit supersedes the
previous wait period"), so a 60 second guess cut a 24 hour block to 60
seconds, while the daemon's mirror of the same limit kept the longer one.

The rule these tests pin:

- on one route the block in force is the later of the block already held and
  the one the new hit asks for; a shorter hit changes neither the expiry nor
  the timer;
- a longer hit extends the block and replaces that route's timer;
- the hit's own sheet still waits, whatever the hit did to the block;
- a wait that is missing, not finite or not positive is unknown, and an
  unknown wait is 60 seconds; a wait beyond the 24 hour cap is the cap;
- the baton and the daemon's mirror hold the same block for the same hits;
- a timer answers for the block it was scheduled for and no other: clearing a
  hold cancels its timer, and an expiry that was already on its way when the
  block was extended, or cleared and started again, does not end the new one;
- a block whose time has run out is over, whether or not its timer has fired.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest

from marianne.core.constants import RESET_TIME_MAXIMUM_WAIT_SECONDS
from marianne.daemon.baton.core import BatonCore
from marianne.daemon.baton.dispatch import dispatch_ready
from marianne.daemon.baton.events import RateLimitExpired, RateLimitHit, SheetAttemptResult
from marianne.daemon.baton.state import BatonSheetStatus, SheetExecutionState
from marianne.daemon.baton.timer import TimerWheel
from marianne.daemon.rate_coordinator import RateLimitCoordinator

HARNESS = "harness"
MODEL_A = "provider-a-large"
MODEL_B = "provider-b-large"
DAY = 86400.0
UNKNOWN_WAIT = 60.0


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

    def live(self) -> list[tuple[float, Any]]:
        return [
            entry
            for handle, entry in enumerate(self.scheduled)
            if handle not in self.cancelled
        ]


def _sheet(num: int, model: str | None) -> SheetExecutionState:
    sheet = SheetExecutionState(
        sheet_num=num,
        instrument_name=HARNESS,
        model=model,
        max_retries=1,
        max_completion=5,
        status=BatonSheetStatus.PENDING,
    )
    sheet.remember_primary_identity()
    return sheet


def _baton(sheets: dict[int, SheetExecutionState], timer: _Timer) -> BatonCore:
    baton = BatonCore(timer=timer)
    baton.register_instrument(HARNESS, max_concurrent=8)
    baton.register_job("j1", sheets, {})
    return baton


def _hit(model: str | None, wait: float, *, sheet_num: int = 1) -> RateLimitHit:
    return RateLimitHit(
        instrument=HARNESS, model=model, wait_seconds=wait, job_id="j1", sheet_num=sheet_num
    )


def _remaining(baton: BatonCore, model: str | None) -> float:
    expires_at = baton.route_hold_expires_at(HARNESS, model)
    assert expires_at is not None, "the route is not held"
    return expires_at - time.monotonic()


# ---------------------------------------------------------------------------
# The block in force is the later one
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", [MODEL_A, None], ids=["one-model", "whole-instrument"])
def test_a_shorter_second_hit_leaves_the_longer_block_in_force(model: str | None) -> None:
    timer = _Timer()
    baton = _baton({1: _sheet(1, MODEL_A)}, timer)

    baton._handle_rate_limit_hit(_hit(model, DAY))
    baton._handle_rate_limit_hit(_hit(model, 60.0))

    assert _remaining(baton, model) > DAY - 5.0
    assert timer.cancelled == [], "the timer of the longer block is not cancelled"
    assert [delay for delay, _event in timer.live()] == [DAY]


@pytest.mark.parametrize("model", [MODEL_A, None], ids=["one-model", "whole-instrument"])
def test_a_longer_second_hit_extends_the_block(model: str | None) -> None:
    timer = _Timer()
    baton = _baton({1: _sheet(1, MODEL_A)}, timer)

    baton._handle_rate_limit_hit(_hit(model, 60.0))
    baton._handle_rate_limit_hit(_hit(model, DAY))

    assert _remaining(baton, model) > DAY - 5.0
    assert timer.cancelled == [0]
    assert [delay for delay, _event in timer.live()] == [DAY]


def test_a_shorter_hit_on_another_model_does_not_touch_this_models_block() -> None:
    timer = _Timer()
    baton = _baton({1: _sheet(1, MODEL_A), 2: _sheet(2, MODEL_B)}, timer)

    baton._handle_rate_limit_hit(_hit(MODEL_A, DAY))
    baton._handle_rate_limit_hit(_hit(MODEL_B, 60.0, sheet_num=2))

    assert _remaining(baton, MODEL_A) > DAY - 5.0
    assert _remaining(baton, MODEL_B) < 61.0
    assert timer.cancelled == []


def test_the_hits_own_sheet_still_waits_when_the_block_is_unchanged() -> None:
    """A straggler in flight is still refused work; only the block's length is kept."""
    timer = _Timer()
    sheets = {1: _sheet(1, MODEL_A), 2: _sheet(2, MODEL_A)}
    baton = _baton(sheets, timer)
    sheets[2].status = BatonSheetStatus.DISPATCHED

    baton._handle_rate_limit_hit(_hit(MODEL_A, DAY))
    sheets[2].status = BatonSheetStatus.DISPATCHED  # a straggler the first hit did not see
    baton._handle_rate_limit_hit(_hit(MODEL_A, 60.0, sheet_num=2))

    assert sheets[2].status is BatonSheetStatus.WAITING


def test_a_block_whose_timer_was_lost_gets_one_for_the_time_left() -> None:
    """A held route with no timer would wait for an operator; the next hit re-arms it."""
    timer = _Timer()
    baton = _baton({1: _sheet(1, MODEL_A)}, timer)
    baton._handle_rate_limit_hit(_hit(MODEL_A, DAY))
    baton._rate_limit_timers.clear()

    baton._handle_rate_limit_hit(_hit(MODEL_A, 60.0))

    delay, event = timer.scheduled[-1]
    assert (event.instrument, event.model) == (HARNESS, MODEL_A)
    # The timer covers the time the block has left, not the new wait.
    assert DAY - 5.0 < delay <= DAY
    assert len(baton._rate_limit_timers) == 1


# ---------------------------------------------------------------------------
# What counts as a wait
# ---------------------------------------------------------------------------


def test_a_wait_beyond_the_cap_is_the_cap() -> None:
    timer = _Timer()
    baton = _baton({1: _sheet(1, MODEL_A)}, timer)

    baton._handle_rate_limit_hit(_hit(MODEL_A, 1e9))

    assert [delay for delay, _event in timer.live()] == [RESET_TIME_MAXIMUM_WAIT_SECONDS]
    assert _remaining(baton, MODEL_A) <= RESET_TIME_MAXIMUM_WAIT_SECONDS


def _refused(wait: float | None) -> SheetAttemptResult:
    return SheetAttemptResult(
        job_id="j1",
        sheet_num=1,
        instrument_name=HARNESS,
        attempt=1,
        execution_success=False,
        rate_limited=True,
        rate_limit_wait_seconds=wait,
        model_used=MODEL_A,
        validations_total=1,
    )


async def _refuse_dispatched_sheet(wait: float | None) -> tuple[BatonCore, _Timer]:
    timer = _Timer()
    baton = _baton({1: _sheet(1, MODEL_A)}, timer)

    async def accept(job_id: str, sheet_num: int, sheet: SheetExecutionState) -> bool:
        return True

    await dispatch_ready(baton, baton.build_dispatch_config(), accept)
    await baton.handle_event(_refused(wait))
    while not baton.inbox.empty():
        await baton.handle_event(baton.inbox.get_nowait())
    return baton, timer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stated",
    [None, 0.0, -30.0, float("nan"), float("inf"), float("-inf")],
    ids=["missing", "zero", "negative", "nan", "inf", "minus-inf"],
)
async def test_a_wait_that_is_not_a_usable_number_is_unknown(stated: float | None) -> None:
    """Sixty seconds, the wait for an unknown reset: never a block with no end,
    and never an immediate retry into a provider that has just refused."""
    baton, timer = await _refuse_dispatched_sheet(stated)

    assert [delay for delay, _event in timer.live()] == [UNKNOWN_WAIT]
    assert UNKNOWN_WAIT - 5.0 < _remaining(baton, MODEL_A) <= UNKNOWN_WAIT


@pytest.mark.asyncio
@pytest.mark.parametrize(("stated", "held"), [(5.0, 5.0), (600.0, 600.0), (1e9, DAY)])
async def test_a_stated_wait_is_kept_up_to_the_cap(stated: float, held: float) -> None:
    baton, timer = await _refuse_dispatched_sheet(stated)

    assert [delay for delay, _event in timer.live()] == [held]
    assert _remaining(baton, MODEL_A) <= held


# ---------------------------------------------------------------------------
# The baton and the daemon's mirror hold the same block
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "waits",
    [(DAY, 60.0), (60.0, DAY), (600.0, 600.0), (1e9, 5.0)],
    ids=["long-then-short", "short-then-long", "equal", "over-cap-then-short"],
)
@pytest.mark.parametrize("model", [MODEL_A, None], ids=["one-model", "whole-instrument"])
async def test_baton_and_mirror_agree_on_the_block(
    waits: tuple[float, float], model: str | None
) -> None:
    timer = _Timer()
    baton = _baton({1: _sheet(1, MODEL_A)}, timer)
    mirror = RateLimitCoordinator()

    for wait in waits:
        hit = _hit(model, wait)
        baton._handle_rate_limit_hit(hit)
        await mirror.report_rate_limit(
            instrument=hit.instrument,
            wait_seconds=hit.wait_seconds,
            job_id=hit.job_id,
            sheet_num=hit.sheet_num,
            model=hit.model,
        )

    limited, mirror_remaining = await mirror.is_rate_limited(HARNESS, model)
    assert limited is True
    assert _remaining(baton, model) == pytest.approx(mirror_remaining, abs=2.0)


# ---------------------------------------------------------------------------
# A timer answers for the block it was scheduled for
# ---------------------------------------------------------------------------


def _held_sheets(model: str | None = MODEL_A) -> tuple[BatonCore, _Timer, SheetExecutionState]:
    timer = _Timer()
    sheet = _sheet(1, model)
    baton = _baton({1: sheet}, timer)
    sheet.status = BatonSheetStatus.DISPATCHED
    return baton, timer, sheet


def test_clearing_an_instrument_cancels_every_timer_on_it() -> None:
    baton, timer, _sheet1 = _held_sheets()
    baton._handle_rate_limit_hit(_hit(MODEL_A, DAY))
    baton._handle_rate_limit_hit(_hit(MODEL_B, 600.0))
    baton._handle_rate_limit_hit(_hit(None, 60.0))

    assert baton.clear_instrument_rate_limit(HARNESS) == 1

    assert timer.live() == []
    assert baton._rate_limit_timers == {}


def test_clearing_one_route_cancels_that_routes_timer_alone() -> None:
    baton, timer, _sheet1 = _held_sheets()
    baton._handle_rate_limit_hit(_hit(MODEL_A, DAY))
    baton._handle_rate_limit_hit(_hit(MODEL_B, 600.0))

    assert baton.clear_instrument_rate_limit(f"{HARNESS}:{MODEL_A}") == 1

    assert [(delay, event.model) for delay, event in timer.live()] == [(600.0, MODEL_B)]
    assert list(baton._rate_limit_timers) == [(HARNESS, MODEL_B)]


def test_clearing_everything_cancels_every_timer() -> None:
    baton, timer, _sheet1 = _held_sheets()
    baton._handle_rate_limit_hit(_hit(MODEL_A, DAY))
    baton._handle_rate_limit_hit(_hit(None, 600.0))

    baton.clear_instrument_rate_limit(None)

    assert timer.live() == []
    assert baton._rate_limit_timers == {}


def test_an_expiry_on_its_way_does_not_end_a_block_that_was_extended() -> None:
    """The timer wheel puts the expiry in the inbox before the baton reads it."""
    baton, timer, sheet = _held_sheets()
    baton._handle_rate_limit_hit(_hit(MODEL_A, 60.0))
    on_its_way = timer.scheduled[0][1]
    baton._handle_rate_limit_hit(_hit(MODEL_A, DAY))

    baton._handle_rate_limit_expired(on_its_way)

    assert _remaining(baton, MODEL_A) > DAY - 5.0
    assert sheet.status is BatonSheetStatus.WAITING
    assert [delay for delay, _event in timer.live()] == [DAY]
    assert list(baton._rate_limit_timers) == [(HARNESS, MODEL_A)]


@pytest.mark.parametrize("model", [MODEL_A, None], ids=["one-model", "whole-instrument"])
def test_an_expiry_on_its_way_does_not_end_a_block_started_after_a_clear(
    model: str | None,
) -> None:
    baton, timer, sheet = _held_sheets()
    baton._handle_rate_limit_hit(_hit(model, 60.0))
    on_its_way = timer.scheduled[0][1]
    baton.clear_instrument_rate_limit(HARNESS)
    sheet.status = BatonSheetStatus.DISPATCHED
    baton._handle_rate_limit_hit(_hit(model, DAY))

    baton._handle_rate_limit_expired(on_its_way)

    assert _remaining(baton, model) > DAY - 5.0
    assert sheet.status is BatonSheetStatus.WAITING
    assert [delay for delay, _event in timer.live()] == [DAY]


def test_the_expiry_of_the_block_in_force_ends_it() -> None:
    baton, timer, sheet = _held_sheets()
    baton._handle_rate_limit_hit(_hit(MODEL_A, 600.0))
    baton._handle_rate_limit_hit(_hit(MODEL_A, 60.0))  # kept: the 600 s block stands

    baton._handle_rate_limit_expired(timer.live()[0][1])

    assert baton.route_hold_expires_at(HARNESS, MODEL_A) is None
    assert sheet.status is BatonSheetStatus.PENDING
    assert baton._rate_limit_timers == {}


def test_an_expiry_that_names_no_block_ends_the_hold() -> None:
    """An expiry built by hand, as an operator tool or an older caller builds it."""
    baton, _timer, sheet = _held_sheets()
    baton._handle_rate_limit_hit(_hit(MODEL_A, DAY))

    baton._handle_rate_limit_expired(RateLimitExpired(instrument=HARNESS, model=MODEL_A))

    assert baton.route_hold_expires_at(HARNESS, MODEL_A) is None
    assert sheet.status is BatonSheetStatus.PENDING


def test_a_stale_expiry_leaves_a_held_route_with_a_timer() -> None:
    """Refusing a stale expiry must never leave a block nothing will end."""
    baton, timer, _sheet1 = _held_sheets()
    baton._handle_rate_limit_hit(_hit(MODEL_A, 60.0))
    on_its_way = timer.scheduled[0][1]
    baton._handle_rate_limit_hit(_hit(MODEL_A, DAY))
    baton._rate_limit_timers.clear()

    baton._handle_rate_limit_expired(on_its_way)

    delay, event = timer.scheduled[-1]
    assert (event.instrument, event.model) == (HARNESS, MODEL_A)
    assert DAY - 5.0 < delay <= DAY
    assert list(baton._rate_limit_timers) == [(HARNESS, MODEL_A)]


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.mark.parametrize(("asked", "armed"), [(0.0, 0.0), (30.0, 30.0)])
def test_a_block_whose_time_has_run_out_is_over_though_its_timer_has_not_fired(
    monkeypatch: pytest.MonkeyPatch, asked: float, armed: float
) -> None:
    clock = _Clock(1000.0)
    monkeypatch.setattr("marianne.daemon.baton.core.time.monotonic", clock)
    baton, timer, _sheet1 = _held_sheets()
    baton._handle_rate_limit_hit(_hit(MODEL_A, 100.0))
    clock.now = 1100.0

    baton._handle_rate_limit_hit(_hit(MODEL_A, asked))

    assert timer.cancelled == [0], "the finished block's timer is replaced"
    assert [delay for delay, _event in timer.live()] == [armed]
    assert baton.route_hold_expires_at(HARNESS, MODEL_A) == 1100.0 + armed


# ---------------------------------------------------------------------------
# The same, through the real timer wheel
# ---------------------------------------------------------------------------
#
# The wheel puts a fired timer's event in the inbox; the baton reads it later.
# These tests take the event out of the inbox themselves, so the moment
# between "fired" and "handled" is held open without any sleep.

FIRES_SOON = 0.05
FIRES_LATER = 0.3
PATIENCE = 20.0


@contextlib.asynccontextmanager
async def _wheel_baton() -> AsyncIterator[
    tuple[BatonCore, TimerWheel, asyncio.Queue[Any], SheetExecutionState]
]:
    inbox: asyncio.Queue[Any] = asyncio.Queue()
    wheel = TimerWheel(inbox)
    baton = BatonCore(timer=wheel, inbox=inbox)
    baton.register_instrument(HARNESS, max_concurrent=8)
    sheet = _sheet(1, MODEL_A)
    baton.register_job("j1", {1: sheet}, {})
    sheet.status = BatonSheetStatus.DISPATCHED
    running = asyncio.create_task(wheel.run())
    try:
        yield baton, wheel, inbox, sheet
    finally:
        running.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await running


async def _fired(inbox: asyncio.Queue[Any]) -> RateLimitExpired:
    event = await asyncio.wait_for(inbox.get(), timeout=PATIENCE)
    assert isinstance(event, RateLimitExpired)
    return event


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [MODEL_A, None], ids=["one-model", "whole-instrument"])
async def test_real_wheel_a_fired_expiry_does_not_end_the_block_that_replaced_its_own(
    model: str | None,
) -> None:
    async with _wheel_baton() as (baton, wheel, inbox, sheet):
        await baton.handle_event(_hit(model, FIRES_SOON))
        fired_for_the_first_block = await _fired(inbox)
        await baton.handle_event(_hit(model, FIRES_LATER))

        await baton.handle_event(fired_for_the_first_block)

        assert baton.route_hold_expires_at(HARNESS, model) is not None
        assert sheet.status is BatonSheetStatus.WAITING
        assert list(baton._rate_limit_timers) == [(HARNESS, model)]

        await baton.handle_event(await _fired(inbox))

        assert baton.route_hold_expires_at(HARNESS, model) is None
        assert sheet.status is BatonSheetStatus.PENDING
        assert baton._rate_limit_timers == {}
        assert wheel.pending_count == 0


@pytest.mark.asyncio
async def test_real_wheel_a_clear_leaves_nothing_to_fire() -> None:
    async with _wheel_baton() as (baton, wheel, _inbox, sheet):
        await baton.handle_event(_hit(MODEL_A, DAY))
        await baton.handle_event(_hit(None, 600.0))
        assert wheel.pending_count == 2

        baton.clear_instrument_rate_limit(None)

        assert wheel.pending_count == 0
        assert sheet.status is BatonSheetStatus.PENDING


@pytest.mark.asyncio
async def test_real_wheel_a_fired_expiry_does_not_end_a_block_started_after_a_clear() -> None:
    async with _wheel_baton() as (baton, wheel, inbox, sheet):
        await baton.handle_event(_hit(MODEL_A, FIRES_SOON))
        fired_before_the_clear = await _fired(inbox)
        baton.clear_instrument_rate_limit(HARNESS)
        sheet.status = BatonSheetStatus.DISPATCHED
        await baton.handle_event(_hit(MODEL_A, FIRES_LATER))

        await baton.handle_event(fired_before_the_clear)

        assert baton.route_hold_expires_at(HARNESS, MODEL_A) is not None
        assert sheet.status is BatonSheetStatus.WAITING

        await baton.handle_event(await _fired(inbox))

        assert baton.route_hold_expires_at(HARNESS, MODEL_A) is None
        assert sheet.status is BatonSheetStatus.PENDING
        assert wheel.pending_count == 0
