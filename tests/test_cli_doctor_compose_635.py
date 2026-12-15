"""GH #635: command availability, readiness, remedies and preservation."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from click.testing import Result
from typer.testing import CliRunner

from marianne.cli import app
from marianne.core.config.instruments import (
    CliCommand,
    CliOutputConfig,
    CliProfile,
    InstrumentProfile,
)
from marianne.instruments.availability import ProfileProbe

doctor_module = importlib.import_module("marianne.cli.commands.doctor")
runner = CliRunner()
ROUTES = (
    "composing skill",
    "examples/engineering/lovable-generator.yaml",
    "examples/engineering/design-to-orchestra.yaml",
    "mzt compile",
    "agent configs",
)


def _profile(name: str = "agent", raw: bool = False) -> InstrumentProfile:
    return InstrumentProfile(
        name=name,
        display_name=name,
        kind="cli",
        raw_prompt=raw,
        cli=CliProfile(
            command=CliCommand(executable="test-agent", required_env=[]),
            output=CliOutputConfig(format="text"),
        ),
    )


@pytest.fixture
def venue(monkeypatch: pytest.MonkeyPatch) -> dict[str, InstrumentProfile]:
    monkeypatch.setenv("COLUMNS", "240")
    for name, value in {
        "_check_conductor_status": ("not running", None),
        "_scan_storage_findings": [],
        "_scan_unreferenced_user_profiles": [],
        "_scan_shadowing_copies": [],
        "_rea_pool_entries": [],
        "_rea_provider_checks": [],
        "_credential_exposure": [],
        "_silently_filtered": [],
        "_musician_hook_report": {"status": "ok", "hooks": [], "detail": "none"},
        "_claude_code_hooks_disabled": False,
    }.items():
        monkeypatch.setattr(doctor_module, name, Mock(return_value=value))
    profiles = {"agent": _profile()}
    monkeypatch.setattr(doctor_module, "_get_all_profiles", lambda: profiles)
    monkeypatch.setattr(
        doctor_module, "probe_profile", lambda p: ProfileProbe("ready", binary_path="test-agent")
    )
    return profiles


def _doctor(mode: str, *options: str, input: str | None = None) -> Result:
    return runner.invoke(
        app, ["doctor", *options, *(["--json"] if mode == "json" else [])], input=input
    )


def _error_text(output: str, mode: str) -> str:
    return " ".join(json.loads(output)["errors"]) if mode == "json" else " ".join(output.split())


@pytest.mark.parametrize("mode", ["text", "json"])
def test_doctor_errors_exit_one(venue: dict[str, InstrumentProfile], mode: str) -> None:
    venue.clear()
    result = _doctor(mode)
    assert result.exit_code == 1, result.output
    if mode == "json":
        report = json.loads(result.output)
        assert report["ready"] is False
        assert report["errors_count"] == len(report["errors"]) == 1
    else:
        assert "Marianne is not ready" in result.output


@pytest.mark.parametrize("mode", ["text", "json"])
def test_doctor_warnings_only_exit_zero(venue: dict[str, InstrumentProfile], mode: str) -> None:
    result = _doctor(mode)
    assert result.exit_code == 0, result.output
    if mode == "json":
        report = json.loads(result.output)
        assert report["ready"] is True
        assert report["errors_count"] == 0
        assert report["errors"] == []
        assert report["warnings_count"] > 0
    else:
        assert "Marianne is ready" in result.output


@pytest.mark.parametrize("mode", ["text", "json"])
def test_doctor_python_error_names_recovery(
    venue: dict[str, InstrumentProfile], monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setattr(doctor_module, "sys", SimpleNamespace(version_info=(3, 10)))
    result = _doctor(mode)
    text = _error_text(result.output, mode)
    assert "Python 3.11+" in text
    assert "reinstall" in text and "interpreter" in text
    assert result.exit_code == 1


@pytest.mark.parametrize("mode", ["text", "json"])
def test_doctor_no_agent_error_names_recovery(
    venue: dict[str, InstrumentProfile], mode: str
) -> None:
    venue.clear()
    result = _doctor(mode)
    assert "npm install -g @openai/codex" in _error_text(result.output, mode)
    assert result.exit_code == 1


@pytest.mark.parametrize("mode", ["text", "json"])
@pytest.mark.parametrize("failed_mode", ["plain", "schema"])
def test_doctor_all_live_failures_name_recovery(
    venue: dict[str, InstrumentProfile],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    failed_mode: str,
) -> None:
    report = {
        "ok": False,
        "plain": {"ok": failed_mode != "plain", "classification": "AUTH"},
        "schema": {"ok": False, "classification": "AUTH"} if failed_mode == "schema" else None,
    }
    monkeypatch.setattr("marianne.cli.commands.instruments.live_probe", lambda *a, **k: report)
    result = _doctor(mode, "--live")
    text = _error_text(result.output, mode)
    assert "agent" in text and failed_mode in text and "AUTH" in text
    assert "Correct" in text and "credentials" in text
    assert "mzt instruments check agent --live" in text
    assert result.exit_code == 1


def test_compose_refuses_planned_system_with_working_routes() -> None:
    result = runner.invoke(app, ["compose"])
    assert result.exit_code == 1
    text = " ".join(result.output.split())
    assert "planned and not built" in text
    for route in ROUTES:
        assert route in text


def test_compose_help_explains_planned_system_and_routes() -> None:
    result = runner.invoke(app, ["compose", "--help"], env={"COLUMNS": "240"})
    assert result.exit_code == 0
    text = " ".join(result.output.split())
    assert "planned and not built" in text
    for route in ROUTES:
        assert route in text


def test_top_help_places_compose_in_planned_panel() -> None:
    result = runner.invoke(app, ["--help"], env={"COLUMNS": "240"})
    assert result.exit_code == 0
    lines = result.output.splitlines()
    current = None
    panels = {}
    for line in lines:
        if line.startswith("╭"):
            current = line
        if current:
            panels.setdefault(current, []).append(line)
    getting = next(v for k, v in panels.items() if "Getting Started" in k)
    assert not any("compose" in line for line in getting)
    planned = next(v for k, v in panels.items() if "Planned" in k)
    assert any("compose" in line for line in planned)


@pytest.mark.parametrize("mode", ["text", "json"])
def test_doctor_raw_shell_does_not_make_ready(
    venue: dict[str, InstrumentProfile], mode: str
) -> None:
    venue.clear()
    venue["shell"] = _profile("shell", raw=True)
    assert _doctor(mode).exit_code == 1


@pytest.mark.parametrize("mode", ["text", "json"])
def test_doctor_optional_missing_binary_preserves_ready(
    venue: dict[str, InstrumentProfile], monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    venue["optional"] = _profile("optional")
    monkeypatch.setattr(
        doctor_module,
        "probe_profile",
        lambda p: ProfileProbe("unavailable", "missing")
        if p.name == "optional"
        else ProfileProbe("ready", binary_path="test-agent"),
    )
    assert _doctor(mode).exit_code == 0


@pytest.mark.parametrize("mode", ["text", "json"])
def test_doctor_partial_live_failure_is_warning(
    venue: dict[str, InstrumentProfile], monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    venue["broken"] = _profile("broken")
    monkeypatch.setattr(
        "marianne.cli.commands.instruments.live_probe",
        lambda p, **k: {
            "ok": p.name == "agent",
            "plain": {"ok": p.name == "agent", "classification": "AUTH"},
            "schema": None,
        },
    )
    result = _doctor(mode, "--live")
    assert result.exit_code == 0
    assert "broken" in result.output
    if mode == "json":
        assert json.loads(result.output)["ready"] is True


@pytest.mark.parametrize("mode", ["text", "json"])
@pytest.mark.parametrize("confirm", [False, True])
@pytest.mark.parametrize("ready", [False, True])
def test_doctor_clean_preserves_confirmation_and_readiness(
    venue: dict[str, InstrumentProfile],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: str,
    confirm: bool,
    ready: bool,
) -> None:
    if not ready:
        venue.clear()
    owned = tmp_path / "stale"
    owned.write_text("old")
    finding = {"path": str(owned), "size_bytes": 3, "detail": "stale backup", "cleanable": True}
    scan = Mock(side_effect=[[finding], []])
    monkeypatch.setattr(doctor_module, "_scan_storage_findings", scan)

    def remove(findings):
        assert findings == [finding]
        owned.unlink()
        return [str(owned)]

    cleaner = Mock(side_effect=remove)
    monkeypatch.setattr(doctor_module, "_clean_storage_findings", cleaner)
    result = _doctor(mode, "--clean", input="y\n" if confirm else "n\n")
    assert result.exit_code == (0 if ready else 1), result.output
    assert owned.exists() is not confirm
    assert cleaner.call_count == int(confirm)
    assert scan.call_count == (2 if confirm else 1)
    if mode == "json":
        report = json.loads(result.output[result.output.index("{") :])
        assert report["ready"] is ready
        assert report["cleaned_paths"] == ([str(owned)] if confirm else [])
