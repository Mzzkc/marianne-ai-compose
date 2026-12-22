"""A provider that keeps refusing is asked less and less often, whatever its message says.

A Codex account out of quota for five days answered "try again at Dec 27th, 2026 1:53 AM". No
parser knew that form, so the wait was the 60 second default, and the sheet was run again every
minute: 226 refused attempts in four hours. Two rules, pinned here:

- the form is read, in this machine's clock, which is the one Codex prints (checked by asking the
  same account under three TZ values);
- for ANY harness, refusals on one route with no success between them at least double the wait each
  time, up to an hour, so a message nobody can read, or a clock read wrongly, is
  never a tight loop. A longer stated wait is kept.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Any

import pytest

from marianne.core.errors.classifier import ErrorClassifier
from marianne.daemon.baton import core as baton_core
from marianne.daemon.baton.core import BatonCore
from marianne.daemon.baton.events import RateLimitHit, SheetAttemptResult
from marianne.daemon.baton.state import BatonSheetStatus, SheetExecutionState

# A naive time made aware is in this machine's zone, whatever that is.
NOW = datetime(2026, 12, 22, 2, 38).astimezone()
HOUR = 3600.0


def _wait(text: str, now: datetime = NOW) -> float | None:
    return ErrorClassifier().parse_reset_time(text, now=now)


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("purchase more credits or try again at 6:15 AM.", 3 * HOUR + 37 * 60),
        ("or try again at Dec 22nd, 2026 1:53 PM.", 11 * HOUR + 15 * 60),
        ("or try again at Dec 27th, 2026 1:53 AM.", 24 * HOUR),  # the cap: wait, ask, wait again
        ("resets Dec 22, 2026 at 1:53pm", 11 * HOUR + 15 * 60),
    ],
)
def test_the_stated_time_is_read_in_the_clock_of_this_machine(text: str, seconds: float) -> None:
    assert _wait(text) == pytest.approx(seconds)


@pytest.mark.parametrize(
    "text",
    [
        "try again at Dec 22nd, 2026 2:38 AM.",
        "try again at Dec 21st, 2026 9:00 AM.",
        "resets Dec 22, 2:38am",
        "try again at 2:37 AM.",
        "resets 2:37am",
    ],
)
def test_a_time_that_has_just_passed_is_not_read_as_next_day_or_next_year(text: str) -> None:
    wait = _wait(text, NOW + timedelta(seconds=30))
    assert wait is not None
    assert wait <= 300.0


def test_a_time_well_past_today_is_still_tomorrow() -> None:
    assert _wait("try again at 1:00 AM.") == pytest.approx(22 * HOUR + 22 * 60)


def test_the_real_codex_refusal_gives_a_wait() -> None:
    text = (
        "You've hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more "
        "credits or try again at Dec 27th, 2099 1:53 AM."
    )
    assert ErrorClassifier().extract_rate_limit_wait(text) == 24 * HOUR


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return time.time()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(baton_core, "time", clock)
    return clock


def _baton(*instruments: str) -> BatonCore:
    baton = BatonCore()
    sheets = {
        n: SheetExecutionState(sheet_num=n, instrument_name=name, model=None)
        for n, name in enumerate(instruments, 1)
    }
    baton.register_job("job", sheets, {})
    for name in set(instruments):
        baton.register_instrument(name, max_concurrent=9)
    return baton


async def _refuse(baton: BatonCore, sheet_num: int = 1, stated: float | None = None) -> float:
    """One refused attempt; returns the wait the baton then holds the route for."""
    sheet: Any = baton._jobs["job"].sheets[sheet_num]
    sheet.status = BatonSheetStatus.DISPATCHED
    await baton.handle_event(
        SheetAttemptResult(
            job_id="job", sheet_num=sheet_num, instrument_name=sheet.instrument_name, attempt=1,
            execution_success=False, rate_limited=True, rate_limit_wait_seconds=stated,
        )
    )
    hit = baton.inbox.get_nowait()
    assert isinstance(hit, RateLimitHit)
    await baton.handle_event(hit)
    return hit.wait_seconds


async def _succeed(baton: BatonCore, sheet_num: int) -> None:
    sheet: Any = baton._jobs["job"].sheets[sheet_num]
    sheet.status = BatonSheetStatus.DISPATCHED
    await baton.handle_event(
        SheetAttemptResult(
            job_id="job", sheet_num=sheet_num, instrument_name=sheet.instrument_name, attempt=1,
            execution_success=True, validation_pass_rate=100.0,
        )
    )


async def _refuse_repeatedly(
    baton: BatonCore, clock: _Clock, times: int, stated: float | None = None,
) -> list[float]:
    waits = []
    for _ in range(times):
        waits.append(await _refuse(baton, stated=stated))
        clock.now += waits[-1] + 1
    return waits


async def test_an_unread_limit_doubles_its_wait_up_to_an_hour(clock: _Clock) -> None:
    waits = await _refuse_repeatedly(_baton("h"), clock, 9)
    assert waits == [60, 120, 240, 480, 960, 1920, 3600, 3600, 3600]


async def test_four_hours_of_refusals_are_a_handful_of_attempts(clock: _Clock) -> None:
    baton, start, attempts = _baton("h"), clock.now, 0
    while clock.now - start < 4 * HOUR:
        clock.now += await _refuse(baton)
        attempts += 1
    assert attempts <= 10


async def test_a_short_stated_wait_that_keeps_being_wrong_grows_too(clock: _Clock) -> None:
    waits = await _refuse_repeatedly(_baton("h"), clock, 5, stated=300.0)
    assert waits == [300, 300, 300, 480, 960]


async def test_a_very_short_stated_wait_is_kept_once_then_grows(clock: _Clock) -> None:
    waits = await _refuse_repeatedly(_baton("h"), clock, 5, stated=5.0)
    assert waits == [5, 10, 20, 40, 80]


async def test_a_long_stated_wait_is_kept(clock: _Clock) -> None:
    waits = await _refuse_repeatedly(_baton("h"), clock, 3, stated=20000.0)
    assert waits == [20000, 20000, 20000]


async def test_sheets_that_report_one_limit_together_count_once(clock: _Clock) -> None:
    baton = _baton("h", "h", "h")
    assert [await _refuse(baton, n) for n in (1, 2, 3)] == [60, 60, 60]
    clock.now += 61
    assert await _refuse(baton) == 120


async def test_a_success_on_the_route_starts_over(clock: _Clock) -> None:
    baton = _baton("h", "h")
    await _refuse_repeatedly(baton, clock, 4)
    await _succeed(baton, 2)
    assert await _refuse(baton) == 60


async def test_a_success_that_began_before_the_limit_does_not_start_over(clock: _Clock) -> None:
    baton = _baton("h", "h")
    await _refuse_repeatedly(baton, clock, 3)
    assert await _refuse(baton) == 480
    await _succeed(baton, 2)  # arrives while the route is held
    clock.now += 481
    assert await _refuse(baton) == 960


async def test_routes_are_counted_apart(clock: _Clock) -> None:
    baton = _baton("h", "other")
    await _refuse_repeatedly(baton, clock, 4)
    assert await _refuse(baton, 2) == 60
    clock.now += 1000
    assert await _refuse(baton) == 960


@pytest.mark.parametrize("cleared", [None, "h"])
async def test_an_operator_clear_starts_over(clock: _Clock, cleared: str | None) -> None:
    baton = _baton("h")
    await _refuse_repeatedly(baton, clock, 3)
    await _refuse(baton)
    baton.clear_instrument_rate_limit(cleared)
    assert await _refuse(baton) == 60


async def test_a_route_left_alone_starts_over(clock: _Clock) -> None:
    baton = _baton("h")
    await _refuse_repeatedly(baton, clock, 5)
    clock.now += 2 * HOUR
    assert await _refuse(baton) == 60
