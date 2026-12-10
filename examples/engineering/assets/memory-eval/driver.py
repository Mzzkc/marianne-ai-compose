#!/usr/bin/env python3
"""Driver for the memory-eval score (GH #600): preflight, seed-and-recall, blind packs.

Every backend is reached through the ``memory-backend/1.1`` seam the conductor
itself uses (``FilesBackend``, ``CamBackend``); ``none`` is the memory-off arm.
This harness imports the backend classes directly. That bypasses the conductor
memory gate on purpose and says so: it measures the backend, not the gate.

``preflight`` makes no model call and no write to any backend. A declared
backend whose ``health()`` is not ``healthy`` is a refusal that ends the run
(GH #574): there is no substitution, no skipping one arm to run the others,
and no row for a degraded backend. The operator's CAM settings are read from
``memory_backends.cam.default`` only, read-only; the key file is never opened
here and its path is never printed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import scorer  # noqa: E402

KNOWN = ("none", "files", "cam")
SITUATIONS = ("episodes", "project-facts", "conflicts-stale")
PRINCIPAL = "agent:memory-eval"
ALL_PERMS = ("read", "write", "verify", "bind", "forget", "admin", "export")


class RefusedError(Exception):
    """A refusal that must end the run before any model call."""


# ----------------------------------------------------------------- backends


class NoneBackend:
    """The memory-off arm: always healthy, remembers nothing, recalls nothing."""

    def health(self) -> dict:
        return {"schema": "memory-health/1", "status": "healthy", "detail": "memory off by design",
                "checked_at": time.time(), "failure_class": None}

    def declare(self, ctx: Any, fact: str, scope: str, provenance: Any = None, **_: Any) -> dict:
        return {}

    def recall(self, ctx: Any, query: str, scope: str, limit: int = 100, **_: Any) -> dict:
        return {"results": []}


def _import_seam():
    """Import the Marianne memory seam; refuse with the import path when it is absent."""
    try:
        from marianne.memory.backend_protocol import RequestContext
        from marianne.memory.backends.cam.backend import cam_backend_factory
        from marianne.memory.backends.files.backend import files_backend_factory
        from marianne.memory.backends.files.config import resolve_files_location
    except ImportError as exc:  # pragma: no cover - environment
        raise RefusedError(
            f"cannot import the marianne memory seam ({exc}); set PYTHONPATH to the checkout's src/"
        ) from None
    return RequestContext, cam_backend_factory, files_backend_factory, resolve_files_location


def read_cam_settings(path: Path) -> dict:
    """The ``memory_backends.cam.default`` block, read-only; refuses when absent."""
    import yaml

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise RefusedError(f"cannot read the conductor settings file for cam: {type(exc).__name__}") from None
    block = ((data.get("memory_backends") or {}).get("cam") or {}).get("default")
    if not isinstance(block, dict):
        raise RefusedError("cam is declared but memory_backends.cam.default is not configured")
    return block


def build_backend(name: str, scratch: Path, scope: str, cam_settings_file: Path):
    """The backend for ``name``, built through the seam. No other backend ever stands in."""
    ctx_cls, cam_factory, files_factory, resolve = _import_seam()
    if name == "none":
        return NoneBackend()
    if name == "files":
        loc = resolve(scope, scratch / "files")
        return files_factory({"attachment_id": f"memory-eval:{scope}", "scope": scope, **loc.as_config()})
    if name == "cam":
        return cam_factory(read_cam_settings(cam_settings_file))
    raise RefusedError(f"unknown backend {name!r}; known: {', '.join(KNOWN)}")


def make_ctx(scope: str, seconds: float = 120.0):
    ctx_cls = _import_seam()[0]
    return ctx_cls(principal=PRINCIPAL, scope=scope, permissions=ALL_PERMS, deadline_at=time.time() + seconds)


# ----------------------------------------------------------------- preflight


def cmd_preflight(a: argparse.Namespace) -> int:
    ws = Path(a.workspace)
    ws.mkdir(parents=True, exist_ok=True)
    declared = [b.strip() for b in a.backends.split(",") if b.strip()]
    receipt: dict[str, Any] = {
        "schema": "memory-eval-preflight/1", "declared": declared, "backends": {}, "admitted": [],
        "answer": {"instrument": a.answer_instrument, "model": a.answer_model},
        "judge": {"instrument": a.judge_instrument, "model": a.judge_model}, "seed": a.seed,
    }
    refusals: list[str] = []
    if not declared:
        refusals.append("no backend declared")
    if len(set(declared)) != len(declared):
        refusals.append(f"backend declared twice: {declared}")
    for name in declared:
        if name not in KNOWN:
            refusals.append(f"{name}: unknown backend (known: {', '.join(KNOWN)})")
    af, jf = scorer.family_of(a.answer_model), scorer.family_of(a.judge_model)
    receipt["answer"]["family"], receipt["judge"]["family"] = af, jf
    if af == jf or af.startswith("unknown") or jf.startswith("unknown"):
        refusals.append(f"answer family {af!r} and judge family {jf!r} must be two known, different families")
    for situation in SITUATIONS:
        if not (Path(a.fixtures) / f"{situation}.json").is_file():
            refusals.append(f"fixture {situation}.json is missing")
    scratch = Path(a.scratch or tempfile.mkdtemp(prefix="memory-eval-preflight-"))
    for name in declared:
        if name not in KNOWN:
            continue
        try:
            backend = build_backend(name, scratch, "project/eval-preflight", Path(a.conductor_config).expanduser())
            health = dict(backend.health())
        except RefusedError as exc:
            health = {"status": "unreachable", "detail": str(exc)}
        except Exception as exc:  # noqa: BLE001 - any construction failure is a refusal
            health = {"status": "unreachable", "detail": f"{type(exc).__name__}: {getattr(exc, 'detail', exc)}"}
        receipt["backends"][name] = {"status": health.get("status"), "detail": health.get("detail")}
        if health.get("status") == "healthy":
            receipt["admitted"].append(name)
        else:
            refusals.append(f"{name}: {health.get('status')}: {health.get('detail')}")
    receipt["refused"] = refusals
    (ws / "01-preflight.json").write_text(json.dumps(receipt, indent=2) + "\n")
    for name, h in receipt["backends"].items():
        print(f"health {name}: {h['status']}: {h['detail']}")
    if refusals:
        print("RUN REFUSED before any model call (GH #574: a declared backend is never substituted):", file=sys.stderr)
        for r in refusals:
            print(f"  - {r}", file=sys.stderr)
        return 1
    print(f"preflight ok: admitted={','.join(receipt['admitted'])} answer={af} judge={jf}")
    return 0


# ----------------------------------------------------------------- seed and recall


def _load(fixtures: Path, situation: str) -> dict:
    return json.loads((fixtures / f"{situation}.json").read_text())


def cmd_recall(a: argparse.Namespace) -> int:
    ws, fixtures = Path(a.workspace), Path(a.fixtures)
    pre = json.loads((ws / "01-preflight.json").read_text())
    if pre.get("refused") or set(pre["admitted"]) != set(pre["declared"]):
        raise SystemExit("RUN REFUSED: preflight did not admit every declared backend")
    scratch = Path(a.scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    out_dir = ws / "02-recall"
    out_dir.mkdir(exist_ok=True)
    items: list[dict] = []
    token_text: dict[str, list[str]] = {b: [] for b in pre["admitted"]}
    for name in pre["admitted"]:
        report = {"backend": name, "situations": []}
        for situation in SITUATIONS:
            fx = _load(fixtures, situation)
            # A fresh scope per backend and situation: the same seed, the same stored facts.
            scope = f"{fx['scope']}-{pre['seed']}-{name}"
            backend = build_backend(name, scratch / name, scope, Path(a.conductor_config).expanduser())
            ctx = make_ctx(scope)
            seeded = 0
            for f in fx["facts"]:
                backend.declare(ctx, f["text"], scope, {"evidence_locator": f["evidence"]})
                seeded += 1
            by_content = {f["text"].strip(): f["id"] for f in fx["facts"]}
            questions = []
            for q in fx["questions"]:
                t0 = time.perf_counter()
                res = backend.recall(ctx, q["text"], scope, limit=fx["k"])
                ms = (time.perf_counter() - t0) * 1000.0
                got = res["results"][: fx["k"]]
                ranked = [by_content.get(r["content"].strip(), f"?{r['fact_id']}") for r in got]
                questions.append({"id": q["id"], "ranked_ids": ranked, "latency_ms": round(ms, 3),
                                  "contents": [r["content"] for r in got]})
                items.append({"backend": name, "qid": q["id"], "situation": situation,
                              "question": q["text"], "context": [r["content"] for r in got]})
            report["situations"].append({"situation": situation, "seeded": seeded, "questions": questions})
        (out_dir / f"{name}.json").write_text(json.dumps(report, indent=2) + "\n")
    # Answer input: backend-blind, shuffled by the seed. The map to backend and question
    # stays in a private directory the answer and judge sheets are never pointed at.
    rng = random.Random(pre["seed"])
    rng.shuffle(items)
    private = Path(a.private)
    private.mkdir(parents=True, exist_ok=True)
    blind_items, mapping = [], {}
    for n, it in enumerate(items, 1):
        item_id = f"i{n:03d}"
        mapping[item_id] = f"{it['backend']}/{it['qid']}"
        blind_items.append({"item": item_id, "question": it["question"], "context": it["context"]})
        token_text[it["backend"]].append(it["question"] + "".join(it["context"]))
    (ws / "03-answer-input.json").write_text(json.dumps({"items": blind_items}, indent=2) + "\n")
    (private / "blind-map.json").write_text(json.dumps({"map": mapping, "seed": pre["seed"]}, indent=2) + "\n")
    (private / "arm-input-text.json").write_text(json.dumps(token_text) + "\n")
    print(f"recall ok: backends={','.join(pre['admitted'])} items={len(blind_items)} "
          f"medians_ms={ {n: _median(ws, n) for n in pre['admitted']} }")
    return 0


def _median(ws: Path, name: str) -> float:
    import statistics

    data = json.loads((ws / "02-recall" / f"{name}.json").read_text())
    return round(statistics.median(q["latency_ms"] for s in data["situations"] for q in s["questions"]), 3)


# ----------------------------------------------------------------- blind pack for the judge


def cmd_pack(a: argparse.Namespace) -> int:
    ws, fixtures, private = Path(a.workspace), Path(a.fixtures), Path(a.private)
    pre = json.loads((ws / "01-preflight.json").read_text())
    inp = json.loads((ws / "03-answer-input.json").read_text())
    try:
        ans = json.loads((ws / "04-answers.json").read_text())
    except (OSError, ValueError) as exc:
        raise SystemExit(f"PACK REFUSED: 04-answers.json unreadable: {exc}")
    answers = ans.get("answers", {})
    missing = [i["item"] for i in inp["items"] if not str(answers.get(i["item"], "")).strip()]
    if missing:
        raise SystemExit(f"PACK REFUSED: {len(missing)} item(s) unanswered: {missing[:5]}")
    bmap = json.loads((private / "blind-map.json").read_text())["map"]
    ref: dict[str, dict] = {}
    for situation in SITUATIONS:
        for q in _load(fixtures, situation)["questions"]:
            ref[q["id"]] = q
    # Relabel with a second shuffle so the judge's item order is independent of the answerer's.
    ids = sorted(bmap)
    random.Random(pre["seed"] + 1).shuffle(ids)
    packets, judge_map = [], {}
    for n, item in enumerate(ids, 1):
        jid = f"j{n:03d}"
        q = ref[bmap[item].split("/", 1)[1]]
        judge_map[jid] = item
        packets.append({"item": jid, "question": q["text"], "reference_answer": q["answer"],
                        "key_points": q["key_points"], "candidate_answer": answers[item]})
    (ws / "05-judge-input.json").write_text(json.dumps({"items": packets}, indent=2) + "\n")
    (private / "judge-map.json").write_text(json.dumps(judge_map, indent=2) + "\n")
    forbidden = [b for b in KNOWN]
    leaks = [p["item"] for p in packets if any(f" {b} backend" in json.dumps(p).lower() or f"backend: {b}" in json.dumps(p).lower() for b in forbidden)]
    if leaks:
        raise SystemExit(f"PACK REFUSED: backend name leaks into judge packets: {leaks[:5]}")
    print(f"pack ok: {len(packets)} judge items, no backend label in any packet")
    return 0


# ----------------------------------------------------------------- finish: grades -> scorer inputs


def cmd_finish(a: argparse.Namespace) -> int:
    """Join judge grades back to backend/question and write the files the scorer reads."""
    ws, private = Path(a.workspace), Path(a.private)
    jmap = json.loads((private / "judge-map.json").read_text())
    bmap = json.loads((private / "blind-map.json").read_text())["map"]
    arm_text = json.loads((private / "arm-input-text.json").read_text())
    ans = json.loads((ws / "04-answers.json").read_text())["answers"]
    grades = json.loads((ws / "06-grades.json").read_text())["grades"]
    got = {g["item"]: g for g in grades}
    if set(got) != set(jmap):
        raise SystemExit(f"FINISH REFUSED: grades cover {len(got)} of {len(jmap)} items")
    for g in grades:
        if g.get("grade") not in (0, 1, 2, 3, 4) or not str(g.get("reason", "")).strip():
            raise SystemExit(f"FINISH REFUSED: item {g.get('item')}: grade must be 0-4 with a reason")
    packets = [{"label": "all", "items": {}, "answers": {}}]
    judged = {"grades": []}
    answered_text: dict[str, list[str]] = {}
    for jid, item in jmap.items():
        real = bmap[item]
        packets[0]["items"][jid] = real
        packets[0]["answers"][jid] = ans[item]
        judged["grades"].append({"item": jid, "grade": got[jid]["grade"]})
        answered_text.setdefault(real.split("/")[0], []).append(ans[item] + got[jid]["reason"])
    (ws / "06-judge").mkdir(exist_ok=True)
    (ws / "06-judge" / "grades-all.json").write_text(json.dumps(judged, indent=2) + "\n")
    tokens = {b: scorer.est_tokens("".join(arm_text.get(b, [])), "".join(answered_text.get(b, []))) for b in arm_text}
    (ws / "05-blind-map.json").write_text(json.dumps({"packets": packets, "tokens": tokens}, indent=2) + "\n")
    print(f"finish ok: {len(grades)} grades joined for {len(tokens)} backend(s)")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("preflight", "recall", "pack", "finish"):
        s = sub.add_parser(name)
        s.add_argument("--workspace", required=True)
        s.add_argument("--fixtures", default=str(HERE / "fixtures"))
        s.add_argument("--private", default="")
        s.add_argument("--scratch", default="")
        s.add_argument("--conductor-config", default="~/.marianne/conductor.yaml")
        if name == "preflight":
            s.add_argument("--backends", required=True)
            s.add_argument("--answer-instrument", required=True)
            s.add_argument("--answer-model", required=True)
            s.add_argument("--judge-instrument", required=True)
            s.add_argument("--judge-model", required=True)
            s.add_argument("--seed", type=int, default=600)
    a = p.parse_args(argv)
    try:
        return {"preflight": cmd_preflight, "recall": cmd_recall, "pack": cmd_pack, "finish": cmd_finish}[a.cmd](a)
    except RefusedError as exc:
        print(f"RUN REFUSED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
