"""GH #624: one-line human notices preserve hostile exception text literally."""

from __future__ import annotations

from typing import Any

import pytest

from marianne.daemon import process
from tests import test_baton_loop_survives_624 as rig_mod

rig = rig_mod.rig
running_rig = rig_mod.running_rig
_reap = rig_mod._reap_loop_tasks


@pytest.mark.parametrize("separator", ["\n", "\r\n", "\r"])
async def test_a_multi_line_exception_message_keeps_not_ready_reason_one_line(
    running_rig: tuple[Any, Any, Any],
    separator: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    r, task, _ = running_rig
    await r.crash_loop(
        fault=ValueError(separator.join(["line one", "line two", "  [/watch/path] three"]))
    )
    await rig_mod._until_task_settled(task)
    ready = await r.readiness()
    reason = ready["not_ready_reason"]
    assert isinstance(reason, str) and reason
    assert "\n" not in reason and "\r" not in reason, repr(reason)
    assert "line one line two [/watch/path] three" in reason
    out = rig_mod._render_conductor_status(process, r, ready, capsys)
    assert "[/watch/path]" in out, out
    assert "not_ready" in out
    # The structured/raw source remains intact for traceback diagnostics.
    assert separator in r.adapter.loop_fault
