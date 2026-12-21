"""CUT5: the dead ``--workspace`` option is gone from the commands that ignored it.

``--workspace`` was deprecated twice and never removed. On ``list`` and
``dashboard`` the path never changed what the command read or printed, so the
option is removed there. The commands that still do real work with the path
keep it. A user who still passes it gets one message that says it was removed
and that the command needs no workspace, never a silent acceptance and never a
bare "No such option".
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import click
import pytest
import typer
from typer.testing import CliRunner

from marianne.cli import app

runner = CliRunner()

# command words -> argv up to the option under test
_REMOVED = {
    "list": ["list"],
    "dashboard": ["dashboard"],
}

# The commands that still act on the option. run, logs, diagnose, remediate,
# verdict, compile and mcp use the path for real work. status, errors and
# history do not read the path, but passing the option is today the only switch
# that lets them answer from the registry when no conductor runs; they are
# handled with that read, not here.
_KEPT = {
    "run", "logs", "diagnose", "remediate", "verdict", "compile", "mcp",
    "status", "errors", "history",
}


@pytest.fixture(autouse=True)
def _no_conductor(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No live conductor and no host registry: the CLI is pointed at nothing."""
    from marianne.cli import helpers

    async def _absent(method: str, params: dict, *, socket_path=None):  # noqa: ANN001
        return False, None

    monkeypatch.setattr("marianne.daemon.detect.try_daemon_route", _absent)
    monkeypatch.setattr(helpers, "DAEMON_STATE_DB_PATH", tmp_path / "absent.db")


@pytest.mark.parametrize("flag", ["--workspace", "-w"])
@pytest.mark.parametrize("command", sorted(_REMOVED))
def test_removed_option_is_refused_with_a_message_that_says_what_to_do(
    command: str, flag: str, tmp_path: Path
) -> None:
    result = runner.invoke(
        app, [*_REMOVED[command], flag, str(tmp_path)], env={"COLUMNS": "200"}
    )
    out = click.unstyle(result.output)

    assert result.exit_code == 2, out
    assert "--workspace was removed" in out
    assert f"mzt {command} needs no workspace" in out
    assert "No such option" not in out


@pytest.mark.parametrize("command", sorted(_REMOVED))
def test_help_does_not_offer_the_removed_option(command: str) -> None:
    result = runner.invoke(app, [command, "--help"], env={"COLUMNS": "200"})

    assert result.exit_code == 0
    assert "--workspace" not in click.unstyle(result.output)


def test_list_still_runs_without_the_option() -> None:
    jobs = [{"job_id": "a", "status": "running", "submitted_at": 1.0e9}]
    with patch(
        "marianne.daemon.detect.try_daemon_route",
        new_callable=AsyncMock,
        return_value=(True, jobs),
    ):
        result = runner.invoke(app, ["list", "--json"])

    assert result.exit_code == 0, result.output
    assert '"job_id": "a"' in result.output


def test_only_commands_that_use_the_path_still_accept_it() -> None:
    """The set of commands carrying ``--workspace`` is exactly the live set."""
    root = typer.main.get_command(app)
    assert isinstance(root, click.Group)

    carrying: set[str] = set()
    for name, command in root.commands.items():
        # A removed option stays registered only to refuse; it hands the
        # command no value (expose_value=False). A live one does.
        if any(
            "--workspace" in getattr(p, "opts", []) and p.expose_value
            for p in command.params
        ):
            carrying.add(name)

    assert carrying == _KEPT
