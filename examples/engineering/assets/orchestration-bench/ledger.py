#!/usr/bin/env python3
"""Append-only, versioned ledger for the orchestration benchmark.

One JSON line per task per arm. The writer holds four rules, each pinned by a
control in selftest_ledger.py:

* A token count is a non-negative integer or the string "UNKNOWN". A route that
  reports nothing is UNKNOWN. A missing value never becomes 0, and a sum that
  contains an UNKNOWN is UNKNOWN. An explicit 0 stays 0.
* A task with no verdict is written as ``no_verdict``. It counts as a failure in
  every denominator. A row set that does not cover exactly the task list is
  refused, so a task cannot vanish from a run.
* Two rows are comparable when their comparison key is equal: benchmark, pin,
  retriever, seed, task id, arm and a hash of the arm's configuration. Wall
  time, tokens, timestamps and run ids are volatile and never part of the key.
* The file is append-only. An append never rewrites a byte already there, and a
  file that holds another schema version or a torn last line is refused.

Standard library only. ``input_tokens`` means fresh (uncached) input; cached
input is counted in ``cached_tokens`` and never twice.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Iterable

SCHEMA_VERSION = 1
UNKNOWN = "UNKNOWN"
VERDICTS = ("solved", "failed", "no_verdict")
USER_SIM_ROLE = "user_sim"  # a treatment, shown per row but outside the arm total
LAUNCHER_ROLE = "launcher"  # a sheet that only starts the harness: shown, outside the arm total
OUTSIDE_ARM_ROLES = (USER_SIM_ROLE, LAUNCHER_ROLE)
TOKEN_CLASSES = ("input", "output", "cached")

# Shadow credits per 10,000 tokens: (fresh input, cached input, output). Published
# plan formula of the GLM coding plan; a model not listed here has UNKNOWN credits.
CREDIT_RATES: dict[str, tuple[float, float, float]] = {
    "glm-5.4": (4.6, 1.1, 16.0),
    "glm-5.3": (6.9, 1.7, 24.0),
    "glm-5.3-flash": (1.15, 0.28, 4.0),
}


class LedgerError(ValueError):
    """The ledger refuses a write or a read; the message names the rule."""


def _tok_checked(value: Any) -> int | str:
    if value == UNKNOWN and isinstance(value, str):
        return UNKNOWN
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise LedgerError(f"token count must be a non-negative integer or UNKNOWN, got {value!r}")
    return value


def _tok(value: Any) -> int | str:
    # MUTATION_SITE: missing count stays UNKNOWN
    if value is None:
        return UNKNOWN
    return _tok_checked(value)


def sum_tokens(values: Iterable[Any]) -> int | str:
    """Sum counts; any UNKNOWN (or an empty list) makes the sum UNKNOWN."""
    vals = list(values)
    if not vals or any(v == UNKNOWN and isinstance(v, str) for v in vals):
        return UNKNOWN
    return sum(int(v) for v in vals)


def _sum_credits(values: Iterable[Any]) -> float | str:
    vals = list(values)
    if not vals or any(isinstance(v, str) for v in vals):
        return UNKNOWN
    return float(sum(vals))


def route_credits(model: str, tokens: dict[str, int | str]) -> float | str:
    """Shadow credits for one route; UNKNOWN unless all three classes are known."""
    rate = CREDIT_RATES.get(model)
    if rate is None or any(isinstance(tokens[c], str) for c in TOKEN_CLASSES):
        return UNKNOWN
    r_in, r_cached, r_out = rate
    return (tokens["input"] * r_in + tokens["cached"] * r_cached + tokens["output"] * r_out) / 10000.0


def _norm_route(route: dict[str, Any]) -> dict[str, Any]:
    for need in ("route", "model", "role"):
        if not route.get(need):
            raise LedgerError(f"route entry is missing {need!r}: {route!r}")
    tokens = {
        "input": _tok(route.get("input_tokens")),
        "output": _tok(route.get("output_tokens")),
        "cached": _tok(route.get("cached_tokens")),
    }
    return {
        "route": route["route"],
        "model": route["model"],
        "role": route["role"],
        "input_tokens": tokens["input"],
        "output_tokens": tokens["output"],
        "cached_tokens": tokens["cached"],
        "credits_shadow": route_credits(route["model"], tokens),
    }


def config_sha(config: dict[str, Any]) -> str:
    blob = json.dumps(config, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def draw(seed: int, task_ids: Iterable[str], n: int) -> list[str]:
    """Seeded draw independent of input order: sha256(f"{seed}:{task_id}") order, first n."""
    ids = sorted(set(task_ids))
    if not 1 <= n <= len(ids):
        raise LedgerError(f"cannot draw {n} of {len(ids)} tasks")
    ranked = sorted(ids, key=lambda t: (hashlib.sha256(f"{seed}:{t}".encode()).hexdigest(), t))
    return ranked[:n]


def make_row(
    *,
    run_id: str,
    benchmark: str,
    bench_pin: str,
    retriever: str,
    seed: int,
    task_id: str,
    arm: str,
    config: dict[str, Any],
    verdict: str | None,
    reason: str = "",
    attempts: int = 1,
    wall_seconds: float | None = None,
    routes: list[dict[str, Any]] | None = None,
    contaminated: bool = False,
    sheet_wall_seconds: float | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if verdict is None:
        verdict = "no_verdict"
    if verdict not in VERDICTS:
        raise LedgerError(f"verdict must be one of {VERDICTS}, got {verdict!r}")
    if verdict == "no_verdict" and not reason:
        reason = "no verdict was produced"
    norm = [_norm_route(r) for r in (routes or [])]
    arm_routes = [r for r in norm if r["role"] not in OUTSIDE_ARM_ROLES]
    totals = {
        "input": sum_tokens(r["input_tokens"] for r in arm_routes),
        "output": sum_tokens(r["output_tokens"] for r in arm_routes),
        "cached": sum_tokens(r["cached_tokens"] for r in arm_routes),
    }
    row = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "benchmark": benchmark,
        "bench_pin": bench_pin,
        "retriever": retriever,
        "seed": seed,
        "task_id": task_id,
        "arm": arm,
        "config": config,
        "config_sha": config_sha(config),
        "verdict": verdict,
        "verdict_reason": reason,
        "contaminated": bool(contaminated),
        "attempts": attempts,
        "wall_seconds": UNKNOWN if wall_seconds is None else wall_seconds,
        "sheet_wall_seconds": UNKNOWN if sheet_wall_seconds is None else sheet_wall_seconds,
        "routes": norm,
        "tokens_arm_total": totals,
        "credits_arm_total": _sum_credits(r["credits_shadow"] for r in arm_routes),
        "credits_basis": "shadow: plan formula, only when input, cached and output are all known",
    }
    if extra:
        row["extra"] = extra
    return row


def comparison_key(row: dict[str, Any]) -> tuple:
    return (row["benchmark"], row["bench_pin"], row["retriever"], row["seed"],
            row["task_id"], row["arm"], row["config_sha"])


def comparable(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return comparison_key(a) == comparison_key(b)


def read_rows(path: Path | str) -> list[dict[str, Any]]:
    path = Path(path)
    if not path.exists():
        return []
    data = path.read_bytes()
    if data and not data.endswith(b"\n"):
        raise LedgerError(f"{path.name}: last line has no newline (torn write); refusing to read past it")
    rows = []
    for no, line in enumerate(data.decode().splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise LedgerError(f"{path.name}:{no}: not JSON ({exc})") from exc
        if row.get("schema_version") != SCHEMA_VERSION:
            raise LedgerError(
                f"{path.name}:{no}: schema_version {row.get('schema_version')!r}, this writer reads {SCHEMA_VERSION}")
        rows.append(row)
    return rows


def append_run(path: Path | str, rows: list[dict[str, Any]], task_ids: list[str]) -> None:
    """Append one run: exactly one row per task of the list, or nothing at all."""
    path = Path(path)
    if not rows:
        raise LedgerError("refusing an empty run: a run that wrote no rows did not run")
    runs = {r["run_id"] for r in rows}
    if len(runs) != 1:
        raise LedgerError(f"one run per append, got run ids {sorted(runs)}")
    keys = [comparison_key(r) for r in rows]
    if len(set(keys)) != len(keys):
        raise LedgerError("duplicate comparison key inside one run")
    wanted = sorted(task_ids)
    got = sorted(r["task_id"] for r in rows)
    if got != wanted:
        missing = sorted(set(wanted) - set(got))
        extra = sorted(set(got) - set(wanted))
        raise LedgerError(f"rows do not cover the task list: missing {missing}, unexpected {extra}")
    for r in rows:
        if r.get("schema_version") != SCHEMA_VERSION:
            raise LedgerError(f"row schema_version {r.get('schema_version')!r} != {SCHEMA_VERSION}")
    existing = read_rows(path)  # refuses a foreign schema version or a torn line
    if any(e["run_id"] in runs for e in existing):
        raise LedgerError(f"run_id {sorted(runs)[0]!r} is already in the ledger")
    payload = "".join(json.dumps(r, sort_keys=True, separators=(",", ":")) + "\n" for r in rows).encode()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)


def summarize(rows: list[dict[str, Any]], arm: str) -> dict[str, Any]:
    """Aggregate one arm. no_verdict stays in the denominator; UNKNOWN poisons sums."""
    mine = [r for r in rows if r["arm"] == arm]
    clean = [r for r in mine if not r.get("contaminated")]
    solved = sum(1 for r in clean if r["verdict"] == "solved")
    failed = sum(1 for r in clean if r["verdict"] == "failed")
    no_verdict = sum(1 for r in clean if r["verdict"] == "no_verdict")
    contaminated = len(mine) - len(clean)
    credits = _sum_credits(r["credits_arm_total"] for r in mine)
    if credits == UNKNOWN or solved == 0:
        per_solved: float | str = UNKNOWN
    else:
        per_solved = credits / solved
    walls = [r["wall_seconds"] for r in mine]
    return {
        "arm": arm,
        "tasks": len(mine),
        "solved": solved,
        "failed": failed,
        "no_verdict": no_verdict,
        "contaminated": contaminated,
        "solve_rate": (solved / len(mine)) if mine else UNKNOWN,
        "tokens_total": {c: sum_tokens(r["tokens_arm_total"][c] for r in mine) for c in TOKEN_CLASSES},
        "credits_total": credits,
        "cost_per_solved": per_solved,
        "wall_seconds_total": UNKNOWN if not walls or any(isinstance(w, str) for w in walls) else sum(walls),
        "attempts_total": sum(r["attempts"] for r in mine),
    }


def _cli() -> int:
    import argparse
    import sys

    ap = argparse.ArgumentParser(description="Summarize a bench ledger")
    ap.add_argument("ledger")
    ap.add_argument("--arm", action="append")
    args = ap.parse_args()
    rows = read_rows(args.ledger)
    arms = args.arm or sorted({r["arm"] for r in rows})
    for arm in arms:
        json.dump(summarize(rows, arm), sys.stdout, indent=2, sort_keys=True)
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
