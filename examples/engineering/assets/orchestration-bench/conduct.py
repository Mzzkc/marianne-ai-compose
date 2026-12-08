#!/usr/bin/env python3
"""Arm d helper: prepare, check and gate for the conducted run.

    prepare --ws W --child-id ID --run-id R --ledger L --n N
    check   --ws W --what prepared|child-ran
    finish  --ws W

Arm d is arm c (small workers, one stronger reviewer) with a small model as the
conductor. The conductor submits the arm c score as a child job; this helper only
holds the facts the gates read. It never calls a model.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ledger  # noqa: E402

MARKERS = ("conductor-done.txt", "gate-passed.txt")


def _plan(ws: Path) -> dict:
    return json.loads((ws / "conduct.json").read_text())


def _child_rows(plan: dict) -> list:
    try:
        rows = ledger.read_rows(plan["ledger"])
    except (OSError, ledger.LedgerError):
        return []
    return [r for r in rows if r["run_id"] == plan["run_id"] and r["arm"] == "d"]


def cmd_prepare(a) -> dict:
    ws = Path(a.ws)
    ws.mkdir(parents=True, exist_ok=True)
    for m in MARKERS:
        (ws / m).unlink(missing_ok=True)  # a stale marker from an earlier run must not pass this one
    plan = {"child_id": a.child_id, "run_id": a.run_id, "ledger": a.ledger, "n": a.n}
    (ws / "conduct.json").write_text(json.dumps(plan))
    # The score's validations run a fixed command; this script holds the resolved paths.
    (ws / "check.sh").write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{Path(__file__).resolve()}" check --ws "{ws.resolve()}" --what "$1"\n')
    return {"prepared": True, **plan}


def cmd_check(a) -> dict:
    ws = Path(a.ws)
    ok, why = False, ""
    try:
        if a.what == "prepared":
            ok = _plan(ws)["n"] > 0
        elif a.what == "gated":
            ok = (ws / "gate-passed.txt").exists()
        elif a.what == "child-ran":
            plan = _plan(ws)
            # The child's own gate wrote the rows; "the conductor said it finished" is not evidence.
            ok = (ws / "conductor-done.txt").exists() and len(_child_rows(plan)) == plan["n"]
            if not ok:
                why = "the child job left no complete set of arm d rows"
    except (OSError, KeyError, ValueError) as exc:
        why = type(exc).__name__
    if not ok:
        raise SystemExit(f"check {a.what} failed {why}".strip())
    return {"check": a.what, "ok": True}


def cmd_finish(a) -> dict:
    ws = Path(a.ws)
    plan = _plan(ws)
    rows = _child_rows(plan)
    if len(rows) != plan["n"]:
        raise SystemExit(f"gate refuses: {len(rows)} arm d rows for run {plan['run_id']}, expected {plan['n']}; the child did not run to its end")
    (ws / "conductor-done.txt").unlink(missing_ok=True)  # the gate clears the marker it read
    (ws / "gate-passed.txt").write_text("ok\n")
    return {"rows": len(rows), "verdicts": {r["task_id"]: r["verdict"] for r in rows}}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for n in ("prepare", "check", "finish"):
        p = sub.add_parser(n)
        p.add_argument("--ws", required=True)
    sub.choices["prepare"].add_argument("--child-id", required=True)
    sub.choices["prepare"].add_argument("--run-id", required=True)
    sub.choices["prepare"].add_argument("--ledger", required=True)
    sub.choices["prepare"].add_argument("--n", type=int, required=True)
    sub.choices["check"].add_argument("--what", required=True)
    a = ap.parse_args(argv)
    out = {"prepare": cmd_prepare, "check": cmd_check, "finish": cmd_finish}[a.cmd](a)
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
