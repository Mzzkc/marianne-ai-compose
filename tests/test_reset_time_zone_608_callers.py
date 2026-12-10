"""Each forwarding edge must carry the profile clock into the real parser."""

import ast
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from marianne.core.config.instruments import InstrumentProfile
from marianne.core.errors.classifier import ErrorClassifier
from marianne.core.errors.models import ClassificationInput
from marianne.execution.instruments.cli_backend import PluginCliBackend
from marianne.execution.instruments.interactive.backend import InteractiveCliBackend
from marianne.execution.instruments.interactive.driver import DriverResult
from marianne.execution.instruments.openai_compat_backend import OpenAICompatibleBackend

MESSAGE = "Usage limit reached for 5 hour. Your limit will reset at 2026-12-09 07:34:25"
OBSERVED = datetime(2026, 12, 8, 19, 53, 17, tzinfo=UTC)


@pytest.fixture(autouse=True)
def freeze_clock(monkeypatch):
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return OBSERVED.replace(tzinfo=None) if tz is None else OBSERVED.astimezone(tz)

    monkeypatch.setattr("marianne.core.errors.classifier.datetime", FrozenDatetime)


def cli_profile(*, screen=True, output="text", zone="+08:00"):
    return InstrumentProfile.model_validate(
        {
            "name": "clock-agent",
            "display_name": "Clock agent",
            "kind": "cli",
            "cli": {
                "command": {"executable": "clock-agent"},
                "output": {"format": output},
                "errors": {
                    "rate_limit_patterns": ["Your limit will reset at"],
                    "reset_timezone": zone,
                },
                "interactive": {
                    "ready_pattern": "ready",
                    "rate_limit_screen_patterns": [
                        "Your limit will reset at" if screen else "not-the-refusal"
                    ],
                },
            },
        }
    )


def test_extractor_forwards_reset_timezone():
    assert ErrorClassifier().extract_rate_limit_wait(MESSAGE, reset_timezone="+08:00") == 13268


def test_pattern_classifier_forwards_reset_timezone():
    result = ErrorClassifier().classify(stderr=MESSAGE, exit_code=1, reset_timezone="+08:00")
    assert result.suggested_wait_seconds == 13268


@pytest.mark.parametrize("bundled", [False, True])
def test_execution_fallback_forwards_reset_timezone(bundled):
    classifier = ErrorClassifier()
    result = (
        classifier.classify_execution(
            input=ClassificationInput(stderr=MESSAGE, exit_code=1, reset_timezone="+08:00")
        )
        if bundled
        else classifier.classify_execution(stderr=MESSAGE, exit_code=1, reset_timezone="+08:00")
    )
    assert result.primary.suggested_wait_seconds == 13268


@pytest.mark.parametrize("bundled", [False, True])
def test_execution_override_forwards_reset_timezone(bundled):
    stdout = json.dumps({"errors": [{"type": "system", "message": "Connection refused"}]})
    classifier = ErrorClassifier()
    result = (
        classifier.classify_execution(
            input=ClassificationInput(
                stdout=stdout, stderr=MESSAGE, exit_code=1, reset_timezone="+08:00"
            )
        )
        if bundled
        else classifier.classify_execution(
            stdout=stdout, stderr=MESSAGE, exit_code=1, reset_timezone="+08:00"
        )
    )
    assert [
        e.suggested_wait_seconds for e in result.all_errors if e.error_code.value == "E104"
    ] == [13268]


@pytest.mark.parametrize("structured", [False, True])
def test_cli_backend_uses_profile_reset_timezone(structured):
    backend = PluginCliBackend(cli_profile(output="jsonl" if structured else "text"))
    stdout = json.dumps({"type": "error", "message": MESSAGE}) if structured else ""
    result = backend._parse_output(stdout, "" if structured else MESSAGE, exit_code=1)
    assert result.rate_limited
    assert result.rate_limit_wait_seconds == 13268


def test_interactive_screen_uses_profile_reset_timezone():
    backend = InteractiveCliBackend(cli_profile())
    result = backend._map_result(
        DriverResult(outcome="nudges_exhausted", final_screen=MESSAGE, nudges_sent=0), 1
    )
    assert result.rate_limited
    assert result.rate_limit_wait_seconds == 13268


def test_interactive_cli_fallback_uses_profile_reset_timezone():
    backend = InteractiveCliBackend(cli_profile(screen=False))
    result = backend._map_result(
        DriverResult(outcome="session_lost", final_screen=MESSAGE, nudges_sent=0), 1
    )
    assert result.rate_limited
    assert result.rate_limit_wait_seconds == 13268


def test_http_body_uses_profile_reset_timezone():
    profile = InstrumentProfile.model_validate(
        {
            "name": "clock-http",
            "display_name": "Clock HTTP",
            "kind": "http",
            "http": {
                "base_url": "http://localhost",
                "schema_family": "openai",
                "errors": {"reset_timezone": "+08:00"},
            },
        }
    )
    backend = OpenAICompatibleBackend(
        base_url="http://localhost", model="test", loaded_profile=profile
    )
    result = backend._handle_rate_limit(httpx.Response(429, text=MESSAGE), 1, None, "test")
    assert result.rate_limit_wait_seconds == 13268
    result = backend._handle_rate_limit(
        httpx.Response(429, text=MESSAGE, headers={"Retry-After": "12"}), 1, None, "test"
    )
    assert result.rate_limit_wait_seconds == 12


def test_http_without_profile_explicitly_rechecks_unknown_clock():
    backend = OpenAICompatibleBackend(base_url="http://localhost", model="test")
    result = backend._handle_rate_limit(httpx.Response(429, text=MESSAGE), 1, None, "test")
    assert result.rate_limit_wait_seconds == 60


def test_production_zone_census_has_no_silent_defaults():
    root = Path(__file__).resolve().parents[1] / "src/marianne"
    calls = []
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in {
                    "parse_reset_time",
                    "extract_rate_limit_wait",
                    "classify_execution",
                }:
                    calls.append((path, node))
    assert len(calls) == 7
    for path, node in calls:
        assert any(k.arg == "reset_timezone" for k in node.keywords), (path, node.lineno)


def test_every_error_classification_call_states_its_clock():
    """``.classify(`` reaches the same parser. Two classes own that name.

    The technique router's ``classify`` takes agent output and has no clock; its
    one call is on a variable named ``router``. Every other call is an
    ``ErrorClassifier`` and must say which clock it has, even if that is none.
    A new call of either kind changes a count here and has to be looked at.
    """
    root = Path(__file__).resolve().parents[1] / "src/marianne"
    with_clock, routers, unexplained = [], [], []
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr != "classify":
                continue
            where = (path.name, node.lineno)
            if any(k.arg == "reset_timezone" for k in node.keywords):
                with_clock.append(where)
            elif isinstance(node.func.value, ast.Name) and node.func.value.id == "router":
                routers.append(where)
            else:
                unexplained.append(where)
    assert unexplained == []
    assert len(with_clock) == 3, with_clock
    assert [name for name, _ in routers] == ["musician.py"], routers
