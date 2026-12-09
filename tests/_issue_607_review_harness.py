"""Fixture helpers for the #607 review regressions (offline, no model calls).

Lifted from the independent reviewer's probe so the seven minimal regressions
read the same way here as they did in review: ``state``/``build`` make real
sheets through ``build_sheets``, ``dispatch`` records what the dispatcher
seated, and ``capture_attempt`` runs the adapter's own attempt-context
function with only the musician replaced.

Provenance: when ``I607_EXPECT_SRC`` is set, importing this module asserts the
``marianne`` package under test lives below that directory, so a run against a
scratch export of an older commit cannot silently test the wrong source.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import marianne
from marianne.core.checkpoint import CheckpointState, SheetStatus
from marianne.core.config.flow import LoopConfig
from marianne.core.config.job import JobConfig
from marianne.core.sheet import Sheet, build_sheets
from marianne.daemon.baton.adapter import (
    BatonAdapter,
    _attempt_entry_config,
    sheets_to_execution_states,
)
from marianne.daemon.baton.core import BatonCore
from marianne.daemon.baton.dispatch import DispatchConfig, DispatchResult, dispatch_ready
from marianne.daemon.baton.events import SheetAttemptResult
from marianne.daemon.baton.state import SheetExecutionState

_expected = os.environ.get("I607_EXPECT_SRC")
if _expected:
    assert Path(marianne.__file__).resolve().is_relative_to(Path(_expected).resolve()), (
        marianne.__file__,
        _expected,
    )

__all__ = [
    "BatonAdapter",
    "BatonCore",
    "CheckpointState",
    "LoopConfig",
    "SheetAttemptResult",
    "SheetStatus",
    "attempt_entry_config",
    "baton_for",
    "build",
    "capture_attempt",
    "config",
    "dispatch",
    "route",
    "sheets_to_execution_states",
    "state",
]

attempt_entry_config = _attempt_entry_config


def route(s: SheetExecutionState) -> tuple[str | None, str | None]:
    return (s.instrument_name, s.model)


def state(
    n: int = 1,
    chain: tuple[tuple[str, str], ...] = (("p", "a"), ("q", "b")),
    **kw: Any,
) -> SheetExecutionState:
    """A sheet whose authored chain is ``chain``; entry i carries temperature i/10."""
    entries = [(p, {"model": m, "temperature": i / 10}) for i, (p, m) in enumerate(chain)]
    s = SheetExecutionState(
        sheet_num=n,
        instrument_name=entries[0][0],
        model=entries[0][1]["model"],
        instrument_model=entries[0][1]["model"],
        primary_config=entries[0][1],
        fallback_chain=[p for p, _ in entries[1:]],
        fallback_configs=[c for _, c in entries[1:]],
        **kw,
    )
    s.remember_primary_identity()
    return s


def config(**kw: Any) -> DispatchConfig:
    """Every route holds one slot; an unrelated job occupies p:a."""
    fields: dict[str, Any] = {
        "max_concurrent_sheets": 100,
        "model_concurrency": {"p:a": 1, "q:b": 1, "r:c": 1},
        "active_executions": {("occupier", 1): ("p", "a")},
    }
    fields.update(kw)
    return DispatchConfig(**fields)


def baton_for(
    sheets: dict[int, SheetExecutionState],
    deps: dict[int, list[int]] | None = None,
    **kw: Any,
) -> BatonCore:
    b = BatonCore()
    b.register_job("j", sheets, deps or {}, **kw)
    return b


async def dispatch(
    b: BatonCore,
    c: DispatchConfig,
    accept: bool = True,
) -> tuple[DispatchResult, list[tuple[Any, ...]]]:
    """Run one pass; each call is (job, sheet, instrument, model, entry-config)."""
    calls: list[tuple[Any, ...]] = []

    async def record(j: str, n: int, s: SheetExecutionState) -> bool:
        calls.append((j, n, *route(s), dict(_attempt_entry_config({}, s))))
        return accept

    return await dispatch_ready(b, c, record), calls


def build(
    root: Path,
    *,
    chains: list[dict[str, Any]] | None = None,
    n: int = 1,
    per_sheet: dict[str, Any] | None = None,
    select: list[str] | None = None,
    **kw: Any,
) -> tuple[JobConfig, list[Sheet]]:
    """A score of ``n`` one-item sheets on the alias ``role`` (default chain p:a then q:b)."""
    fields: dict[str, Any] = {
        "name": "issue-607",
        "workspace": str(root),
        "instrument": "role",
        "instruments": {
            "role": {
                "chain": chains
                or [
                    {"profile": "p", "config": {"model": "a"}},
                    {"profile": "q", "config": {"model": "b"}},
                ],
                **({"select": select} if select else {}),
            }
        },
        "sheet": {"size": 1, "total_items": n, **(per_sheet or {})},
        "prompt": {"template": "offline {{ sheet_num }}"},
    }
    fields.update(kw)
    cfg = JobConfig.model_validate(fields)
    return cfg, build_sheets(cfg)


async def capture_attempt(
    adapter: BatonAdapter,
    sheet: Sheet,
    s: SheetExecutionState,
) -> dict[str, Any]:
    """The adapter's own attempt-context function, with only the musician replaced."""
    contexts: list[Any] = []

    async def recorder(**kwargs: Any) -> None:
        contexts.append(kwargs["context"])

    adapter._musician_wrapper = recorder  # type: ignore[method-assign]

    class Backend:
        pass

    instrument = s.instrument_name
    generation = adapter._baton.get_job_generation("j")
    assert instrument is not None, "a sheet under test always stands on a route"
    assert generation is not None, "'j' is registered before this runs"
    task, _mode = adapter._create_musician_task_after_acquire(
        job_id="j",
        sheet_num=s.sheet_num,
        sheet=sheet,
        state=s,
        backend=Backend(),  # type: ignore[arg-type]
        effective_instrument=instrument,
        technique_manifest=None,
        technique_skill_docs={},
        mcp_config_path=None,
        output_router_active=False,
        mcp_code_bridge_active=False,
        mcp_bind_mounts=[],
        event_generation=generation,
        memory_manifest=None,
        memory_dispatch=None,
    )
    await task
    ctx = contexts[0]
    return {
        "model": ctx.model,
        "temperature": ctx.temperature,
        "route_model_override": ctx.route_model_override,
    }
