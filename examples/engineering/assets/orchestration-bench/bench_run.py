#!/usr/bin/env python3
"""Deterministic steps of the orchestration-bench score, one command per `cli` sheet.

    select  --bench-dir D --seed S --n N --arm A --ws W
            draws the task list, checks the benchmark pin, clears every marker
    open    --bench-dir D --ws W [--review]
            takes the next task off the list; arms b and c get an open environment
    plain   --bench-dir D --ws W    arm a: the benchmark's own plain agent
    attempt --ws W                  arm b: count one attempt at the current task
    settle  --ws W                  arm c: ends the worker/reviewer loop for this task
            when the conversation ended and no ticket is pending
    grade   --ws W                  closes the current task into results/<task>.json
    check   --ws W --what W     exit 0 only when the named outcome is on disk
            (selected, opened, result, ended, no-pending, gated)
    gate    --ws W
            appends one row per task to the ledger, or refuses

Runs under the benchmark's Python. All state is files in W. A step that did not
run leaves no file and the gate refuses on the missing file; nothing is inferred.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ledger  # noqa: E402
import tau2_adapter as T  # noqa: E402

ARMS = ("a", "b", "c")
# The ledger label of a run. Arm d is arm c conducted by a small model: the job runs as c,
# the rows say d.
LABELS = ("a", "b", "c", "d")
MARKERS = ("tasks-done.txt", "inner-done.txt", "gate-passed.txt")
AGENT_MODEL = {"a": "anthropic/glm-5.4", "b": "anthropic/glm-5.4"}
# Text that, found in a worker's captured output, means the worker read the answers.
CONTAMINATION = re.compile(r"tasks\.json|evaluation_criteria|tau2-bench/data|/data/tau2/")


def _read(ws: Path, name: str):
    return json.loads((ws / name).read_text())


def _write(ws: Path, name: str, obj) -> None:
    (ws / name).write_text(json.dumps(obj, indent=1))


def cmd_select(a) -> dict:
    ws = Path(a.ws)
    if a.arm not in ARMS:
        raise SystemExit(f"arm must be one of {ARMS}, got {a.arm!r}")
    T.check_pin(Path(a.bench_dir))
    universe = T.list_all_tasks(a.bench_dir)
    tasks = ledger.draw(a.seed, universe, a.n)
    ws.mkdir(parents=True, exist_ok=True)
    for m in MARKERS:
        (ws / m).unlink(missing_ok=True)
    for stale in (ws / "results", ws / "tasks"):
        if stale.exists():
            for f in stale.rglob("*"):
                if f.is_file():
                    f.unlink()
    (ws / "results").mkdir(exist_ok=True)
    (ws / "tasks").mkdir(exist_ok=True)
    (ws / "task_idx.txt").write_text("0")
    (ws / "arm.txt").write_text(a.arm)
    label = a.label or a.arm
    if label not in LABELS or (label == "d" and a.arm != "c"):
        raise SystemExit(f"label {label!r} does not fit arm {a.arm!r}")
    (ws / "label.txt").write_text(label)
    _write(ws, "tasklist.json", {"seed": a.seed, "n": a.n, "universe": len(universe), "tasks": tasks,
                                 "bench_pin": T.BENCH_PIN, "retriever": T.RETRIEVER,
                                 "ledger": a.ledger, "run_id": a.run_id})
    # The score's validations run a fixed command; this script holds the resolved
    # interpreter and assets path so no validation needs a template.
    (ws / "check.sh").write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{Path(__file__).resolve()}" check --ws "{ws.resolve()}" --what "$1"\n')
    return_info = {"arm": a.arm}
    return {**return_info, "tasks": tasks, "universe": len(universe)}


def cmd_open(a) -> dict:
    ws = Path(a.ws)
    tl = _read(ws, "tasklist.json")
    arm = (ws / "arm.txt").read_text().strip()
    idx = int((ws / "task_idx.txt").read_text())
    if idx >= len(tl["tasks"]):
        raise SystemExit("open ran past the task list; the loop should have ended")
    task_id = tl["tasks"][idx]
    (ws / "task_idx.txt").write_text(str(idx + 1))
    (ws / "inner-done.txt").unlink(missing_ok=True)
    (ws / "contaminated.txt").unlink(missing_ok=True)
    if arm != "c":
        (ws / "inner-done.txt").write_text("not arm c\n")  # ends the skipped worker loop at once
    cur = {"task_id": task_id, "index": idx, "opened_at": time.time(), "arm": arm}
    _write(ws, "current.json", cur)
    out = {"task_id": task_id, "index": idx + 1, "of": len(tl["tasks"]), "arm": arm}
    if arm in ("b", "c"):
        import bx2_env as E
        ns = argparse.Namespace(bench_dir=a.bench_dir, task_id=task_id, workdir=str(ws / "tasks" / task_id),
                                seed=tl["seed"], agent_model=AGENT_MODEL["b"], user_model=T.DEFAULT_USER_MODEL,
                                review=(arm == "c"))
        out["env"] = E.cmd_open(ns)
    if idx + 1 == len(tl["tasks"]):
        out["last"] = True
    return out


def cmd_plain(a) -> dict:
    ws = Path(a.ws)
    tl = _read(ws, "tasklist.json")
    cur = _read(ws, "current.json")
    res = T.run_plain(a.bench_dir, cur["task_id"], str(ws / "tasks" / cur["task_id"]),
                      {"agent_model": AGENT_MODEL["a"], "user_model": T.DEFAULT_USER_MODEL, "seed": tl["seed"]})
    out = T._result_json(res)
    # The sheet that started this step is a model call too (a cli sheet cannot reach the
    # router); its usage is not reported to the score, so it is recorded as UNKNOWN.
    out["routes"].append({"route": "marianne:claude-code", "model": "glm-5.3-flash", "role": "launcher",
                          "input_tokens": None, "output_tokens": None, "cached_tokens": None, "calls": None})
    _write(ws, f"results/{cur['task_id']}.json", out)
    return {"task_id": cur["task_id"], "verdict": res.verdict}


def _count(f: Path) -> int:
    return int(f.read_text()) if f.exists() else 0


def _audit_contamination(ws: Path, task_id: str) -> bool:
    """True when a worker's captured output names the benchmark's answer files."""
    for name in ("stdout-b.txt", "stdout-c.txt"):
        f = ws / name
        if f.exists() and CONTAMINATION.search(f.read_text(errors="replace")):
            return True
    return False


def _bump(ws: Path, task_id: str) -> int:
    f = ws / "tasks" / task_id / "attempts.txt"
    n = (int(f.read_text()) if f.exists() else 0) + 1
    f.write_text(str(n))
    return n


def cmd_attempt(a) -> dict:
    ws = Path(a.ws)
    cur = _read(ws, "current.json")
    return {"task_id": cur["task_id"], "attempt": _bump(ws, cur["task_id"])}


def cmd_settle(a) -> dict:
    ws = Path(a.ws)
    cur = _read(ws, "current.json")
    _bump(ws, cur["task_id"])  # one pass of the worker and reviewer loop
    wd = ws / "tasks" / cur["task_id"]
    if _audit_contamination(ws, cur["task_id"]):
        (ws / "contaminated.txt").write_text("1\n")
    import bx2_env as E
    pending = [t for t in E._tickets(wd) if t["status"] == "PENDING_REVIEW"]
    ended = (wd / "ended.json").exists()
    if ended and not pending:
        (ws / "inner-done.txt").write_text("done\n")
    return {"task_id": cur["task_id"], "ended": ended, "pending": len(pending),
            "inner_done": (ws / "inner-done.txt").exists()}


def cmd_grade(a) -> dict:
    ws = Path(a.ws)
    tl = _read(ws, "tasklist.json")
    cur = _read(ws, "current.json")
    arm, task_id = cur["arm"], cur["task_id"]
    done = ws / "results" / f"{task_id}.json"
    if arm in ("b", "c"):
        import bx2_env as E
        wd = ws / "tasks" / task_id
        pending = [x for x in E._tickets(wd) if x["status"] == "PENDING_REVIEW"] if arm == "c" else []
        fin = E.cmd_finish(argparse.Namespace(workdir=str(wd)))
        if pending:
            fin["verdict"] = None  # the pass cap ended with a write still waiting: no verdict
            fin["termination"] = f"{fin['termination']}; {len(pending)} ticket(s) still pending at the cap"
        us = fin["user_sim"]
        # The agent seats ran as Marianne sheets: the harness reports no token counts to the
        # score, so they are recorded as unreported (None), never 0.
        role = "agent" if arm == "b" else "worker"
        routes = [{"route": "marianne:claude-code" if arm == "b" else "marianne:class-fast/review",
                   "model": "glm-5.4" if arm == "b" else "class:fast+review", "role": role,
                   "input_tokens": None, "output_tokens": None, "cached_tokens": None}]
        routes.append({"route": "plan-router:litellm", "model": us["model"].split("/", 1)[-1], "role": "user_sim",
                       "input_tokens": us["input_tokens"], "output_tokens": us["output_tokens"],
                       "cached_tokens": None})
        _write(ws, f"results/{task_id}.json", {
            "task_id": task_id, "verdict": fin["verdict"], "reason": f"reward {fin['reward']}; termination {fin['termination']}",
            "attempts": max(1, _count(wd / "attempts.txt")), "wall_seconds": time.time() - cur["opened_at"],
            "contaminated": _audit_contamination(ws, task_id) or (ws / "contaminated.txt").exists(),
            "extra": {"termination_reason": fin["termination"], "reward": fin["reward"],
                      "tool_calls": fin["tool_calls"], "messages": fin["messages"],
                      "median_call_replay_s": fin["median_call_replay_s"]},
            "routes": routes})
    elif not done.exists():
        _write(ws, f"results/{task_id}.json", {
            "task_id": task_id, "verdict": None, "reason": "plain step left no result", "attempts": 1,
            "wall_seconds": None, "contaminated": False, "extra": {}, "routes": []})
    if cur["index"] + 1 == len(tl["tasks"]):
        (ws / "tasks-done.txt").write_text("done\n")
    return {"task_id": task_id, "graded": True}


def cmd_check(a) -> dict:
    """An outcome check for the score's validations: exit 0 only when the fact is on disk."""
    ws = Path(a.ws)
    ok, why = False, ""
    try:
        if a.what == "selected":
            tl = _read(ws, "tasklist.json")
            ok = len(tl["tasks"]) == tl["n"] and (ws / "arm.txt").read_text().strip() in ARMS
        else:
            cur = _read(ws, "current.json")
            tid = cur["task_id"]
            if a.what == "opened":
                ok = int((ws / "task_idx.txt").read_text()) == cur["index"] + 1
            elif a.what == "result":
                r = _read(ws, f"results/{tid}.json")
                ok = r["task_id"] == tid and "verdict" in r
            elif a.what == "ended":
                ok = (ws / "tasks" / tid / "ended.json").exists()
            elif a.what == "no-pending":
                import bx2_env as E
                ok = not [x for x in E._tickets(ws / "tasks" / tid) if x["status"] == "PENDING_REVIEW"]
            elif a.what == "gated":
                tl = _read(ws, "tasklist.json")
                rows = [r for r in ledger.read_rows(tl["ledger"]) if r["run_id"] == tl["run_id"]]
                ok = (ws / "gate-passed.txt").exists() and sorted(r["task_id"] for r in rows) == sorted(tl["tasks"])
    except (OSError, KeyError, ValueError, ledger.LedgerError) as exc:
        why = f"{type(exc).__name__}"
    if not ok:
        raise SystemExit(f"check {a.what} failed {why}".strip())
    return {"check": a.what, "ok": True}


def cmd_gate(a) -> dict:
    ws = Path(a.ws)
    tl = _read(ws, "tasklist.json")
    arm = (ws / "arm.txt").read_text().strip()
    label = (ws / "label.txt").read_text().strip() if (ws / "label.txt").exists() else arm
    errors = []
    if not (ws / "tasks-done.txt").exists():
        errors.append("tasks-done.txt is missing: the task loop did not run to its end")
    results = sorted((ws / "results").glob("*.json")) if (ws / "results").exists() else []
    if not results:
        errors.append("results/ is empty: the benchmark did not run")
    if errors:
        raise SystemExit("gate refuses: " + "; ".join(errors))
    config = {"arm": label, "agent_model": AGENT_MODEL.get(arm, "class:fast+review"),
              "user_model": T.DEFAULT_USER_MODEL, "temperature": T.TEMPERATURE, "k": 1,
              "max_steps": 200, "max_errors": 10, "mode": "text", "domain": T.DOMAIN}
    rows = []
    for task_id in tl["tasks"]:
        f = ws / "results" / f"{task_id}.json"
        r = json.loads(f.read_text()) if f.exists() else {
            "verdict": None, "reason": "no result file for this task", "attempts": 0,
            "wall_seconds": None, "contaminated": False, "extra": {}, "routes": []}
        if label == "d" and r["routes"]:
            # The conductor ran once for the whole job: its usage is not split by task, and the
            # harness gives the score no counts. Recorded as unreported on every row.
            r["routes"] = r["routes"] + [{"route": "marianne:class-fast", "model": "class:fast",
                                          "role": "conductor", "input_tokens": None,
                                          "output_tokens": None, "cached_tokens": None}]
        rows.append(ledger.make_row(
            run_id=tl["run_id"], benchmark=T.NAME, bench_pin=T.BENCH_PIN, retriever=T.RETRIEVER, seed=tl["seed"],
            task_id=task_id, arm=label, config=config, verdict=r["verdict"], reason=r["reason"],
            attempts=r["attempts"], wall_seconds=r["wall_seconds"], routes=r["routes"],
            contaminated=r["contaminated"], extra=r["extra"]))
    ledger.append_run(tl["ledger"], rows, tl["tasks"])
    for m in MARKERS[:2]:
        (ws / m).unlink(missing_ok=True)  # the gate clears the markers it read
    (ws / "gate-passed.txt").write_text("ok\n")
    return {"rows_appended": len(rows), "arm": arm,
            "verdicts": {t["task_id"]: t["verdict"] for t in rows}}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for n in ("select", "open", "plain", "attempt", "settle", "grade", "check", "gate"):
        p = sub.add_parser(n)
        p.add_argument("--ws", required=True)
        if n in ("select", "open", "plain"):
            p.add_argument("--bench-dir", required=True)
        if n == "select":
            p.add_argument("--seed", type=int, required=True)
            p.add_argument("--n", type=int, required=True)
            p.add_argument("--arm", required=True)
            p.add_argument("--label", default="")
            p.add_argument("--ledger", required=True)
            p.add_argument("--run-id", required=True)
        if n == "check":
            p.add_argument("--what", required=True)

    a = ap.parse_args(argv)
    out = {"select": cmd_select, "open": cmd_open, "plain": cmd_plain, "attempt": cmd_attempt, "settle": cmd_settle, "grade": cmd_grade, "check": cmd_check, "gate": cmd_gate}[a.cmd](a)
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
