"""The builtin claude-code profile must accept the folder-trust dialog Claude Code draws today.

Claude Code 2.1.353 reworded the dialog: the sentence the profile's startup gate waited for
("Is this a project you created or one you trust") is gone, so in a directory the client had not
been told to trust no gate fired, the session never became ready, and every interactive start
ended ``startup_failed``. The panes below were captured from Claude Code 2.1.354 on 2026-12-22;
only the directory line is changed.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from marianne.core.config.instruments import InteractiveGate
from tests.test_interactive_mode import FakeTmux, make_interactive_config, run_driver

PROFILE = Path(__file__).resolve().parents[1] / "src/marianne/instruments/builtins/claude-code.yaml"

RULE = "─" * 60

TRUST_PANE = f"""\
{RULE}
 Trust this folder?

 /work/runs/run-1

 Files here can run code without asking. Learn more: https://code.claude.com/docs/en/permissions

 ❯ No, exit
   Yes, I trust this folder

 enter to confirm · esc to cancel
"""

# The same dialog with the accepting option already under the cursor. No client has been seen
# to draw it; Down then Enter here would choose "No, exit".
TRUST_PANE_YES_SELECTED = TRUST_PANE.replace(
    " ❯ No, exit\n   Yes, I trust this folder", " ❯ Yes, I trust this folder\n   No, exit"
)

EARLIER_TRUST_PANE = """\
 Quick safety check: Is this a project you created or one you trust?

 ❯ No, exit
   Yes, I trust this folder
"""

READY_PANE = f"""\
 ▐▛███▛█   Claude Code v2.1.354
▝▜██████▀  Sonnet 5.5 with high effort · Claude Max
 ▝▝   ▝▝   /work/runs/run-1

{RULE}
❯ Try "create a util logging.py that…"
{RULE}
  -- INSERT -- ⏵⏵ auto mode on (shift+tab to cycle) · ← for agents      0 tokens
"""

BARE_READY_PANE = f"{RULE}\n❯ \n{RULE}\n  0 tokens\n"


def _interactive() -> dict[str, Any]:
    data = yaml.safe_load(PROFILE.read_text(encoding="utf-8"))
    interactive: dict[str, Any] = data["cli"]["interactive"]
    return interactive


def _gates_on(pane: str) -> list[dict[str, Any]]:
    return [g for g in _interactive()["startup_gates"] if re.search(g["pattern"], pane)]


def test_a_gate_accepts_the_current_trust_dialog() -> None:
    gates = _gates_on(TRUST_PANE)
    assert len(gates) == 1, gates
    # "No, exit" is under the cursor: accepting takes Down, then Enter.
    assert gates[0]["keys"] == ["Down", "Enter"]


def test_the_earlier_wording_is_still_accepted() -> None:
    gates = _gates_on(EARLIER_TRUST_PANE)
    assert gates, "the gate for clients before 2.1.353 was removed"
    assert all(g["keys"] == ["Down", "Enter"] for g in gates)


def test_the_current_trust_dialog_is_not_a_ready_prompt() -> None:
    assert not re.search(_interactive()["ready_pattern"], TRUST_PANE)


def test_no_gate_holds_a_ready_prompt_back() -> None:
    # A gate that matches the idle prompt keeps the session from ever being ready.
    assert _gates_on(READY_PANE) == []
    assert _gates_on(BARE_READY_PANE) == []


def test_the_gate_does_not_press_down_when_yes_is_under_the_cursor() -> None:
    assert _gates_on(TRUST_PANE_YES_SELECTED) == []


async def test_a_session_started_in_an_untrusted_directory_reaches_its_prompt(
    tmp_path: Path,
) -> None:
    interactive = _interactive()
    marker = tmp_path / "m.complete"

    def done() -> str:
        marker.touch()
        return BARE_READY_PANE

    config = make_interactive_config(
        ready_pattern=interactive["ready_pattern"],
        startup_gates=[InteractiveGate(**g) for g in interactive["startup_gates"]],
    )
    fake = FakeTmux([TRUST_PANE, TRUST_PANE, BARE_READY_PANE, done])
    result = await run_driver(fake, tmp_path, config=config, marker=marker)

    assert result.outcome == "completed"
    assert fake.sent_keys.count(["Down", "Enter"]) == 1
