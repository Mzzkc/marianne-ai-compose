#!/usr/bin/env python3
"""tau2-bench adapter for the orchestration bench: text mode, domain banking_knowledge.

Runs under the benchmark's own Python 3.12 virtual environment, never under
Marianne's interpreter. The benchmark checkout is given by --bench-dir and lives
in scratch space; this repository never contains benchmark code.

Pins recorded in every row: the benchmark commit (checked against the checkout,
refused on mismatch), retriever ``bm25``, text mode, half-duplex, one trial per
task, tau2's own defaults for max steps and max errors, temperature 0.0 for the
agent and the user simulator, and tau2's LLM cache disabled (asserted).

Commands (all print one JSON object on stdout; the score reads that, not logs):

    list-tasks   --bench-dir D                   every task id of the slice
    draw         --bench-dir D --seed S --n N    seeded draw (ledger.draw)
    plain        --bench-dir D --task-id T --out-dir O [arm config flags]
                 arm (a): tau2's own LLMAgent, one task, a result JSON in O

Model routes: litellm model names with the ``anthropic/`` prefix reach the
subscription router named by the environment (ANTHROPIC_BASE_URL and the key
already in the process environment). Nothing here reads, prints or stores a key.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ledger  # noqa: E402  (stdlib-only writer beside this file)
from adapter import RouteUsage, TaskResult  # noqa: E402

NAME = "tau2-banking-knowledge"
BENCH_PIN = "d92229001ad574251e4696545abcae1e74c3edaf"
RETRIEVER = "bm25"
DOMAIN = "banking_knowledge"
DEFAULT_AGENT_MODEL = "anthropic/glm-5.4"
DEFAULT_USER_MODEL = "anthropic/glm-5.3"
TEMPERATURE = 0.0
SCRIPTED_GREETING = "Hi! How can I help you today?"  # constant in the benchmark's orchestrator, not a model call


def check_pin(bench_dir: Path) -> None:
    head = subprocess.run(["git", "-C", str(bench_dir), "rev-parse", "HEAD"],
                          capture_output=True, text=True)
    if head.returncode != 0 or head.stdout.strip() != BENCH_PIN:
        raise SystemExit(f"benchmark checkout is not at pin {BENCH_PIN}: {head.stdout.strip() or head.stderr.strip()}")


def _tau2():
    """Import tau2 lazily so list/draw/--help work without the benchmark's venv."""
    import litellm  # noqa: F401
    from tau2.config import LLM_CACHE_ENABLED
    if LLM_CACHE_ENABLED:
        raise SystemExit("tau2 LLM cache is enabled; a cached rerun would measure the cache. Refusing.")
    import litellm as _l
    if getattr(_l, "cache", None) is not None:
        raise SystemExit("litellm.cache is set; refusing to run with a response cache.")
    return __import__("tau2")


def list_all_tasks(bench_dir: str) -> list[str]:
    _tau2()
    from tau2.run import get_tasks
    tasks = get_tasks(DOMAIN, task_split_name="base") if _has_split("base") else get_tasks(DOMAIN)
    return sorted(t.id for t in tasks)


def _has_split(name: str) -> bool:
    try:
        from tau2.runner import load_task_splits
        return name in (load_task_splits(DOMAIN) or {})
    except Exception:
        return False


def _usage_from_messages(messages, role_of) -> dict[str, dict]:
    """Sum the per-message usage dicts by role. tau2 text mode records only
    prompt_tokens and completion_tokens: the cached count is not reported, so it
    stays None (UNKNOWN in the ledger), never 0."""
    acc: dict[str, dict] = {}
    for i, m in enumerate(messages or []):
        role = role_of(m)
        if role is None:
            continue
        # The benchmark opens every conversation with a fixed greeting that no
        # model produced: it has no usage because it was never a call.
        if i == 0 and getattr(m, "usage", None) is None and getattr(m, "content", None) == SCRIPTED_GREETING:
            continue
        a = acc.setdefault(role, {"input": 0, "output": 0, "calls": 0, "missing": 0})
        u = getattr(m, "usage", None)
        a["calls"] += 1
        if not u or u.get("prompt_tokens") is None or u.get("completion_tokens") is None:
            a["missing"] += 1
            continue
        a["input"] += int(u["prompt_tokens"])
        a["output"] += int(u["completion_tokens"])
    return acc


def run_plain(bench_dir: str, task_id: str, out_dir: str, arm_config: dict) -> TaskResult:
    check_pin(Path(bench_dir))
    _tau2()
    from tau2.data_model.simulation import TextRunConfig
    from tau2.run import get_tasks, run_single_task

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    agent_model = arm_config.get("agent_model", DEFAULT_AGENT_MODEL)
    user_model = arm_config.get("user_model", DEFAULT_USER_MODEL)
    cfg = TextRunConfig(
        domain=DOMAIN, agent="llm_agent", user="user_simulator",
        llm_agent=agent_model, llm_args_agent={"temperature": TEMPERATURE},
        llm_user=user_model, llm_args_user={"temperature": TEMPERATURE},
        retrieval_config=RETRIEVER, num_trials=1, task_ids=[task_id],
        seed=int(arm_config.get("seed", 0)), auto_review=False,
    )
    task = get_tasks(DOMAIN, task_ids=[task_id])[0]
    t0 = time.monotonic()
    try:
        sim = run_single_task(cfg, task, seed=int(arm_config.get("seed", 0)))
    except Exception as exc:  # noqa: BLE001 - an infrastructure crash is no_verdict
        return TaskResult(task_id=task_id, verdict=None,
                          reason=f"harness raised {type(exc).__name__}: {str(exc)[:200]}",
                          wall_seconds=time.monotonic() - t0)
    wall = time.monotonic() - t0
    (out / f"{task_id}.sim.json").write_text(sim.model_dump_json(indent=1))
    ri = sim.reward_info
    if ri is None or ri.reward is None:
        return TaskResult(task_id=task_id, verdict=None, wall_seconds=wall,
                          reason=f"no reward_info (termination {sim.termination_reason})")
    usage = _usage_from_messages(
        sim.messages, lambda m: {"assistant": "agent", "user": "user_sim"}.get(getattr(m, "role", None)))
    routes = []
    for role, model in (("agent", agent_model), ("user_sim", user_model)):
        a = usage.get(role)
        reported = a is not None and a["calls"] > 0 and a["missing"] == 0
        routes.append(RouteUsage(
            route="plan-router:litellm", model=model.split("/", 1)[-1], role=role,
            input_tokens=a["input"] if reported else None,
            output_tokens=a["output"] if reported else None,
            cached_tokens=None,  # tau2 text mode does not record cached tokens
            calls=a["calls"] if a else None))
    verdict = "solved" if ri.reward >= 1.0 else "failed"
    return TaskResult(
        task_id=task_id, verdict=verdict, wall_seconds=wall, routes=routes,
        reason=f"reward {ri.reward}; termination {sim.termination_reason}",
        extra={"termination_reason": str(sim.termination_reason), "reward": ri.reward,
               "reward_basis": [str(b) for b in (ri.reward_basis or [])],
               "messages": len(sim.messages or [])})


def _result_json(res: TaskResult) -> dict:
    return {
        "task_id": res.task_id, "verdict": res.verdict, "reason": res.reason,
        "attempts": res.attempts, "wall_seconds": res.wall_seconds,
        "contaminated": res.contaminated, "extra": res.extra,
        "routes": [r.__dict__ for r in res.routes],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("list-tasks", "draw", "plain"):
        p = sub.add_parser(name)
        p.add_argument("--bench-dir", required=True)
        if name == "draw":
            p.add_argument("--seed", type=int, required=True)
            p.add_argument("--n", type=int, required=True)
        if name == "plain":
            p.add_argument("--task-id", required=True)
            p.add_argument("--out-dir", required=True)
            p.add_argument("--seed", type=int, default=0)
            p.add_argument("--agent-model", default=DEFAULT_AGENT_MODEL)
            p.add_argument("--user-model", default=DEFAULT_USER_MODEL)
    a = ap.parse_args(argv)
    check_pin(Path(a.bench_dir))
    if a.cmd == "list-tasks":
        print(json.dumps({"tasks": list_all_tasks(a.bench_dir)}))
    elif a.cmd == "draw":
        ids = list_all_tasks(a.bench_dir)
        print(json.dumps({"seed": a.seed, "n": a.n, "universe": len(ids),
                          "tasks": ledger.draw(a.seed, ids, a.n)}))
    else:
        res = run_plain(a.bench_dir, a.task_id, a.out_dir,
                        {"agent_model": a.agent_model, "user_model": a.user_model, "seed": a.seed})
        print(json.dumps(_result_json(res)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
