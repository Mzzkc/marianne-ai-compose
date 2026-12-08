#!/usr/bin/env python3
"""The contract every benchmark adapter of the orchestration bench implements.

An adapter is a small module. The score never imports a benchmark; it calls an
adapter's command line, and the adapter may run under another Python (the
benchmark's own virtual environment). The ledger writer is the only code that
decides what a row means.

Required of an adapter module:

    NAME      short benchmark name, e.g. "tau2-banking-knowledge"
    BENCH_PIN identifier of the exact benchmark revision (a commit hash)
    RETRIEVER the retrieval configuration pinned for the run, or "none"

    list_all_tasks(bench_dir) -> list[str]
        Every task id the benchmark offers for this slice, in any order.
        The seeded draw lives in ledger.draw so it does not depend on the
        benchmark's own randomness.

    run_plain(bench_dir, task_id, out_dir, arm_config) -> TaskResult
        Arm (a): the benchmark's own plain agent harness, one task.

    The Marianne-driven arms use the adapter's step interface instead of a
    plain harness: open / call / say / finish, defined by the adapter's
    command line (see tau2_adapter.py). What every adapter must return for any
    arm is a TaskResult.

TaskResult.verdict is "solved", "failed" or None. None means the harness did
not produce a verdict; the ledger writes it as no_verdict, which is a failure.
An adapter never maps an infrastructure crash to "failed" with a made-up
reason, and never maps a missing token count to 0: leave the field None.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class RouteUsage:
    """Usage of one model on one route in one task. None means the route did not report it."""

    route: str            # how the model was reached, e.g. "plan-router:litellm"
    model: str
    role: str             # "agent", "user_sim", "worker", "reviewer", "conductor"
    input_tokens: int | None = None   # fresh (uncached) input
    output_tokens: int | None = None
    cached_tokens: int | None = None
    calls: int | None = None


@dataclass
class TaskResult:
    task_id: str
    verdict: str | None                      # "solved" | "failed" | None
    reason: str = ""
    attempts: int = 1
    wall_seconds: float | None = None        # measured inside the adapter, open to grade
    routes: list[RouteUsage] = field(default_factory=list)
    contaminated: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


class Adapter(Protocol):
    NAME: str
    BENCH_PIN: str
    RETRIEVER: str

    def list_all_tasks(self, bench_dir: str) -> list[str]: ...

    def run_plain(self, bench_dir: str, task_id: str, out_dir: str,
                  arm_config: dict[str, Any]) -> TaskResult: ...


def route_dicts(result: TaskResult) -> list[dict[str, Any]]:
    """Shape a result's routes for ledger.make_row (None stays None, ledger makes it UNKNOWN)."""
    return [
        {"route": r.route, "model": r.model, "role": r.role,
         "input_tokens": r.input_tokens, "output_tokens": r.output_tokens,
         "cached_tokens": r.cached_tokens}
        for r in result.routes
    ]
