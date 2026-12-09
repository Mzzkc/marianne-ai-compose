"""Capacity admission must preserve route/config identity and physical slot accounting."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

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
        sheet_num=num,
        instrument_name="primary",
        model="model-a",
        primary_config=PRIMARY.copy(),
        fallback_chain=["first", "last"],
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
    baton: BatonCore,
    config: DispatchConfig,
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
    config.active_executions.update(
        {
            ("occupied", 2): ("first", "model-b"),
            ("occupied", 3): ("last", "model-c"),
        }
    )
    result, calls = await _dispatch(baton, config)
    assert result.dispatched_count == 0 and not calls
    assert sheet.instrument_name == "primary"
    assert sheet.fallback_chain == ["first", "last"]
    assert sheet.fallback_configs == [FIRST, LAST]
    assert sheet.primary_config == PRIMARY
    assert not sheet.instrument_fallback_history
    assert sheet.dispatch_blocked_details == {
        "instrument": "primary",
        "model_key": "primary:model-a",
        "model_count": 1,
        "model_limit": 1,
    }


async def test_explicit_empty_per_sheet_chain_never_moves(tmp_path: Path) -> None:
    job = JobConfig.model_validate(
        {
            "name": "isolated",
            "workspace": str(tmp_path),
            "instrument": "primary",
            "instruments": {"primary": {"profile": "primary", "config": PRIMARY}},
            "instrument_fallbacks": ["first"],
            "sheet": {"size": 1, "total_items": 2, "per_sheet_fallbacks": {2: []}},
            "prompt": {"template": "work {{ sheet_num }}"},
        }
    )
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
    monkeypatch: pytest.MonkeyPatch,
    view: str,
) -> None:
    """All human sheet views expose the model and its occupied capacity."""
    import importlib
    from io import StringIO

    from rich.console import Console

    status_module = importlib.import_module("marianne.cli.commands.status")
    output = StringIO()
    monkeypatch.setattr(status_module, "console", Console(file=output, width=160))
    state = CheckpointState(
        job_id="capacity-wait",
        job_name="Capacity Wait",
        total_sheets=1,
        status=JobStatus.RUNNING,
        sheets={
            1: SheetState(
                sheet_num=1,
                status=SheetStatus.PENDING,
                instrument_name="primary",
                dispatch_blocked_reason="model_concurrency",
                dispatch_blocked_details={
                    "model_key": "primary:model-a",
                    "model_count": 1,
                    "model_limit": 1,
                },
            )
        },
    )
    render = {
        "detail": status_module._output_status_rich,
        "compact": status_module._render_sheet_summary,
        "waits": status_module._render_dispatch_waits,
    }[view]
    render(state)
    assert "primary:model-a" in output.getvalue()
    assert "(1/1)" in output.getvalue()


# ─── Second candidate: one authored chain, restored whole on every rewind ───────

CONTRACT_SATURATED = {("other-job", 1): ("primary", "model-a")}


def _contract_states(tmp_path: Path, **sheet_fields: Any) -> dict[int, SheetExecutionState]:
    """Real score-to-state conversion, so the authored chain is captured the production way."""
    job = JobConfig.model_validate(
        {
            "name": "contract-607",
            "workspace": str(tmp_path),
            "instrument": "primary",
            "instruments": {
                "primary": {"profile": "primary", "config": PRIMARY},
                "first": {"profile": "first", "config": FIRST},
                "last": {"profile": "last", "config": LAST},
            },
            "instrument_fallbacks": ["first", "last"],
            "sheet": {"size": 1, "total_items": 1, **sheet_fields},
            "prompt": {"template": "work {{ sheet_num }}"},
        }
    )
    states = sheets_to_execution_states(build_sheets(job))
    sheet = states[1]
    assert sheet.fallback_chain == ["first", "last"]
    assert sheet.fallback_configs == [FIRST, LAST]
    assert sheet.primary_config == PRIMARY
    return states


def _contract_baton(
    states: dict[int, SheetExecutionState],
) -> tuple[BatonCore, DispatchConfig]:
    baton = BatonCore()
    for name in ("primary", "first", "last"):
        baton.register_instrument(name, max_concurrent=1)
    baton.register_job("job", states, {})
    config = DispatchConfig(
        max_concurrent_sheets=20,
        model_concurrency={"primary:model-a": 1, "first:model-b": 2, "last:model-c": 2},
        active_executions=dict(CONTRACT_SATURATED),
    )
    return baton, config


def _read_like_adapter(state: SheetExecutionState) -> dict[str, Any]:
    """What the adapter builds one attempt from: route, model, entry config."""
    entry = _attempt_entry_config({}, state)
    return {
        "instrument": state.instrument_name or "",
        "model": state.model,
        "index": state.current_instrument_index,
        "effort": entry.get("effort"),
        "tools": list(entry.get("tools") or []),
        "entry": dict(entry),
    }


async def _pass(
    baton: BatonCore,
    config: DispatchConfig,
    outcome: bool = True,
) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    async def callback(job_id: str, num: int, state: SheetExecutionState) -> bool:
        seen.append(_read_like_adapter(state))
        return outcome

    await dispatch_ready(baton, config, callback)
    return seen


def _ran_once(sheet: SheetExecutionState, instrument: str, model: str | None) -> None:
    """What record_attempt leaves in attempt_history after a run."""
    sheet.attempt_history.append(
        {"attempt": 1, "instrument": instrument, "model": model, "epoch": sheet.dispatch_epoch}
    )


async def test_flow_reset_after_capacity_move_reads_the_running_entrys_config(
    tmp_path: Path,
) -> None:
    """A reopened loop member must run the config of the entry it runs on."""
    states = _contract_states(tmp_path)
    sheet = states[1]
    baton, config = _contract_baton(states)
    first_pass = await _pass(baton, config)
    assert first_pass[0]["instrument"] == "first"
    _ran_once(sheet, "first", "model-b")

    sheet.reset_for_flow("loop iteration", {"pass_no": 2})
    assert sheet.instrument_name == "primary" and sheet.current_instrument_index == 0
    assert sheet.fallback_chain == ["first", "last"], "authored order returns whole"
    assert sheet.fallback_configs == [FIRST, LAST]

    assert config.active_executions is not None
    config.active_executions.clear()
    second_pass = await _pass(baton, config)
    assert len(second_pass) == 1, second_pass
    assert second_pass[0]["instrument"] == "primary"
    assert second_pass[0]["entry"] == PRIMARY, second_pass


async def test_stated_reset_after_capacity_move_reads_the_running_entrys_config(
    tmp_path: Path,
) -> None:
    """GH #542 parks an exhausted sheet on the chain entry that frees first."""
    states = _contract_states(tmp_path)
    sheet = states[1]
    baton, config = _contract_baton(states)
    await _pass(baton, config)
    assert sheet.advance_fallback("execution_failure") == "primary"
    assert sheet.advance_fallback("execution_failure") == "last"
    assert not sheet.has_fallback_available

    inst = baton._instruments["primary"]
    inst.rate_limited = True
    inst.rate_limit_expires_at = time.monotonic() + 60
    assert baton._wait_for_earliest_rate_limit("job", sheet) is True
    parked = _read_like_adapter(sheet)
    assert parked["instrument"] == "primary" and parked["index"] == 0
    assert parked["entry"] == PRIMARY, parked


@pytest.mark.parametrize("modifier", ["capacity", "balance"])
async def test_real_adapter_effort_and_tools_after_flow_reset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    modifier: str,
) -> None:
    """A move, a flow reset, then the adapter's own attempt-context function.

    The reopened attempt carries the AUTHORED primary's model, effort and tools,
    for the default capacity move and for the opt-in ``balance`` rotation alike.
    """
    from marianne.execution.instruments.cli_backend import PluginCliBackend
    from tests.test_sheet_effort_535 import _dispatch as attempt_context
    from tests.test_sheet_effort_535 import _dispatch_setup
    from tests.test_sheet_tools_534 import _tprofile

    real_primary = {"model": "model-a", "effort": "low", "tools": ["Read"]}
    real_first = {"model": "model-b", "effort": "high", "tools": ["Read", "Write"]}
    adapter, sheet_entity, state = _dispatch_setup(tmp_path, dict(real_primary))
    state.fallback_chain = ["first"]
    state.fallback_configs = [dict(real_first)]
    state.remember_primary_identity()
    state.balance_chain = modifier == "balance"
    for name in ("claude-code", "first"):
        adapter.baton.register_instrument(name, max_concurrent=1)
    config = DispatchConfig(
        max_concurrent_sheets=20,
        model_concurrency={"claude-code:model-a": 1, "first:model-b": 2},
        active_executions={("other-job", 1): ("claude-code", "model-a")},
    )
    seen = await _pass(adapter.baton, config)
    assert [s["instrument"] for s in seen] == ["first"], seen
    assert state.instrument_fallback_history[-1]["reason"] == modifier
    _ran_once(state, "first", "model-b")

    backend = PluginCliBackend(_tprofile())
    promoted = await attempt_context(adapter, sheet_entity, state, backend, monkeypatch)
    assert (promoted.effort, promoted.tools) == ("high", ("Read", "Write"))

    state.reset_for_flow("loop iteration", {"pass_no": 2})
    reopened = await attempt_context(adapter, sheet_entity, state, backend, monkeypatch)
    assert state.instrument_name == "claude-code"
    assert state.model == "model-a"
    assert (reopened.effort, reopened.tools) == ("low", ("Read",)), reopened


async def test_reopened_member_borrows_again_in_a_new_epoch(tmp_path: Path) -> None:
    """A reopened loop member is fresh again: while the primary is occupied it borrows."""
    states = _contract_states(tmp_path)
    sheet = states[1]
    baton, config = _contract_baton(states)
    assert (await _pass(baton, config))[0]["instrument"] == "first"
    _ran_once(sheet, "first", "model-b")
    sheet.reset_for_flow("loop iteration", {"pass_no": 2})
    second = await _pass(baton, config)  # primary still occupied
    assert [s["instrument"] for s in second] == ["first"], second
    assert second[0]["entry"] == FIRST
    assert [h["reason"] for h in sheet.instrument_fallback_history][-1] == "capacity"


async def test_a_sheet_that_ran_in_this_epoch_keeps_its_route(tmp_path: Path) -> None:
    states = _contract_states(tmp_path)
    sheet = states[1]
    baton, config = _contract_baton(states)
    await _pass(baton, config, outcome=False)  # promoted, not dispatched
    _ran_once(sheet, "first", "model-b")
    config.model_concurrency["first:model-b"] = 0  # the promoted route is now full
    assert await _pass(baton, config) == []
    assert sheet.instrument_name == "first", "ran in this epoch: no second move"


async def test_second_move_keeps_authored_order_of_the_rest(tmp_path: Path) -> None:
    states = _contract_states(tmp_path)
    sheet = states[1]
    baton, config = _contract_baton(states)
    await _pass(baton, config, outcome=False)  # promoted to first, not dispatched
    assert config.active_executions is not None
    config.active_executions[("other-job", 2)] = ("first", "model-b")
    config.model_concurrency["first:model-b"] = 1  # now saturated
    seen = await _pass(baton, config)
    assert [s["instrument"] for s in seen] == ["last"]
    assert sheet.fallback_chain == ["primary", "first"], "authored order, not [first, primary]"


async def test_authored_chain_survives_a_checkpoint_round_trip(tmp_path: Path) -> None:
    states = _contract_states(tmp_path)
    sheet = states[1]
    baton, config = _contract_baton(states)
    await _pass(baton, config)
    assert sheet.instrument_name == "first"
    checkpoint = CheckpointState(job_id="job", job_name="job", total_sheets=1, sheets=states)
    restored = CheckpointState.model_validate_json(checkpoint.model_dump_json()).sheets[1]
    restored.reset_for_flow("loop iteration", {})
    assert restored.instrument_name == "primary" and restored.model == "model-a"
    assert restored.fallback_chain == ["first", "last"]
    assert _attempt_entry_config({}, restored) == PRIMARY


async def test_legacy_checkpoint_without_authored_chain_still_realigns_config() -> None:
    """A checkpoint written before the field existed: identity restores, config lifted."""
    sheet = _sheet()
    sheet.remember_primary_identity()
    sheet.authored_chain = None  # what an old checkpoint loads as
    baton, config = _setup(sheet)
    await _dispatch(baton, config)
    assert sheet.instrument_name == "first"
    sheet.authored_chain = None
    sheet.reset_for_flow("loop iteration", {})
    assert sheet.instrument_name == "primary"
    assert _attempt_entry_config({}, sheet) == PRIMARY


async def test_balance_reset_realigns_the_authored_entry(tmp_path: Path) -> None:
    states = _contract_states(tmp_path)
    sheet = states[1]
    sheet.balance_chain = True
    baton, config = _contract_baton(states)
    seen = await _pass(baton, config)
    assert [s["instrument"] for s in seen] == ["first"]
    assert sheet.instrument_fallback_history[-1]["reason"] == "balance"
    _ran_once(sheet, "first", "model-b")
    sheet.reset_for_flow("loop iteration", {})
    reopened = _read_like_adapter(sheet)
    assert reopened["instrument"] == "primary" and reopened["entry"] == PRIMARY


async def test_control_reset_without_a_move_reads_the_authored_config(tmp_path: Path) -> None:
    states = _contract_states(tmp_path)
    sheet = states[1]
    baton, config = _contract_baton(states)
    assert config.active_executions is not None
    config.active_executions.clear()
    seen = await _pass(baton, config)
    assert [s["instrument"] for s in seen] == ["primary"] and seen[0]["entry"] == PRIMARY
    _ran_once(sheet, "primary", "model-a")
    sheet.reset_for_flow("loop iteration", {})
    assert _read_like_adapter(sheet)["entry"] == PRIMARY


# ─── F2 (cap precedence) and F3 (bounded history) ──────────────────────────────


async def test_fallback_model_cap_outweighs_instrument_cap() -> None:
    sheet = _sheet()
    baton, config = _setup(sheet)
    config.model_concurrency["first:model-b"] = 2
    config.instrument_concurrency["first"] = 1
    assert config.active_executions is not None
    config.active_executions[("occupied", 2)] = ("first", "model-b")
    result, calls = await _dispatch(baton, config)
    assert result.dispatched_count == 1
    assert calls == [("ready", 1, "first", FIRST)]


async def test_fallback_instrument_cap_does_not_outweigh_a_tighter_model_cap() -> None:
    sheet = _sheet()
    baton, config = _setup(sheet)
    config.model_concurrency["first:model-b"] = 1
    config.instrument_concurrency["first"] = 2
    assert config.active_executions is not None
    config.active_executions[("occupied", 2)] = ("first", "model-b")
    result, calls = await _dispatch(baton, config)
    assert result.dispatched_count == 1
    assert calls == [("ready", 1, "last", LAST)]


async def test_reorder_appends_history_through_the_bounded_helper() -> None:
    from marianne.core.checkpoint import MAX_INSTRUMENT_FALLBACK_HISTORY

    sheet = _sheet()
    baton, config = _setup(sheet)
    for index in range(MAX_INSTRUMENT_FALLBACK_HISTORY + 5):
        # A fresh epoch each time: the sheet is on its authored primary, which is full.
        sheet.reset_for_flow("loop iteration", {"n": index})
        sheet.instrument_fallback_history = list(sheet.instrument_fallback_history)
        await _dispatch(baton, config)
        assert len(sheet.instrument_fallback_history) <= MAX_INSTRUMENT_FALLBACK_HISTORY
    import marianne.daemon.baton.dispatch as dispatch_module

    assert "instrument_fallback_history.append" not in Path(dispatch_module.__file__).read_text()


# ─── (c) a fallback is eligible only when its profile is loaded ─────────────────


def _registry_with(*names: str) -> Any:
    from marianne.core.config.instruments import (
        CliCommand,
        CliErrorConfig,
        CliOutputConfig,
        CliProfile,
        InstrumentProfile,
        ModelCapacity,
    )
    from marianne.instruments.registry import InstrumentRegistry

    registry = InstrumentRegistry()
    for name in names:
        registry.register(
            InstrumentProfile(
                name=name,
                display_name=name,
                kind="cli",
                models=[
                    ModelCapacity(
                        name="m",
                        context_window=1000,
                        cost_per_1k_input=0.0,
                        cost_per_1k_output=0.0,
                    )
                ],
                default_model="m",
                cli=CliProfile(
                    command=CliCommand(executable="echo", prompt_flag="-n"),
                    output=CliOutputConfig(format="text"),
                    errors=CliErrorConfig(success_exit_codes=[0]),
                ),
            )
        )
    return registry


async def test_registry_authority_skips_a_registered_but_unloaded_fallback() -> None:
    from marianne.daemon.baton.backend_pool import BackendPool

    sheet = _sheet()
    baton, config = _setup(sheet)  # "first" is registered with the baton
    baton.set_profile_authority(BackendPool(_registry_with("primary", "last")))
    result, calls = await _dispatch(baton, _with_models(baton, config))
    assert result.dispatched_count == 1
    assert calls == [("ready", 1, "last", LAST)], "an unloaded 'first' is never chosen"


def _with_models(baton: BatonCore, config: DispatchConfig) -> DispatchConfig:
    built = baton.build_dispatch_config(
        max_concurrent_sheets=config.max_concurrent_sheets,
        active_executions=config.active_executions,
    )
    built.model_concurrency = dict(config.model_concurrency)
    return built


async def test_registry_authority_control_loaded_fallback_is_chosen() -> None:
    from marianne.daemon.baton.backend_pool import BackendPool

    sheet = _sheet()
    baton, config = _setup(sheet)
    baton.set_profile_authority(BackendPool(_registry_with("primary", "first", "last")))
    result, calls = await _dispatch(baton, _with_models(baton, config))
    assert calls == [("ready", 1, "first", FIRST)]
    assert result.dispatched_count == 1


async def test_bare_core_without_registry_authority_keeps_registration_as_voucher() -> None:
    sheet = _sheet()
    baton, config = _setup(sheet)
    assert getattr(baton, "_profile_authority", None) is None
    result, calls = await _dispatch(baton, config)
    assert calls == [("ready", 1, "first", FIRST)] and result.dispatched_count == 1


# ─── (e) borrowing is bounded by other jobs' primary demand ─────────────────────


def _fair_baton(early_sheets: int = 10) -> BatonCore:
    baton = BatonCore()
    for name in ("p", "q", "r"):
        baton.register_instrument(name, max_concurrent=1)

    def chain_sheet(num: int, chain: tuple[tuple[str, str], ...]) -> SheetExecutionState:
        entries = [(p, {"model": m}) for p, m in chain]
        s = SheetExecutionState(
            sheet_num=num,
            instrument_name=entries[0][0],
            model=entries[0][1]["model"],
            primary_config=entries[0][1],
            fallback_chain=[p for p, _ in entries[1:]],
            fallback_configs=[c for _, c in entries[1:]],
        )
        s.remember_primary_identity()
        return s

    baton.register_job(
        "early",
        {
            i: chain_sheet(i, (("p", "a"), ("q", "b"), ("r", "c")))
            for i in range(1, early_sheets + 1)
        },
        {},
    )
    baton.register_job("late-q", {1: chain_sheet(1, (("q", "b"),))}, {})
    baton.register_job("late-r", {1: chain_sheet(1, (("r", "c"),))}, {})
    return baton


def _fair_config(**kw: Any) -> DispatchConfig:
    fields: dict[str, Any] = {
        "max_concurrent_sheets": 100,
        "model_concurrency": {"p:a": 1, "q:b": 1, "r:c": 1},
        "active_executions": {("occupier", 1): ("p", "a")},
    }
    fields.update(kw)
    return DispatchConfig(**fields)


async def test_borrowing_yields_to_a_ready_sheet_whose_primary_the_route_is() -> None:
    baton = _fair_baton()
    config = _fair_config()
    result = await dispatch_ready(baton, config, _accept_all)
    assert {"late-q", "late-r"} <= {job for job, _ in result.dispatched_sheets}, (
        result.dispatched_sheets
    )
    assert not [j for j, _ in result.dispatched_sheets if j == "early"], "early borrows nothing"


async def test_borrowing_resumes_when_no_other_sheet_wants_the_route() -> None:
    baton = _fair_baton()
    for job in ("late-q", "late-r"):
        baton._jobs[job].sheets[1].status = BatonSheetStatus.COMPLETED
    result = await dispatch_ready(baton, _fair_config(), _accept_all)
    assert [j for j, _ in result.dispatched_sheets].count("early") == 2


async def test_within_job_early_fan_out_does_not_starve_its_own_later_sheet() -> None:
    baton = BatonCore()
    for name in ("p", "q"):
        baton.register_instrument(name, max_concurrent=1)

    def make(num: int, chain: tuple[tuple[str, str], ...]) -> SheetExecutionState:
        entries = [(p, {"model": m}) for p, m in chain]
        s = SheetExecutionState(
            sheet_num=num,
            instrument_name=entries[0][0],
            model=entries[0][1]["model"],
            primary_config=entries[0][1],
            fallback_chain=[p for p, _ in entries[1:]],
            fallback_configs=[c for _, c in entries[1:]],
        )
        s.remember_primary_identity()
        return s

    baton.register_job("j", {1: make(1, (("p", "a"), ("q", "b"))), 2: make(2, (("q", "b"),))}, {})
    config = _fair_config(model_concurrency={"p:a": 1, "q:b": 1})
    result = await dispatch_ready(baton, config, _accept_all)
    assert result.dispatched_sheets == [("j", 2)]


async def test_look_ahead_changes_nothing_at_the_global_ceiling() -> None:
    baton = _fair_baton()
    config = _fair_config(max_concurrent_sheets=1)
    result = await dispatch_ready(baton, config, _accept_all)
    assert result.dispatched_count == 0
    assert result.skipped_reasons == {"global_concurrency": 1}


async def _accept_all(job_id: str, num: int, state: SheetExecutionState) -> bool:
    return True


# ── Property: the authored chain is one persisted fact (AuthoredEntry) ─────────
#
# The quality gate asks for a @given test per Pydantic model. For AuthoredEntry
# the property worth generating is the one the F1 fix rests on: whatever an
# entry's config holds, it survives the checkpoint's JSON round trip, and every
# production rewind returns the sheet to exactly the authored chain.


def _json_value() -> st.SearchStrategy[Any]:
    return st.recursive(
        st.none()
        | st.booleans()
        | st.integers(min_value=-(10**9), max_value=10**9)
        | st.text(max_size=12),
        lambda children: st.lists(children, max_size=3)
        | st.dictionaries(st.text(max_size=6), children, max_size=3),
        max_leaves=6,
    )


def _entry_config() -> st.SearchStrategy[dict[str, Any]]:
    return st.dictionaries(
        st.sampled_from(["model", "effort", "tools", "temperature", "notes", "k"]),
        _json_value(),
        min_size=1,
        max_size=4,
    )


def _authored(
    configs: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
) -> SheetExecutionState:
    head, second, third = configs
    # The product reads an entry's model as str(raw) or None; use its own rule.
    from marianne.daemon.baton.dispatch import _entry_model

    models = [_entry_model(c) for c in configs]
    state = SheetExecutionState(
        sheet_num=1,
        instrument_name="primary",
        model=models[0],
        instrument_model=models[0],
        primary_config=dict(head),
        fallback_chain=["first", "last"],
        fallback_configs=[dict(second), dict(third)],
    )
    state.remember_primary_identity()
    return state


def _as_entries(state: SheetExecutionState) -> list[tuple[str, str | None, dict[str, Any]]]:
    """The live layout as the chain the adapter reads: position 0, then the tail.

    The model of each entry is read with the product's own rule (``_entry_model``),
    so this helper never invents a second definition of "the model".
    """
    from marianne.daemon.baton.dispatch import _entry_model

    return [
        (state.instrument_name or "", state.model, dict(state.primary_config or {})),
        *(
            (name, _entry_model(cfg), dict(cfg))
            for name, cfg in zip(state.fallback_chain, state.fallback_configs, strict=False)
        ),
    ]


@given(head=_entry_config(), second=_entry_config(), third=_entry_config())
@settings(max_examples=60, suppress_health_check=[HealthCheck.too_slow], deadline=None)
async def test_authored_entry_round_trips_and_every_rewind_restores_the_chain(
    head: dict[str, Any],
    second: dict[str, Any],
    third: dict[str, Any],
) -> None:
    from marianne.core.checkpoint import AuthoredEntry

    configs = (head, second, third)
    state = _authored(configs)
    expected = _as_entries(state)
    for name, model, cfg in expected:
        entry = AuthoredEntry(name=name, model=model, config=dict(cfg))
        restored = AuthoredEntry.model_validate_json(entry.model_dump_json())
        assert (restored.name, restored.model, restored.config) == (name, model, cfg)

    # Disturb the live layout the way a capacity move does: promote the LAST
    # authored entry. Without this, "restored" would be trivially true.
    from marianne.daemon.baton.dispatch import _configured_chain, _reorder_chain

    _reorder_chain(state, _configured_chain(state), len(expected) - 1, reason="capacity")
    assert _as_entries(state)[0] == expected[-1], "the last entry was promoted"
    assert _as_entries(state) != expected

    state.reset_for_flow("property", None)
    assert _as_entries(state) == expected, "a flow reopen restores the authored chain whole"
    assert state.current_instrument_index == 0

    # And through the failure walk, then the retry reset.
    # Promote entry 1, then walk one step: the layout is now well off the authored one.
    _reorder_chain(state, _configured_chain(state), 1, reason="capacity")
    state.advance_fallback("rate_limit")
    assert state.current_instrument_index == 1
    assert _as_entries(state) != expected
    state.reset_for_retry()
    assert _as_entries(state) == expected, "a retry reset restores the authored chain whole"
    assert state.current_instrument_index == 0
