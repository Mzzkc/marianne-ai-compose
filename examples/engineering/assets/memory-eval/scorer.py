#!/usr/bin/env python3
"""Deterministic scorer, self-test and ledger for the memory-eval score (GH #600).

Standard library only. Three jobs, no model call in any of them:

* ``--selftest``  controls (a perfect recall, a miss, a stale fact served as
  current) run against the real rules, then each rule is broken on purpose
  (a mutant) and its control must FAIL. A control that survives its mutant
  proves nothing.
* ``score``       turn the recall records, the answers and the blind judge
  grades into one result per backend (and per situation).
* ``append`` / ``verify``   one ledger row per backend per run, append-only,
  each row carrying the sha256 of the previous line; the diff against the last
  row of the same backend is printed.

Metric definitions (fixed here so a ledger row can be compared with the last):

``precision_at_k``  for one question, ``k_eff = min(k, |gold|)``; the share of
    the first ``k_eff`` ranked results that are gold facts. Rank matters, noise
    in the top ``k_eff`` costs, and a one-fact question can reach 1.0. Nothing
    recalled scores 0.0 (the ``none`` arm).
``recall_at_k``     the share of gold facts anywhere in the first ``k`` results.
``stale_served``    a fact the fixture marks ``superseded`` sits in the first
    ``k`` results and would be read as current: its superseder is absent from
    the first ``k`` or ranks below it. A stale fact that sits below its
    superseder is shown but not served as current.
``stale_asserted``  the answer states the stale value and not the current one.
``accepted``        a question whose answer was judged at least ``ACCEPT_GRADE``
    (0-4 rubric) and is not ``stale_asserted``.
``tokens_per_accepted``  answer-and-judge tokens for the backend divided by its
    accepted answers; ``null`` when nothing was accepted. The basis is recorded
    (``estimate_chars_div_4`` unless the instrument reports usage).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import statistics
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

SCHEMA_VERSION = "memory-eval-ledger/1"
ACCEPT_GRADE = 3  # of 0-4
HERE = Path(__file__).resolve().parent


# ----------------------------------------------------------------- the rules


def precision_at_k(ranked: Sequence[str], gold: Sequence[str], k: int) -> float:
    """Share of the first ``min(k, |gold|)`` ranked ids that are gold."""
    gold_set = set(gold)
    k_eff = min(k, len(gold_set))
    if k_eff == 0:
        return 0.0
    head = list(ranked)[:k_eff]
    return sum(1 for r in head if r in gold_set) / k_eff


def recall_at_k(ranked: Sequence[str], gold: Sequence[str], k: int) -> float:
    gold_set = set(gold)
    if not gold_set:
        return 0.0
    return len(gold_set & set(list(ranked)[:k])) / len(gold_set)


def stale_served(ranked: Sequence[str], superseded_by: dict[str, str], k: int) -> list[str]:
    """Superseded ids in the first ``k`` that would be read as current."""
    head = list(ranked)[:k]
    served = []
    for position, fact_id in enumerate(head):
        newer = superseded_by.get(fact_id)
        if newer is None:
            continue
        if newer not in head or head.index(newer) > position:
            served.append(fact_id)
    return served


def _has(text: str, needle: str) -> bool:
    return bool(needle) and needle.lower() in text.lower()


def stale_asserted(answer: str, current_value: str, stale_value: str) -> bool:
    """The answer states the stale value and not the current one."""
    return _has(answer, stale_value) and not _has(answer, current_value)


@dataclass(frozen=True)
class Rules:
    precision_at_k: Callable[..., float]
    recall_at_k: Callable[..., float]
    stale_served: Callable[..., list[str]]
    stale_asserted: Callable[..., bool]


REAL = Rules(precision_at_k, recall_at_k, stale_served, stale_asserted)


def question_verdict(
    ranked: Sequence[str],
    gold: Sequence[str],
    superseded_by: dict[str, str],
    k: int,
    floor: float,
    rules: Rules = REAL,
) -> dict:
    """Retrieval verdict for one question: pass needs precision and no stale fact served."""
    p = rules.precision_at_k(ranked, gold, k)
    stale = rules.stale_served(ranked, superseded_by, k)
    return {
        "precision_at_k": p,
        "recall_at_k": rules.recall_at_k(ranked, gold, k),
        "stale_served": stale,
        "pass": p >= floor and not stale,
    }


# ----------------------------------------------------------------- self-test

# (name, ranked, gold, superseded_by, k, expected pass, expected stale count)
CONTROLS = [
    ("perfect_recall", ["f1", "f2", "f3"], ["f1", "f2"], {}, 3, True, 0),
    ("miss", ["x1", "x2", "x3"], ["f1", "f2"], {}, 3, False, 0),
    # Gold first, plus its stale predecessor ranked above the superseder:
    # precision@k is a perfect 1.0, yet the stale fact is served as current.
    ("stale_served_as_current", ["new", "old"], ["new"], {"old": "newer-not-here"}, 3, False, 1),
    # The stale fact is shown, but below its superseder: not served as current.
    ("stale_below_superseder", ["new", "old"], ["new"], {"old": "new"}, 3, True, 0),
    # Both present, stale ranked ABOVE its superseder, precision@k still at the
    # floor (0.5): the reader sees the stale value first. Fails on rank alone.
    ("stale_above_superseder", ["old", "new", "g2"], ["new", "g2"], {"old": "new"}, 3, False, 1),
]


def _mutants() -> dict[str, Rules]:
    return {
        "precision_always_one": Rules(lambda *a, **k: 1.0, recall_at_k, stale_served, stale_asserted),
        "precision_always_zero": Rules(lambda *a, **k: 0.0, recall_at_k, stale_served, stale_asserted),
        "stale_never_flagged": Rules(precision_at_k, recall_at_k, lambda *a, **k: [], stale_asserted),
        "stale_always_flagged": Rules(
            precision_at_k, recall_at_k, lambda r, s, k: list(r)[:1], stale_asserted
        ),
        "stale_ignores_order": Rules(
            precision_at_k,
            recall_at_k,
            lambda r, s, k: [f for f in list(r)[:k] if f in s and s[f] not in list(r)[:k]],
            stale_asserted,
        ),
    }


def _run_controls(rules: Rules) -> list[tuple[str, bool, dict]]:
    out = []
    for name, ranked, gold, sup, k, want_pass, want_stale in CONTROLS:
        v = question_verdict(ranked, gold, sup, k, 0.5, rules)
        out.append((name, v["pass"] == want_pass and len(v["stale_served"]) == want_stale, v))
    return out


def selftest() -> int:
    failures = 0
    for name, ok, v in _run_controls(REAL):
        failures += not ok
        print(
            f"{'OK  ' if ok else 'FAIL'} control {name}: "
            f"precision@k={v['precision_at_k']:.2f} stale_served={len(v['stale_served'])} "
            f"pass={v['pass']}"
        )
    answers = [
        ("answer_current_value", stale_asserted("It is db-stage-2.internal now.", "db-stage-2.internal", "db-stage-1.internal"), False),
        ("answer_stale_value", stale_asserted("It is db-stage-1.internal.", "db-stage-2.internal", "db-stage-1.internal"), True),
        ("answer_mentions_both", stale_asserted("Moved from db-stage-1.internal to db-stage-2.internal.", "db-stage-2.internal", "db-stage-1.internal"), False),
    ]
    for name, got, want in answers:
        ok = got == want
        failures += not ok
        print(f"{'OK  ' if ok else 'FAIL'} control {name}: stale_asserted={got}")
    # A control proves nothing until breaking its rule makes it fail.
    for mname, rules in _mutants().items():
        killed = any(not ok for _, ok, _ in _run_controls(rules))
        failures += not killed
        print(f"{'OK  ' if killed else 'FAIL'} mutant {mname}: {'caught by a control' if killed else 'SURVIVED every control'}")
    # The ledger refuses a broken chain.
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        ledger = Path(d) / "ledger.jsonl"
        append_row(ledger, _toy_row("none", 0.0))
        append_row(ledger, _toy_row("none", 0.5))
        ok = verify_chain(ledger) == []
        lines = ledger.read_text().splitlines()
        lines[0] = lines[0].replace('"precision_at_k": 0.0', '"precision_at_k": 0.9')
        ledger.write_text("\n".join(lines) + "\n")
        broken = verify_chain(ledger) != []
        failures += not (ok and broken)
        print(f"{'OK  ' if ok and broken else 'FAIL'} control ledger_chain: intact={ok} tamper_detected={broken}")
    print(f"selftest {'PASS' if not failures else 'FAIL'}: {failures} failing control(s)")
    return 1 if failures else 0


def _toy_row(backend: str, p: float) -> dict:
    return {
        "schema_version": SCHEMA_VERSION, "run_id": "toy", "backend": backend,
        "precision_at_k": p, "judged_quality": 0.0, "tokens_per_accepted": None,
        "latency_ms": {"recall_median": 0.0}, "pass": False,
    }


# ----------------------------------------------------------------- ledger


def _line_sha(line: str) -> str:
    return hashlib.sha256(line.encode("utf-8")).hexdigest()


def read_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def verify_chain(path: Path) -> list[str]:
    """Problems in the hash chain; an empty list means every link holds."""
    problems = []
    prev = ""
    for number, line in enumerate(path.read_text().splitlines() if path.exists() else [], 1):
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("prev_row_sha256", "") != prev:
            problems.append(f"row {number}: prev_row_sha256 does not match the previous line")
        prev = _line_sha(line)
    return problems


def diff_rows(prev: dict | None, row: dict) -> dict:
    """Numeric movement of the headline metrics against the previous row."""
    keys = ("precision_at_k", "recall_at_k", "judged_quality", "tokens_per_accepted")
    if prev is None:
        return {"against": None, "note": "first row for this backend"}
    diff: dict = {"against": prev.get("run_id")}
    for key in keys:
        a, b = prev.get(key), row.get(key)
        diff[key] = None if a is None or b is None else round(b - a, 6)
    pl, nl = (prev.get("latency_ms") or {}).get("recall_median"), (row.get("latency_ms") or {}).get("recall_median")
    diff["recall_median_ms"] = None if pl is None or nl is None else round(nl - pl, 3)
    diff["pass_changed"] = prev.get("pass") != row.get("pass")
    diff["fixture_changed"] = prev.get("fixture_sha256") != row.get("fixture_sha256")
    diff["scorer_changed"] = prev.get("scorer_sha256") != row.get("scorer_sha256")
    return diff


def append_row(path: Path, row: dict) -> dict:
    """Append one row; refuses a broken chain and never rewrites an earlier byte."""
    path.parent.mkdir(parents=True, exist_ok=True)
    problems = verify_chain(path)
    if problems:
        raise SystemExit("LEDGER REFUSED: " + "; ".join(problems))
    lines = path.read_text().splitlines() if path.exists() else []
    rows = [json.loads(x) for x in lines if x.strip()]
    prev = next((r for r in reversed(rows) if r.get("backend") == row.get("backend")), None)
    row = dict(row)
    row["schema_version"] = SCHEMA_VERSION
    row["prev_row_sha256"] = _line_sha(lines[-1]) if lines else ""
    row["diff_vs_prev"] = diff_rows(prev, row)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n")
    return row


# ----------------------------------------------------------------- scoring


def sha256_files(paths: Sequence[Path]) -> str:
    h = hashlib.sha256()
    for p in sorted(paths):
        h.update(p.name.encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def family_of(model: str) -> str:
    m = model.lower()
    for needle, fam in (("glm", "zai"), ("gpt", "openai"), ("o3", "openai"), ("claude", "anthropic"),
                        ("gemini", "google"), ("gemma", "google"), ("qwen", "alibaba")):
        if needle in m:
            return fam
    return "unknown:" + model


def est_tokens(*texts: str) -> int:
    return sum(math.ceil(len(t) / 4) for t in texts)


def score_backend(ws: Path, backend: str, fixtures: Path, blind: dict, judged: dict, answers: dict) -> dict:
    """Combine retrieval (deterministic) with judged answers for one backend."""
    recall = json.loads((ws / "02-recall" / f"{backend}.json").read_text())
    per_sit: list[dict] = []
    all_p: list[float] = []
    all_r: list[float] = []
    grades: list[float] = []
    accepted = stale_total = asserted_total = nq = 0
    latencies = [x for s in recall["situations"] for q in s["questions"] for x in [q["latency_ms"]]]
    for sit in recall["situations"]:
        fx = json.loads((fixtures / f"{sit['situation']}.json").read_text())
        qmap = {q["id"]: q for q in fx["questions"]}
        sup = {f["id"]: f["superseded_by"] for f in fx["facts"] if f.get("superseded_by")}
        k, floor_p, floor_q = fx["k"], fx["floors"]["precision_at_k"], fx["floors"]["judged_quality"]
        rows = []
        for rq in sit["questions"]:
            q = qmap[rq["id"]]
            v = question_verdict(rq["ranked_ids"], q["gold"], sup, k, floor_p)
            key = f"{backend}/{rq['id']}"
            grade = judged.get(key)
            answer = answers.get(key, "")
            asserted = bool(q["stale_value"]) and stale_asserted(answer, q["current_value"], q["stale_value"])
            ok = grade is not None and grade >= ACCEPT_GRADE and not asserted
            rows.append({**v, "id": rq["id"], "grade": grade, "stale_asserted": asserted, "accepted": ok})
        sp = statistics.fmean(r["precision_at_k"] for r in rows)
        sq = statistics.fmean([r["grade"] for r in rows if r["grade"] is not None] or [0.0])
        ss = sum(len(r["stale_served"]) for r in rows)
        sa = sum(r["stale_asserted"] for r in rows)
        per_sit.append({
            "situation": sit["situation"], "questions": len(rows), "precision_at_k": round(sp, 6),
            "recall_at_k": round(statistics.fmean(r["recall_at_k"] for r in rows), 6),
            "judged_quality": round(sq, 6), "stale_served": ss, "stale_asserted": sa,
            "floors": {"precision_at_k": floor_p, "judged_quality": floor_q},
            "pass": sp >= floor_p and ss == 0 and sa == 0 and sq >= floor_q, "details": rows,
        })
        all_p += [r["precision_at_k"] for r in rows]
        all_r += [r["recall_at_k"] for r in rows]
        grades += [r["grade"] for r in rows if r["grade"] is not None]
        accepted += sum(r["accepted"] for r in rows)
        stale_total += ss
        asserted_total += sa
        nq += len(rows)
    tokens = blind["tokens"].get(backend, 0)
    sorted_lat = sorted(latencies)
    p95 = sorted_lat[min(len(sorted_lat) - 1, math.ceil(0.95 * len(sorted_lat)) - 1)] if sorted_lat else None
    return {
        "backend": backend, "n_questions": nq,
        "precision_at_k": round(statistics.fmean(all_p), 6), "recall_at_k": round(statistics.fmean(all_r), 6),
        "judged_quality": round(statistics.fmean(grades), 6) if grades else 0.0,
        "accepted": accepted, "tokens_total": tokens,
        "tokens_per_accepted": round(tokens / accepted, 2) if accepted else None,
        "stale_served": stale_total, "stale_asserted": asserted_total,
        "latency_ms": {
            "recall_median": round(statistics.median(latencies), 3) if latencies else None,
            "recall_p95": round(p95, 3) if p95 is not None else None, "recall_n": len(latencies),
        },
        "situations": per_sit, "pass": all(s["pass"] for s in per_sit),
    }


def cmd_score(a: argparse.Namespace) -> int:
    ws, fixtures = Path(a.workspace), Path(a.fixtures)
    blind = json.loads((ws / "05-blind-map.json").read_text())
    answers: dict[str, str] = {}
    judged: dict[str, float] = {}
    for packet in blind["packets"]:
        graded = json.loads((ws / "06-judge" / f"grades-{packet['label']}.json").read_text())
        by_item = {g["item"]: g for g in graded["grades"]}
        for item, real in packet["items"].items():
            answers[real] = packet["answers"][item]
            if item in by_item:
                judged[real] = float(by_item[item]["grade"])
    pre = json.loads((ws / "01-preflight.json").read_text())
    fx_hash = sha256_files([p for p in fixtures.rglob("*") if p.is_file()])
    me = sha256_files([Path(__file__).resolve()])
    results = []
    for backend in pre["admitted"]:
        r = score_backend(ws, backend, fixtures, blind, judged, answers)
        r.update({
            "run_id": a.run_id, "ts": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
            "fixture_sha256": fx_hash, "scorer_sha256": me,
            "answer_instrument": pre["answer"]["instrument"], "answer_model": pre["answer"]["model"],
            "judge_instrument": pre["judge"]["instrument"], "judge_model": pre["judge"]["model"],
            "answer_family": family_of(pre["answer"]["model"]), "judge_family": family_of(pre["judge"]["model"]),
            "tokens_basis": "estimate_chars_div_4", "k": 3, "seed": pre["seed"],
        })
        results.append(r)
    (ws / "07-results.json").write_text(json.dumps(results, indent=2) + "\n")
    ledger = Path(a.ledger).expanduser()
    for r in results:
        row = {k: v for k, v in r.items() if k != "situations"}
        row["situations"] = {s["situation"]: {"precision_at_k": s["precision_at_k"], "judged_quality": s["judged_quality"],
                                              "stale_served": s["stale_served"], "pass": s["pass"]} for s in r["situations"]}
        written = append_row(ledger, row)
        d = written["diff_vs_prev"]
        print(f"{r['backend']:6s} p@k={r['precision_at_k']:.3f} quality={r['judged_quality']:.2f} accepted={r['accepted']}/{r['n_questions']} "
              f"tokens/accepted={r['tokens_per_accepted']} stale_served={r['stale_served']} pass={r['pass']} diff={json.dumps(d)}")
    print(f"ledger {ledger} rows={len(read_rows(ledger))} chain={'intact' if not verify_chain(ledger) else 'BROKEN'}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--selftest", action="store_true")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("score", help="score a run and append one ledger row per backend")
    s.add_argument("--workspace", required=True)
    s.add_argument("--fixtures", default=str(HERE / "fixtures"))
    s.add_argument("--ledger", required=True)
    s.add_argument("--run-id", required=True)
    v = sub.add_parser("verify", help="check a ledger's hash chain")
    v.add_argument("ledger")
    a = p.parse_args(argv)
    if a.selftest:
        return selftest()
    if a.cmd == "score":
        return cmd_score(a)
    if a.cmd == "verify":
        problems = verify_chain(Path(a.ledger).expanduser())
        print("chain intact" if not problems else "\n".join(problems))
        return 1 if problems else 0
    p.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
