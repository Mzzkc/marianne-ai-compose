"""Inputs two independent reviews proved wrong on the first #608 candidate.

Each case is one exact message. Every test here failed at 7e0c55c0 except the
two controls at the end and the machine-zone guard, which that commit already
satisfied and which had no test.
"""

from datetime import UTC, datetime, timedelta

import pytest

from marianne.core.errors.classifier import ErrorClassifier

# Built from parts so the provider's refusal never appears whole in this file
# or on a terminal showing it (the interactive screen detector reads terminals).
STEM = "Your limit will " + "reset at "
MESSAGE = "Usage limit " + "reached for 5 hour. " + STEM + "2026-12-09 07:34:25"
OBSERVED = datetime(2026, 12, 8, 19, 53, 17, tzinfo=UTC)
PROVIDER = 13268  # 07:34:25 at UTC+8, seen from OBSERVED
AS_UTC = 42068  # the same wall time read as UTC: the original eight-hour over-wait
RECHECK = 60
DAY = 86400


def wait(text, zone, now=OBSERVED):
    return ErrorClassifier().parse_reset_time(text, now=now, reset_timezone=zone)


# --- A stated time already past is not a known instant ----------------------


def test_utc_providers_time_read_through_a_plus8_profile_is_a_recheck_not_one_second():
    # 02:32:17 at UTC+8 is 18:32:17 UTC the day before: 81 minutes ago.
    assert wait(STEM + "2026-12-09 02:32:17", "+08:00") == RECHECK


@pytest.mark.parametrize("ago", [1, 100, 3600, 8 * 3600])
def test_any_instant_already_past_is_the_bounded_recheck(ago):
    stated = OBSERVED - timedelta(seconds=ago)
    assert wait(f"{STEM}{stated:%Y-%m-%d %H:%M:%S}", "UTC") == RECHECK


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 11, 1, 5, 0, tzinfo=UTC), 1800),  # both 01:30s ahead: the earlier
        (datetime(2026, 11, 1, 5, 45, tzinfo=UTC), 2700),  # first is past: the later
        (datetime(2026, 11, 1, 6, 15, tzinfo=UTC), 900),
        (datetime(2026, 11, 1, 7, 0, tzinfo=UTC), RECHECK),  # both past
    ],
)
def test_repeated_hour_uses_the_instant_still_ahead(now, expected):
    assert wait("reset at 2026-11-01 01:30:00", "America/New_York", now) == expected


# --- Text that is a zone wins; text that is not a zone changes nothing ------


@pytest.mark.parametrize(
    ("suffix", "profile", "expected"),
    [
        (" UTC+8", None, PROVIDER),
        (" UTC+8", "+08:00", PROVIDER),
        (" UTC+08:00", "+08:00", PROVIDER),
        (" UTC+08:00", "-08:00", PROVIDER),
        (" GMT+8", None, PROVIDER),
        ("+8:00", "-08:00", PROVIDER),
        ("+0800", "-08:00", PROVIDER),
        (" Z", "-08:00", AS_UTC),
        (" Z", None, AS_UTC),
        (" (Z)", "+08:00", AS_UTC),
        (" utc", "+08:00", AS_UTC),
        (" GMT", "+08:00", AS_UTC),
        (" (EST)", "+08:00", 60068),  # a tz database key: fixed UTC-5
    ],
)
def test_a_zone_written_in_the_message_is_read_whole(suffix, profile, expected):
    assert wait(MESSAGE + suffix, profile) == expected


@pytest.mark.parametrize("suffix", [" PST", " CST", " PDT", " (PDT)", " IST", " BST", " (CEST)"])
def test_a_zone_abbreviation_nobody_can_resolve_means_the_time_is_not_trusted(suffix):
    assert wait(MESSAGE + suffix, "+08:00") == RECHECK


# --- The same message means the same thing on every machine -----------------

# 07:34:25 read in each zone, seen from OBSERVED (19:53:17 UTC the day
# before). EST, MST and HST are fixed offsets (UTC-5, -7, -10). CET, MET, EET
# and WET follow European summer time; in December they are UTC+1, +1, +2, +0.
_LEGACY_ABBREVIATIONS = [
    (" EST", 60068),
    (" (EST)", 60068),
    (" MST", 67268),
    (" (HST)", 78068),
    (" CET", 38468),
    (" (MET)", 38468),
    (" EET", 34868),
    (" (WET)", 42068),
]
_LEGACY_NAMES = frozenset({"EST", "MST", "HST", "CET", "MET", "EET", "WET"})


@pytest.mark.parametrize(("suffix", "expected"), _LEGACY_ABBREVIATIONS)
@pytest.mark.parametrize("legacy_names_installed", [True, False])
def test_a_legacy_zone_abbreviation_does_not_depend_on_the_hosts_zone_files(
    suffix, expected, legacy_names_installed, monkeypatch
):
    """These seven are "backward" names in the tz database, which newer
    systems ship in a separate package. With it a message was read in the
    zone; without it a parenthesised one became an unknown clock (a 60-second
    recheck) and a bare one was ignored, so the profile's clock was used. The
    meaning of a message must not depend on which packages the host has."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    from marianne.core.errors import classifier

    looked_up: list[str] = []

    def host_zone(key: str) -> ZoneInfo:
        looked_up.append(key)
        if not legacy_names_installed and key in _LEGACY_NAMES:
            raise ZoneInfoNotFoundError(key)  # a host without the legacy package
        return ZoneInfo(key)

    monkeypatch.setattr(classifier, "ZoneInfo", host_zone)
    assert wait(MESSAGE + suffix, "+08:00") == expected
    assert not _LEGACY_NAMES.intersection(looked_up)  # never asked of the host


def test_summer_time_is_kept_for_the_european_abbreviations():
    """CET in July is UTC+2: these map to zones, not to fixed offsets."""
    july = datetime(2026, 7, 8, 19, 53, 17, tzinfo=UTC)
    # 07:34:25 CEST on 9 July is 05:34:25 UTC: 9h41m08s after `july`.
    assert wait(STEM + "2026-07-09 07:34:25 CET", "+08:00", july) == 34868


def test_fractional_seconds_do_not_hide_the_zone():
    assert wait(STEM + "2026-12-09T07:34:25.123Z", "+08:00") == AS_UTC


# Independent review of 6f5063e4 (13 Dec): the zone reader allowed at most one whitespace
# character, so a zone after two spaces or a tab fell back to the profile's clock.
@pytest.mark.parametrize(
    ("suffix", "profile", "expected"),
    [
        ("  Z", "+08:00", AS_UTC),
        ("\t Z", "+08:00", AS_UTC),
        ("\tZ", "+08:00", AS_UTC),
        ("  Asia/Shanghai", "UTC", PROVIDER),
        ("   UTC+8", "-08:00", PROVIDER),
        ("  (Z)", "+08:00", AS_UTC),
    ],
)
def test_a_zone_after_more_than_one_space_is_still_read(suffix, profile, expected):
    assert wait(MESSAGE + suffix, profile) == expected


@pytest.mark.parametrize("suffix", ["  PST", "\tPST", "  (PDT)"])
def test_an_unresolvable_zone_after_more_than_one_space_is_still_not_trusted(suffix):
    assert wait(MESSAGE + suffix, "+08:00") == RECHECK


def test_a_newline_ends_the_reset_statement():
    # Text on the next line is not part of the stated time.
    assert wait(MESSAGE + "\nZ", "+08:00") == PROVIDER


@pytest.mark.parametrize(
    "tail",
    [" and/or retry later", " (see below)", " (5 hour window)", ". Please wait.", " or/and"],
)
def test_prose_after_the_time_leaves_the_profile_clock_in_force(tail):
    assert wait(MESSAGE + tail, "+08:00") == PROVIDER
    assert wait(MESSAGE + tail, None) == RECHECK


@pytest.mark.parametrize(
    "tail",
    [
        " API",
        " ERROR",
        " OK",
        " I",
        " N/A",
        " TODO",
        " See/Docs",
        " IMPORTANT: retry",
        " HTTP/1.1",
        " -1",
        " +1 more",
        " -5 remaining",
        " [20261210100301b3c57ab]",
        " · retrying in 3s · attempt 3/10",
    ],
)
def test_words_and_numbers_after_the_time_are_not_zones(tail):
    # A capitalised word is not an abbreviation of a zone, and a signed number
    # after a space is not an offset.
    assert wait(MESSAGE + tail, "+08:00") == PROVIDER


@pytest.mark.parametrize("suffix", ["+08", "-0800", " UTC-5", " GMT+1"])
def test_offsets_attached_to_the_time_or_to_a_utc_prefix_are_zones(suffix):
    expected = {"+08": PROVIDER, "-0800": 70868, " UTC-5": 60068, " GMT+1": 38468}[suffix]
    assert wait(MESSAGE + suffix, None) == expected


# --- The dated parser never raises ------------------------------------------


def test_year_one_east_of_utc_is_a_recheck():
    assert wait(STEM + "0001-01-01 00:00:00", "+08:00") == RECHECK


def test_year_9999_west_of_utc_is_the_day_cap():
    assert wait(STEM + "9999-12-31 23:59:59", "-08:00") == DAY


# --- The machine's own zone is never read -----------------------------------


@pytest.fixture
def machine_in_los_angeles():
    import os
    import time

    before = os.environ.get("TZ")
    os.environ["TZ"] = "America/Los_Angeles"
    time.tzset()
    try:
        yield
    finally:
        if before is None:
            del os.environ["TZ"]
        else:
            os.environ["TZ"] = before
        time.tzset()


def test_a_machine_in_another_zone_gets_the_same_wait(machine_in_los_angeles):
    from unittest.mock import patch

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            # What the real clock would return: the machine's wall time when
            # no zone is asked for. Reading it gave 70,868 s before #608.
            if tz is None:
                return OBSERVED.astimezone().replace(tzinfo=None)
            return OBSERVED.astimezone(tz)

    assert Frozen.now().hour == 11  # 19:53 UTC is 11:53 in Los Angeles: the fixture took
    with patch("marianne.core.errors.classifier.datetime", Frozen):
        assert ErrorClassifier().parse_reset_time(MESSAGE, reset_timezone="+08:00") == PROVIDER
        assert ErrorClassifier().parse_reset_time(MESSAGE, reset_timezone=None) == RECHECK


# --- Controls: what was right stays right -----------------------------------


def test_the_reported_message_keeps_its_answers():
    assert wait(MESSAGE, "+08:00") == PROVIDER
    assert wait(MESSAGE, "Asia/Shanghai") == PROVIDER
    assert wait(MESSAGE, None) == RECHECK
