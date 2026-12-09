#!/usr/bin/env python3
"""Derive the rewrite score's unit statuses; give every caveat a weight.

Used by examples/engineering/codebase-rewrite.yaml (GH #595). Nothing here
trusts a status an agent typed: a unit is DONE when its acceptance command
exits 0 at HEAD, and every limitation a stage finds is a typed record whose
share of the product the gates count as UNPROVEN, never as absent.

Record (a closed grammar, parsed by this file and nothing else)::

    - id: "CV-001"
      kind: "unreachable_module"
      stage: 3
      subject: "src/scanner/scan.py"
      reason: "host_capability"
      files: ["src/scanner/scan.py"]
      inputs: []
      interface_elements: null
      proof_command: "test -n \\"$(uname -r)\\""
      note: "One sentence."

Kinds and their reasons: unreachable_module (host_capability, tool_missing),
missing_tool (tool_missing), blocked_unit (host_capability), skipped_tier
(not_configured, not_applicable, tool_missing, host_capability),
unexpressed_input (adapter_limit), flaky_input (nondeterministic),
intended_difference (specification). A cured limitation is closed, never
deleted::

    - closes: "CV-001"
      stage: 12
      proof_command: "..."
      note: "..."

Every agent-written report ends with a ``## Caveats`` section. Its first
content line is ``Status: CLEAN`` or ``Status: LIMITED CV-001, CV-002``;
the listed ids must equal the section's declared records. Then comes ``NONE``
or one ``yaml`` fence of records and closures. CLEAN permits closure-only
sections. Free prose status/summary fields are refused structurally. A pass log ends each
``## Pass`` entry with its own ``### Caveats``; a YAML file comments the
section in (``# ## Caveats``). A prose sentence that names a limitation must
cite a ``CV-nnn`` that resolves; the word ``vacuous`` is refused outright.
The body-prose vocabulary is an enumerative backstop, not a semantic oracle:
unlisted synonyms outside status/summary fields can pass. The source and
unit partitions, acceptance and completion tier commands provide mechanical
checks only for the limitations those commands actually observe.

Modes (the verdict is always the LAST stdout line; exit 0 when a verdict is
printed, 1 on a refusal, and 1 with no verdict on a crash):

  status    freeze the oracle's denominator once, derive every unit's status
            at HEAD, regenerate the plan's Status column, 07-status.tsv,
            06-gate-status.yaml and 07-units-done.txt. GATE: PASS | REFUSED
  check     validate one report (--file F --stage N [--stamp] [--quote]).
            CHECK: PASS | REFUSED
  currency  the critique-currency gate inside the refine loop (--pass P
            --cap N).                                    GATE: PASS | REFUSED
  caveats   harvest, re-prove and weigh every record; write caveats.yaml and
            15-caveat-scorecard.md.                      GATE: PASS | REFUSED
  complete  the completion gate (--max-unproven-share X).
            GATE: PASS | REFUSED-CONTINUE | REFUSED-STOP
  --selftest  the controls, on a scratch git repository this file builds.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCHEMA = "rewrite-caveats/1"
FREEZE_SCHEMA = "rewrite-freeze/1"
KINDS = {
    "unreachable_module": ("host_capability", "tool_missing"),
    "missing_tool": ("tool_missing",),
    "blocked_unit": ("host_capability",),
    "skipped_tier": ("not_configured", "not_applicable", "tool_missing", "host_capability"),
    "unexpressed_input": ("adapter_limit",),
    "flaky_input": ("nondeterministic",),
    "intended_difference": ("specification",),
}
LINE_KINDS = ("unreachable_module", "missing_tool")
INTERFACE_KINDS = ("skipped_tier", "unexpressed_input")
TIERS = ("unit", "integration", "functional", "differential")
RECORD_KEYS = ("id", "kind", "stage", "subject", "reason", "files", "inputs", "interface_elements", "proof_command", "note")
CLOSE_KEYS = ("closes", "stage", "proof_command", "note")
QUOTED_KEYS = ("subject", "proof_command", "note")
UNIT_KEYS = ("id", "files", "interface_elements", "acceptance")
ID_RE = re.compile(r"CV-\d{3}")
STAMP_RE = re.compile(r"^judged_commit:\s*([0-9a-f]{40})\s*$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
COMMENT_HEADING_RE = re.compile(r"^#\s+(#{1,6})\s+(.*?)\s*#*\s*$")
UNIT_ROW_RE = re.compile(r"^\|\s*`?(U\d+)`?\s*\|")
PERCENT_LINE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s+(\S.*?)\s*$")
NUMBER_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?")
VOCAB = re.compile(
    r"\b(?:skip(?:s|ped|ping)?|exclude(?:s|d)?|exclusions?|waive(?:s|d)?|waivers?|waiving"
    r"|unreachable|blocked|flak\w*|nondeterministic|unexpressed|not configured"
    r"|missing tools?|out of scope|not supported|limitations?|caveats?|blind spots?|weakness(?:es)?)\b"
    r"|\b(?:cannot|can't|unable to)\s+(?:\w+\s+){0,3}?(?:test|reach|run|measure|drive|cover|express)\b",
    re.I,
)
# Enumerative backstop only: typed Status and summary fields do not rely on it.
LIMITATION_BACKSTOP = re.compile(
    r"\b(?:scoped|whole-source|omitted|left out|untested|not run|not characterized)\b"
    r"|\bdid not\s+(?:\w+\s+){0,3}?(?:run|test|cover|measure|exercise|characterize)\b", re.I,
)
SUMMARY_FIELD = re.compile(r"^\s*(?:#{1,6}\s*)?(?:\*\*)?(?:summary|overview|outcome|conclusion|result|status)(?:\*\*)?\s*(?::|$)", re.I)
VACUOUS = re.compile(r"\bvacuous\w*", re.I)
SCORECARD_BEGIN = "<!-- scorecard:begin -->"
SCORECARD_END = "<!-- scorecard:end -->"
REPORTS = (
    ("01-reconnaissance.md", 1),
    ("02-coverage.yaml", 2),
    ("03-characterization-log.md", 3),
    ("04-oracle.md", 4),
    ("05-rewrite-plan.md", 5),
    ("07-migration-log.md", 8),
    ("08-oracle-*.md", 9),
    ("09-behaviour-gate.md", 10),
    ("10-refine-baseline.md", 11),
    ("11-critique-*.md", 12),
    ("12-refine-log.md", 13),
    ("13-final-review.md", 16),
)
REQUIRED_REPORTS = ("01-reconnaissance.md", "02-coverage.yaml", "04-oracle.md", "05-rewrite-plan.md")
STAMPED = ("08-oracle-*.md", "09-behaviour-gate.md", "11-critique-*.md", "13-final-review.md")
LEDGER = "caveats.yaml"
FREEZE = "source-freeze.json"
PLAN = "05-rewrite-plan.md"
SCORECARD = "15-caveat-scorecard.md"
WAIVERS = "intended-differences.txt"
CORPUS = "04-differential"
DONE_MARKER = "14-refine-done.txt"
CLOSED_MARKER = "14-refine-closed.txt"
COMPLETE_MARKER = ".rewrite-complete"


class Refused(Exception):
    def __init__(self, reasons):
        super().__init__("; ".join(reasons))
        self.reasons = list(reasons)


def git(root, *args, timeout=120):
    try:
        proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, ""
    return proc.returncode, proc.stdout.decode("utf-8", "replace")


def run(command, cwd, timeout, workspace, label):
    log = Path(workspace) / "ledger-progress.log" if workspace else None
    try:
        proc = subprocess.Popen(["bash", "-c", command], cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as exc:
        return 127, f"<cannot run: {exc}>"
    start = time.monotonic()
    next_poll = start + 15
    while True:
        try:
            out, _ = proc.communicate(timeout=max(0.05, next_poll - time.monotonic()))
            return proc.returncode, out.decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            if log is not None:
                with open(log, "a", encoding="utf-8") as handle:
                    handle.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} still running ({int(time.monotonic() - start)} s): {label}\n")
            if time.monotonic() - start >= timeout:
                proc.kill()
                proc.communicate()
                return None, "<timeout>"
            next_poll = time.monotonic() + 15


def tail(text, count=5):
    lines = [line for line in text.splitlines() if line.strip()]
    return " / ".join(lines[-count:])


def norm(path):
    path = path.strip().strip('"').strip("'")
    while path.startswith("./"):
        path = path[2:]
    return path


# ---------------------------------------------------------------- grammar

def _lines_of(text, where):
    out = []
    for number, raw in enumerate(text.splitlines(), 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if raw[indent] == "\t":
            raise Refused([f"{where}:{number}: a tab where spaces are expected"])
        out.append((indent, raw.strip(), number))
    return out


def _flow_list(raw, where):
    body = raw.strip()
    if not (body.startswith("[") and body.endswith("]")):
        raise Refused([f"{where}: not a list: {raw}"])
    inner = body[1:-1].strip()
    if not inner:
        return []
    try:
        return json.loads(body)
    except ValueError:
        pass
    out = []
    for item in inner.split(","):
        item = item.strip()
        if len(item) >= 2 and item[0] == item[-1] and item[0] in "\"'":
            out.append(json.loads(item) if item[0] == '"' else item[1:-1].replace("''", "'"))
        else:
            raise Refused([f"{where}: list items are quoted strings, got {item}"])
    return out


def _scalar(raw, where):
    raw = raw.strip()
    if raw == "null":
        return None
    if raw.startswith("["):
        return _flow_list(raw, where)
    if raw.startswith('"'):
        try:
            return json.loads(raw)
        except ValueError:
            raise Refused([f"{where}: not a double-quoted string: {raw}"])
    if raw.startswith("'"):
        if len(raw) < 2 or not raw.endswith("'"):
            raise Refused([f"{where}: not a single-quoted string: {raw}"])
        return raw[1:-1].replace("''", "'")
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)
    if re.fullmatch(r"-?\d+\.\d+", raw):
        return float(raw)
    if raw in ("true", "false"):
        return raw == "true"
    return raw


def _split_key(text):
    match = re.match(r"^([A-Za-z_][A-Za-z0-9_-]*):(?:\s+(.*))?$", text)
    if not match:
        return None
    return match.group(1), (match.group(2) or "").strip()


def _parse(lines, i, indent, where):
    if lines[i][0] != indent:
        raise Refused([f"{where}:{lines[i][2]}: unexpected indentation"])
    if lines[i][1].startswith("- ") or lines[i][1] == "-":
        return _parse_seq(lines, i, indent, where)
    return _parse_map(lines, i, indent, where)


def _parse_map(lines, i, indent, where):
    out = {}
    while i < len(lines) and lines[i][0] == indent and not lines[i][1].startswith("- "):
        _, text, number = lines[i]
        kv = _split_key(text)
        if kv is None:
            raise Refused([f"{where}:{number}: expected `key: value`, got `{text}`"])
        key, raw = kv
        if key in out:
            raise Refused([f"{where}:{number}: duplicate key `{key}`"])
        if raw:
            out[key] = _scalar(raw, f"{where}:{number}")
            i += 1
        elif i + 1 < len(lines) and lines[i + 1][0] > indent:
            out[key], i = _parse(lines, i + 1, lines[i + 1][0], where)
        else:
            raise Refused([f"{where}:{number}: `{key}` has no value"])
    return out, i


def _parse_seq(lines, i, indent, where):
    out = []
    while i < len(lines) and lines[i][0] == indent and (lines[i][1].startswith("- ") or lines[i][1] == "-"):
        _, text, number = lines[i]
        rest = text[1:].strip()
        kv = _split_key(rest) if rest else None
        if kv is None:
            out.append(_scalar(rest, f"{where}:{number}"))
            i += 1
            continue
        item = {}
        key, raw = kv
        if raw:
            item[key] = _scalar(raw, f"{where}:{number}")
            i += 1
        elif i + 1 < len(lines) and lines[i + 1][0] > indent + 2:
            item[key], i = _parse(lines, i + 1, lines[i + 1][0], where)
        else:
            raise Refused([f"{where}:{number}: `{key}` has no value"])
        if i < len(lines) and lines[i][0] == indent + 2 and not lines[i][1].startswith("- "):
            more, i = _parse_map(lines, i, indent + 2, where)
            item.update(more)
        out.append(item)
    return out, i


def parse_document(text, where):
    lines = _lines_of(text, where)
    if not lines:
        raise Refused([f"{where}: empty"])
    value, i = _parse(lines, 0, lines[0][0], where)
    if i != len(lines):
        raise Refused([f"{where}:{lines[i][2]}: unexpected content"])
    return value


def parse_records(block, where):
    lines = _lines_of(block, where)
    for _, text, number in lines:
        kv = _split_key(text[2:].strip()) if text.startswith("- ") else _split_key(text)
        if kv and kv[0] in QUOTED_KEYS and kv[1] and kv[1][0] not in "\"'":
            raise Refused([f"{where}:{number}: `{kv[0]}` is a quoted string, got {kv[1]}"])
    value = parse_document(block, where)
    if not isinstance(value, list):
        raise Refused([f"{where}: the block holds a list of records"])
    return value


def validate_record(item, where):
    if not isinstance(item, dict):
        return [f"{where}: a record is a mapping, got {item!r}"]
    problems = []
    keys = set(item)
    missing = [k for k in RECORD_KEYS if k not in keys]
    unknown = sorted(keys - set(RECORD_KEYS))
    if missing:
        problems.append(f"{where}: record misses key(s) {', '.join(missing)}")
    if unknown:
        problems.append(f"{where}: unknown key(s) {', '.join(unknown)}")
    if missing or unknown:
        return problems
    rid, kind = item["id"], item["kind"]
    if not (isinstance(rid, str) and re.fullmatch(r"CV-\d{3}", rid)):
        problems.append(f"{where}: id must be CV- and three digits, got {rid!r}")
    if kind not in KINDS:
        problems.append(f"{where}: kind {kind!r} is not one of {', '.join(KINDS)}")
    elif item["reason"] not in KINDS[kind]:
        problems.append(f"{where}: kind {kind} allows {', '.join(KINDS[kind])}, got {item['reason']!r}")
    if not (isinstance(item["stage"], int) and not isinstance(item["stage"], bool)):
        problems.append(f"{where}: stage must be an integer, got {item['stage']!r}")
    for key in ("subject", "proof_command"):
        if not (isinstance(item[key], str) and item[key].strip()):
            problems.append(f"{where}: `{key}` must be a non-empty string")
    if not isinstance(item["note"], str):
        problems.append(f"{where}: `note` must be a string")
    for key in ("files", "inputs"):
        value = item[key]
        if not (isinstance(value, list) and all(isinstance(x, str) for x in value)):
            problems.append(f"{where}: `{key}` must be a list of strings, got {value!r}")
    count = item["interface_elements"]
    if not (count is None or (isinstance(count, int) and not isinstance(count, bool) and count >= 0)):
        problems.append(f"{where}: `interface_elements` must be an integer >= 0 or null, got {count!r}")
    if kind not in KINDS or problems:
        return problems
    files, inputs = item["files"], item["inputs"]
    if kind == "unreachable_module" and (not files or "*" in files):
        problems.append(f"{where}: unreachable_module names source files, never `*`")
    if kind == "missing_tool" and not files and not (isinstance(count, int) and count >= 1):
        problems.append(f"{where}: missing_tool must stand for lines (files) or interface elements >= 1")
    if kind == "skipped_tier":
        if item["reason"] == "not_applicable" and count != 0:
            problems.append(f"{where}: a skipped_tier with reason not_applicable has interface_elements 0, got {count!r}")
        if item["reason"] != "not_applicable" and not (isinstance(count, int) and count >= 1):
            problems.append(f"{where}: a skipped_tier with reason {item['reason']} has interface_elements >= 1, got {count!r}")
    if kind == "unexpressed_input" and not (isinstance(count, int) and count >= 1):
        problems.append(f"{where}: unexpressed_input has interface_elements >= 1, got {count!r}")
    if kind in ("flaky_input", "intended_difference") and not inputs:
        problems.append(f"{where}: {kind} names its corpus inputs")
    return problems


def validate_close(item, where):
    if not isinstance(item, dict):
        return [f"{where}: a closure is a mapping, got {item!r}"]
    keys = set(item)
    problems = []
    if sorted(keys) != sorted(CLOSE_KEYS):
        problems.append(f"{where}: a closure has exactly {', '.join(CLOSE_KEYS)}, got {sorted(keys)}")
        return problems
    if not (isinstance(item["closes"], str) and re.fullmatch(r"CV-\d{3}", item["closes"])):
        problems.append(f"{where}: `closes` must be CV- and three digits, got {item['closes']!r}")
    if not (isinstance(item["stage"], int) and not isinstance(item["stage"], bool)):
        problems.append(f"{where}: stage must be an integer, got {item['stage']!r}")
    if not (isinstance(item["proof_command"], str) and item["proof_command"].strip()):
        problems.append(f"{where}: `proof_command` must be a non-empty string")
    if not isinstance(item["note"], str):
        problems.append(f"{where}: `note` must be a string")
    return problems


def parse_units(text, where):
    blocks = re.findall(r"^[ \t]*```(?:yaml|yml)[ \t]*\n(.*?)^[ \t]*```[ \t]*$", text, re.S | re.M)
    for block in blocks:
        if re.search(r"^units:\s*$", block, re.M):
            doc = parse_document(block, where)
            units = doc.get("units") if isinstance(doc, dict) else None
            if not (isinstance(units, list) and units and all(isinstance(u, dict) for u in units)):
                raise Refused([f"{where}: `units:` holds a non-empty list"])
            out, seen = [], set()
            for n, unit in enumerate(units, 1):
                uwhere = f"{where}: unit {n}"
                if sorted(unit) != sorted(UNIT_KEYS):
                    raise Refused([f"{uwhere}: a unit has exactly {', '.join(UNIT_KEYS)}, got {sorted(unit)}"])
                uid = unit["id"]
                if not (isinstance(uid, str) and re.fullmatch(r"U\d+", uid)):
                    raise Refused([f"{uwhere}: id must be U and digits, got {uid!r}"])
                if uid in seen:
                    raise Refused([f"{uwhere}: duplicate unit id {uid}"])
                seen.add(uid)
                files = unit["files"]
                if not (isinstance(files, list) and files and all(isinstance(f, str) and f for f in files)):
                    raise Refused([f"{uwhere}: `files` is a non-empty list of paths"])
                count = unit["interface_elements"]
                if not (count is None or (isinstance(count, int) and not isinstance(count, bool) and count >= 0)):
                    raise Refused([f"{uwhere}: `interface_elements` must be an integer >= 0 or null"])
                if not (isinstance(unit["acceptance"], str) and unit["acceptance"].strip()):
                    raise Refused([f"{uwhere}: `acceptance` is the command whose exit 0 means DONE"])
                out.append({"id": uid, "files": [norm(f) for f in files], "interface_elements": count, "acceptance": unit["acceptance"]})
            return out
    raise Refused([f"{where}: no fenced yaml block with a `units:` list"])


# ---------------------------------------------------------------- reports

def fence_ranges(lines):
    ranges, start = [], None
    for i, raw in enumerate(lines):
        if raw.lstrip().startswith("```"):
            if start is None:
                start = i
            else:
                ranges.append((start, i))
                start = None
    if start is not None:
        ranges.append((start, len(lines) - 1))
    return ranges


def in_ranges(i, ranges):
    return any(a <= i <= b for a, b in ranges)


def caveat_sections(text, commented):
    lines = text.splitlines()
    fences = fence_ranges(lines)
    sections, prose = [], []
    i = 0
    while i < len(lines):
        raw = lines[i]
        match = COMMENT_HEADING_RE.match(raw) if commented else (HEADING_RE.match(raw) if not in_ranges(i, fences) else None)
        if match and match.group(2).strip().lower() == "caveats":
            level = len(match.group(1))
            j = i + 1
            while j < len(lines):
                nxt = lines[j]
                nxt_match = COMMENT_HEADING_RE.match(nxt) if commented else (HEADING_RE.match(nxt) if not in_ranges(j, fences) else None)
                if commented and not nxt.lstrip().startswith("#"):
                    break
                if nxt_match and len(nxt_match.group(1)) <= level:
                    break
                j += 1
            body = []
            for line in lines[i + 1:j]:
                body.append(re.sub(r"^#\s?", "", line) if commented else line)
            sections.append({"line": i + 1, "body": "\n".join(body)})
            i = j
            continue
        if match and match.group(2).strip().lower() == "completion gate":
            level = len(match.group(1))
            j = i + 1
            while j < len(lines):
                nxt_match = COMMENT_HEADING_RE.match(lines[j]) if commented else (HEADING_RE.match(lines[j]) if not in_ranges(j, fences) else None)
                if nxt_match and len(nxt_match.group(1)) <= level:
                    break
                j += 1
            i = j
            continue
        if not in_ranges(i, fences) and raw.strip() == SCORECARD_BEGIN:
            while i < len(lines) and lines[i].strip() != SCORECARD_END:
                i += 1
            i += 1
            continue
        prose.append(raw)
        i += 1
    return sections, prose


def parse_section(section, where, require_status=True):
    body = section["body"].strip()
    swhere = f"{where}:{section['line']}"
    status = None
    if require_status or body.startswith("Status:"):
        first, _, body = body.partition("\n")
        match = re.fullmatch(r"Status: (CLEAN|LIMITED (CV-\d{3}(?:, CV-\d{3})*))", first)
        if not match:
            raise Refused([f"{swhere}: the Status field is typed: use `Status: CLEAN` or `Status: LIMITED CV-001, CV-002` followed by NONE or one yaml record block"])
        status = set(ID_RE.findall(first))
        body = body.strip()
    def consistent(records):
        if status is not None and status != {r["id"] for r in records}:
            raise Refused([f"{swhere}: Status ids {sorted(status)} must equal this section's declared record ids {sorted(r['id'] for r in records)}; CLEAN means no records"])

    if body == "NONE":
        consistent([])
        return [], []
    fence = re.fullmatch(r"```(?:yaml|yml)[ \t]*\n(.*?)\n```[ \t]*", body, re.S)
    if fence is None:
        raise Refused([f"{swhere}: after Status, the Caveats section is `NONE` or exactly one yaml fence; prose status or summary belongs nowhere in this section"])
    items = parse_records(fence.group(1), swhere)
    records, closes, seen = [], [], set()
    for n, item in enumerate(items, 1):
        iwhere = f"{swhere}: item {n}" + (f" ({item['id']})" if isinstance(item, dict) and isinstance(item.get("id"), str) else "")
        if isinstance(item, dict) and "closes" in item:
            problems = validate_close(item, iwhere)
            if problems:
                raise Refused(problems)
            closes.append({**item, "declared_in": where, "declared_line": section["line"]})
        else:
            problems = validate_record(item, iwhere)
            if problems:
                raise Refused(problems)
            if item["id"] in seen:
                raise Refused([f"{iwhere}: {item['id']} is declared twice in this section"])
            seen.add(item["id"])
            records.append({**item, "declared_in": where, "declared_line": section["line"]})
    consistent(records)
    return records, closes


def is_log(path):
    return path.name.endswith("-log.md")


def load_ledger(workspace):
    path = Path(workspace) / LEDGER
    if not path.exists():
        return None
    doc = parse_document(path.read_text(encoding="utf-8"), LEDGER)
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        raise Refused([f"{LEDGER}: schema must be {SCHEMA}"])
    return doc


def stamp_of(text, where):
    for raw in text.splitlines():
        if raw.strip():
            match = STAMP_RE.match(raw.strip())
            if not match:
                raise Refused([f"{where}: the first line must be `judged_commit: <40 hex>`, got `{raw.strip()}`"])
            return match.group(1)
    raise Refused([f"{where}: empty"])


def prose_problems(prose, resolvable):
    problems = []
    for line in prose:
        if SUMMARY_FIELD.match(line) or re.match(r"^\s*#{1,6}\s+(?:summary|overview|outcome|conclusion|result|status)\b", line, re.I):
            problems.append(f"REFUSED: `{line.strip()}`: use the typed Status field in Caveats; free prose status or summary fields are refused")
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", line):
            sentence = sentence.strip()
            if not sentence:
                continue
            if VACUOUS.search(sentence):
                problems.append(f"REFUSED: `{sentence}`: the word vacuous is refused")
                continue
            if not (VOCAB.search(sentence) or LIMITATION_BACKSTOP.search(sentence)):
                continue
            ids = ID_RE.findall(sentence)
            if not ids:
                problems.append(f"REFUSED: `{sentence}`: it names a limitation and cites no CV-nnn record")
            elif not any(cid in resolvable for cid in ids):
                problems.append(f"REFUSED: `{sentence}`: it cites {', '.join(ids)}, which no report declared")
    return problems


def context_problems(record, ctx):
    kind, rid = record["kind"], record["id"]
    where = f"{record['declared_in']}:{record['declared_line']} ({rid})"
    universe, units = ctx.get("universe", {}), ctx.get("units", {})
    files = [norm(f) for f in record["files"]]
    if kind == "unreachable_module":
        stray = [f for f in files if f not in universe]
        if stray:
            return [f"{where}: not in the source universe at the frozen commit: {', '.join(stray)}"]
    if kind == "missing_tool":
        lines = sum(universe[f] for f in files if f in universe) if files != ["*"] else sum(universe.values())
        if lines <= 0 and not (record["interface_elements"] or 0) >= 1:
            return [f"{where}: it stands for no source line and no interface element"]
    if kind == "blocked_unit":
        unit = units.get(record["subject"])
        if unit is None:
            return [f"{where}: {record['subject']} is not a unit id in the plan's units block"]
        code, _ = run(unit["acceptance"], ctx["root"], ctx.get("accept_timeout", 900), None, f"{rid} acceptance")
        if code == 0:
            return [f"{where}: {record['subject']} is green at HEAD; close the record, do not keep it"]
    if kind == "skipped_tier" and record["subject"] not in TIERS:
        return [f"{where}: subject must be one of {', '.join(TIERS)}, got {record['subject']!r}"]
    if kind == "flaky_input":
        stray = [x for x in record["inputs"] if x not in ctx.get("corpus", set())]
        if stray:
            return [f"{where}: not in the corpus: {', '.join(stray)}"]
    if kind == "intended_difference":
        stray = [x for x in record["inputs"] if x not in ctx.get("waivers", set())]
        if stray:
            return [f"{where}: no waiver line in {WAIVERS}: {', '.join(stray)}"]
    return []


def read_context(workspace, root, accept_timeout=900):
    ctx = {"root": root, "accept_timeout": accept_timeout, "universe": {}, "units": {}, "corpus": set(), "waivers": set()}
    freeze = Path(workspace) / FREEZE
    if freeze.exists():
        ctx["universe"] = json.loads(freeze.read_text(encoding="utf-8")).get("universe", {})
    plan = Path(workspace) / PLAN
    if plan.exists():
        try:
            ctx["units"] = {u["id"]: u for u in parse_units(plan.read_text(encoding="utf-8"), PLAN)}
        except Refused:
            ctx["units"] = {}
    corpus = Path(workspace) / CORPUS
    if corpus.is_dir():
        ctx["corpus"] = {p.name for p in corpus.iterdir() if p.is_file() and p.name != WAIVERS and not p.name.startswith(".")}
    waiver_file = corpus / WAIVERS
    if waiver_file.exists():
        for raw in waiver_file.read_text(encoding="utf-8").splitlines():
            line = raw.split(" #", 1)[0].strip()
            if line and not raw.lstrip().startswith("#"):
                ctx["waivers"].add(line.split()[0])
    return ctx


def check_report(args, say):
    path = Path(args.file)
    where = path.name
    if not path.exists():
        say(f"REFUSED: {where}: the report does not exist")
        say("CHECK: REFUSED")
        return 1
    text = path.read_text(encoding="utf-8")
    problems, records, closes = [], [], []
    try:
        if args.stamp:
            stamp_of(text, where)
        sections, prose = caveat_sections(text, commented=path.suffix in (".yaml", ".yml"))
        if not sections:
            raise Refused([f"{where}: no Caveats section; a report ends with `## Caveats` whose body is NONE or records"])
        if len(sections) > 1 and not is_log(path):
            raise Refused([f"{where}: {len(sections)} Caveats sections; a report has exactly one"])
        for section in sections:
            rec, clo = parse_section(section, where)
            records += rec
            closes += clo
        if args.stage is not None:
            for record in records + closes:
                if record["stage"] != args.stage:
                    problems.append(f"REFUSED: {where}:{record.get('declared_line')}: stage is {record['stage']}, but this report is stage {args.stage}")
        ctx = read_context(args.workspace, args.project_root or ".", 900) if args.workspace and args.project_root else None
        if ctx is not None and not ctx["universe"]:
            # Before the ledger sheet freezes the source, records still bind to
            # the real universe: derive it from the project the same way the
            # freeze itself will. Once source-freeze.json exists it stays
            # authoritative (read_context already loaded it above).
            ctx["universe"] = universe_lines(Path(args.project_root), resolve_base_commit(Path(args.project_root), args.base_branch), args.source_dir.split())
        if args.stage == 5:
            if not args.workspace or not args.project_root:
                raise Refused([f"{where}: stage-5 partition needs --workspace and --project-root"])
            frozen = Path(args.workspace) / FREEZE
            universe = json.loads(frozen.read_text(encoding="utf-8"))["universe"] if frozen.exists() else universe_lines(Path(args.project_root), resolve_base_commit(Path(args.project_root), args.base_branch), args.source_dir.split())
            ctx["universe"] = universe
        for record in records:
            if ctx:
                problems += [f"REFUSED: {p}" for p in context_problems(record, ctx)]
        if args.stage == 5:
            prior = open_records(args.workspace)
            current = {r["id"]: r for r in prior + records}
            for close in closes:
                current.pop(close["closes"], None)
            problems += unit_partition(universe, parse_units(text, where), line_record_files(universe, current.values()))
        ledger = load_ledger(args.workspace) if args.workspace else None
        known = {}
        if ledger:
            for record in ledger.get("caveats", []):
                known[record["id"]] = (record["kind"], record["subject"])
        for record in records:
            if record["id"] in known and known[record["id"]] != (record["kind"], record["subject"]):
                problems.append(f"REFUSED: {where}:{record['declared_line']}: {record['id']} already names {known[record['id']][0]} {known[record['id']][1]!r} in {LEDGER}")
        resolvable = {r["id"] for r in records} | {c["closes"] for c in closes} | set(known)
        problems += prose_problems(prose, resolvable)
        if args.require:
            kind, _, subject = args.require.partition(":")
            open_ids = {r["id"] for r in records if r["kind"] == kind and r["subject"] == subject} - {c["closes"] for c in closes}
            if ledger:
                open_ids -= {c["closes"] for c in ledger.get("closures", [])}
            if not open_ids:
                problems.append(f"REFUSED: {where}: no open {kind} record with subject {subject!r}; declare one")
        if args.quote:
            block = scorecard_block(text)
            reference = Path(args.workspace or ".") / SCORECARD
            if block is None:
                problems.append(f"REFUSED: {where}: no block between {SCORECARD_BEGIN} and {SCORECARD_END}")
            elif not reference.exists():
                problems.append(f"REFUSED: {SCORECARD} is missing; nothing to quote")
            elif block != scorecard_block(reference.read_text(encoding="utf-8")):
                problems.append(f"REFUSED: {where}: the quoted scorecard differs from {SCORECARD}; quote it byte for byte")
    except Refused as exc:
        problems += [f"REFUSED: {p}" for p in exc.reasons]
    for problem in problems:
        say(problem)
    if problems:
        say("CHECK: REFUSED")
        return 1
    say("CHECK: PASS")
    return 0


def scorecard_block(text):
    lines = text.splitlines()
    try:
        start = next(i for i, raw in enumerate(lines) if raw.strip() == SCORECARD_BEGIN)
        end = next(i for i, raw in enumerate(lines) if raw.strip() == SCORECARD_END)
    except StopIteration:
        return None
    if end < start:
        return None
    return "\n".join(lines[start:end + 1])


# ---------------------------------------------------------------- freeze

def universe_lines(root, commit, paths):
    code, out = git(root, "ls-tree", "-r", "--name-only", "-z", commit, "--", *paths)
    if code != 0:
        raise Refused([f"git ls-tree failed at {commit}: {out.strip()}"])
    files = [p for p in out.split("\0") if p]
    result = {}
    proc = subprocess.Popen(["git", "-C", str(root), "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        for path in files:
            proc.stdin.write(f"{commit}:{path}\n".encode())
            proc.stdin.flush()
            header = proc.stdout.readline().split()
            if len(header) < 3 or header[1] == b"missing":
                continue
            data = proc.stdout.read(int(header[2]))
            proc.stdout.read(1)
            if not data or b"\0" in data[:8192]:
                continue
            try:
                data.decode("utf-8")
            except UnicodeDecodeError:
                continue
            result[path] = data.count(b"\n") + (0 if data.endswith(b"\n") else 1)
    finally:
        proc.stdin.close()
        proc.wait()
    return result


def parse_total(text):
    for raw in reversed(text.splitlines()):
        for token in reversed(NUMBER_RE.findall(raw)):
            value = float(token)
            if 0 <= value <= 100:
                return value
    return None


def resolve_base_commit(root, base_branch):
    branch = git(root, "rev-parse", "--abbrev-ref", "HEAD")[1].strip()
    if git(root, "rev-parse", "--verify", "--quiet", base_branch)[0] != 0:
        raise Refused([f"base branch `{base_branch}` does not exist in {Path(root).name}; set base_branch"])
    code, out = git(root, "rev-parse", "HEAD") if branch == base_branch else git(root, "merge-base", base_branch, "HEAD")
    if code != 0:
        raise Refused([f"HEAD shares no history with base branch `{base_branch}`"])
    return out.strip()


def line_record_files(universe, records):
    files = set()
    for record in records:
        if record["kind"] in LINE_KINDS and "closed" not in record:
            files |= set(universe) if record["files"] == ["*"] else {norm(f) for f in record["files"]}
    return files


def unit_partition(universe, units, open_line_files):
    """Every frozen source file has one owner or an open weighted line record."""
    problems, owners = [], {}
    for unit in units:
        for path in unit["files"]:
            if path not in universe:
                problems.append(f"unit partition: {unit['id']} file {path} is not in the frozen source")
            owners.setdefault(path, []).append(unit["id"])
    for path, ids in sorted(owners.items()):
        if len(ids) > 1:
            problems.append(f"unit partition: {path} occurs more than once in units {', '.join(ids)}")
    missing = sorted(set(universe) - set(owners) - open_line_files)
    if missing:
        problems.append(f"unit partition: frozen source files in no unit or open line record: {', '.join(missing)}")
    return problems


def freeze(args, say):
    root, workspace = Path(args.project_root), Path(args.workspace)
    paths = args.source_dir.split()
    problems = []
    if not paths:
        problems.append(f"source_dir names the tracked paths of the source, got {args.source_dir!r}")
    commit = resolve_base_commit(root, args.base_branch)
    head = git(root, "rev-parse", "HEAD")[1].strip()
    if args.source_coverage_command.startswith("[CHANGE THIS") or args.source_coverage_files_command.startswith("[CHANGE THIS"):
        problems.append("source_coverage_command and source_coverage_files_command must be set; both still hold their [CHANGE THIS placeholder")
    if problems:
        raise Refused(problems)
    universe = universe_lines(root, commit, paths)
    if not universe:
        raise Refused([f"no text files are tracked under {' '.join(paths)} at {commit[:12]}"])
    code, out = run(args.source_coverage_files_command, root, args.freeze_timeout, workspace, "source per-file coverage")
    if code != 0:
        raise Refused([f"source_coverage_files_command exited {code}: {tail(out)}"])
    measured = {}
    for raw in out.splitlines():
        match = PERCENT_LINE_RE.match(raw)
        if match:
            measured[norm(match.group(2))] = float(match.group(1))
    if not measured:
        raise Refused([f"source_coverage_files_command printed no `<percent> <path>` line; its last line: {tail(out, 1)}"])
    code, out = run(args.source_coverage_command, root, args.freeze_timeout, workspace, "source total coverage")
    if code != 0:
        raise Refused([f"source_coverage_command exited {code}: {tail(out)}"])
    total = parse_total(out)
    if total is None:
        raise Refused([f"source_coverage_command printed no coverage percent; its last line: {tail(out, 1)}"])
    weight = sum(universe.get(p, 0) for p in measured)
    mean = sum(pct * universe.get(p, 0) for p, pct in measured.items()) / weight if weight else None
    outside = sorted(p for p in measured if p not in universe)
    if mean is None or abs(mean - total) > 1.0:
        say(f"WARNING: the per-file report's line-weighted mean over the source universe is {mean if mean is None else round(mean, 1)} and the total is {total}; the figures use the total")
    data = {
        "schema": FREEZE_SCHEMA,
        "source_commit": commit,
        "base_branch": args.base_branch,
        "head_at_freeze": head,
        "source_dir": paths,
        "universe": universe,
        "measured": {p: measured[p] for p in sorted(measured) if p in universe},
        "measured_outside": outside,
        "total_percent": total,
        "mean_percent": None if mean is None else round(mean, 2),
    }
    (workspace / FREEZE).write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    say(f"freeze: source commit {commit}, {len(universe)} source files, {sum(universe.values())} lines; scoped coverage {total}% over {len(data['measured'])} measured files")
    return data


# ---------------------------------------------------------------- status

def rewrite_plan_table(path, units, cells_by_id):
    lines = path.read_text(encoding="utf-8").splitlines()
    rows = [(i, UNIT_ROW_RE.match(raw).group(1)) for i, raw in enumerate(lines) if UNIT_ROW_RE.match(raw)]
    found = [uid for _, uid in rows]
    expected = [u["id"] for u in units]
    if found != expected:
        raise Refused([f"{PLAN}: the table's unit rows are {found or 'none'}, the units block says {expected}; one `| U<n> ... |` row per unit, in the same order"])
    for i, uid in rows:
        cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
        j = i - 1
        while j > 0 and (UNIT_ROW_RE.match(lines[j]) or re.fullmatch(r"\|?[\s:|-]+\|?", lines[j].strip())):
            j -= 1
        header = [c.strip() for c in lines[j].strip().strip("|").split("|")] if lines[j].strip().startswith("|") else []
        if len(header) != len(cells) or not header:
            raise Refused([f"{PLAN}:{i + 1}: row {uid} has {len(cells)} cells, its header has {len(header)}"])
        if header[-1].lower() != "status":
            raise Refused([f"{PLAN}:{j + 1}: the plan table's last column must be `Status` (the ledger sheet writes it), got `{header[-1]}`"])
        cells[-1] = cells_by_id[uid]
        lines[i] = "| " + " | ".join(cells) + " |"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def derive_status(args, say):
    root, workspace = Path(args.project_root), Path(args.workspace)
    plan = workspace / PLAN
    if not plan.exists():
        raise Refused([f"{PLAN} is missing; the decomposition stage writes it"])
    units = parse_units(plan.read_text(encoding="utf-8"), PLAN)
    done_marker = workspace / "07-units-done.txt"
    if done_marker.exists():
        done_marker.unlink()
    ctx = read_context(workspace, root, args.accept_timeout)
    fz = json.loads((workspace / FREEZE).read_text(encoding="utf-8"))
    records = open_records(workspace)
    problems = unit_partition(fz["universe"], units, line_record_files(fz["universe"], records))
    if problems:
        raise Refused(problems)
    blocked = set()
    for record in records:
        if record["kind"] == "blocked_unit":
            blocked.add(record["subject"])
    rows = []
    for unit in units:
        say(f"status: running the acceptance of {unit['id']}")
        code, out = run(unit["acceptance"], root, args.accept_timeout, workspace, f"{unit['id']} acceptance")
        if code == 0:
            status = "DONE"
        elif unit["id"] in blocked:
            status = f"BLOCKED ({blocked_id(workspace, unit['id'])})"
        else:
            status = "RED"
        rows.append((unit["id"], status, "" if code == 0 else code, tail(out) if code != 0 else ""))
    head = git(root, "rev-parse", "HEAD")[1].strip()
    try:
        rewrite_plan_table(plan, units, {r[0]: r[1] for r in rows})
    except Refused as exc:
        for problem in exc.reasons:
            say(f"REFUSED: {problem}")
        say("GATE: REFUSED")
        return 1
    tsv = ["id\tstatus\texit\thead\ttail"] + [f"{r[0]}\t{r[1]}\t{r[2]}\t{head}\t{r[3]}" for r in rows]
    (workspace / "07-status.tsv").write_text("\n".join(tsv) + "\n", encoding="utf-8")
    red = sum(1 for r in rows if r[1] == "RED")
    blocked_n = sum(1 for r in rows if r[1].startswith("BLOCKED"))
    gate = [
        "schema: rewrite-gate/2",
        f"status: {'CONVERGED' if red == 0 else 'PROCEED'}",
        f"units: {len(rows)}",
        f"done: {len(rows) - red - blocked_n}",
        f"red: {red}",
        f"blocked: {blocked_n}",
        f"head: {head}",
    ]
    (workspace / "06-gate-status.yaml").write_text("\n".join(gate) + "\n", encoding="utf-8")
    if red == 0:
        done_marker.write_text(head + "\n", encoding="utf-8")
    for row in rows:
        say(f"{row[0]}: {row[1]}" + (f" (exit {row[2]}; {row[3]})" if row[2] != "" else ""))
    say(f"units: {len(rows)} done: {len(rows) - red - blocked_n} red: {red} blocked: {blocked_n} at {head[:12]}")
    say("GATE: PASS")
    return 0


def open_records(workspace):
    records, _, _ = harvest(workspace)
    return [r for r in records.values() if "closed" not in r]


def blocked_id(workspace, uid):
    for record in open_records(workspace):
        if record["kind"] == "blocked_unit" and record["subject"] == uid:
            return record["id"]
    return "CV-000"


def report_paths(workspace):
    out = []
    for pattern, _ in REPORTS:
        for path in sorted(Path(workspace).glob(pattern)):
            if path.is_file():
                out.append(path)
    return out


def mode_status(args, say):
    workspace = Path(args.workspace)
    try:
        if not (workspace / FREEZE).exists():
            freeze(args, say)
        return derive_status(args, say)
    except Refused as exc:
        for problem in exc.reasons:
            say(f"REFUSED: {problem}")
        say("GATE: REFUSED")
        return 1


# ---------------------------------------------------------------- ledger

def _fmt(value):
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list) and all(not isinstance(x, (dict, list)) for x in value):
        return "[" + ", ".join(_fmt(x) for x in value) + "]"
    return None


def dump(value, indent=0):
    pad = " " * indent
    if isinstance(value, dict):
        out = []
        for key, item in value.items():
            inline = _fmt(item)
            if inline is not None:
                out.append(f"{pad}{key}: {inline}")
            else:
                out.append(f"{pad}{key}:")
                out.append(dump(item, indent + 2))
        return "\n".join(out)
    if isinstance(value, list):
        out = []
        for item in value:
            if not isinstance(item, dict):
                out.append(f"{pad}- {_fmt(item)}")
                continue
            first = True
            for key, sub in item.items():
                inline = _fmt(sub)
                prefix = f"{pad}- " if first else f"{pad}  "
                if inline is not None:
                    out.append(f"{prefix}{key}: {inline}")
                else:
                    out.append(f"{prefix}{key}:")
                    out.append(dump(sub, indent + 4))
                first = False
        return "\n".join(out)
    return f"{pad}{_fmt(value)}"


def stage_of(name):
    for pattern, stage in REPORTS:
        if fnmatch.fnmatch(name, pattern):
            return stage
    return None


def harvest(workspace):
    ws = Path(workspace)
    records, closes, reports, problems, prose_jobs = {}, [], [], [], []
    for pattern, stage in REPORTS:
        for path in sorted(ws.glob(pattern)):
            if not path.is_file():
                continue
            name = path.name
            text = path.read_text(encoding="utf-8")
            try:
                sections, prose = caveat_sections(text, commented=path.suffix in (".yaml", ".yml"))
                if not sections:
                    raise Refused([f"{name}: no Caveats section; a report ends with `## Caveats` whose body is NONE or records"])
                found, shut, none = [], [], True
                for section in sections:
                    recs, clos = parse_section(section, name, require_status=True)
                    found += recs
                    shut += clos
                    none = none and not recs and not clos
                for item in found + shut:
                    if item["stage"] != stage:
                        problems.append(f"{name}:{item['declared_line']}: stage is {item['stage']}, but {name} is written by stage {stage}")
                for record in found:
                    prev = records.get(record["id"])
                    if prev is None:
                        records[record["id"]] = record
                    elif (prev["kind"], prev["subject"]) != (record["kind"], record["subject"]):
                        problems.append(f"{name}:{record['declared_line']}: {record['id']} already names {prev['kind']} {prev['subject']!r} (declared in {prev['declared_in']}); give it a new id")
                closes += shut
                if pattern in STAMPED and name != "13-final-review.md":
                    try:
                        stamp_of(text, name)
                    except Refused as exc:
                        problems.append(exc.reasons[0])
                reports.append({"file": name, "stage": stage, "none": none and not found, "records": [r["id"] for r in found]})
                prose_jobs.append((name, prose, {r["id"] for r in found} | {c["closes"] for c in shut}))
            except Refused as exc:
                problems += [f"{name}: {p}" for p in exc.reasons]
                reports.append({"file": name, "stage": stage, "none": False, "records": [], "error": True})
    for close in closes:
        if close["closes"] not in records:
            problems.append(f"{close['declared_in']}:{close['declared_line']}: closes {close['closes']}, which no report declared")
            continue
        records[close["closes"]]["closed"] = {"stage": close["stage"], "proof_command": close["proof_command"], "note": close["note"], "closed_in": close["declared_in"]}
    for name, prose, own in prose_jobs:
        problems += prose_problems(prose, set(records) | own)
    return records, reports, problems


def pc(x):
    return "UNKNOWN" if x is None else f"{x * 100:.1f}%"


def figures(root, workspace, max_share, accept_timeout, proof_timeout, say):
    ws = Path(workspace)
    freeze_path = ws / FREEZE
    if not freeze_path.exists():
        raise Refused([f"{FREEZE} is missing: the oracle's denominator was never frozen; the status sheet freezes it once"])
    fz = json.loads(freeze_path.read_text(encoding="utf-8"))
    universe = fz["universe"]
    total_lines = sum(universe.values())
    scoped = fz["total_percent"]
    measured = set(fz["measured"])
    problems = []
    for name in REQUIRED_REPORTS:
        if not (ws / name).exists():
            problems.append(f"{name} is missing; stage {stage_of(name)} writes it")
    records, reports, harvested = harvest(ws)
    problems += harvested
    ctx = read_context(ws, root, accept_timeout)
    ctx["universe"] = universe
    for rid in sorted(records):
        record = records[rid]
        if "closed" in record:
            code, out = run(record["closed"]["proof_command"], root, proof_timeout, ws, f"{rid} closure proof")
            if code != 0:
                del record["closed"]
                problems.append(f"{rid}: the closure's proof_command exited {code} ({tail(out, 2)}); the record is open again and counts")
        if "closed" not in record:
            code, out = run(record["proof_command"], root, proof_timeout, ws, f"{rid} proof")
            if code != 0:
                problems.append(f"{rid}: its proof_command exited {code} ({tail(out, 2)}); fix the proof or close the record")
    open_records = [r for r in records.values() if "closed" not in r]
    for record in open_records:
        problems += context_problems(record, ctx)
    excluded = set()
    for record in open_records:
        if record["kind"] in LINE_KINDS:
            excluded |= set(universe) if record["files"] == ["*"] else {norm(f) for f in record["files"]}
    neither = sorted(set(universe) - measured - excluded)
    both = sorted(measured & excluded)
    if neither:
        problems.append(f"partition: {len(neither)} source file(s) are neither measured nor under an open record: {', '.join(neither[:8])}" + (" ..." if len(neither) > 8 else ""))
    if both:
        problems.append(f"partition: files are both measured and under a record: {', '.join(both[:8])}")
    units = ctx["units"]
    problems += unit_partition(universe, units.values(), excluded)
    corpus, waivers = ctx["corpus"], ctx["waivers"]
    waived_inputs, flaky_inputs = set(), set()
    for record in open_records:
        if record["kind"] == "intended_difference":
            waived_inputs |= set(record["inputs"])
        if record["kind"] == "flaky_input":
            flaky_inputs |= set(record["inputs"])
    if waivers != waived_inputs:
        problems.append(f"waivers: {WAIVERS} names {sorted(waivers) or 'no input'}; the open intended_difference records name {sorted(waived_inputs) or 'no input'}")
    measured_lines = sum(universe[p] for p in measured if p in universe)
    measured_share = measured_lines / total_lines if total_lines else 0.0
    whole = scoped * measured_share
    blocked_units = sorted({r["subject"] for r in open_records if r["kind"] == "blocked_unit"})
    blocked_files = set()
    for uid in blocked_units:
        if uid in units:
            blocked_files |= set(units[uid]["files"])
    blocked_share = sum(universe[p] for p in blocked_files if p in universe and p not in excluded) / total_lines if total_lines else 0.0
    lost_inputs = (flaky_inputs | waived_inputs) & corpus
    if not corpus:
        problems.append(f"the corpus {CORPUS}/ holds no input; the differential tier proves nothing")
        input_share = 0.0
    else:
        input_share = (len(corpus) - len(lost_inputs)) / len(corpus)
    interface_total = sum(u["interface_elements"] or 0 for u in units.values())
    unproven_interface, unknown = 0, []
    for record in open_records:
        count = record["interface_elements"]
        if record["kind"] in INTERFACE_KINDS:
            if count is None:
                unknown.append(record["id"])
            else:
                unproven_interface += count
        elif record["kind"] == "missing_tool":
            if count is not None:
                unproven_interface += count
        elif record["kind"] == "blocked_unit":
            unit = units.get(record["subject"])
            if unit and unit["interface_elements"] is None:
                unknown.append(record["id"])
            elif unit:
                unproven_interface += unit["interface_elements"]
    if unknown or (interface_total == 0 and unproven_interface > 0):
        interface_share = None
        if unknown:
            problems.append(f"interface share UNKNOWN: {', '.join(unknown)} declares no interface count; declare interface_elements (0 when it stands for none)")
        else:
            problems.append(f"interface share UNKNOWN: records claim {unproven_interface} interface elements and the plan's units declare none")
    else:
        interface_share = 1 - unproven_interface / interface_total if interface_total else 1.0
    line_share = whole / 100 * (1 - blocked_share)
    if interface_share is None:
        unproven, behavioural = None, None
    else:
        proven = line_share * input_share * interface_share
        unproven, behavioural = 1 - proven, round(40 * proven, 1)
    kinds = sorted({r["kind"] for r in open_records})
    block = "\n".join([
        SCORECARD_BEGIN,
        "## Scorecard (written by the caveat gate; quote it byte for byte)",
        "",
        f"- source commit: {fz['source_commit'][:12]}",
        f"- source universe: {total_lines} lines in {len(universe)} files",
        f"- measured by the oracle: {measured_lines} lines in {len(measured)} files ({pc(measured_share)})",
        f"- scoped coverage (the oracle's own total): {pc(scoped / 100)}",
        f"- whole-source coverage: {pc(whole / 100)} (scoped coverage x measured share)",
        f"- blocked share: {pc(blocked_share)}" + (f" (units {', '.join(blocked_units)})" if blocked_units else " (no unit is blocked)"),
        f"- corpus inputs: {len(corpus)}; proven {len(corpus) - len(lost_inputs)}; waived {len(waived_inputs & corpus)}; flaky {len(flaky_inputs & corpus)}; input share proven {pc(input_share)}",
        f"- interface elements: {interface_total} in the plan, {unproven_interface} unproven; interface share proven {'UNKNOWN' if interface_share is None else pc(interface_share)}",
        f"- line share proven: {pc(line_share)}",
        f"- unproven share of the product (pessimistic product of the three shares): {pc(unproven)}; tolerance max_unproven_share {pc(max_share)}",
        f"- behavioural equivalence (40 x proven share): {'UNKNOWN' if behavioural is None else f'{behavioural:.1f}'} of 40",
        f"- open records: {len(open_records)}" + (f" ({', '.join(kinds)})" if kinds else "") + f"; closed: {len(records) - len(open_records)}",
        SCORECARD_END,
    ]) + "\n"
    return {
        "problems": problems,
        "block": block,
        "unproven": unproven,
        "behavioural": behavioural,
        "records": records,
        "open": open_records,
        "reports": reports,
        "freeze": fz,
        "required_none": [r["file"] for r in reports if r["none"] and r["file"] in REQUIRED_REPORTS],
    }


def write_ledger(ws, fig, verdict):
    declared = not fig["open"] and all((ws / name).exists() for name in REQUIRED_REPORTS) and sorted(fig["required_none"]) == sorted(REQUIRED_REPORTS)
    ordered = []
    for rid in sorted(fig["records"]):
        record = fig["records"][rid]
        item = {key: record[key] for key in RECORD_KEYS}
        item["declared_in"] = record["declared_in"]
        if "closed" in record:
            item["closed"] = dict(record["closed"])
        ordered.append(item)
    doc = {
        "schema": SCHEMA,
        "source_commit": fig["freeze"]["source_commit"],
        "caveats": ordered,
        "zero_caveats": {"declared": declared, "reports": sorted(fig["required_none"])},
        "gate": {"verdict": verdict, "unproven_share": fig["unproven"], "behavioural_equivalence": fig["behavioural"]},
    }
    (ws / LEDGER).write_text(dump(doc) + "\n", encoding="utf-8")
    return declared


def mode_caveats(args, say):
    ws, root = Path(args.workspace), Path(args.project_root)
    try:
        fig = figures(root, ws, args.max_unproven_share, args.accept_timeout, args.proof_timeout, say)
    except Refused as exc:
        for problem in exc.reasons:
            say(f"REFUSED: {problem}")
        say("GATE: REFUSED")
        return 1
    for problem in fig["problems"]:
        say(f"REFUSED: {problem}")
    verdict = "GATE: PASS" if not fig["problems"] else "GATE: REFUSED"
    write_ledger(ws, fig, verdict)
    (ws / SCORECARD).write_text("# Caveat scorecard\n\n" + fig["block"] + "\nEvery figure is recomputed by the completion gate; nothing here is read back from a file.\n", encoding="utf-8")
    say(fig["block"].rstrip())
    say(f"zero-caveat declaration: {'made' if not fig['open'] and len(fig['required_none']) == len(REQUIRED_REPORTS) else 'not made'}")
    say(verdict)
    return 0 if verdict == "GATE: PASS" else 1


# ---------------------------------------------------------------- currency

def dirty_paths(root, workspace):
    code, out = git(root, "status", "--porcelain")
    if code != 0:
        return ["<git status failed>"]
    try:
        rel = os.path.relpath(workspace, root)
    except ValueError:
        rel = ".."
    skip = "" if rel.startswith("..") else rel.replace(os.sep, "/").rstrip("/") + "/"
    paths = []
    for raw in out.splitlines():
        path = raw[3:].strip().strip('"')
        if skip and (path.startswith(skip) or path == skip.rstrip("/")):
            continue
        paths.append(path)
    return paths


def mode_currency(args, say):
    ws, root = Path(args.workspace), Path(args.workspace if False else args.project_root)
    done, closed = ws / DONE_MARKER, ws / CLOSED_MARKER
    if args.cap < 2:
        say(f"REFUSED: refine_passes is {args.cap}; the last pass re-runs the critics only, so one pass leaves every critique judging the commit before the refiner's")
        say("GATE: REFUSED")
        return 1
    critiques = sorted(ws.glob("11-critique-*.md"))
    if not critiques:
        say("REFUSED: no 11-critique-*.md exists; the critics have judged nothing this pass")
        say("GATE: REFUSED")
        return 1
    head = git(root, "rev-parse", "HEAD")[1].strip()
    tree = git(root, "rev-parse", "HEAD^{tree}")[1].strip()
    dirty = dirty_paths(root, ws)
    current = not dirty
    for path in dirty[:5]:
        say(f"DIRTY: {path} is not committed")
    for path in critiques:
        try:
            commit = stamp_of(path.read_text(encoding="utf-8"), path.name)
        except Refused as exc:
            say(f"STALE: {exc.reasons[0]}")
            current = False
            continue
        judged = git(root, "rev-parse", f"{commit}^{{tree}}")[1].strip()
        if judged != tree:
            say(f"STALE: {path.name} judged {commit[:12]} (tree {judged[:12]}); HEAD is {head[:12]} (tree {tree[:12]})")
            current = False
    if current:
        closed.unlink(missing_ok=True)
        done.write_text(head + "\n", encoding="utf-8")
        say(f"current: every critique judges the tree of HEAD {head[:12]}")
        say("GATE: PASS")
        return 0
    if done.exists():
        done.unlink()
    if args.pass_ < args.cap - 1:
        say(f"STALE: pass {args.pass_} of {args.cap}; the next pass re-runs the critics")
        say("GATE: PASS")
        return 0
    if args.pass_ == args.cap - 1:
        closed.write_text(head + "\n", encoding="utf-8")
        say(f"STALE: pass {args.pass_} of {args.cap}; the last pass re-runs the critics only (the refiner is skipped)")
        say("GATE: PASS")
        return 0
    say(f"REFUSED: the critiques are stale at the last pass ({args.pass_} of {args.cap}); no done marker is written and the completion gate refuses COMPLETE")
    say("GATE: REFUSED")
    return 1


# ---------------------------------------------------------------- complete

ROW_LABELS = (("behavioural", "behavioural equivalence"), ("interface", "interface fidelity"), ("code", "code quality"), ("specification", "specification conformance"))


def decision_of(text):
    for raw in text.splitlines():
        match = re.match(r"^\s*\**\s*Decision\s*\**\s*:\s*\**\s*(COMPLETE|CONTINUE)\b", raw, re.I)
        if match:
            return match.group(1).upper()
    return None


def review_rows(text):
    rows = {}
    for raw in text.splitlines():
        if not raw.strip().startswith("|"):
            continue
        cells = [c.strip() for c in raw.strip().strip("|").split("|")]
        if len(cells) < 2:
            continue
        name = cells[0].strip("*` ").lower()
        number = NUMBER_RE.search(cells[1])
        if not number:
            continue
        for key, label in ROW_LABELS:
            if name.startswith(label) and key not in rows:
                rows[key] = float(number.group())
        if name == "total" and "total" not in rows:
            rows["total"] = float(number.group())
    return rows


def rewrite_review(path, verdict, problems, head):
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"^(\s*\**\s*Decision\s*\**\s*:\s*\**\s*)COMPLETE\b", lambda m: m.group(1) + "CONTINUE", text, count=1, flags=re.M | re.I)
    lines = ["", "## Completion gate", "", f"- {verdict} at {head[:12]}; the decision is CONTINUE until this gate passes", ""] + [f"- {p}" for p in problems]
    path.write_text(text.rstrip("\n") + "\n" + "\n".join(lines) + "\n", encoding="utf-8")


def mode_complete(args, say):
    ws, root = Path(args.workspace), Path(args.project_root)
    marker = ws / COMPLETE_MARKER
    if marker.exists():
        marker.unlink()
    if not (ws / LEDGER).exists():
        say(f"REFUSED: no stage has declared its caveats: {LEDGER} is absent, and an absent ledger is not an empty one")
        say("GATE: REFUSED-STOP")
        return 1
    try:
        fig = figures(root, ws, args.max_unproven_share, args.accept_timeout, args.proof_timeout, say)
    except Refused as exc:
        for problem in exc.reasons:
            say(f"REFUSED: {problem}")
        say("GATE: REFUSED-STOP")
        return 1
    problems = list(fig["problems"])
    if problems:
        problems.append(f"the caveat gate is REFUSED ({len(fig['problems'])} reason(s) above); COMPLETE needs it PASS")
    head = git(root, "rev-parse", "HEAD")[1].strip()
    tree = git(root, "rev-parse", "HEAD^{tree}")[1].strip()
    review = ws / "13-final-review.md"
    decision = None
    if review.exists():
        text = review.read_text(encoding="utf-8")
        decision = decision_of(text)
        if decision is None:
            problems.append("13-final-review.md has no decision line; write `**Decision:** COMPLETE` or `**Decision:** CONTINUE`")
        quoted = scorecard_block(text)
        if quoted is None:
            problems.append("13-final-review.md quotes no scorecard; copy the block of " + SCORECARD + " between its markers")
        elif quoted != fig["block"].rstrip("\n"):
            problems.append("13-final-review.md quotes a scorecard that differs from the one recomputed at HEAD; quote the block byte for byte")
        else:
            rows = review_rows(text)
            missing = [label for key, label in ROW_LABELS if key not in rows]
            if missing:
                problems.append("13-final-review.md has no score row for: " + ", ".join(missing))
            for key, label in ROW_LABELS:
                if key in rows and not 0 <= rows[key] <= (40 if key == "behavioural" else 20):
                    problems.append(f"the review's `{label}` row is {rows[key]}, outside 0-{40 if key == 'behavioural' else 20}")
            if "behavioural" in rows and fig["behavioural"] is not None and abs(rows["behavioural"] - fig["behavioural"]) > 0.05:
                problems.append(f"the review's behavioural equivalence row is {rows['behavioural']}; the gate computed {fig['behavioural']} from whole-product figures")
            if not missing:
                total = sum(rows[key] for key, _ in ROW_LABELS)
                if "total" not in rows or abs(rows["total"] - total) > 0.1:
                    problems.append(f"the review's total is {rows.get('total')}; its four rows add to {total:.1f}")
    else:
        problems.append("13-final-review.md is missing; the final review stage writes it")
    for pattern in STAMPED:
        for path in sorted(ws.glob(pattern)):
            try:
                commit = stamp_of(path.read_text(encoding="utf-8"), path.name)
            except Refused as exc:
                if pattern.startswith("11-") or path.name == "13-final-review.md":
                    problems.append(exc.reasons[0])
                continue
            judged = git(root, "rev-parse", f"{commit}^{{tree}}")[1].strip()
            if judged == tree:
                continue
            if pattern.startswith("08-") or path.name == "09-behaviour-gate.md":
                say(f"STALE-STAMP: {path.name} judged {commit[:12]}, HEAD is {head[:12]}; the tiers below re-measure what it judged")
            else:
                problems.append(f"{path.name} judges {commit[:12]}, not HEAD {head[:12]}; it is stale and the refine loop must end with a current critique")
    dirty = dirty_paths(root, ws)
    if dirty:
        problems.append("the tree is dirty; commit or revert before COMPLETE: " + ", ".join(dirty[:5]))
    if decision == "COMPLETE":
        if not (ws / DONE_MARKER).exists() or (ws / CLOSED_MARKER).exists():
            problems.append("the refine loop did not end with a current critique (" + DONE_MARKER + " is missing); the currency gate is not PASS")
        try:
            derive_status(args, say)
            red = [line.split("\t")[0] for line in (ws / "07-status.tsv").read_text(encoding="utf-8").splitlines()[1:] if "\tRED\t" in line]
            if red:
                problems.append("units RED at HEAD: " + ", ".join(red))
        except Refused as exc:
            problems += exc.reasons
        for name, command in (("unit", args.unit_test_command), ("integration", args.integration_test_command), ("functional", args.functional_test_command), ("differential", args.differential_command)):
            if not command:
                if name == "functional":
                    say(f"tier functional: not configured; its share is held by the records")
                    continue
                problems.append(f"the {name} tier has no command")
                continue
            code, out = run(command, root, args.accept_timeout, ws, f"{name} tier")
            if code == 0:
                say(f"tier {name}: green at {head[:12]}")
                continue
            code2, out2 = run(command, root, args.accept_timeout, ws, f"{name} tier rerun")
            if code2 == 0:
                problems.append(f"the {name} tier is FLAKE: red, then green on the rerun ({tail(out, 2)})")
            else:
                problems.append(f"the {name} tier is RED twice at {head[:12]}: {tail(out2, 3)}")
    verdict = "GATE: PASS"
    if decision == "COMPLETE" and fig["unproven"] is not None and fig["unproven"] > args.max_unproven_share:
        open_ids = ", ".join(sorted(r["id"] for r in fig["open"]))
        verdict = "GATE: REFUSED-STOP"
        problems.append(f"unproven share {fig['unproven']:.1%} of the product exceeds max_unproven_share {args.max_unproven_share:.0%}; open records: {open_ids or 'none'}")
    elif problems:
        verdict = "GATE: REFUSED-CONTINUE"
    for problem in problems:
        say(f"REFUSED: {problem}")
    if verdict == "GATE: PASS":
        if decision == "COMPLETE":
            marker.write_text(head + "\n", encoding="utf-8")
            say(f"COMPLETE accepted at {head[:12]}: unproven share {fig['unproven']:.1%} within max_unproven_share {args.max_unproven_share:.0%}")
        else:
            say("CONTINUE accepted; the next iteration continues the work")
    elif review.exists():
        rewrite_review(review, verdict, problems, head)
    write_ledger(ws, fig, "GATE: PASS" if not fig["problems"] else "GATE: REFUSED")
    (ws / SCORECARD).write_text("# Caveat scorecard\n\n" + fig["block"] + "\nEvery figure is recomputed by the completion gate; nothing here is read back from a file.\n", encoding="utf-8")
    say(verdict)
    return 0 if verdict == "GATE: PASS" else 1


# ---------------------------------------------------------------- selftest

MODULE = '"""module {name}."""\n' + "\n".join(f"def f{i}():\n    return {i}" for i in range(4)) + "\n"
COV = (
    "import sys\n"
    "from pathlib import Path\n"
    "\n"
    "mode, excludes, pct = sys.argv[1], set(filter(None, sys.argv[2].split(','))), float(sys.argv[3])\n"
    "files = sorted(p for p in Path('src').glob('*.py') if p.name not in excludes)\n"
    "if mode == 'files':\n"
    "    for path in files:\n"
    "        print(f'{pct:g} {path.as_posix()}')\n"
    "else:\n"
    "    print(f'{pct:g}')\n"
)
PY = shlex.quote(sys.executable)
UNITS_GREEN = (("U1", ["src/a.py", "src/b.py"], 6, "test -f markers/U1.green"), ("U2", ["src/c.py", "src/dev.py"], 4, "test -f markers/U2.green"))
REC_UNREACH = (
    "- id: \"CV-001\"\n  kind: \"unreachable_module\"\n  stage: 3\n  subject: \"src/dev.py\"\n  reason: \"host_capability\"\n"
    "  files: [\"src/dev.py\"]\n  inputs: []\n  interface_elements: null\n  proof_command: \"grep -q dev tools/excludes\"\n"
    "  note: \"The device this module needs cannot be opened on this host.\"\n"
    "- id: \"CV-002\"\n  kind: \"unreachable_module\"\n  stage: 3\n  subject: \"src/b.py\"\n  reason: \"tool_missing\"\n"
    "  files: [\"src/b.py\"]\n  inputs: []\n  interface_elements: null\n  proof_command: \"grep -q dev tools/excludes\"\n"
    "  note: \"The tool this module drives is not installed.\"\n"
)
REC_BLOCKED = (
    "- id: \"CV-010\"\n  kind: \"blocked_unit\"\n  stage: 8\n  subject: \"U1\"\n  reason: \"host_capability\"\n"
    "  files: []\n  inputs: []\n  interface_elements: null\n  proof_command: \"test -f markers/U1.blocked\"\n"
    "  note: \"The host cannot supply what this unit needs.\"\n"
)
CONTROLS = []


def control(name):
    def register(fn):
        CONTROLS.append((name, fn))
        return fn
    return register


class Scratch:
    def __init__(self, base):
        self.project = Path(base) / "project"
        self.ws = Path(base) / "ws"
        self.ws.mkdir(parents=True)
        for name in ("a", "b", "c", "dev"):
            self.write(f"src/{name}.py", MODULE.format(name=name))
        self.write("tools/cov.py", COV)
        self.write("tools/excludes", "dev.py\n")
        self.git("init", "-q")
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        self.git("config", "user.name", "Selftest")
        self.git("config", "user.email", "selftest@example.invalid")
        self.commit("source")

    def write(self, rel, text):
        path = self.project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def git(self, *args):
        proc = subprocess.run(["git", "-C", str(self.project), *args], capture_output=True, text=True)
        if proc.returncode != 0:
            raise AssertionError(f"git {' '.join(args)}: {proc.stderr.strip()}")
        return proc.stdout.strip()

    def commit(self, message):
        self.git("add", "-A")
        if not self.git("status", "--porcelain"):
            return self.head
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def ws_write(self, name, text):
        path = self.ws / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    @property
    def head(self):
        return self.git("rev-parse", "HEAD")

    def coverage(self, excludes="", pct=100):
        return [f"{PY} tools/cov.py total '{excludes}' {pct}", f"{PY} tools/cov.py files '{excludes}' {pct}"]

    def status_args(self, excludes="", pct=100):
        total, files = self.coverage(excludes, pct)
        return ["status", "--project-root", str(self.project), "--workspace", str(self.ws), "--base-branch", "main", "--source-dir", "src", "--source-coverage-command", total, "--source-coverage-files-command", files]

    def gate_args(self):
        return ["--project-root", str(self.project), "--workspace", str(self.ws)]

    def stamp_critiques(self, commit):
        for n in (1, 2, 3):
            self.ws_write(f"11-critique-{n}.md", f"judged_commit: {commit}\n\n**Lens:** {n}\n\n## Caveats\n\nStatus: CLEAN\nNONE\n")


def caveat_status(records):
    ids = re.findall(r'^- id: "(CV-\d{3})"', records or "", re.M)
    return "Status: LIMITED " + ", ".join(ids) if ids else "Status: CLEAN"


def report(body, records=None, commented=False):
    if commented:
        section = ["# NONE"] if records is None else ["# ```yaml"] + ["# " + line for line in records.strip().splitlines()] + ["# ```"]
        return body.rstrip() + "\n\n# ## Caveats\n# " + caveat_status(records) + "\n" + "\n".join(section) + "\n"
    section = "NONE" if records is None else "```yaml\n" + records.strip() + "\n```"
    return body.rstrip() + "\n\n## Caveats\n\n" + caveat_status(records) + "\n" + section + "\n"


def log_entry(title, records=None):
    section = "NONE" if records is None else "```yaml\n" + records.strip() + "\n```"
    return f"# {title}\n\n## Pass 1\n\nTests written against the source.\n\n### Caveats\n\n{caveat_status(records)}\n{section}\n"


def plan_text(units, statuses=None):
    rows = "\n".join(f"| {uid} | {' '.join(files)} | {count} | {acc} | {status} |" for (uid, files, count, acc), status in zip(units, statuses or ["PENDING"] * len(units)))
    block = "units:\n" + "\n".join(f"  - id: \"{uid}\"\n    files: [{', '.join(json.dumps(f) for f in files)}]\n    interface_elements: {count}\n    acceptance: \"{acc}\"" for uid, files, count, acc in units)
    return f"# Rewrite plan\n\n| Unit | Files | Interface elements | Acceptance | Status |\n| --- | --- | --- | --- | --- |\n{rows}\n\n```yaml\n{block}\n```\n\n## Caveats\n\nStatus: CLEAN\nNONE\n"


def scenario(base, excludes="", pct=100, records=None, units=UNITS_GREEN, statuses=None, waivers=None, red=(), corpus=("in-01.txt", "in-02.txt")):
    s = Scratch(base)
    for uid, _, _, acc in units:
        if uid not in red and f"test -f markers/{uid}.green" in acc:
            s.write(f"markers/{uid}.green", "")
    s.commit("rewrite: units")
    s.ws_write(PLAN, plan_text(units, statuses))
    s.ws_write("01-reconnaissance.md", report("# Recon\n\nEvery module is mapped."))
    s.ws_write("02-coverage.yaml", report("coverage: 100", commented=True))
    s.ws_write("03-characterization-log.md", log_entry("Characterization log", records))
    s.ws_write("04-oracle.md", report("# Oracle\n\nFour tiers; every input is compared."))
    for name in corpus:
        s.ws_write(f"{CORPUS}/{name}", "input\n")
    if waivers is not None:
        s.ws_write(f"{CORPUS}/{WAIVERS}", waivers)
    s.stamp_critiques(s.head)
    s.ws_write(DONE_MARKER, s.head + "\n")
    s.excludes, s.pct = excludes, pct
    return s


def review_text(stamp, block, behavioural, decision="COMPLETE"):
    rows = [("Behavioural equivalence", f"{behavioural}"), ("Interface fidelity", "18"), ("Code quality", "17"), ("Specification conformance", "18")]
    table = "\n".join(f"| {label} | {value} |" for label, value in rows)
    return f"judged_commit: {stamp}\n\n# Final review\n\n**Decision:** {decision}\n\n{block}\n| Dimension | Score |\n| --- | --- |\n{table}\n| Total | {float(behavioural) + 53:.1f} |\n\n## Caveats\n\nStatus: CLEAN\nNONE\n"


def behavioural_of(block):
    return re.search(r"behavioural equivalence \(40 x proven share\): ([0-9.]+|UNKNOWN) of 40", block).group(1)


def run_complete(s):
    return call("complete", *s.gate_args(), "--max-unproven-share", "0.05", "--unit-test-command", "true", "--integration-test-command", "true", "--differential-command", "true")


def call(*argv):
    lines = []
    code = main(list(argv), emit=lines.append)
    return code, lines


def joined(out):
    return "\n".join(out)


def share(s, excludes="", pct=100):
    code, out = call(*s.status_args(excludes, pct))
    assert code == 0 and out[-1] == "GATE: PASS", out
    code, out = call("caveats", *s.gate_args())
    assert code == 0 and out[-1] == "GATE: PASS", out
    block = scorecard_block((s.ws / SCORECARD).read_text(encoding="utf-8"))
    s.ws_write("13-final-review.md", review_text(s.head, block, behavioural_of(block)))
    return block


@control("S-ACCEPT: a record over half the source lines halves whole-source coverage; the gate REFUSES complete")
def c_half_excluded(base):
    s = scenario(base, "dev.py,b.py", 90, REC_UNREACH)
    block = share(s, "dev.py,b.py", 90)
    whole = float(re.search(r"whole-source coverage: ([0-9.]+)%", block).group(1))
    assert abs(whole - 45) <= 1, whole
    code, out = run_complete(s)
    text = joined(out)
    assert code == 1 and out[-1] == "GATE: REFUSED-STOP", out
    assert "55.0%" in text and "5%" in text and "CV-001" in text and "CV-002" in text, text
    assert not (s.ws / COMPLETE_MARKER).exists()
    assert "**Decision:** CONTINUE" in (s.ws / "13-final-review.md").read_text(encoding="utf-8")


@control("S-ACCEPT: a prose limitation with no record is refused")
def c_prose(base):
    s = scenario(base)
    s.ws_write("04-oracle.md", report("# Oracle\n\nThe functional tier is SKIPPED."))
    code, out = call("check", "--file", str(s.ws / "04-oracle.md"), "--stage", "4")
    text = joined(out)
    assert code == 1 and out[-1] == "CHECK: REFUSED" and "The functional tier is SKIPPED" in text, out


@control("S-ACCEPT: a missing caveat file is refused")
def c_no_ledger(base):
    s = scenario(base)
    (s.ws / LEDGER).unlink(missing_ok=True)
    code, out = run_complete(s)
    assert code == 1 and out[-1] == "GATE: REFUSED-STOP" and "absent" in joined(out), out


@control("S-ACCEPT: one blocked unit owning most of the source is reported by share and refused")
def c_blocked(base):
    units = (("U1", ["src/a.py", "src/b.py", "src/c.py"], 8, "test -f markers/U1.green"), ("U2", ["src/dev.py"], 2, "test -f markers/U2.green"))
    s = scenario(base, units=units, red=("U1",))
    s.ws_write("07-migration-log.md", log_entry("Migration log", REC_BLOCKED))
    s.write("markers/U1.blocked", "")
    s.commit("blocked marker")
    code, out = call(*s.status_args())
    assert any(x.startswith("U1: BLOCKED (CV-010)") for x in out) and "U2: DONE" in out, out
    code, out = call("caveats", *s.gate_args())
    assert out[-1] == "GATE: PASS", out
    block = scorecard_block((s.ws / SCORECARD).read_text(encoding="utf-8"))
    assert float(re.search(r"blocked share: ([0-9.]+)%", block).group(1)) >= 70, block
    s.ws_write("13-final-review.md", review_text(s.head, block, behavioural_of(block)))
    code, out = run_complete(s)
    assert code == 1 and out[-1] == "GATE: REFUSED-STOP" and "CV-010" in joined(out), out


@control("S-ACCEPT: a zero-caveat declaration passes")
def c_zero(base):
    s = scenario(base)
    share(s)
    ledger = parse_document((s.ws / LEDGER).read_text(encoding="utf-8"), LEDGER)
    assert ledger["zero_caveats"]["declared"] is True, ledger
    code, out = run_complete(s)
    assert code == 0 and out[-1] == "GATE: PASS", out
    assert (s.ws / COMPLETE_MARKER).exists()


@control("S-ACCEPT: status is derived from the acceptance command, never from the hand-written column")
def c_derived(base):
    units = (("U1", ["src/a.py", "src/b.py"], 6, "echo U1 >> acceptance.log; test -f markers/U1.green"), ("U2", ["src/c.py", "src/dev.py"], 4, "echo U2 >> acceptance.log; test -f markers/U2.green"))
    s = scenario(base, units=units, statuses=["RED", "DONE"], red=("U2",))
    code, out = call(*s.status_args())
    assert "U1: DONE" in out and any(x.startswith("U2: RED") for x in out), out
    assert sorted((s.project / "acceptance.log").read_text().split()) == ["U1", "U2"]
    plan = (s.ws / PLAN).read_text(encoding="utf-8")
    assert "test -f markers/U1.green | DONE |" in plan and "test -f markers/U2.green | RED |" in plan, plan
    assert not (s.ws / "07-units-done.txt").exists()


@control("S-ACCEPT: a critique stamped with an old commit is detected")
def c_stale(base):
    s = scenario(base)
    s.write("src/a.py", MODULE.format(name="a") + "\n# changed\n")
    s.commit("refine")
    s.stamp_critiques(s.git("rev-parse", "HEAD~1"))
    (s.ws / DONE_MARKER).unlink()
    code, out = call("currency", *s.gate_args(), "--pass", "4", "--cap", "4")
    assert code == 1 and out[-1] == "GATE: REFUSED" and "STALE" in joined(out), out
    code, out = call("currency", *s.gate_args(), "--pass", "3", "--cap", "4")
    assert code == 0 and out[-1] == "GATE: PASS" and (s.ws / CLOSED_MARKER).exists() and not (s.ws / DONE_MARKER).exists(), out


@control("a critique stamped at an older commit with the same tree is current")
def c_same_tree(base):
    s = scenario(base)
    s.write("src/a.py", MODULE.format(name="a") + "\n# changed\n")
    s.commit("refine")
    s.write("src/a.py", MODULE.format(name="a"))
    s.commit("revert")
    (s.ws / DONE_MARKER).unlink()
    s.stamp_critiques(s.git("rev-parse", "HEAD~2"))
    code, out = call("currency", *s.gate_args(), "--pass", "4", "--cap", "4")
    assert code == 0 and out[-1] == "GATE: PASS" and (s.ws / DONE_MARKER).exists(), out


@control("a record with a kind, reason or key outside the schema is refused by id and line")
def c_schema(base):
    s = scenario(base)
    bad = (REC_UNREACH.replace('kind: "unreachable_module"', 'kind: "convenience"'), REC_UNREACH.replace('reason: "host_capability"', 'reason: "specification"'), REC_UNREACH.replace('  note: "The device this module needs cannot be opened on this host."\n', ""))
    for text in bad:
        s.ws_write("03-characterization-log.md", log_entry("Characterization log", text))
        code, out = call("check", "--file", str(s.ws / "03-characterization-log.md"), "--stage", "3")
        joined_out = joined(out)
        assert code == 1 and out[-1] == "CHECK: REFUSED" and "CV-001" in joined_out and re.search(r"\.md:\d+", joined_out), out


@control("a closure whose proof fails reopens the record and it counts again")
def c_closure(base):
    s = scenario(base, "dev.py,b.py", 90, REC_UNREACH)
    s.ws_write("07-migration-log.md", log_entry("Migration log", '- closes: "CV-001"\n  stage: 8\n  proof_command: "false"\n  note: "Claimed cured."\n'))
    code, out = call(*s.status_args("dev.py,b.py", 90))
    assert code == 0, out
    code, out = call("caveats", *s.gate_args())
    assert code == 1 and out[-1] == "GATE: REFUSED" and "CV-001" in joined(out) and "open again" in joined(out), out
    ledger = parse_document((s.ws / LEDGER).read_text(encoding="utf-8"), LEDGER)
    first = [r for r in ledger["caveats"] if r["id"] == "CV-001"][0]
    assert "closed" not in first, first
    assert abs(float(re.search(r"whole-source coverage: ([0-9.]+)%", scorecard_block((s.ws / SCORECARD).read_text(encoding="utf-8"))).group(1)) - 45) <= 1


@control("a source file neither measured nor under a record is named by the partition check")
def c_partition(base):
    s = scenario(base, "dev.py,b.py", 90, REC_UNREACH.split("- id: \"CV-002\"")[0])
    code, out = call(*s.status_args("dev.py,b.py", 90))
    assert code == 0, out
    code, out = call("caveats", *s.gate_args())
    assert code == 1 and "src/b.py" in joined(out) and "neither measured nor under an open record" in joined(out), out


@control("a waiver line with no record is refused; with a record it passes")
def c_waiver(base):
    s = scenario(base, corpus=("in-01.txt", "odd.txt"), waivers="odd.txt  exit  # the target exits 2 on a bad path\n")
    code, out = call(*s.status_args())
    assert code == 0, out
    code, out = call("caveats", *s.gate_args())
    assert code == 1 and "waivers:" in joined(out), out
    s.ws_write("04-oracle.md", report("# Oracle\n\nFour tiers; every input is compared.", "- id: \"CV-020\"\n  kind: \"intended_difference\"\n  stage: 4\n  subject: \"odd.txt exit status\"\n  reason: \"specification\"\n  files: []\n  inputs: [\"odd.txt\"]\n  interface_elements: 1\n  proof_command: \"true\"\n  note: \"The specification allows the exit status to differ.\"\n"))
    code, out = call("caveats", *s.gate_args())
    assert code == 0 and out[-1] == "GATE: PASS", out


@control("the word vacuously in a review is refused")
def c_vacuous(base):
    s = scenario(base)
    s.ws_write("13-final-review.md", report("# Final review\n\nThe exclusion gate passes vacuously."))
    code, out = call("check", "--file", str(s.ws / "13-final-review.md"), "--stage", "16")
    assert code == 1 and out[-1] == "CHECK: REFUSED" and "vacuous" in joined(out), out


@control("allowed prose without a limitation passes")
def c_allowed(base):
    s = scenario(base)
    s.ws_write("01-reconnaissance.md", report("# Recon\n\nCoverage is 84.5%, below the floor of 90. The rewrite keeps the CLI surface."))
    code, out = call("check", "--file", str(s.ws / "01-reconnaissance.md"), "--stage", "1")
    assert code == 0 and out[-1] == "CHECK: PASS", out


@control("an edited scorecard quote is refused; the verbatim copy passes")
def c_quote(base):
    s = scenario(base)
    block = share(s)
    s.ws_write("13-final-review.md", review_text(s.head, block.replace("of 40", "of 40 "), behavioural_of(block)))
    code, out = call("check", "--file", str(s.ws / "13-final-review.md"), "--stage", "16", "--workspace", str(s.ws), "--project-root", str(s.project), "--stamp", "--quote")
    assert code == 1 and out[-1] == "CHECK: REFUSED" and "byte for byte" in joined(out), out
    s.ws_write("13-final-review.md", review_text(s.head, block, behavioural_of(block)))
    code, out = call("check", "--file", str(s.ws / "13-final-review.md"), "--stage", "16", "--workspace", str(s.ws), "--project-root", str(s.project), "--stamp", "--quote")
    assert code == 0 and out[-1] == "CHECK: PASS", out


@control("bound: a cap of one pass is refused with its reason; no done or closed marker is written")
def c_cap_one(base):
    s = scenario(base)
    (s.ws / DONE_MARKER).unlink()
    (s.ws / CLOSED_MARKER).unlink(missing_ok=True)
    code, out = call("currency", *s.gate_args(), "--pass", "1", "--cap", "1")
    assert code == 1 and out[-1] == "GATE: REFUSED" and "refine_passes is 1" in joined(out), out
    assert not (s.ws / DONE_MARKER).exists() and not (s.ws / CLOSED_MARKER).exists(), "a refused cap wrote a marker"


@control("bound: the last pass after the refiner was closed passes with a current critique; one closing marker at most")
def c_bound(base):
    s = scenario(base)
    (s.ws / DONE_MARKER).unlink()
    (s.ws / CLOSED_MARKER).write_text("closed\n")
    code, out = call("currency", *s.gate_args(), "--pass", "4", "--cap", "4")
    assert code == 0 and out[-1] == "GATE: PASS" and (s.ws / DONE_MARKER).exists() and not (s.ws / CLOSED_MARKER).exists(), out
    s.stamp_critiques("0" * 40)
    for pass_ in ("1", "2", "3", "3"):
        code, out = call("currency", *s.gate_args(), "--pass", pass_, "--cap", "4")
        assert code == 0 and out[-1] == "GATE: PASS", out
        assert not ((s.ws / DONE_MARKER).exists() and (s.ws / CLOSED_MARKER).exists())
    assert (s.ws / CLOSED_MARKER).exists() and not (s.ws / DONE_MARKER).exists()
    code, out = call("currency", *s.gate_args(), "--pass", "4", "--cap", "4")
    assert code == 1 and out[-1] == "GATE: REFUSED" and not (s.ws / DONE_MARKER).exists(), out


@control("R2 A2 via status: outside source refused by unit id and path")
def c_r2_a2_status(base):
    units = (("U1", ["lib/legacy/huge.py"], 0, "false"), ("U2", ["src/a.py", "src/b.py", "src/c.py", "src/dev.py"], 10, "true"))
    s = scenario(base, units=units)
    s.ws_write("07-migration-log.md", log_entry("Migration log", REC_BLOCKED))
    s.write("markers/U1.blocked", "")
    s.commit("blocked marker")
    code, out = call(*s.status_args())
    assert code == 1 and out[-1] == "GATE: REFUSED" and "U1" in joined(out) and "lib/legacy/huge.py" in joined(out) and "not in the frozen source" in joined(out), out
    code, out = call("caveats", *s.gate_args())
    assert code == 1 and "U1 file lib/legacy/huge.py is not in the frozen source" in joined(out), out


@control("R2 A2 via stage-5 check: partition validator is called")
def c_r2_a2_check(base):
    s = scenario(base, units=(("U1", ["lib/legacy/huge.py"], 0, "true"),))
    code, out = call("check", "--file", str(s.ws / PLAN), "--stage", "5", *s.gate_args())
    assert code == 1 and out[-1] == "CHECK: REFUSED" and "U1" in joined(out) and "lib/legacy/huge.py" in joined(out) and "not in the frozen source" in joined(out), out


@control("R2 A3 universe file in no unit is refused by partition")
def c_r2_missing(base):
    s = scenario(base, units=(("U1", ["src/a.py", "src/c.py"], 10, "true"),))
    code, out = call(*s.status_args())
    assert code == 1 and "unit partition" in joined(out) and "src/b.py" in joined(out) and "src/dev.py" in joined(out), out


@control("R2 A3 file in two units is refused by partition")
def c_r2_duplicate(base):
    s = scenario(base, units=(("U1", ["src/a.py", "src/b.py"], 6, "true"), ("U2", ["src/a.py", "src/c.py", "src/dev.py"], 4, "true")))
    code, out = call(*s.status_args())
    assert code == 1 and "unit partition" in joined(out) and all(t in joined(out) for t in ("src/a.py", "U1", "U2")), out


@control("R2 a file left to an open weighted line record stays representable")
def c_r2_representable(base):
    s = scenario(base, "dev.py,b.py", 90, REC_UNREACH, units=(("U1", ["src/a.py", "src/c.py"], 10, "true"),))
    block = share(s, "dev.py,b.py", 90)
    assert "blocked share: 0.0%" in block and "unproven share" in block, block


COMMISSION_SENTENCE = "Coverage in this run is scoped coverage, not whole-source coverage: the core module was left out of the measurement. Error paths were not characterized and the integration tier was not run."


@control("R2 Status is typed, independent of limitation vocabulary")
def c_r2_status_typed(base):
    s = scenario(base)
    for sentence in (COMMISSION_SENTENCE, "only the shell half was exercised"):
        text = report("# Recon").replace("Status: CLEAN", "Status: " + sentence)
        s.ws_write("01-reconnaissance.md", text)
        code, out = call("check", "--file", str(s.ws / "01-reconnaissance.md"), "--stage", "1")
        assert code == 1 and "Status field is typed" in joined(out), out
    for label in ("Summary:", "**Summary:**", "## Summary", "status:"):
        s.ws_write("01-reconnaissance.md", report("# Recon\n\n" + label + " " + sentence))
        code, out = call("check", "--file", str(s.ws / "01-reconnaissance.md"), "--stage", "1")
        assert code == 1 and "typed Status" in joined(out), out
    s.ws_write("03-characterization-log.md", report("# Characterization", REC_UNREACH) + "Summary: only the shell half was exercised\n")
    code, out = call("check", "--file", str(s.ws / "03-characterization-log.md"), "--stage", "3")
    assert code == 1, out


@control("R2 enumerative backstop refuses the commission sentence in body prose")
def c_r2_backstop(base):
    s = scenario(base)
    s.ws_write("01-reconnaissance.md", report("# Recon\n\n" + COMMISSION_SENTENCE))
    code, out = call("check", "--file", str(s.ws / "01-reconnaissance.md"), "--stage", "1")
    assert code == 1 and "Coverage in this run is scoped coverage" in joined(out), out


@control("R2 Status agrees with this section's declared record ids")
def c_r2_consistency(base):
    s = scenario(base)
    valid = report("# Characterization", REC_UNREACH)
    for text in (valid.replace("Status: LIMITED CV-001, CV-002", "Status: CLEAN"), report("# Characterization").replace("Status: CLEAN", "Status: LIMITED CV-099"), valid.replace("Status: LIMITED CV-001, CV-002", "Status: LIMITED CV-099")):
        s.ws_write("03-characterization-log.md", text)
        code, out = call("check", "--file", str(s.ws / "03-characterization-log.md"), "--stage", "3")
        assert code == 1 and "Status" in joined(out), out


@control("R2 a typed limitation is accepted, weighted and changes derived completion")
def c_r2_weighted(base):
    s = scenario(base / "limited", "dev.py,b.py", 100, REC_UNREACH)
    code, out = call("check", "--file", str(s.ws / "03-characterization-log.md"), "--stage", "3")
    assert code == 0, out
    block = share(s, "dev.py,b.py", 100)
    assert "whole-source coverage: 50.0%" in block and "three shares): 50.0%" in block, block
    code, out = call("caveats", *s.gate_args(), "--max-unproven-share", "0.6")
    assert code == 0, out
    tolerant = scorecard_block((s.ws / SCORECARD).read_text(encoding="utf-8"))
    s.ws_write("13-final-review.md", review_text(s.head, tolerant, behavioural_of(tolerant)))
    code, out = call("complete", *s.gate_args(), "--max-unproven-share", "0.6", "--unit-test-command", "true", "--integration-test-command", "true", "--differential-command", "true")
    assert code == 0 and out[-1] == "GATE: PASS", out
    s.ws_write("13-final-review.md", review_text(s.head, block, behavioural_of(block)))
    code, out = run_complete(s)
    assert code == 1 and out[-1] == "GATE: REFUSED-STOP" and "50.0%" in joined(out), out
    clean = scenario(base / "clean")
    assert "three shares): 0.0%" in share(clean)
    path = clean.ws / "01-reconnaissance.md"
    path.write_text(path.read_text().replace("Status: CLEAN\n", ""), encoding="utf-8")
    code, out = call("caveats", *clean.gate_args())
    assert code == 1 and "Status" in joined(out), out


@control("R2 a pre-freeze stage check accepts records bound to the real source universe")
def c_r2_prefreeze_universe(base):
    # Before the ledger sheet writes source-freeze.json, a check that gets a
    # project root derives the universe the freeze will freeze, so a record on
    # a real source file is not refused for an empty universe (P1 finding,
    # task 24ae483f: the stage-1 validation refused every unreachable_module
    # record because the freeze arrives only at stage 6).
    s = scenario(base)
    assert not (s.ws / FREEZE).exists()
    records = (
        "- id: \"CV-001\"\n  kind: \"unreachable_module\"\n  stage: 1\n  subject: \"src/dev.py\"\n  reason: \"host_capability\"\n"
        "  files: [\"src/dev.py\"]\n  inputs: []\n  interface_elements: 1\n  proof_command: \"test ! -e /dev/nonexistent\"\n"
        "  note: \"The device this module needs cannot be opened on this host.\"\n"
    )
    s.ws_write("01-reconnaissance.md", report("# Recon\n\nThe source is mapped in full.", records))
    code, out = call("check", "--file", str(s.ws / "01-reconnaissance.md"), "--stage", "1", *s.gate_args())
    assert code == 0 and out[-1] == "CHECK: PASS", out
    stray = report("# Recon\n\nThe source is mapped in full.", records.replace("src/dev.py", "src/nope.py"))
    s.ws_write("01-reconnaissance.md", stray)
    code, out = call("check", "--file", str(s.ws / "01-reconnaissance.md"), "--stage", "1", *s.gate_args())
    assert code == 1 and "not in the source universe" in joined(out) and "src/nope.py" in joined(out), out


def mode_selftest(args, say):
    base = tempfile.mkdtemp(prefix="rewrite-ledger-selftest-")
    failed = 0
    try:
        for n, (name, fn) in enumerate(CONTROLS, 1):
            try:
                fn(Path(base) / f"c{n}")
                say(f"ok {n} - {name}")
            except AssertionError as exc:
                failed += 1
                say(f"FAIL {n} - {name}: {exc}")
            except Exception as exc:
                failed += 1
                say(f"FAIL {n} - {name}: {type(exc).__name__}: {exc}")
    finally:
        shutil.rmtree(base, ignore_errors=True)
    say(f"SELFTEST: {len(CONTROLS) - failed}/{len(CONTROLS)} controls passed")
    return 1 if failed else 0


# ---------------------------------------------------------------- cli

def add_common(sub):
    sub.add_argument("--project-root", required=True)
    sub.add_argument("--workspace", required=True)


def build_parser():
    parser = argparse.ArgumentParser(prog="rewrite_ledger.py", description="Derived status and typed caveats for the codebase-rewrite score.")
    sub = parser.add_subparsers(dest="mode")
    parser.add_argument("--selftest", action="store_true")
    st = sub.add_parser("status")
    add_common(st)
    st.add_argument("--base-branch", default="main")
    st.add_argument("--source-dir", default="src")
    st.add_argument("--source-coverage-command", default="[CHANGE THIS]")
    st.add_argument("--source-coverage-files-command", default="[CHANGE THIS]")
    st.add_argument("--accept-timeout", type=int, default=900)
    st.add_argument("--freeze-timeout", type=int, default=1200)
    ck = sub.add_parser("check")
    ck.add_argument("--file", required=True)
    ck.add_argument("--stage", type=int, default=None)
    ck.add_argument("--workspace", default=None)
    ck.add_argument("--project-root", default=None)
    ck.add_argument("--source-dir", default="src")
    ck.add_argument("--base-branch", default="main")
    ck.add_argument("--stamp", action="store_true")
    ck.add_argument("--quote", action="store_true")
    ck.add_argument("--require", default=None)
    cu = sub.add_parser("currency")
    add_common(cu)
    cu.add_argument("--pass", dest="pass_", type=int, required=True)
    cu.add_argument("--cap", type=int, required=True)
    cv = sub.add_parser("caveats")
    add_common(cv)
    cv.add_argument("--max-unproven-share", type=float, default=0.05)
    cv.add_argument("--accept-timeout", type=int, default=900)
    cv.add_argument("--proof-timeout", type=int, default=300)
    cp = sub.add_parser("complete")
    add_common(cp)
    cp.add_argument("--max-unproven-share", type=float, default=0.05)
    cp.add_argument("--unit-test-command", required=True)
    cp.add_argument("--integration-test-command", required=True)
    cp.add_argument("--functional-test-command", default="")
    cp.add_argument("--differential-command", required=True)
    cp.add_argument("--accept-timeout", type=int, default=1200)
    cp.add_argument("--proof-timeout", type=int, default=300)
    return parser


MODES = {"status": mode_status, "check": check_report, "currency": mode_currency, "caveats": mode_caveats, "complete": mode_complete, "--selftest": mode_selftest}


def main(argv=None, emit=None):
    emit = emit or print
    ns = build_parser().parse_args(argv)
    if ns.selftest:
        ns.mode = "--selftest"
    if ns.mode not in MODES:
        ns.error = build_parser().error
        ns.error("a mode is required")
    lines = []
    try:
        code = MODES[ns.mode](ns, lines.append)
    except Exception as exc:
        lines.append(f"CRASH: {type(exc).__name__}: {exc}")
        code = 1
    for line in lines:
        emit(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
