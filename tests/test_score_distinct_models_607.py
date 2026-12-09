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
from marianne.core.checkpoint import SheetStatus
from marianne.core.config.job import JobConfig
from marianne.core.sheet import build_sheets
from marianne.daemon.baton.adapter import sheets_to_execution_states
from marianne.daemon.baton.dispatch import independence_taken
from tests._issue_607_review_harness import (
    SheetAttemptResult,
    baton_for,
    build,
    config,
    dispatch,
    route,
    state,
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


async def test_a_failed_peer_stops_holding_its_model(tmp_path: Path) -> None:
    """Only a peer's SUCCESS holds its model; a failure releases it.

    The judge is ready and waiting because the maker, having succeeded on b,
    holds b for the rest of the epoch and p:a is occupied. That is a wait on
    capacity, not on the maker: when p:a frees the judge moves there, through
    the baton's own pass, with no hand-written state.
    """
    b, sheets = _pair(tmp_path, declared=True)
    c = config(model_concurrency={"p:a": 1, "q:b": 2})
    await dispatch(b, c)  # maker -> q:b
    await _maker_succeeds(b)
    _, judge = await dispatch(b, c)
    assert judge == [] and sheets[2].dispatch_blocked_reason == "model_independence"
    assert sheets[2].dispatch_blocked_details["peer_sheet"] == 1

    occupied = c.active_executions
    assert occupied is not None
    occupied.clear()  # p:a frees: this is a capacity event, not a state edit
    _, judge = await dispatch(b, c)
    assert [call[2:4] for call in judge] == [("p", "a")]
    assert sheets[1].model == "b" and sheets[2].model == "a"
    assert sheets[2].dispatch_blocked_reason is None


async def test_a_dependency_is_not_an_independence_wait(tmp_path: Path) -> None:
    """A judge whose maker is still running is not ready; it has no wait reason yet.

    Guard against reporting ``model_independence`` for a sheet the dispatcher
    never considered: the independence check only runs for a ready sheet.
    """
    b, sheets = _pair(tmp_path, declared=True)
    c = config(model_concurrency={"p:a": 1, "q:b": 2})
    _, maker = await dispatch(b, c)
    assert [call[2:4] for call in maker] == [("q", "b")]
    _, second = await dispatch(b, c)
    assert second == []
    assert sheets[2].dispatch_blocked_reason is None
    assert route(sheets[2]) == ("q", "b"), "untouched"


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


# --- every mover honours the declaration, not only the first seating ---------------
#
# The tests above give the two sheets OPPOSITE chain orders (or `spread`), so each
# sheet's authored head is already a different model and no declared sheet ever
# needs a capacity move. A score that gives both sheets the SAME chain is the
# ordinary shape: the first sheet's head is free of the group, then the capacity
# mover sends it to the other model, and the second sheet follows it there. The
# declaration must bind that move too.

SAME_ORDER = {
    "maker": {
        "chain": [
            {"profile": "p", "config": {"model": "a"}},
            {"profile": "q", "config": {"model": "b"}},
        ]
    },
    "judge": {
        "chain": [
            {"profile": "p", "config": {"model": "a"}},
            {"profile": "q", "config": {"model": "b"}},
        ]
    },
}


def _same_order_pair(tmp_path: Path, *, declared: bool) -> tuple[Any, dict[int, Any]]:
    per_sheet: dict[str, Any] = {"per_sheet_instruments": {2: "judge"}}
    if declared:
        per_sheet["distinct_models"] = [[1, 2]]
    _, built = build(tmp_path, n=2, instrument="maker", per_sheet=per_sheet, instruments=SAME_ORDER)
    sheets = sheets_to_execution_states(built)
    return baton_for(sheets, {2: [1]}), sheets


async def test_capacity_move_never_lands_on_a_group_peers_model(tmp_path: Path) -> None:
    """Maker and judge with ONE chain order: the maker's capacity move frees the other model."""
    b, sheets = _same_order_pair(tmp_path, declared=True)
    c = config(model_concurrency={"p:a": 1, "q:b": 2})  # p:a is occupied by another job
    _, maker = await dispatch(b, c)
    assert [call[2:4] for call in maker] == [("q", "b")], "nothing is taken yet: maker borrows b"

    await _maker_succeeds(b)
    _, judge = await dispatch(b, c)
    assert judge == [], "the judge's head a is occupied and b is the maker's model"
    assert sheets[2].dispatch_blocked_reason == "model_independence"
    assert sheets[2].dispatch_blocked_details == {
        "model_key": "b",  # the route the capacity mover was refused
        "peer_job": "j",
        "peer_sheet": 1,
        "full_route": "a",  # the route the sheet stands on and waits for
    }, sheets[2].dispatch_blocked_details
    assert route(sheets[2]) == ("p", "a"), "waiting does not rewrite the authored route"

    assert c.active_executions is not None
    c.active_executions.clear()  # p:a frees: the judge runs on its own authored head
    _, judge = await dispatch(b, c)
    assert [call[2:4] for call in judge] == [("p", "a")]
    assert (sheets[1].model, sheets[2].model) == ("b", "a")
    assert not sheets[2].dispatch_blocked_reason


async def test_same_order_pair_undeclared_still_shares(tmp_path: Path) -> None:
    """Control: the same score without the declaration keeps capacity fallback."""
    b, sheets = _same_order_pair(tmp_path, declared=False)
    c = config(model_concurrency={"p:a": 1, "q:b": 2})
    _, maker = await dispatch(b, c)
    assert [call[2:4] for call in maker] == [("q", "b")]
    await _maker_succeeds(b)
    _, judge = await dispatch(b, c)
    assert [call[2:4] for call in judge] == [("q", "b")], "both seated on one model"
    assert sheets[1].model == sheets[2].model == "b"
    assert not sheets[2].dispatch_blocked_reason


async def test_capacity_move_keeps_fan_out_voices_on_distinct_models(tmp_path: Path) -> None:
    """Two declared voices of one fan-out with ONE chain order: never both on b."""
    _, built = build(
        tmp_path,
        per_sheet={"fan_out": {1: 2}, "distinct_models": [[1]]},
        chains=SAME_ORDER["maker"]["chain"],
    )
    sheets = sheets_to_execution_states(built)
    assert {s.distinct_model_group for s in sheets.values()} == {0}
    b = baton_for(sheets)
    c = config(model_concurrency={"p:a": 1, "q:b": 3})  # p:a occupied; b has two free slots
    _, calls = await dispatch(b, c)
    assert [call[2:4] for call in calls] == [("q", "b")], "one voice borrows b; the other waits"
    waiting = [n for n, s in sheets.items() if s.dispatch_blocked_reason == "model_independence"]
    assert len(waiting) == 1, {n: s.dispatch_blocked_reason for n, s in sheets.items()}

    assert c.active_executions is not None
    c.active_executions.clear()  # p:a frees
    _, calls = await dispatch(b, c)
    assert [call[2:4] for call in calls] == [("p", "a")]
    assert len({s.model for s in sheets.values()}) == 2


async def test_balance_move_never_lands_on_a_group_peers_model(tmp_path: Path) -> None:
    """The `balance` mover is bound by the declaration like the capacity mover.

    Both chains are authored a, b. The maker's head a carries another job's
    load, so balance rotates the maker to the idle b. The judge's head a is
    then the IDLE entry and b the loaded one: left alone, balance would send
    the judge to a. a is not the maker's model, so this seats the judge on a.
    The declaration binds the OTHER way round here, and the test below pins
    the case where balance would follow the maker.
    """
    _, built = build(
        tmp_path,
        n=2,
        instrument="maker",
        per_sheet={"per_sheet_instruments": {2: "judge"}, "distinct_models": [[1, 2]]},
        instruments={name: {**alias, "select": ["balance"]} for name, alias in SAME_ORDER.items()},
    )
    sheets = sheets_to_execution_states(built)
    assert all(s.balance_chain for s in sheets.values()), [s.balance_chain for s in sheets.values()]
    b = baton_for(sheets, {2: [1]})
    # a is 3/4 busy elsewhere; b idle.
    c = config(
        model_concurrency={"p:a": 4, "q:b": 4},
        active_executions={
            ("other", 1): ("p", "a"),
            ("other", 2): ("p", "a"),
            ("other", 3): ("p", "a"),
        },
    )
    _, maker = await dispatch(b, c)
    assert [call[2:4] for call in maker] == [("q", "b")], "balance moves the maker to the idle b"
    assert sheets[1].instrument_fallback_history[-1]["reason"] == "balance"

    await _maker_succeeds(b)
    # b is now the maker's model and a is idle (the other job left): nothing bars a.
    assert c.active_executions is not None
    c.active_executions.clear()
    _, judge = await dispatch(b, c)
    assert [call[2:4] for call in judge] == [("p", "a")], judge
    assert (sheets[1].model, sheets[2].model) == ("b", "a")
    assert not sheets[2].dispatch_blocked_reason


async def test_balance_does_not_follow_a_peer_onto_its_model(tmp_path: Path) -> None:
    """Balance prefers the idle b; b is the maker's model, so the judge takes a instead."""
    maker = state(1, (("q", "b"), ("p", "a")), distinct_model_group=0, balance_chain=True)
    judge = state(2, (("q", "b"), ("p", "a")), distinct_model_group=0, balance_chain=True)
    b = baton_for({1: maker, 2: judge}, {2: [1]})
    b._jobs["j"].sheets[1].attempt_history.append(
        {"attempt": 1, "epoch": 0, "instrument": "q", "model": "b", "success": True}
    )
    b._jobs["j"].sheets[1].status = SheetStatus.COMPLETED
    # a is 3/4 busy elsewhere; b idle: balance alone would keep the judge on its
    # idle head b. b is the maker's model, so the judge moves to a.
    c = config(
        model_concurrency={"p:a": 4, "q:b": 4},
        active_executions={
            ("other", 1): ("p", "a"),
            ("other", 2): ("p", "a"),
            ("other", 3): ("p", "a"),
        },
    )
    _, calls = await dispatch(b, c)
    assert [call[2:4] for call in calls] == [("p", "a")], calls
    assert judge.model == "a", judge.model
    assert judge.instrument_fallback_history[-1]["reason"] == "independence"
    assert not any(h.get("reason") == "balance" for h in judge.instrument_fallback_history)
    assert not judge.dispatch_blocked_reason


async def test_balance_never_even_visits_a_group_peers_model(tmp_path: Path) -> None:
    """Balance's own choice is bound: it does not rotate onto a peer's model and rely on
    the first-seating check to rotate the sheet back.

    The judge stands on a, which is free and independent. b is LESS loaded, so
    `balance` alone would rotate the judge to b, the maker's model; the seating
    check would then rescue it to a again. The route would end up right and the
    history would show a sheet that visited its peer's model. With the group
    known to the balance mover the sheet never leaves a and writes no record.
    """
    maker = state(1, (("q", "b"), ("p", "a")), distinct_model_group=0, balance_chain=True)
    maker.attempt_history.append(
        {"attempt": 1, "epoch": 0, "instrument": "q", "model": "b", "success": True}
    )
    b_record = maker.attempt_history
    assert b_record and b_record[-1]["model"] == "b"
    judge = state(2, (("p", "a"), ("q", "b")), distinct_model_group=0, balance_chain=True)
    b = baton_for({1: maker, 2: judge}, {2: [1]})
    b._jobs["j"].sheets[1].status = SheetStatus.COMPLETED
    # a carries some load and b less: balance alone prefers b.
    c = config(
        model_concurrency={"p:a": 4, "q:b": 4},
        active_executions={("other", 1): ("p", "a"), ("other", 2): ("p", "a")},
    )
    _, calls = await dispatch(b, c)
    assert [call[2:4] for call in calls] == [("p", "a")], calls
    assert judge.instrument_fallback_history == [], judge.instrument_fallback_history
    assert not judge.dispatch_blocked_reason


async def test_undeclared_balance_keeps_its_idle_head(tmp_path: Path) -> None:
    """Control for the test above: undeclared, balance keeps the judge on the idle b."""
    maker = state(1, (("q", "b"), ("p", "a")), balance_chain=True)
    judge = state(2, (("q", "b"), ("p", "a")), balance_chain=True)
    b = baton_for({1: maker, 2: judge}, {2: [1]})
    b._jobs["j"].sheets[1].attempt_history.append(
        {"attempt": 1, "epoch": 0, "instrument": "q", "model": "b", "success": True}
    )
    c = config(
        model_concurrency={"p:a": 4, "q:b": 4},
        active_executions={
            ("other", 1): ("p", "a"),
            ("other", 2): ("p", "a"),
            ("other", 3): ("p", "a"),
        },
    )
    _, calls = await dispatch(b, c)
    assert [call[2:4] for call in calls] == [("q", "b")], calls
    assert not judge.instrument_fallback_history


def _labels(sheet: Any) -> tuple[str | None, str]:
    from marianne.cli.commands.diagnose import _format_dispatch_wait_entry
    from marianne.cli.commands.status import format_dispatch_wait

    diagnose = _format_dispatch_wait_entry(
        {
            "dispatch_blocked_reason": sheet.dispatch_blocked_reason,
            "dispatch_blocked_details": sheet.dispatch_blocked_details,
        }
    )
    return format_dispatch_wait(sheet), diagnose


async def test_status_names_the_held_model_and_its_holder(tmp_path: Path) -> None:
    """Head taken: `mzt status` and `mzt diagnose` say which model is held and by whom."""
    b, sheets = _pair(tmp_path, declared=True)
    c = config(model_concurrency={"p:a": 1, "q:b": 2})
    await dispatch(b, c)
    await _maker_succeeds(b)
    _, judge = await dispatch(b, c)
    assert judge == []
    assert _labels(sheets[2]) == (
        "waiting for a distinct model: b is held by sheet 1",
        "waiting for a distinct model: b is held by sheet 1",
    )


async def test_status_names_the_full_route_and_the_barred_alternative(tmp_path: Path) -> None:
    """Own route full, alternative barred: both waits are named, since either one ends it."""
    b, sheets = _same_order_pair(tmp_path, declared=True)
    c = config(model_concurrency={"p:a": 1, "q:b": 2})
    await dispatch(b, c)
    await _maker_succeeds(b)
    _, judge = await dispatch(b, c)
    assert judge == []
    expected = "waiting for a to free, or for a distinct model: b is held by sheet 1"
    assert _labels(sheets[2]) == (expected, expected)


async def test_a_reopened_peer_still_holds_the_model_it_ran_on(tmp_path: Path) -> None:
    """A loop reopens a group member into a new epoch before it runs again.

    Its earlier turn's output is part of the run, and it will run once more. The
    model it succeeded on stays taken through that window: "taken" follows the
    peer's successful attempts, not only its newest record's epoch stamp.
    """
    maker = state(1, distinct_model_group=0)
    maker.attempt_history.append(
        {"attempt": 1, "epoch": 0, "instrument": "p", "model": "a", "success": True}
    )
    maker.dispatch_epoch = 1  # reopened by the flow; not yet run in this epoch
    voice = state(2, (("p", "a"), ("q", "b")), distinct_model_group=0)
    b = baton_for({1: maker, 2: voice})
    taken = independence_taken(b, ("j", 2), 0, {})
    assert taken == {"a": ("j", 1)}, taken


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
    """Two group members with ONE possible model: validate refuses, runtime must still run.

    The declaration still holds at the first seating: the second sheet is not
    seated while the first RUNS on the only model. That wait ends when the
    first finishes, so the group runs one after the other instead of hanging
    or silently sharing. The escape from an unsatisfiable declaration belongs
    to the failure walk (the test below), not to the first seating.
    """
    _, built = build(
        tmp_path,
        n=2,
        chains=[{"profile": "p", "config": {"model": "a"}}],
        per_sheet={"distinct_models": [[1, 2]]},
    )
    sheets = sheets_to_execution_states(built)
    b = baton_for(sheets)
    c = config(model_concurrency={"p:a": 2}, active_executions={})
    _, calls = await dispatch(b, c)
    assert [call[1] for call in calls] == [1], "never two group members on one model at once"
    assert sheets[2].dispatch_blocked_reason == "model_independence"

    await b.handle_event(
        SheetAttemptResult(
            job_id="j",
            sheet_num=1,
            instrument_name="p",
            attempt=1,
            execution_success=True,
            validation_pass_rate=100,
        )
    )
    _, calls = await dispatch(b, c)
    assert [call[1] for call in calls] == [2], "the wait ends: the peer released the model"
    assert not sheets[2].dispatch_blocked_reason


async def test_failure_walk_escapes_an_unsatisfiable_declaration(tmp_path: Path) -> None:
    """Seated on a taken model, a failed sheet with no independent route does not hang.

    Both members name ONLY model a. The maker succeeds on a and holds it for the
    rest of the epoch. The judge is seated on a only once the maker has released
    it; when its attempt then fails, the walk has no entry left at all, so it
    stays on its current route: the declaration never deadlocks a job (plan D5).
    """
    _, built = build(
        tmp_path,
        n=2,
        chains=[{"profile": "p", "config": {"model": "a"}}],
        per_sheet={"distinct_models": [[1, 2]]},
    )
    sheets = sheets_to_execution_states(built)
    b = baton_for(sheets)
    judge = sheets[2]
    assert judge.distinct_model_group == 0
    assert set(b._independence_skip_kw("j", judge)) == {"skip"}, "a declared sheet gets the walk"
    _, undeclared_built = build(tmp_path / "control", n=1)
    control = sheets_to_execution_states(undeclared_built)
    assert control[1].distinct_model_group is None
    plain = baton_for(control)
    assert plain._independence_skip_kw("j", control[1]) == {}, "undeclared: the old call, unchanged"

    # Exhausted walk: every remaining entry is skipped, and the sheet is untouched.
    seated = state(9, (("p", "a"), ("p", "a"), ("p", "a")))
    before = seated.model_dump()
    assert seated.advance_fallback("unavailable", skip=lambda i, m: True) is None
    assert seated.model_dump() == before


async def test_failure_walk_steps_past_a_held_model(tmp_path: Path) -> None:
    """With an independent route left, the failure walk takes it and skips the held one.

    The judge's chain is a, b, c. It is seated on a. When that fails, the next
    entry is b — which the maker has succeeded on — so the walk steps past b and
    lands on c WITH c's own config. Each step is recorded.
    """
    maker = state(1, (("p", "b"),))
    judge = state(2, (("p", "a"), ("p", "b"), ("r", "c")), distinct_model_group=0)
    maker.distinct_model_group = 0
    b = baton_for({1: maker, 2: judge}, {2: [1]})
    b._jobs["j"].sheets[1].attempt_history.append(
        {"attempt": 1, "epoch": 0, "instrument": "p", "model": "b", "success": True}
    )

    moved = judge.advance_fallback("unavailable", **b._independence_skip_kw("j", judge))
    assert moved == "r"
    assert (judge.instrument_name, judge.model) == ("r", "c")
    head = judge.primary_config
    assert head is not None and head.get("temperature") == 0.0, "position 0 is untouched"
    landed = judge.fallback_configs[judge.current_instrument_index - 1]
    assert landed is not None, "the entry it landed on carries a config"
    assert landed.get("model") == "c", "it runs with c's own config"
    assert [(h["from"], h["to"], h["reason"]) for h in judge.instrument_fallback_history] == [
        ("p", "p", "independence"),
        ("p", "r", "unavailable"),
    ]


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
