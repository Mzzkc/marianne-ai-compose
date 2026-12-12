"""The provider clock is a validated, inheritable profile declaration."""

from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from marianne.core.config.instruments import (
    CliErrorConfig,
    HttpProfile,
    InstrumentProfile,
    RateLimitErrorConfig,
)
from marianne.instruments.loader import InstrumentProfileLoader


@pytest.mark.parametrize("zone", ["+08:00", "-03:30", "+23:59", "UTC", "Asia/Shanghai"])
def test_cli_and_http_accept_provider_zones(zone):
    errors = CliErrorConfig(reset_timezone=zone)
    assert errors.model_dump()["reset_timezone"] == zone
    http = HttpProfile(
        base_url="http://localhost", schema_family="openai", errors={"reset_timezone": zone}
    )
    profile = InstrumentProfile(name="test", display_name="Test", kind="http", http=http)
    assert profile.reset_timezone == zone


@pytest.mark.parametrize("zone", ["", "local", "+24:00", "+08:60", "+8:00", "Mars/Olympus", 8])
def test_invalid_provider_zone_refused(zone):
    with pytest.raises(ValidationError):
        CliErrorConfig(reset_timezone=zone)


def test_unknown_is_explicit_null_and_roundtrips():
    errors = CliErrorConfig(reset_timezone=None)
    assert CliErrorConfig.model_validate(errors.model_dump()).reset_timezone is None


def test_shipped_zai_dated_messages_have_evidenced_zone():
    # The evidenced UTC+8 clock is on the Z.AI-served models, not on the shared
    # profiles that also run other providers' models (owner, 12 Dec 2026).
    builtins = Path(__file__).resolve().parents[1] / "src/marianne/instruments/builtins"
    profiles = InstrumentProfileLoader.load_directory(builtins)
    assert profiles["claude-code"].reset_timezone_for("glm-5.4[1m]") == "+08:00"
    assert profiles["opencode"].reset_timezone_for("zai-coding-plan/glm-5.4") == "+08:00"
    assert profiles["ollama"].reset_timezone is None


def test_inheritance_and_explicit_null_clear_the_clock(tmp_path):
    import yaml

    base = tmp_path / "builtin"
    org = tmp_path / "organization"
    venue = tmp_path / "venue"
    for directory in (base, org, venue):
        directory.mkdir()
    data = {
        "name": "clock",
        "display_name": "Clock",
        "kind": "cli",
        "cli": {
            "command": {"executable": "unused"},
            "output": {"format": "text"},
            "errors": {"reset_timezone": "+08:00"},
        },
    }
    (base / "clock.yaml").write_text(yaml.safe_dump(data))
    (org / "clock.yaml").write_text("extends: clock\n")
    assert InstrumentProfileLoader.load_directories([base, org])["clock"].reset_timezone == "+08:00"
    (venue / "clock.yaml").write_text("extends: clock\ncli:\n  errors:\n    reset_timezone: null\n")
    loaded = InstrumentProfileLoader.load_directories([base, org, venue])["clock"]
    assert loaded.reset_timezone is None
    assert InstrumentProfile.model_validate(loaded.model_dump()).reset_timezone is None


@given(zone=st.one_of(st.none(), st.timezones().map(lambda tz: tz.key)))
def test_rate_limit_error_config_preserves_declared_clock(zone):
    errors = RateLimitErrorConfig(reset_timezone=zone, rate_limit_patterns=["reset at"])
    loaded = RateLimitErrorConfig.model_validate(errors.model_dump())
    assert loaded.reset_timezone == zone
    assert loaded.rate_limit_patterns == ["reset at"]
