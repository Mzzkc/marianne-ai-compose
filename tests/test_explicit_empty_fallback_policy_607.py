"""An explicit empty fallback policy is absolute (#607 amended specification, item b).

``per_sheet_fallbacks: {N: []}`` and ``movements.N.instrument_fallbacks: []`` say
"this sheet has no fallback". That must hold through alias-chain expansion, class
expansion and every admission modifier (capacity, balance, independence): a sheet
its author pinned never moves. A score-level ``instrument_fallbacks: []`` is the
default value spelled out, not a pin, and keeps the alias's own authored tail.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from marianne.core.config.job import JobConfig
from marianne.core.sheet import build_sheets
from marianne.daemon.baton.adapter import sheets_to_execution_states
from marianne.instruments.classes import load_class_map, resolve_job_classes
from tests._issue_607_review_harness import baton_for, build, config, dispatch, route

# Capacity fallback alone can seat a maker and its judge, or two spread voices, on one
# model. These pins need declared independence (#607 part 2), which is not merged yet.
_NEEDS_DECLARATION = "needs declared independence (#607 part 2, not merged)"



def _chain_of(sheet_fields: dict[str, Any], tmp_path: Path, **kw: Any) -> list[list[str]]:
    _, built = build(tmp_path, n=2, per_sheet=sheet_fields, **kw)
    return [list(sheet.instrument_fallbacks) for sheet in built]


def test_per_sheet_empty_list_drops_the_alias_tail(tmp_path: Path) -> None:
    assert _chain_of({"per_sheet_fallbacks": {1: []}}, tmp_path) == [[], ["q"]]


def test_movement_level_empty_list_drops_the_alias_tail(tmp_path: Path) -> None:
    cfg = JobConfig.model_validate(
        {
            "name": "m",
            "workspace": str(tmp_path),
            "instrument": "role",
            "instruments": {
                "role": {
                    "chain": [
                        {"profile": "p", "config": {"model": "a"}},
                        {"profile": "q", "config": {"model": "b"}},
                    ]
                }
            },
            "movements": {1: {"instrument_fallbacks": []}},
            "sheet": {"size": 1, "total_items": 2},
            "prompt": {"template": "x {{ sheet_num }}"},
        }
    )
    built = build_sheets(cfg)
    assert [s.instrument_fallbacks for s in built] == [[], ["q"]]


def test_score_level_empty_list_is_not_a_pin(tmp_path: Path) -> None:
    _, built = build(tmp_path, n=1, instrument_fallbacks=[])
    assert built[0].instrument_fallbacks == ["q"]


def test_non_empty_per_sheet_list_keeps_the_alias_tail_first(tmp_path: Path) -> None:
    _, built = build(
        tmp_path,
        n=1,
        per_sheet={"per_sheet_fallbacks": {1: ["r"]}},
    )
    assert built[0].instrument_fallbacks == ["q", "r"]


def test_empty_list_drops_the_class_tail(tmp_path: Path) -> None:
    classes_file = tmp_path / "classes.yaml"
    classes_file.write_text("version: 1\nclasses:\n  strong: [claude-code, codex-cli]\n")
    cfg = JobConfig.model_validate(
        {
            "name": "c",
            "workspace": str(tmp_path),
            "instrument": "strong",
            "sheet": {"size": 1, "total_items": 2, "per_sheet_fallbacks": {1: []}},
            "prompt": {"template": "x {{ sheet_num }}"},
        }
    )
    snapshot = resolve_job_classes(
        cfg,
        {"claude-code", "codex-cli"},
        load_class_map(user_path=classes_file, venue_path=tmp_path / "absent"),
    )
    built = build_sheets(cfg, classes=snapshot)
    assert [s.instrument_fallbacks for s in built] == [[], ["codex-cli"]]


@pytest.mark.parametrize("modifier", ["capacity", "balance"])
async def test_a_pinned_multi_entry_alias_never_moves(tmp_path: Path, modifier: str) -> None:
    _, built = build(tmp_path, per_sheet={"per_sheet_fallbacks": {1: []}})
    sheets = sheets_to_execution_states(built)
    if modifier == "balance":
        sheets[1].balance_chain = True
    b = baton_for(sheets)
    for _ in range(2):
        result, calls = await dispatch(b, config())
        assert result.dispatched_count == 0 and not calls
    assert route(sheets[1]) == ("p", "a")
    assert not sheets[1].instrument_fallback_history


@pytest.mark.skip(reason=_NEEDS_DECLARATION)
async def test_a_pinned_declared_sheet_waits_rather_than_moving(tmp_path: Path) -> None:
    """Independence has no entry to choose from when the chain is empty: it waits."""
    _, built = build(
        tmp_path,
        n=2,
        per_sheet={"per_sheet_fallbacks": {2: []}, "distinct_models": [[1, 2]]},
    )
    sheets = sheets_to_execution_states(built)
    b = baton_for(sheets)
    await dispatch(b, config(model_concurrency={"p:a": 1, "q:b": 1}, active_executions={}))
    # sheet 1 took p:a; sheet 2 has the same head and no fallback: it waits.
    assert route(sheets[2]) == ("p", "a")
    assert sheets[2].dispatch_blocked_reason is not None
