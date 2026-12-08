"""``sheet.distinct_models``: independence is declared, not inferred (#607, item d).

A maker and its judge, or the voices of a fan-out, may be required to run on
distinct effective models. A score says so with ``sheet.distinct_models``: a list
of groups, each a list of STAGE numbers (like ``skip_when`` keys). A stage that
fans out stands for all of its voices. Dispatch refuses to seat two sheets of a
group on one model and waits (``dispatch_blocked_reason: model_independence``);
without the declaration nothing changes and capacity fallback applies.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from marianne.cli import app
from marianne.core.config.job import JobConfig
from marianne.core.sheet import build_sheets
from marianne.daemon.baton.adapter import sheets_to_execution_states
from tests._issue_607_review_harness import (
    SheetAttemptResult,
    baton_for,
    build,
    config,
    dispatch,
    route,
)

OPPOSED = {
    "maker": {
        "chain": [
            {"profile": "p", "config": {"model": "a"}},
            {"profile": "q", "config": {"model": "b"}},
        ]
    },
    "judge": {
        "chain": [
            {"profile": "q", "config": {"model": "b"}},
            {"profile": "p", "config": {"model": "a"}},
        ]
    },
}


def _pair(tmp_path: Path, *, declared: bool) -> tuple[Any, dict[int, Any]]:
    per_sheet: dict[str, Any] = {"per_sheet_instruments": {2: "judge"}}
    if declared:
        per_sheet["distinct_models"] = [[1, 2]]
    _, built = build(
        tmp_path,
        n=2,
        instrument="maker",
        per_sheet=per_sheet,
        instruments=OPPOSED,
    )
    sheets = sheets_to_execution_states(built)
    return baton_for(sheets, {2: [1]}), sheets


async def _maker_succeeds(b: Any) -> None:
    await b.handle_event(
        SheetAttemptResult(
            job_id="j",
            sheet_num=1,
            instrument_name="q",
            attempt=1,
            execution_success=True,
            validation_pass_rate=100,
        )
    )


def _effective(sheets: dict[int, Any]) -> dict[int, str | None]:
    return {n: s.model for n, s in sheets.items()}


async def test_declared_pair_waits_then_moves_and_never_shares_a_model(tmp_path: Path) -> None:
    b, sheets = _pair(tmp_path, declared=True)
    c = config(model_concurrency={"p:a": 1, "q:b": 2})  # p:a is occupied by another job
    _, maker = await dispatch(b, c)
    assert [call[2:4] for call in maker] == [("q", "b")], "maker moves to the free model"

    await _maker_succeeds(b)
    _, judge = await dispatch(b, c)
    assert judge == [], "the judge's head is the maker's model and the other model is occupied"
    assert sheets[2].dispatch_blocked_reason == "model_independence"
    assert sheets[2].dispatch_blocked_details["model_key"] == "b"
    assert sheets[2].dispatch_blocked_details["peer_sheet"] == 1
    assert route(sheets[2]) == ("q", "b"), "waiting does not rewrite the authored route"

    assert c.active_executions is not None
    c.active_executions.clear()  # p:a frees
    _, judge = await dispatch(b, c)
    assert [call[2:4] for call in judge] == [("p", "a")]
    assert sheets[2].instrument_fallback_history[-1]["reason"] == "independence"
    assert sheets[1].model != sheets[2].model, _effective(sheets)
    assert sheets[2].dispatch_blocked_reason is None


async def test_undeclared_pair_uses_capacity_fallback(tmp_path: Path) -> None:
    """Control: without the declaration the specified default (capacity fallback) applies."""
    b, sheets = _pair(tmp_path, declared=False)
    c = config(model_concurrency={"p:a": 1, "q:b": 2})
    _, maker = await dispatch(b, c)
    assert [call[2:4] for call in maker] == [("q", "b")]
    await _maker_succeeds(b)
    _, judge = await dispatch(b, c)
    assert [call[2:4] for call in judge] == [("q", "b")], "both seated on one model"
    assert sheets[1].model == sheets[2].model == "b"


async def test_declared_pair_with_free_heads_runs_on_authored_distinct_models(
    tmp_path: Path,
) -> None:
    b, sheets = _pair(tmp_path, declared=True)
    c = config(active_executions={})
    await dispatch(b, c)
    await _maker_succeeds(b)
    await dispatch(b, c)
    assert (sheets[1].model, sheets[2].model) == ("a", "b")
    assert not sheets[2].dispatch_blocked_reason


async def test_spread_voices_wait_instead_of_sharing_one_model(tmp_path: Path) -> None:
    _, built = build(
        tmp_path,
        select=["spread"],
        per_sheet={"fan_out": {1: 3}, "distinct_models": [[1]]},
    )
    sheets = sheets_to_execution_states(built)
    assert {s.distinct_model_group for s in sheets.values()} == {0}
    b = baton_for(sheets)
    _, calls = await dispatch(
        b,
        config(model_concurrency={"p:a": 1, "q:b": 3}, active_executions={}),
    )
    seated = [call[3] for call in calls]
    assert len(set(seated)) == len(seated), "no two voices on one model"
    assert len(calls) == 2, "two models, three voices: the third waits"
    waiting = [s for s in sheets.values() if s.dispatch_blocked_reason == "model_independence"]
    assert len(waiting) == 1


async def test_declaration_never_deadlocks_a_single_route_group(tmp_path: Path) -> None:
    """Two group members with ONE possible model: validate refuses, runtime must still run."""
    _, built = build(
        tmp_path,
        n=2,
        chains=[{"profile": "p", "config": {"model": "a"}}],
        per_sheet={"distinct_models": [[1, 2]]},
    )
    sheets = sheets_to_execution_states(built)
    b = baton_for(sheets)
    _, calls = await dispatch(
        b,
        config(model_concurrency={"p:a": 2}, active_executions={}),
    )
    assert len(calls) == 2, "an unsatisfiable declaration waits for nothing it cannot get"


def test_stage_keys_expand_to_the_concrete_sheets_of_a_fanned_out_stage(
    tmp_path: Path,
) -> None:
    cfg = JobConfig.model_validate(
        {
            "name": "g",
            "workspace": str(tmp_path),
            "instrument": "p",
            "sheet": {
                "size": 1,
                "total_items": 3,
                "fan_out": {2: 3},
                "dependencies": {2: [1], 3: [2]},
                "distinct_models": [[2]],
            },
            "prompt": {"template": "x {{ sheet_num }}"},
        }
    )
    assert cfg.sheet.distinct_models == [[2, 3, 4]]
    assert {s.num: s.distinct_model_group for s in build_sheets(cfg)} == {
        1: None,
        2: 0,
        3: 0,
        4: 0,
        5: None,
    }


@pytest.mark.parametrize("bad", ["x", [1], [["a"]], [[0, 1]], [[1, 1]]])
def test_malformed_declarations_are_refused_by_the_schema(tmp_path: Path, bad: Any) -> None:
    with pytest.raises(ValidationError):
        JobConfig.model_validate(
            {
                "name": "g",
                "workspace": str(tmp_path),
                "instrument": "p",
                "sheet": {"size": 1, "total_items": 2, "distinct_models": bad},
                "prompt": {"template": "x"},
            }
        )


def test_distinct_models_round_trips_through_checkpoint_state(tmp_path: Path) -> None:
    from marianne.core.checkpoint import CheckpointState

    _, built = build(tmp_path, n=2, per_sheet={"distinct_models": [[1, 2]]})
    sheets = sheets_to_execution_states(built)
    cp = CheckpointState(job_id="j", job_name="j", total_sheets=2, sheets=sheets)
    restored = CheckpointState.model_validate_json(cp.model_dump_json())
    assert [restored.sheets[n].distinct_model_group for n in (1, 2)] == [0, 0]


# ── mzt validate (V352) ────────────────────────────────────────────────────────


def _validate(tmp_path: Path, body: str) -> tuple[int, list[dict[str, Any]]]:
    path = tmp_path / "score.yaml"
    path.write_text(body)
    result = CliRunner().invoke(app, ["validate", str(path), "--json"])
    return result.exit_code, json.loads(result.stdout)["issues"]


_HEAD = (
    "name: independence\nworkspace: ./w\ninstrument: maker\n"
    "instruments:\n"
    "  maker: {chain: [{profile: claude-code, config: {model: m1}},"
    " {profile: codex-cli, config: {model: m2}}]}\n"
    "  judge: {chain: [{profile: codex-cli, config: {model: m2}},"
    " {profile: claude-code, config: {model: m1}}]}\n"
)


def _score(distinct: str, *, total: int = 2, extra: str = "") -> str:
    return (
        _HEAD
        + f"sheet:\n  size: 1\n  total_items: {total}\n  per_sheet_instruments: {{2: judge}}\n"
        + f"  distinct_models: {distinct}\n{extra}"
        + "prompt: {template: 'work {{ sheet_num }}'}\n"
    )


def test_validate_accepts_a_satisfiable_declaration(tmp_path: Path) -> None:
    code, issues = _validate(tmp_path, _score("[[1, 2]]"))
    assert "V352" not in {i["check_id"] for i in issues}, issues
    assert code == 0


@pytest.mark.parametrize(
    "distinct, why",
    [
        ("[[1, 9]]", "out of range"),
        ("[[1]]", "one sheet"),
        ("[[1, 2], [2, 1]]", "two groups"),
    ],
)
def test_validate_refuses_a_malformed_declaration(tmp_path: Path, distinct: str, why: str) -> None:
    code, issues = _validate(tmp_path, _score(distinct))
    v352 = [i for i in issues if i["check_id"] == "V352"]
    assert v352 and all(i["severity"] == "error" for i in v352), (why, issues)
    assert code != 0, why


def test_validate_refuses_a_group_no_assignment_can_satisfy(tmp_path: Path) -> None:
    body = (
        "name: one-model\nworkspace: ./w\ninstrument: solo\n"
        "instruments:\n  solo: {chain: [{profile: claude-code, config: {model: m1}}]}\n"
        "sheet: {size: 1, total_items: 2, distinct_models: [[1, 2]]}\n"
        "prompt: {template: 'work {{ sheet_num }}'}\n"
    )
    code, issues = _validate(tmp_path, body)
    v352 = [i for i in issues if i["check_id"] == "V352"]
    assert v352 and v352[0]["severity"] == "error", issues
    assert code != 0


def test_v352_is_in_the_validate_table() -> None:
    docs = (Path(__file__).parent.parent / "docs" / "cli-reference.md").read_text()
    assert "V352" in docs
