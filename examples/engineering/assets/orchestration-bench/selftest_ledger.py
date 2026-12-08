#!/usr/bin/env python3
"""Self-test for the orchestration-bench ledger writer.

Run:  python selftest_ledger.py            # test ledger.py beside this file
      python selftest_ledger.py --target P # test the ledger module at path P

Controls (one PASS line each):
  C1 an unknown token count stays UNKNOWN through write, read, totals, credits
  C2 a task with no verdict is written no_verdict, counts as a failure, and a
     row set that is missing a task of the list is refused
  C3 two runs of the same seed give the same ordered task list and the same
     comparison keys; another seed differs; a changed config is not comparable
  C4 an explicit 0 stays 0; a missing value never becomes 0
  C5 append-only: the file prefix is byte-identical after an append; a schema
     version mismatch is refused on read and on append
  C6 a duplicate comparison key inside one run is refused
  C7 a contaminated row stays in the ledger but is not counted as solved
Then a mutation control: a copy of the writer with the zero-coercion bug is
run through this same self-test and the self-test must FAIL on it.

Exit 0 only when every control and the mutation control pass.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(path: Path):
    spec = importlib.util.spec_from_file_location("ledger_under_test", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ledger_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def expect_refused(fn, what: str) -> None:
    try:
        fn()
    except Exception:  # any refusal counts; the message is checked by eye in -v
        return
    raise AssertionError(f"{what} was accepted, it must be refused")


def draw_ids() -> list[str]:
    return [f"task_{i:03d}" for i in range(1, 98)]


def base_config() -> dict:
    return {"arm": "a", "model": "glm-5.4", "temperature": 0.0, "max_steps": 200}


def row(L, task_id: str, *, arm: str = "a", seed: int = 7, run_id: str = "run1",
        verdict="solved", routes=None, config=None, **extra):
    cfg = base_config() if config is None else config
    cfg = dict(cfg, arm=arm)
    return L.make_row(
        run_id=run_id, benchmark="fake", bench_pin="pin0", retriever="bm25",
        seed=seed, task_id=task_id, arm=arm, config=cfg, verdict=verdict,
        reason=extra.pop("reason", ""), attempts=extra.pop("attempts", 1),
        wall_seconds=extra.pop("wall_seconds", 1.5),
        routes=routes if routes is not None else [
            {"route": "r1", "model": "glm-5.4", "role": "agent",
             "input_tokens": 100, "output_tokens": 50, "cached_tokens": 10}],
        **extra)


def c1(L, tmp: Path) -> None:
    unk = row(L, "task_001", routes=[
        {"route": "r1", "model": "glm-5.4", "role": "agent",
         "input_tokens": None, "output_tokens": 50, "cached_tokens": 10}])
    r0 = unk["routes"][0]
    assert r0["input_tokens"] == "UNKNOWN", r0
    assert unk["tokens_arm_total"]["input"] == "UNKNOWN", unk["tokens_arm_total"]
    assert unk["credits_arm_total"] == "UNKNOWN", unk["credits_arm_total"]
    path = tmp / "c1.jsonl"
    L.append_run(path, [unk], ["task_001"])
    back = L.read_rows(path)[0]
    assert back["routes"][0]["input_tokens"] == "UNKNOWN", back["routes"][0]
    assert back["tokens_arm_total"]["input"] == "UNKNOWN"
    s = L.summarize(L.read_rows(path), "a")
    assert s["tokens_total"]["input"] == "UNKNOWN", s
    assert s["credits_total"] == "UNKNOWN", s
    assert s["cost_per_solved"] == "UNKNOWN", s
    # a route that reports nothing at all: every count UNKNOWN, never 0
    none = row(L, "task_002", routes=[
        {"route": "r2", "model": "mystery", "role": "agent"}])
    assert none["routes"][0]["output_tokens"] == "UNKNOWN", none["routes"][0]
    # one UNKNOWN poisons a sum over known values, in both orders
    assert L.sum_tokens([1, "UNKNOWN", 3]) == "UNKNOWN"
    assert L.sum_tokens(["UNKNOWN", 1]) == "UNKNOWN"
    assert L.sum_tokens([1, 2, 3]) == 6
    # the user simulator is a treatment: shown, but outside the arm total
    mixed = row(L, "task_003", routes=[
        {"route": "r1", "model": "glm-5.4", "role": "agent",
         "input_tokens": 100, "output_tokens": 50, "cached_tokens": 10},
        {"route": "u1", "model": "glm-5.3", "role": "user_sim",
         "input_tokens": None, "output_tokens": None, "cached_tokens": None}])
    assert mixed["tokens_arm_total"]["input"] == 100, mixed["tokens_arm_total"]
    assert mixed["credits_arm_total"] != "UNKNOWN", mixed["credits_arm_total"]


def c2(L, tmp: Path) -> None:
    nov = row(L, "task_001", verdict=None, reason="harness crashed")
    assert nov["verdict"] == "no_verdict", nov["verdict"]
    assert nov["verdict_reason"] == "harness crashed"
    ok = row(L, "task_002", verdict="solved")
    bad = row(L, "task_003", verdict="failed")
    path = tmp / "c2.jsonl"
    L.append_run(path, [nov, ok, bad], ["task_001", "task_002", "task_003"])
    s = L.summarize(L.read_rows(path), "a")
    assert s["tasks"] == 3 and s["solved"] == 1, s
    assert s["failed"] == 1 and s["no_verdict"] == 1, s
    assert s["solve_rate"] == 1 / 3, s["solve_rate"]  # no_verdict stays in the denominator
    # a row set missing a task of the list is refused, and nothing is written
    path2 = tmp / "c2b.jsonl"
    expect_refused(lambda: L.append_run(path2, [ok, bad], ["task_001", "task_002", "task_003"]),
                   "a row set missing a task")
    assert not path2.exists() or path2.read_text() == "", "refused write left bytes behind"
    expect_refused(lambda: L.append_run(path2, [ok, bad], ["task_002"]),
                   "a row set with an extra task")
    expect_refused(lambda: row(L, "task_004", verdict="skipped"), "verdict 'skipped'")


def c3(L, tmp: Path) -> None:
    ids = draw_ids()
    a = L.draw(7, ids, 5)
    b = L.draw(7, list(reversed(ids)), 5)  # input order must not matter
    c = L.draw(8, ids, 5)
    assert a == b and len(a) == 5 and len(set(a)) == 5, (a, b)
    assert a != c, "another seed gave the same draw"
    run1 = [row(L, t, run_id="run1", wall_seconds=1.0) for t in a]
    run2 = [row(L, t, run_id="run2", wall_seconds=9.9,
                routes=[{"route": "r1", "model": "glm-5.4", "role": "agent",
                         "input_tokens": 7, "output_tokens": 7, "cached_tokens": 0}]) for t in b]
    k1 = [L.comparison_key(r) for r in run1]
    k2 = [L.comparison_key(r) for r in run2]
    assert k1 == k2, "same seed, same config: keys must be identical and in the same order"
    assert L.comparable(run1[0], run2[0]) is True
    other_cfg = dict(base_config(), temperature=0.7)
    r3 = row(L, a[0], run_id="run3", config=other_cfg)
    assert L.comparable(run1[0], r3) is False, "a changed config must not be comparable"
    r4 = row(L, a[0], run_id="run4", seed=8)
    assert L.comparable(run1[0], r4) is False, "a changed seed must not be comparable"
    # volatile fields are not part of the key
    assert run1[0]["wall_seconds"] != run2[0]["wall_seconds"]


def c4(L, tmp: Path) -> None:
    z = row(L, "task_001", routes=[
        {"route": "r1", "model": "glm-5.4", "role": "agent",
         "input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}])
    assert z["routes"][0]["input_tokens"] == 0, "an explicit 0 must stay 0"
    assert z["routes"][0]["input_tokens"] != "UNKNOWN"
    assert z["credits_arm_total"] == 0.0, z["credits_arm_total"]
    m = row(L, "task_002", routes=[{"route": "r1", "model": "glm-5.4", "role": "agent"}])
    for k in ("input_tokens", "output_tokens", "cached_tokens"):
        assert m["routes"][0][k] == "UNKNOWN", (k, m["routes"][0])
        assert m["routes"][0][k] != 0
    for bad in (-1, 1.5, True, "12", "unknown"):
        expect_refused(lambda b=bad: row(L, "task_003", routes=[
            {"route": "r1", "model": "glm-5.4", "role": "agent",
             "input_tokens": b, "output_tokens": 1, "cached_tokens": 1}]),
            f"token value {bad!r}")
    # solved with zero credits is a real zero cost, not a division error
    path = tmp / "c4.jsonl"
    L.append_run(path, [z], ["task_001"])
    assert L.summarize(L.read_rows(path), "a")["cost_per_solved"] == 0.0
    # solved == 0 gives UNKNOWN, never 0 and never ZeroDivisionError
    f = row(L, "task_009", verdict="failed")
    p2 = tmp / "c4b.jsonl"
    L.append_run(p2, [f], ["task_009"])
    assert L.summarize(L.read_rows(p2), "a")["cost_per_solved"] == "UNKNOWN"


def c5(L, tmp: Path) -> None:
    path = tmp / "c5.jsonl"
    r1 = row(L, "task_001", run_id="run1")
    L.append_run(path, [r1], ["task_001"])
    before = path.read_bytes()
    h0 = hashlib.sha256(before).hexdigest()
    r2 = row(L, "task_002", run_id="run2")
    L.append_run(path, [r2], ["task_002"])
    after = path.read_bytes()
    assert after.startswith(before), "append changed existing bytes"
    assert hashlib.sha256(after[:len(before)]).hexdigest() == h0
    assert len(L.read_rows(path)) == 2
    # a row with another schema version is refused on read ...
    foreign = tmp / "foreign.jsonl"
    d = json.loads(before.decode().splitlines()[0])
    d["schema_version"] = 99
    foreign.write_text(json.dumps(d) + "\n")
    expect_refused(lambda: L.read_rows(foreign), "reading schema_version 99")
    # ... and appending to a file that holds one is refused, bytes untouched
    size = foreign.stat().st_size
    expect_refused(lambda: L.append_run(foreign, [r1], ["task_001"]),
                   "appending onto schema_version 99")
    assert foreign.stat().st_size == size
    # a torn last line (no newline, half a row) is refused rather than glued onto
    torn = tmp / "torn.jsonl"
    torn.write_text(before.decode().splitlines()[0][:40])
    expect_refused(lambda: L.append_run(torn, [r2], ["task_002"]), "appending after a torn line")


def c6(L, tmp: Path) -> None:
    a = row(L, "task_001", run_id="runX")
    b = row(L, "task_001", run_id="runX", wall_seconds=3.0)
    path = tmp / "c6.jsonl"
    expect_refused(lambda: L.append_run(path, [a, b], ["task_001"]),
                   "a duplicate comparison key in one run")
    assert not path.exists() or path.read_text() == ""
    # the same key in a different run is exactly what comparable means: allowed
    L.append_run(path, [a], ["task_001"])
    L.append_run(path, [row(L, "task_001", run_id="runY")], ["task_001"])
    assert len(L.read_rows(path)) == 2
    # but the same run id appended twice is refused
    expect_refused(lambda: L.append_run(path, [a], ["task_001"]), "run_id appended twice")


def c7(L, tmp: Path) -> None:
    ok = row(L, "task_001", verdict="solved")
    dirty = row(L, "task_002", verdict="solved", contaminated=True)
    path = tmp / "c7.jsonl"
    L.append_run(path, [ok, dirty], ["task_001", "task_002"])
    rows = L.read_rows(path)
    assert len(rows) == 2 and rows[1]["contaminated"] is True
    s = L.summarize(rows, "a")
    assert s["solved"] == 1 and s["contaminated"] == 1 and s["tasks"] == 2, s


CONTROLS = [
    ("C1 unknown token count stays UNKNOWN", c1),
    ("C2 no verdict is a failure, a missing task is refused", c2),
    ("C3 same seed gives comparable rows, other seed or config does not", c3),
    ("C4 explicit 0 stays 0, a missing value never becomes 0", c4),
    ("C5 append-only, schema version and torn line refused", c5),
    ("C6 duplicate comparison key in one run refused", c6),
    ("C7 contaminated row kept, not counted as solved", c7),
]


def run_controls(target: Path) -> int:
    L = load(target)
    failed = 0
    for name, fn in CONTROLS:
        with tempfile.TemporaryDirectory() as td:
            try:
                fn(L, Path(td))
            except Exception as exc:  # noqa: BLE001 - report every control
                failed += 1
                print(f"FAIL {name}: {type(exc).__name__}: {exc}")
            else:
                print(f"PASS {name}")
    return failed


def mutation_control(target: Path) -> bool:
    """The zero-coercion bug must be caught. Returns True when the self-test fails on it."""
    src = target.read_text()
    marker = "MUTATION_SITE: missing count stays UNKNOWN"
    if marker not in src:
        print("FAIL mutation control: marker comment not found in the writer")
        return False
    lines = src.splitlines()
    out = []
    mutated = False
    for i, line in enumerate(lines):
        out.append(line)
        if marker in line and not mutated:
            # insert the bug on the next statement: a missing value becomes 0
            indent = line[: len(line) - len(line.lstrip())]
            out.append(f"{indent}return 0 if value is None else _tok_checked(value)")
            mutated = True
    with tempfile.TemporaryDirectory() as td:
        mut = Path(td) / "ledger.py"
        mut.write_text("\n".join(out) + "\n")
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--target", str(mut), "--no-mutation"],
            capture_output=True, text=True)
    if proc.returncode == 0:
        print("FAIL mutation control: the self-test passed on a writer that coerces None to 0")
        return False
    fails = [ln for ln in proc.stdout.splitlines() if ln.startswith("FAIL")]
    print(f"PASS mutation control: the zero-coercion writer is caught ({len(fails)} control(s) failed)")
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", default=str(HERE / "ledger.py"))
    ap.add_argument("--no-mutation", action="store_true")
    args = ap.parse_args()
    target = Path(args.target)
    if not target.is_file():
        print(f"FAIL: no writer at {target}")
        return 1
    failed = run_controls(target)
    if failed:
        print(f"SELFTEST FAIL ({failed} control(s))")
        return 1
    if not args.no_mutation and not mutation_control(target):
        print("SELFTEST FAIL (mutation control)")
        return 1
    print("SELFTEST PASS (7 controls + mutation control)" if not args.no_mutation
          else "SELFTEST PASS (7 controls)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
