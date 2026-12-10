"""Dated reset instants must never borrow the machine's clock zone (#608)."""

import inspect
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from marianne.core.errors.classifier import ErrorClassifier

MESSAGE = "Usage limit reached for 5 hour. Your limit will reset at 2026-12-09 07:34:25"
OBSERVED = datetime(2026, 12, 8, 19, 53, 17, tzinfo=UTC)


def expected_wait(true_interval):
    """The whole contract for a known instant, so a stub returning 1 fails.

    Past: not a known instant, recheck. Ahead: that long, at least a second,
    at most a day.
    """
    return 60 if true_interval < 0 else min(86400, max(1, true_interval))


def parse_at(text, now, zone):
    """Reach numeric assertions on the pre-keyword implementation too.

    This adapter only omits the unsupported keyword at the RED commit; it
    neither replaces the parser nor supplies its answer.
    """

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.replace(tzinfo=None) if tz is None else now.astimezone(tz)

    parser = ErrorClassifier().parse_reset_time
    kwargs = (
        {"reset_timezone": zone} if "reset_timezone" in inspect.signature(parser).parameters else {}
    )
    with patch("marianne.core.errors.classifier.datetime", FrozenDatetime):
        return parser(text, now=now, **kwargs)


@pytest.mark.parametrize("zone", ["+08:00", "Asia/Shanghai"])
def test_exact_provider_instant(zone):
    assert parse_at(MESSAGE, OBSERVED, zone) == pytest.approx(13268, abs=1)


def test_unknown_clock_has_short_recheck():
    assert parse_at(MESSAGE, OBSERVED, None) == 60


def test_supplied_now_changes_dated_wait():
    assert parse_at(MESSAGE, OBSERVED + timedelta(hours=1), "+08:00") == pytest.approx(9668, abs=1)


@given(
    offset=st.integers(-23 * 60 - 59, 23 * 60 + 59),
    clock=st.datetimes(min_value=datetime(2020, 1, 2), max_value=datetime(2035, 12, 29)),
    interval=st.integers(-3600, 200000),
)
@settings(max_examples=150, deadline=None)
def test_known_instant_never_overwaits(offset, clock, interval):
    now = clock.replace(tzinfo=UTC)
    tz = timezone(timedelta(minutes=offset))
    target = (now + timedelta(seconds=interval)).astimezone(tz).replace(microsecond=0)
    sign = "+" if offset >= 0 else "-"
    zone = f"{sign}{abs(offset) // 60:02}:{abs(offset) % 60:02}"
    wait = parse_at(f"reset at {target:%Y-%m-%d %H:%M:%S}", now, zone)
    assert wait == pytest.approx(expected_wait((target.astimezone(UTC) - now).total_seconds()))


@pytest.mark.parametrize("remaining", [-100, 0, 0.3, 10, 299, 90000])
def test_near_past_and_day_cap(remaining):
    # -100 was 1 until review: an instant already past is not known, and a
    # one-second wait on it retries a still-limited provider every second.
    target = OBSERVED + timedelta(seconds=remaining)
    expected = expected_wait((target.replace(microsecond=0) - OBSERVED).total_seconds())
    assert parse_at(f"reset at {target:%Y-%m-%d %H:%M:%S}", OBSERVED, "UTC") == expected


@pytest.mark.parametrize(
    ("suffix", "expected"),
    [
        # Zones other than UTC, so the old machine-zone reading (42,068 on a
        # UTC clock) cannot pass by accident. The UTC spellings are pinned in
        # test_reset_time_zone_608_rework.py.
        ("+02:00", 34868),
        (" (Europe/Berlin)", 38468),
        ("-05:00", 60068),
        (" (America/New_York)", 60068),
    ],
)
def test_explicit_zone_wins(suffix, expected):
    assert parse_at(MESSAGE + suffix, OBSERVED, "-08:00") == expected


@pytest.mark.parametrize("suffix", [" (Unknown/Zone)", "+99:00"])
def test_invalid_explicit_zone_does_not_borrow_profile(suffix):
    assert parse_at(MESSAGE + suffix, OBSERVED, "+08:00") == 60


def test_dst_fold_chooses_earliest_instant_and_gap_rechecks():
    now = datetime(2026, 11, 1, 5, 0, tzinfo=UTC)
    assert parse_at("reset at 2026-11-01 01:30:00", now, "America/New_York") == 1800
    assert parse_at("reset at 2026-03-08 02:30:00", now, "America/New_York") == 60


def test_public_api_supports_zone():
    assert "reset_timezone" in inspect.signature(ErrorClassifier.parse_reset_time).parameters


@given(
    zone=st.timezones(),
    clock=st.datetimes(min_value=datetime(2020, 1, 2), max_value=datetime(2035, 12, 29)),
    interval=st.integers(-3600, 200000),
)
@settings(max_examples=150, deadline=None)
def test_iana_instant_never_overwaits(zone, clock, interval):
    now = clock.replace(tzinfo=UTC)
    target = (now + timedelta(seconds=interval)).astimezone(zone).replace(microsecond=0)
    local = target.replace(tzinfo=None)
    # A repeated hour names two instants; that case has its own exact test.
    first, second = (local.replace(tzinfo=zone, fold=f).utcoffset() for f in (0, 1))
    assume(first == second)
    wait = parse_at(f"reset at {target:%Y-%m-%d %H:%M:%S}", now.astimezone(zone), zone.key)
    assert wait == pytest.approx(expected_wait((target.astimezone(UTC) - now).total_seconds()))


def test_original_issue_example():
    now = datetime(2026, 12, 8, 17, 27, tzinfo=UTC)
    assert parse_at("Your limit will reset at 2026-12-09 02:32:17", now, "+08:00") == 3917


def test_naive_supplied_now_is_utc_and_invalid_declared_zone_rechecks():
    assert parse_at(MESSAGE, OBSERVED.replace(tzinfo=None), "+08:00") == 13268
    assert parse_at(MESSAGE, OBSERVED, "Unknown/Zone") == 60
