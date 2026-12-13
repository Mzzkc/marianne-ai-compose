"""V353 warns about a used profile's unknown dated reset clock."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from typer.testing import CliRunner

from marianne.cli import app
from marianne.core.config import JobConfig
from marianne.core.config.instruments import InstrumentProfile
from marianne.instruments.classes import load_class_map
from marianne.validation.base import ValidationSeverity
from marianne.validation.checks.capability_classes import _ClassContext
from marianne.validation.checks.reset_timezone import ResetTimezoneCheck


def profile(
    name="clock", pattern="Your limit will reset at", zone=None, *, http=False, screen=False
):
    errors = {"rate_limit_patterns": [] if screen else [pattern], "reset_timezone": zone}
    data = {"name": name, "display_name": name, "kind": "http" if http else "cli"}
    if http:
        data["http"] = {"base_url": "http://localhost", "schema_family": "openai", "errors": errors}
    else:
        data["cli"] = {
            "command": {"executable": "clock"},
            "output": {"format": "text"},
            "errors": errors,
        }
        if screen:
            data["cli"]["interactive"] = {
                "ready_pattern": "ready",
                "rate_limit_screen_patterns": [pattern],
            }
    return InstrumentProfile.model_validate(data)


def context(tmp_path, profiles):
    return _ClassContext(
        profiles=profiles,
        class_map=load_class_map(
            user_path=tmp_path / "absent-user",
            venue_path=tmp_path / "absent-venue",
            profile_names=set(profiles),
        ),
    )


def score(tmp_path, **fields):
    data = {
        "name": "clock",
        "workspace": str(tmp_path),
        "instrument": "clock",
        "sheet": {"size": 1, "total_items": 1},
        "prompt": {"template": "work"},
    }
    data.update(fields)
    return JobConfig.model_validate(data)


def check(tmp_path, profiles, **fields):
    with patch(
        "marianne.validation.checks.reset_timezone._load_context",
        return_value=context(tmp_path, profiles),
    ):
        return ResetTimezoneCheck().check(
            score(tmp_path, **fields), tmp_path / "s.yaml", "instrument: clock"
        )


@pytest.mark.parametrize("http,screen", [(False, False), (False, True), (True, False)])
def test_unknown_clock_warns_for_each_transport(tmp_path, http, screen):
    issues = check(
        tmp_path, {"clock": profile(http=http, screen=screen)},
        instrument_config={"model": "m"},
    )
    assert len(issues) == 1
    assert issues[0].check_id == "V353"
    assert issues[0].severity == ValidationSeverity.WARNING
    assert "60" in issues[0].message
    assert ("http.errors.reset_timezone" if http else "cli.errors.reset_timezone") in issues[
        0
    ].suggestion


@pytest.mark.parametrize(
    "pattern",
    [
        "rate.?limit",
        "usage.?limit",
        "429",
        "Usage limit reached",
        r"reset at .*\(UTC\)",
        r"reset at .*\+08:00",
    ],
)
def test_generic_and_explicit_zone_only_patterns_do_not_warn(tmp_path, pattern):
    # A named model, so V353 reaches the pattern check (independent review, 13 Dec: without one
    # these cases returned before the recognizer and passed whatever the pattern policy did).
    profiles = {"clock": profile(pattern=pattern)}
    assert check(tmp_path, profiles, instrument_config={"model": "m"}) == []


def test_the_pattern_cases_reach_the_recognizer(tmp_path):
    # Positive control for the case above: the same named model with a dated pattern does warn.
    issues = check(tmp_path, {"clock": profile()}, instrument_config={"model": "m"})
    assert [i.check_id for i in issues] == ["V353"]


def test_declared_and_unused_profiles_do_not_warn(tmp_path):
    profiles = {"clock": profile(zone="+08:00"), "unused": profile("unused")}
    assert check(tmp_path, profiles, instrument_config={"model": "m"}) == []


def test_alias_chain_fallback_resolves_and_deduplicates(tmp_path):
    profiles = {"clock": profile(zone="UTC"), "unknown": profile("unknown")}
    issues = check(
        tmp_path,
        profiles,
        instrument="alias",
        instruments={"alias": {"chain": [
            {"profile": "clock", "config": {"model": "m"}},
            {"profile": "unknown", "config": {"model": "m"}},
        ]}},
    )
    assert [issue.context for issue in issues] == ["unknown"]


def test_real_validate_json_and_suppression(tmp_path, monkeypatch):
    from marianne.instruments import loader
    from marianne.validation.output_contract import _known_suppression_severities

    assert _known_suppression_severities()["V353"] == ValidationSeverity.WARNING
    monkeypatch.setattr(loader, "load_all_profiles", lambda **kw: {"clock": profile()})
    path = tmp_path / "score.yaml"
    data = score(tmp_path, instrument_config={"model": "m"}).model_dump(
        mode="json", exclude_none=True
    )
    path.write_text(yaml.safe_dump(data))
    result = CliRunner().invoke(app, ["validate", str(path), "--json"])
    payload = json.loads(result.stdout)
    assert any(i["check_id"] == "V353" and i["severity"] == "warning" for i in payload["issues"])
    data["validation_settings"] = {"suppress": ["V353"]}
    path.write_text(yaml.safe_dump(data))
    result = CliRunner().invoke(app, ["validate", str(path), "--json"])
    assert not any(i["check_id"] == "V353" for i in json.loads(result.stdout)["issues"])


def test_validate_reference_has_warning_row():
    text = (Path(__file__).resolve().parents[1] / "docs/cli-reference.md").read_text()
    assert "| WARNING | V353 |" in text


def test_class_fallback_is_checked(tmp_path):
    profiles = {"clock": profile(zone="UTC"), "unknown": profile("unknown")}
    user = tmp_path / "classes.yaml"
    user.write_text(
        "version: 1\nclasses:\n  reset-test:\n"
        "    - {profile: clock, config: {model: m}}\n"
        "    - {profile: unknown, config: {model: m}}\n"
    )
    ctx = _ClassContext(
        profiles=profiles,
        class_map=load_class_map(
            user_path=user,
            venue_path=tmp_path / "absent",
            profile_names=set(profiles),
        ),
    )
    with patch("marianne.validation.checks.reset_timezone._load_context", return_value=ctx):
        issues = ResetTimezoneCheck().check(
            score(tmp_path, instrument="reset-test"), tmp_path / "s.yaml", "instrument: reset-test"
        )
    assert [issue.context for issue in issues] == ["unknown"]


def test_warning_uses_winning_profile_not_shadowed_builtin(tmp_path):
    from marianne.instruments.loader import InstrumentProfileLoader

    base = tmp_path / "base"
    upper = tmp_path / "upper"
    base.mkdir()
    upper.mkdir()
    (base / "clock.yaml").write_text(yaml.safe_dump(profile(zone="UTC").model_dump(mode="json")))
    (upper / "clock.yaml").write_text(yaml.safe_dump(profile().model_dump(mode="json")))
    profiles = InstrumentProfileLoader.load_directories([base, upper])
    assert len(check(tmp_path, profiles, instrument_config={"model": "m"})) == 1


# --- Per model (#608, owner: "this exposes a potential inflexibility in the profiles") ---


def models_profile(name="clock", zone=None, models=(), default_model=None):
    data = profile(name=name, zone=zone).model_dump(mode="json")
    data["models"] = [
        {"name": m, "context_window": 1000, "cost_per_1k_input": 0, "cost_per_1k_output": 0,
         **({"reset_timezone": z} if z else {})}
        for m, z in models
    ]
    data["default_model"] = default_model
    return InstrumentProfile.model_validate(data)


def test_a_model_with_its_own_clock_does_not_warn(tmp_path):
    p = models_profile(models=[("glm", "+08:00"), ("other", None)], default_model="glm")
    assert check(tmp_path, {"clock": p}, instrument_config={"model": "glm"}) == []


def test_the_model_the_sheet_runs_decides_not_the_profile(tmp_path):
    p = models_profile(models=[("glm", "+08:00"), ("other", None)], default_model="glm")
    issues = check(tmp_path, {"clock": p}, instrument_config={"model": "other"})
    assert [i.check_id for i in issues] == ["V353"]
    assert "other" in issues[0].message


def test_a_score_that_names_no_model_is_not_asked_for_a_clock(tmp_path):
    # V353 speaks to the score's author, who can act only on a model the score
    # names. With none named, the model is the profile's default or the
    # harness's own, which the author does not choose (owner, 12 Dec 2026).
    p = models_profile(models=[("glm", "+08:00")], default_model=None)
    assert check(tmp_path, {"clock": p}) == []
    p = models_profile(models=[("other", None)], default_model="other")
    assert check(tmp_path, {"clock": p}) == []


def test_a_named_model_on_a_fallback_is_judged_too(tmp_path):
    p = models_profile(models=[("glm", "+08:00"), ("other", None)])
    issues = check(
        tmp_path, {"clock": p},
        instruments={"a": {"profile": "clock"},
                     "b": {"profile": "clock", "config": {"model": "other"}}},
        instrument="a", instrument_fallbacks=["b"],
    )
    assert [(i.check_id, "'other'" in i.message) for i in issues] == [("V353", True)]


def test_two_models_on_one_profile_are_judged_separately(tmp_path):
    p = models_profile(models=[("glm", "+08:00"), ("other", None)], default_model="glm")
    q = models_profile(name="clock2", models=[("glm", "+08:00"), ("other", None)],
                       default_model="glm")
    issues = check(
        tmp_path, {"clock": p, "clock2": q},
        instruments={"a": {"profile": "clock", "config": {"model": "glm"}},
                     "b": {"profile": "clock2", "config": {"model": "other"}}},
        instrument="a", instrument_fallbacks=["b"],
    )
    assert [(i.check_id, i.context) for i in issues] == [("V353", "clock2")]


def test_a_model_that_states_no_dated_resets_does_not_warn(tmp_path):
    p = models_profile(models=[("glm", "+08:00"), ("claude", "none")], default_model="glm")
    assert check(tmp_path, {"clock": p}, instrument_config={"model": "claude"}) == []


def test_an_undeclared_model_still_warns_beside_one_that_states_none(tmp_path):
    p = models_profile(models=[("claude", "none"), ("new", None)], default_model="claude")
    issues = check(tmp_path, {"clock": p}, instrument_config={"model": "new"})
    assert [i.check_id for i in issues] == ["V353"]
    assert "'new'" in issues[0].message

