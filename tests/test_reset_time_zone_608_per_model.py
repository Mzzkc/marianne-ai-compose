"""A provider's reset clock belongs to the model, not to the profile (#608).

One harness profile serves models from several providers: ``claude-code`` runs
Anthropic models and, through a compatible endpoint, GLM models whose provider
states reset times in UTC+8. A zone on the profile misreads every other
provider's dated message. A model entry carries its own clock, as it already
carries its own reasoning-effort map.
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from marianne.core.config.instruments import InstrumentProfile, ModelCapacity
from marianne.execution.instruments.cli_backend import PluginCliBackend
from marianne.execution.instruments.interactive.backend import InteractiveCliBackend
from marianne.execution.instruments.interactive.driver import DriverResult
from marianne.execution.instruments.openai_compat_backend import OpenAICompatibleBackend
from marianne.instruments.loader import InstrumentProfileLoader

STEM = "Your limit will " + "reset at "
MESSAGE = STEM + "2026-12-09 07:34:25"
OBSERVED = datetime(2026, 12, 8, 19, 53, 17, tzinfo=UTC)
AT_PLUS8 = 13268
RECHECK = 60
BUILTINS = Path(__file__).resolve().parents[1] / "src/marianne/instruments/builtins"


@pytest.fixture(autouse=True)
def freeze_clock(monkeypatch):
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return OBSERVED.replace(tzinfo=None) if tz is None else OBSERVED.astimezone(tz)

    monkeypatch.setattr("marianne.core.errors.classifier.datetime", FrozenDatetime)


def row(name, zone=None):
    entry = {"name": name, "context_window": 1000, "cost_per_1k_input": 0,
             "cost_per_1k_output": 0}
    if zone is not None:
        entry["reset_timezone"] = zone
    return entry


def profile(*, kind="cli", profile_zone=None, models=(), default_model=None):
    data = {"name": "clock", "display_name": "Clock", "kind": kind,
            "models": list(models), "default_model": default_model}
    errors = {"rate_limit_patterns": ["Your limit will"], "reset_timezone": profile_zone}
    if kind == "cli":
        data["cli"] = {
            "command": {"executable": "clock"},
            "output": {"format": "text"},
            "errors": errors,
            "interactive": {"ready_pattern": "ready",
                            "rate_limit_screen_patterns": ["Your limit will"]},
        }
    else:
        data["http"] = {"base_url": "http://localhost", "schema_family": "openai",
                        "errors": errors}
    return InstrumentProfile.model_validate(data)


# --- The schema ---------------------------------------------------------------


@pytest.mark.parametrize("zone", ["+08:00", "Asia/Shanghai", "UTC", None])
def test_a_model_entry_carries_a_reset_clock(zone):
    assert ModelCapacity.model_validate(row("m", zone)).reset_timezone == zone


@pytest.mark.parametrize("zone", ["+8", "Mars/Olympus", "local"])
def test_an_unresolvable_model_clock_is_refused_at_load(zone):
    # Refused for the value, not for an unknown field.
    with pytest.raises(ValueError, match="reset timezone"):
        ModelCapacity.model_validate(row("m", zone))


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("glm", "+08:00"),  # its own clock
        ("claude", "-05:00"),  # no clock of its own: the profile's
        ("unlisted", "-05:00"),  # not a listed model: the profile's
        (None, "+08:00"),  # None means the default model, glm here
    ],
)
def test_the_model_clock_wins_and_the_profile_clock_is_the_default(model, expected):
    p = profile(profile_zone="-05:00", default_model="glm",
                models=[row("glm", "+08:00"), row("claude")])
    assert p.reset_timezone_for(model) == expected


def test_none_declares_a_provider_that_never_states_a_dated_reset():
    # Explicit, so it differs from "not declared": validation stops asking.
    p = profile(profile_zone="-05:00", models=[row("claude", "none")])
    assert p.model_states_no_dated_resets("claude") is True
    # The parser has no clock for it: an unexpected dated message rechecks.
    assert p.reset_timezone_for("claude") is None


@pytest.mark.parametrize("spelling", ["None", "NONE", "null", "off", ""])
def test_only_the_exact_word_none_means_none(spelling):
    with pytest.raises(ValueError, match="reset timezone"):
        ModelCapacity.model_validate(row("m", spelling))


def test_unlisted_and_undeclared_models_do_not_state_none():
    p = profile(models=[row("claude")])
    assert p.model_states_no_dated_resets("claude") is False
    assert p.model_states_no_dated_resets("unlisted") is False


def test_no_clock_anywhere_is_unknown():
    assert profile(models=[row("claude")]).reset_timezone_for("claude") is None


# --- Every edge reads the clock of the model the sheet ran on -----------------


def cli(model):
    backend = PluginCliBackend(profile(models=[row("glm", "+08:00"), row("claude")]))
    backend.apply_overrides({"model": model})
    return backend


@pytest.mark.parametrize(("model", "expected"), [("glm", AT_PLUS8), ("claude", RECHECK)])
def test_cli_backend_reads_the_running_models_clock(model, expected):
    result = cli(model)._parse_output("", MESSAGE, exit_code=1)
    assert result.rate_limited
    assert result.rate_limit_wait_seconds == expected


@pytest.mark.parametrize(("model", "expected"), [("glm", AT_PLUS8), ("claude", RECHECK)])
def test_cli_backend_structured_error_reads_the_running_models_clock(model, expected):
    backend = PluginCliBackend(
        profile(models=[row("glm", "+08:00"), row("claude")]).model_copy(deep=True)
    )
    backend._profile.cli.output.format = "jsonl"
    backend.apply_overrides({"model": model})
    stdout = json.dumps({"type": "error", "message": MESSAGE})
    assert backend._parse_output(stdout, "", exit_code=1).rate_limit_wait_seconds == expected


@pytest.mark.parametrize("outcome", ["nudges_exhausted", "session_lost"])
@pytest.mark.parametrize(("model", "expected"), [("glm", AT_PLUS8), ("claude", RECHECK)])
def test_interactive_backend_reads_the_running_models_clock(outcome, model, expected):
    backend = InteractiveCliBackend(profile(models=[row("glm", "+08:00"), row("claude")]))
    backend.apply_overrides({"model": model})
    result = backend._map_result(
        DriverResult(outcome=outcome, final_screen=MESSAGE, nudges_sent=0), 1
    )
    assert result.rate_limit_wait_seconds == expected


def test_overrides_cleared_restore_the_default_models_clock():
    backend = cli("claude")
    backend.clear_overrides()  # back to the default model, none set: profile clock, none
    assert backend._parse_output("", MESSAGE, exit_code=1).rate_limit_wait_seconds == RECHECK


@pytest.mark.parametrize(("model", "expected"), [("glm", AT_PLUS8), ("claude", RECHECK)])
def test_http_backend_reads_the_attempts_model_not_the_shared_default(model, expected):
    # The HTTP backend is one pooled instance shared by concurrent sheets; the
    # attempt's model arrives per request. Its default here is the other model,
    # so reading the shared default gives the wrong clock.
    p = profile(kind="http", models=[row("glm", "+08:00"), row("claude")])
    other = "claude" if model == "glm" else "glm"
    backend = OpenAICompatibleBackend(base_url="http://localhost", model=other, loaded_profile=p)
    result = backend._handle_rate_limit(httpx.Response(429, text=MESSAGE), 1, None, model)
    assert result.rate_limit_wait_seconds == expected


# --- The shipped profiles -----------------------------------------------------


def test_shared_harness_profiles_carry_no_profile_wide_clock():
    profiles = InstrumentProfileLoader.load_directory(BUILTINS)
    assert profiles["claude-code"].reset_timezone is None
    assert profiles["opencode"].reset_timezone is None


# The clock is the provider's, not the model family's: the same GLM model
# served by OpenCode's own host does not use Z.AI's clock.
ZAI_SERVED = {
    "claude-code": {"glm-5.4[1m]", "glm-5.3[1m]", "glm-5.3", "glm-5.3-flash",
                    "glm-5-Turbo", "glm-4.7"},
    "opencode": {"zai-coding-plan/glm-5.4", "zai-coding-plan/glm-5.3",
                 "zai-coding-plan/glm-5.3-flash", "zai-coding-plan/glm-5.3-highspeed"},
}


@pytest.mark.parametrize("name", sorted(ZAI_SERVED))
def test_zai_served_models_carry_its_clock_and_no_other_model_does(name):
    loaded = InstrumentProfileLoader.load_directory(BUILTINS)[name]
    listed = {m.name for m in loaded.models}
    assert ZAI_SERVED[name] <= listed, name
    for model in sorted(listed):
        expected = "+08:00" if model in ZAI_SERVED[name] else None
        assert loaded.reset_timezone_for(model) == expected, (name, model)


def test_claude_models_state_that_anthropic_sends_no_dated_resets():
    # Claude Code's own limit text is "You've hit your limit · resets <time>":
    # a wall clock, never a date (documented in the profile header).
    loaded = InstrumentProfileLoader.load_directory(BUILTINS)["claude-code"]
    claude = [m.name for m in loaded.models if m.name.startswith("claude-")]
    assert claude
    assert all(loaded.model_states_no_dated_resets(m) for m in claude)


def test_free_tier_models_without_evidence_stay_undeclared():
    # No captured limit message for OpenCode-hosted or OpenRouter free tiers:
    # claiming "none" would be a guess. Validation keeps asking for them.
    loaded = InstrumentProfileLoader.load_directory(BUILTINS)["opencode"]
    others = [m for m in loaded.models if not m.name.startswith("zai-coding-plan/")]
    assert others
    assert all(m.reset_timezone is None for m in others)


def test_glm_from_another_host_does_not_borrow_zais_clock():
    loaded = InstrumentProfileLoader.load_directory(BUILTINS)["opencode"]
    assert loaded.reset_timezone_for("opencode/glm-5.3-flash-free") is None
