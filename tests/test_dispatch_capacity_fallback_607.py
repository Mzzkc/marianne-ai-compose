"""Capacity admission must preserve route/config identity and physical slot accounting."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from marianne.core.checkpoint import CheckpointState, JobStatus, SheetState, SheetStatus
from marianne.core.config.job import JobConfig
from marianne.core.sheet import build_sheets
from marianne.daemon.baton.adapter import _attempt_entry_config, sheets_to_execution_states
from marianne.daemon.baton.core import BatonCore
from marianne.daemon.baton.dispatch import DispatchConfig, DispatchResult, dispatch_ready
from marianne.daemon.baton.state import BatonSheetStatus, SheetExecutionState

PRIMARY = {"model": "model-a", "effort": "low", "tools": ["read"]}
FIRST = {"model": "model-b", "effort": "high", "tools": ["read", "write"]}
LAST = {"model": "model-c", "effort": "medium", "tools": ["search"]}


def _sheet(num: int = 1) -> SheetExecutionState:
    return SheetExecutionState(
        sheet_num=num, instrument_name="primary", model="model-a",
        primary_config=PRIMARY.copy(), fallback_chain=["first", "last"],
        fallback_configs=[FIRST.copy(), LAST.copy()],
    )


def _setup(*sheets: SheetExecutionState) -> tuple[BatonCore, DispatchConfig]:
    baton = BatonCore()
    for name in ("primary", "first", "last"):
        baton.register_instrument(name, max_concurrent=1)
    baton.register_job("ready", {s.sheet_num: s for s in sheets}, {})
    config = DispatchConfig(
        max_concurrent_sheets=20,
        model_concurrency={"primary:model-a": 1, "first:model-b": 2, "last:model-c": 2},
        active_executions={("occupied", 1): ("primary", "model-a")},
    )
    return baton, config


async def _dispatch(
    baton: BatonCore, config: DispatchConfig,
) -> tuple[DispatchResult, list[tuple[str, int, str | None, dict[str, Any]]]]:
    calls: list[tuple[str, int, str | None, dict[str, Any]]] = []

    async def accept(job_id: str, num: int, state: SheetExecutionState) -> bool:
        calls.append((job_id, num, state.instrument_name, _attempt_entry_config(PRIMARY, state)))
        return True

    return await dispatch_ready(baton, config, accept), calls


async def test_full_primary_uses_first_free_fallback_with_capacity_history() -> None:
    sheet = _sheet()
    baton, config = _setup(sheet)
    # First is busier than last, but authored order must win over least load.
    assert config.active_executions is not None
    config.active_executions[("occupied", 2)] = ("first", "model-b")
    result, calls = await _dispatch(baton, config)
    assert result.dispatched_count == 1
    assert calls == [("ready", 1, "first", FIRST)]
    assert sheet.instrument_fallback_history[-1]["reason"] == "capacity"
    assert sheet.instrument_fallback_history[-1]["from"] == "primary"
    assert sheet.instrument_fallback_history[-1]["to"] == "first"


async def test_all_fallbacks_full_waits_without_reordering() -> None:
    sheet = _sheet()
    baton, config = _setup(sheet)
    config.model_concurrency.update({"first:model-b": 1, "last:model-c": 1})
    assert config.active_executions is not None
    config.active_executions.update({
        ("occupied", 2): ("first", "model-b"), ("occupied", 3): ("last", "model-c"),
    })
    result, calls = await _dispatch(baton, config)
    assert result.dispatched_count == 0 and not calls
    assert sheet.instrument_name == "primary"
    assert sheet.fallback_chain == ["first", "last"]
    assert sheet.fallback_configs == [FIRST, LAST]
    assert sheet.primary_config == PRIMARY
    assert not sheet.instrument_fallback_history
    assert sheet.dispatch_blocked_details == {
        "instrument": "primary", "model_key": "primary:model-a",
        "model_count": 1, "model_limit": 1,
    }


async def test_explicit_empty_per_sheet_chain_never_moves(tmp_path: Path) -> None:
    job = JobConfig.model_validate({
        "name": "isolated", "workspace": str(tmp_path), "instrument": "primary",
        "instruments": {"primary": {"profile": "primary", "config": PRIMARY}},
        "instrument_fallbacks": ["first"],
        "sheet": {"size": 1, "total_items": 2,
                  "per_sheet_fallbacks": {2: []}},
        "prompt": {"template": "work {{ sheet_num }}"},
    })
    states = sheets_to_execution_states(build_sheets(job))
    assert states[1].fallback_chain == ["first"]
    sheet = states[2]
    assert sheet.fallback_chain == []
    baton, config = _setup(sheet)
    for _ in range(2):
        result, calls = await _dispatch(baton, config)
        assert result.dispatched_count == 0 and not calls
    assert sheet.instrument_name == "primary"
    assert not sheet.instrument_fallback_history


async def test_attempt_history_preserves_route_when_primary_full() -> None:
    sheet = _sheet()
    sheet.attempt_history.append({"attempt": 1})
    baton, config = _setup(sheet)
    result, calls = await _dispatch(baton, config)
    assert result.dispatched_count == 0 and not calls
    assert sheet.instrument_name == "primary"
    assert sheet.primary_config == PRIMARY
    assert not sheet.instrument_fallback_history


async def test_nonprimary_index_preserves_route() -> None:
    sheet = _sheet()
    assert sheet.advance_fallback("execution_failure") == "first"
    baton, config = _setup(sheet)
    config.model_concurrency["first:model-b"] = 0
    before = sheet.model_dump()
    result, calls = await _dispatch(baton, config)
    assert result.dispatched_count == 0 and not calls
    assert sheet.instrument_name == "first"
    assert sheet.current_instrument_index == 1
    assert sheet.instrument_fallback_history == before["instrument_fallback_history"]


async def test_capacity_choice_and_later_advance_keep_entry_configs() -> None:
    sheet = _sheet()
    baton, config = _setup(sheet)
    config.rate_limited_instruments.add("first")
    result, calls = await _dispatch(baton, config)
    assert result.dispatched_count == 1
    assert calls == [("ready", 1, "last", LAST)]
    assert sheet.model == sheet.instrument_model == "model-c"
    assert sheet.current_instrument_index == 0
    assert sheet.fallback_chain == ["primary", "first"]
    assert sheet.fallback_configs == [PRIMARY, FIRST]
    assert sheet.advance_fallback("execution_failure") == "primary"
    assert _attempt_entry_config({}, sheet) == PRIMARY
    assert sheet.model == sheet.instrument_model == "model-a"
    assert sheet.advance_fallback("execution_failure") == "first"
    assert _attempt_entry_config({}, sheet) == FIRST
    assert sheet.model == sheet.instrument_model == "model-b"
    assert sheet.advance_fallback("execution_failure") is None


async def test_two_ready_sheets_share_one_free_fallback_slot() -> None:
    sheets = [_sheet(1), _sheet(2)]
    baton, config = _setup(*sheets)
    config.model_concurrency.update({"first:model-b": 1, "last:model-c": 0})
    result, calls = await _dispatch(baton, config)
    assert result.dispatched_count == 1
    assert calls == [("ready", 1, "first", FIRST)]
    assert sheets[1].instrument_name == "primary"
    assert sheets[1].dispatch_blocked_reason == "model_concurrency"
    assert sheets[0].status == BatonSheetStatus.DISPATCHED
    assert sheets[1].status == BatonSheetStatus.PENDING


@pytest.mark.parametrize("unavailable", ["rate_limited", "circuit_open", "unregistered"])
async def test_unavailable_fallback_is_skipped_for_next_eligible(unavailable: str) -> None:
    sheet = _sheet()
    baton, config = _setup(sheet)
    if unavailable == "rate_limited":
        config.rate_limited_instruments.add("first")
    elif unavailable == "circuit_open":
        config.open_circuit_breakers.add("first")
    else:
        del baton._instruments["first"]
    result, calls = await _dispatch(baton, config)
    assert result.dispatched_count == 1
    assert calls == [("ready", 1, "last", LAST)]
    assert sheet.instrument_fallback_history[-1]["reason"] == "capacity"
    assert sheet.fallback_chain == ["primary", "first"]


async def test_zero_cap_is_unavailable() -> None:
    sheet = _sheet()
    baton, config = _setup(sheet)
    config.model_concurrency["first:model-b"] = 0
    result, calls = await _dispatch(baton, config)
    assert result.dispatched_count == 1
    assert calls == [("ready", 1, "last", LAST)]


async def test_same_instrument_different_model_uses_selected_model_capacity() -> None:
    sheet = _sheet()
    sheet.fallback_chain = ["primary"]
    sheet.fallback_configs = [FIRST.copy()]
    baton, config = _setup(sheet)
    config.model_concurrency["primary:model-b"] = 1
    result, calls = await _dispatch(baton, config)
    assert result.dispatched_count == 1
    assert calls == [("ready", 1, "primary", FIRST)]
    assert sheet.model == sheet.instrument_model == "model-b"


async def test_missing_model_cap_uses_instrument_limit() -> None:
    sheet = _sheet()
    baton, config = _setup(sheet)
    del config.model_concurrency["first:model-b"]
    config.instrument_concurrency["first"] = 1
    assert config.active_executions is not None
    config.active_executions[("occupied", 2)] = ("first", "model-b")
    result, calls = await _dispatch(baton, config)
    assert result.dispatched_count == 1
    assert calls == [("ready", 1, "last", LAST)]


async def test_successful_capacity_dispatch_clears_previous_wait() -> None:
    sheet = _sheet()
    sheet.mark_dispatch_blocked("model_concurrency", {"model_key": "primary:model-a"})
    baton, config = _setup(sheet)
    result, _ = await _dispatch(baton, config)
    assert result.dispatched_count == 1
    assert sheet.dispatch_blocked_reason is None
    assert sheet.dispatch_blocked_details == {}


@pytest.mark.parametrize("view", ["detail", "compact", "waits"])
def test_status_human_shows_model_capacity_wait(
    monkeypatch: pytest.MonkeyPatch, view: str,
) -> None:
    """All human sheet views expose the model and its occupied capacity."""
    import importlib
    from io import StringIO

    from rich.console import Console

    status_module = importlib.import_module("marianne.cli.commands.status")
    output = StringIO()
    monkeypatch.setattr(status_module, "console", Console(file=output, width=160))
    state = CheckpointState(
        job_id="capacity-wait", job_name="Capacity Wait", total_sheets=1,
        status=JobStatus.RUNNING,
        sheets={1: SheetState(
            sheet_num=1, status=SheetStatus.PENDING, instrument_name="primary",
            dispatch_blocked_reason="model_concurrency",
            dispatch_blocked_details={
                "model_key": "primary:model-a", "model_count": 1, "model_limit": 1,
            },
        )},
    )
    render = {
        "detail": status_module._output_status_rich,
        "compact": status_module._render_sheet_summary,
        "waits": status_module._render_dispatch_waits,
    }[view]
    render(state)
    assert "primary:model-a" in output.getvalue()
    assert "(1/1)" in output.getvalue()
