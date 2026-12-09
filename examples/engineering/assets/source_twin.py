#!/usr/bin/env python3
"""Build a textually different, behaviourally identical TWIN of a source tree.

Used by examples/engineering/codebase-rewrite.yaml (GH #595, oracle portability).
An oracle written by watching one implementation absorbs its accidents — log
wording, error text, names. A check that fails against a twin that only reads
differently is judging text, not behaviour, and will fail against the rewrite
for reasons that are not the rewrite's fault.

This helper makes a twin for the common case: it copies a PYTHON source tree
(it parses ``*.py`` and nothing else — for compiled, generated or vendored
code write a custom ``source_twin_command``; see the score's twin contract)
and mechanically rewrites every user-visible string literal (log messages,
error text, helper-built messages, module-level message constants) with an
in-place chunk reversal that keeps every ``%`` conversion and every
``{field}`` verbatim, WITHOUT changing behaviour. The rewrite is AST-based
(``ast.parse`` / ``ast.unparse``), so only literals move — no logic, no
names, no timing.

Modes
-----
prepare --src DIR --dst DIR
    Copy DIR to DST with every reachable user-visible message string in
    ``*.py`` files transformed. Refuses (exit 2, copy removed) when no
    message was reachable — that twin would BE the source. Prints the twin's
    run command shape on the last line.

gate --checks FILE --source-cmd CMD --twin-run CMD [--corpus DIR]
     [--weakness FILE] [--marker FILE] [--flake-runs N] [--timeout S]
    Run every check in --checks (TSV: ``check_id TAB command`` with an
    optional third column ``TAB probe``; both run through ``bash -c`` with
    $UNDER_TEST_RUN expanded to a command that runs the build under test)
    against SOURCE and TWIN.

    Run order, each stage before the next:

    1. Flake screen: every check runs ``--flake-runs`` times (default 3)
       against the SOURCE. Mixed verdicts → ``FLAKY``, listed by name and
       excluded from every count: a check that cannot agree with itself
       cannot judge a rewrite. It may not count toward the oracle until
       repaired, or removed with a ``check_id TAB flaky TAB reason``
       disposition — which the gate accepts ONLY for a check it judged FLAKY
       itself; on any other check that row is an input error, never a pardon.
    2. Twin identity: the gate refuses a twin that IS the source — a twin
       run line that names the source build (same command, or a different
       spelling resolving to the same file), or a twin whose observable
       text (stdout AND stderr) is byte-identical to the source's on every
       corpus input. A twin that changed nothing is not a twin. Exit 2.
    3. Per-check twin verification: a check WITH a probe is verified on its
       own invocation — the probe (never the check) drives source and twin,
       and a divergence in exit status or either stream makes that check
       ``TWIN-INVALID``: the twin misbehaves where this check looks, and the
       check is not judged. A row without a probe is ``UNVERIFIED`` if it
       fails on the twin: the gate was never shown how that check drives the
       build, so it cannot say whether the check judges text or the twin
       misbehaves — it refuses to guess, blocks the marker, and asks for the
       probe. (A row without a probe that PASSES on the twin is PORTABLE.)
    4. Classification:

      PORTABLE     passes on both builds
      TEXT-BOUND   passes on the source, fails on the twin (judges text)
      BROKEN       fails on the source on every run (not the gate's subject)
      FLAKY        mixed verdicts on the source across N runs
      TWIN-INVALID the twin diverged on this check's own invocation
      UNVERIFIED   fails on the twin, no probe: the gate will not guess whose
                   fault it is (add a probe; never counted, never clean)

    Before the checks run, the corpus (if given) is compared source vs twin
    on stdout, stderr AND exit status: any divergence makes the whole gate
    TWIN-INVALID (exit 2).

    --weakness FILE: when no twin is possible (the project declared
    ``source_twin_command: ""``), the gate writes this record instead of
    running, and exits 3 — a recorded named weakness, never a silent pass.
    With --marker, a clean gate (no listed TEXT-BOUND, no BROKEN, no FLAKY,
    no TWIN-INVALID, no UNVERIFIED) writes the marker; anything else writes
    nothing. Exit 1 when checks remain to repair; 2 when the twin or the
    inputs are at fault.

selftest
    Twenty-one controls, each with one mutation that must turn it red by
    name, and every control name unique — the count printed on the last line
    is the number of distinct names, computed two ways that must agree,
    never typed. They cover: the two twin-identity refusals (run line,
    observable text), per-check TWIN-INVALID on an uncovered divergence, an
    unprobed failing row refused as a verdict, the flake rule, a ``flaky``
    row that is not a pardon, f-string / nested-quote / multi-file /
    format-string twinning, the ``str % args`` message, the identity constant
    left alone, stderr divergence, the honest stdout-identical twin, custom
    run lines under the same guards, the altered-nothing refusal, and the
    two TSV readers (three-column checks rows, ``flaky`` dispositions).

Exit codes: 0 clean (or marker written) · 1 TEXT-BOUND/BROKEN/FLAKY remain ·
2 TWIN-INVALID or unusable inputs · 3 weakness recorded (no twin possible).
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Spans a message transform must keep verbatim so formatting still works:
# every % conversion (%% included) and every {field}/{} placeholder.
_PROTECTED = re.compile(
    r"%(?:%|[-#0 +]*\d*(?:\.\d+)?[hlL]?[diouxXeEfFgGcrsab])" r"|\{[^{}]*\}"
)


def _different(text: str) -> str:
    """A mechanically different rendering of the same message.

    Each literal chunk is reversed IN PLACE while every % conversion and
    every {field} stays verbatim and in order, so ``log.info("processed %s:
    %d items", ...)`` still formats (whole-string reversal would move the
    ``s`` off the ``%`` and the call would raise inside logging). Reversal
    keeps each line's character multiset and destroys every substring a
    grep or equality assert could anchor on, which is exactly what the gate
    must detect. Deterministic, reversible, touches nothing but message text.
    """
    out: list[str] = []
    i = 0
    for m in _PROTECTED.finditer(text):
        out.append(text[i : m.start()][::-1])
        out.append(m.group())
        i = m.end()
    out.append(text[i:][::-1])
    return "".join(out)


# ── prepare ──────────────────────────────────────────────────────────────────


LOG_METHODS = {
    "debug", "info", "warning", "warn", "error", "critical", "exception", "log",
}


def _message_calls(tree: ast.AST) -> list[ast.Call]:
    """print(...) / logger.<level>(...) / raise SomeError("...") call sites."""
    calls: list[ast.Call] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            if func.id == "print" or func.id.endswith(("Error", "Exception", "Warning")):
                calls.append(node)
        elif isinstance(func, ast.Attribute):
            if func.attr in LOG_METHODS or func.attr.endswith(
                ("Error", "Exception", "Warning")
            ):
                calls.append(node)
    return calls


def _collect_constants(node: ast.AST, seen: set[int]) -> None:
    """String Constants in positional args and f-string literal chunks."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        seen.add(id(node))
    elif isinstance(node, ast.JoinedStr):
        for child in node.values:
            _collect_constants(child, seen)
    elif isinstance(node, ast.Call):
        # nested format helpers keep their plain constants; a method's
        # receiver ("...".format(x)) is the message literal itself
        for arg in node.args:
            _collect_constants(arg, seen)
        if isinstance(node.func, ast.Attribute):
            _collect_constants(node.func.value, seen)
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        # `"... %d items" % n`: the template is the LEFT operand only. The
        # right side is the values, never message text.
        _collect_constants(node.left, seen)


def _message_targets(tree: ast.AST) -> set[int]:
    """ids of string Constants that carry user-visible message text.

    Three shapes, because a message does not have to sit directly in a
    print() call: (1) positional args of message calls (print, logging
    levels, exception constructors) and their f-string chunks; (2) literals
    RETURNED by a function — a helper-built message printed elsewhere by
    name; (3) module-level ALL_CAPS string constants — message catalogues.
    Guards like ``__name__ == "__main__"``, ``__all__``, dict keys, keyword
    arguments and docstrings are left alone: the twin must behave
    identically, and those strings are program identity, not visible text.
    The corpus verification and the stderr comparison are the safety net if
    a constant turns out to be load-bearing.
    """
    targets: set[int] = set()
    for call in _message_calls(tree):
        for arg in call.args:
            _collect_constants(arg, targets)
    for node in ast.walk(tree):
        if isinstance(node, ast.Return) and node.value is not None:
            _collect_constants(node.value, targets)
        elif isinstance(node, ast.Assign):
            value = node.value
            named = [
                t for t in node.targets
                if isinstance(t, ast.Name) and t.id.isupper()
            ]
            if named and not _is_identity_name(tree, named[0].id):
                _collect_constants(value, targets)
    return targets


def _is_identity_name(tree: ast.AST, name: str) -> bool:
    """True when a module constant's NAME is used as program identity.

    A string that is compared (``MODE == "FAST"``), used as a subscript key
    (``d[MODE]``) or tested for membership decides which code runs. Twinning
    it changes behaviour — the twin takes another branch — so such a constant
    is left exactly as written. Only the NAME is followed, within one module:
    a constant compared in another file is not visible to a single-file pass,
    and the corpus verification is the net for that case.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            sides: list[ast.expr] = [node.left, *node.comparators]
        elif isinstance(node, ast.Subscript):
            sl = node.slice
            sides = [sl.value if isinstance(sl, ast.Index) else sl]
        else:
            continue
        if any(isinstance(x, ast.Name) and x.id == name for x in sides):
            return True
    return False


def _twin_literals(tree: ast.AST) -> bool:
    """Transform user-visible message strings; touch nothing else."""
    targets = _message_targets(tree)
    changed = False
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) in targets
            and node.value
        ):
            new = _different(node.value)
            if new != node.value:
                node.value = new
                changed = True
    return changed


def prepare(src: Path, dst: Path) -> int:
    if not src.is_dir():
        print(f"PREPARE-FAIL {src} is not a directory")
        return 2
    if dst.exists():
        print(f"PREPARE-FAIL {dst} already exists; remove it first")
        return 2
    twin_root = dst
    shutil.copytree(src, twin_root, dirs_exist_ok=True)
    py_files = sorted(twin_root.rglob("*.py"))
    if not py_files:
        print(f"PREPARE-FAIL no Python files under {src}")
        shutil.rmtree(dst, ignore_errors=True)
        return 2
    altered = 0
    for path in py_files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError as exc:
            print(f"PREPARE-FAIL {path} does not parse: {exc}")
            shutil.rmtree(dst, ignore_errors=True)
            return 2
        if _twin_literals(tree):
            path.write_text(ast.unparse(tree) + "\n", encoding="utf-8")
            altered += 1
    if altered == 0:
        # A twin that altered nothing IS the source; handing it back would
        # be the silent pass the gate exists to refuse.
        print(
            f"PREPARE-FAIL no user-visible message string reachable under "
            f"{src}; the twin would be the source — write a custom "
            f"source_twin_command (see the score's twin contract)"
        )
        shutil.rmtree(dst, ignore_errors=True)
        return 2
    print(f"PREPARED twin at {dst} ({altered}/{len(py_files)} files altered)")
    # The run contract: same argv, rooted at the twin. Printed LAST.
    print(f"python3 {twin_root}/MAIN_SCRIPT_ARGS...")
    return 0


def _run(command: str, data: bytes | None = None, timeout: float = 60.0):
    proc = subprocess.run(
        ["bash", "-c", command],
        input=data,
        capture_output=True,
        timeout=timeout,
    )
    return (
        proc.stdout.decode("utf-8", "replace"),
        proc.stderr.decode("utf-8", "replace"),
        proc.returncode,
    )


def _same_information(a: str, b: str) -> bool:
    """Equal, or a permutation of the same characters per line.

    A twin BY DEFINITION reads differently, so raw stdout comparison would
    condemn every honest twin. The prepare transform reverses message
    chunks, and reversal preserves each output line's character multiset
    (f-string chunks are permuted in place around unchanged runtime values;
    % conversions and {fields} stay verbatim). Behaviour is therefore
    verified as: same exit code, same line count, and every differing line a
    permutation of the same characters — the twin carries the same
    information in a different rendering. A change that alters any byte's
    identity (a count, a name, a value) breaks the multiset and is refused.
    Named boundary: a behaviour change that only PERMUTES a line's
    characters is undetectable by this contract.
    """
    la, lb = a.splitlines(), b.splitlines()
    if len(la) != len(lb):
        return False
    return all(x == y or sorted(x) == sorted(y) for x, y in zip(la, lb))


def _same_behaviour(a: tuple[str, str, int], b: tuple, label: str) -> str | None:
    """None when the two runs carry the same information, else the reason."""
    if a[2] != b[2]:
        return f"{label}: source rc={a[2]} twin rc={b[2]}"
    if not _same_information(a[0], b[0]):
        return f"{label}: stdout differs beyond the twin's text rendering"
    if not _same_information(a[1], b[1]):
        return f"{label}: stderr differs beyond the twin's text rendering"
    return None


def _corpus_compare(
    source_cmd: str, twin_cmd: str, corpus: Path | None, timeout: float
) -> tuple[bool, str, bool]:
    """(behaviour_ok, detail, text_identical_on_every_input).

    text_identical is True only when stdout AND stderr are byte-identical on
    EVERY corpus input — the shape the twin-identity guard refuses (a twin
    that changed nothing). One differing stream on one input is an honest
    twin and never triggers it.
    """
    if corpus is None:
        return True, "no corpus given; literal-only AST rewrite assumed safe", False
    files = sorted(p for p in corpus.iterdir() if p.is_file())
    if not files:
        return True, "empty corpus", False
    identical = True
    for path in files:
        data = path.read_bytes()
        s = _run(source_cmd, data, timeout)
        t = _run(twin_cmd, data, timeout)
        reason = _same_behaviour(s, t, f"corpus input {path.name}")
        if reason is not None:
            return (
                False,
                f"{reason} — the twin changed behaviour",
                False,
            )
        if s[0] != t[0] or s[1] != t[1]:
            identical = False
    return True, f"corpus agrees on {len(files)} inputs (both streams)", identical


def verify(
    source_cmd: str, twin_cmd: str, corpus: Path | None, timeout: float = 60.0
) -> tuple[bool, str]:
    """The twin must behave like the source on the corpus, or be refused."""
    ok, detail, _ = _corpus_compare(source_cmd, twin_cmd, corpus, timeout)
    return ok, detail


# ── gate ─────────────────────────────────────────────────────────────────────


def read_checks(path: Path) -> list[tuple[str, str, str | None]]:
    """Rows of (check_id, command, probe-or-None).

    Two columns load as before; an optional third column is the probe — a
    command naming $UNDER_TEST_RUN that drives the build the way the check
    does. It must stay SEPARATE from the command: a reader that glued it on
    would execute the probe as part of the check it was meant to observe.
    """
    rows: list[tuple[str, str, str | None]] = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split(" #", 1)[0].rstrip()
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) == 2:
            rows.append((parts[0], parts[1], None))
        elif len(parts) == 3 and parts[2]:
            rows.append((parts[0], parts[1], parts[2]))
        else:
            raise ValueError(
                f"checks line {number} is not "
                f"'check_id<TAB>command[<TAB>probe]' with a non-empty probe: "
                f"{raw[:60]}"
            )
    return rows


DISPOSITIONS = ("source-internal", "target-form", "flaky")


def read_dispositions(path: Path | None) -> dict[str, tuple[str, str]]:
    """check_id -> (disposition, reason) for remediated/removed checks.

    ``flaky`` records why a FLAKY check was repaired or removed with a
    reason; it never lets the check count toward the oracle.
    """
    out: dict[str, tuple[str, str]] = {}
    if path is None or not path.exists():
        return out
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split(" #", 1)[0].rstrip()
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) != 3 or parts[1] not in DISPOSITIONS:
            raise ValueError(
                f"dispositions line {number} is not "
                f"'check_id<TAB>source-internal|target-form|flaky<TAB>reason': "
                f"{raw[:60]}"
            )
        out[parts[0]] = (parts[1], parts[2])
    return out


def _norm_run_line(line: str) -> str:
    s = line.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "'\"":
        s = s[1:-1].strip()
    while s.endswith(";") or s.endswith("&"):
        s = s[:-1].rstrip()
    return " ".join(s.split())


def _existing_files(line: str) -> set[str]:
    """Realpaths of existing file tokens in a run line (env assignments,
    flags and bare interpreter names are skipped)."""
    try:
        toks = shlex.split(line)
    except ValueError:
        toks = line.split()
    files: set[str] = set()
    for tok in toks:
        if not tok or tok.startswith("-"):
            continue
        if "=" in tok and not tok.startswith(("./", "/", "~")):
            continue  # env assignment like PYTHONPATH=.twin
        tok = tok.strip("'\"")
        if tok and os.path.exists(tok):
            files.add(os.path.realpath(tok))
    return files


def _twin_identity_refusal(source_cmd: str, twin_run: str) -> str | None:
    """A twin that IS the source must be refused, whichever path built it.

    Guard 1 (run line): the normalised commands match, or a file token in
    the twin line resolves to the same existing file as one in the source
    line (``./src/app.py`` against an absolute spelling). Guard 2 (what the
    twin DOES) lives in _corpus_compare's identical flag — both run for
    default AND custom twins; no code path skips them.
    """
    if _norm_run_line(source_cmd) == _norm_run_line(twin_run):
        return "twin run line names the source build (identical command)"
    shared = _existing_files(source_cmd) & _existing_files(twin_run)
    if shared:
        return (
            "twin run line names the source build "
            f"(resolves to the same file: {sorted(shared)[0]})"
        )
    return None


def gate(
    checks: Path,
    source_cmd: str,
    twin_run: str,
    corpus: Path | None,
    weakness: Path | None,
    marker: Path | None,
    timeout: float,
    flake_runs: int = 3,
) -> int:
    if weakness is not None:
        # A declared weakness takes precedence: the project said no twin is
        # possible, so there is nothing to run against.
        weakness.write_text(
            "weakness: no-twin-possible\n"
            "declared_by: project (source_twin_command is empty)\n"
            "effect: oracle portability unproven; the final review must report "
            "this weakness and count no check as verified portable\n",
            encoding="utf-8",
        )
        print(f"WEAKNESS-RECORDED {weakness}")
        print(
            "The project declares no twin is possible. This is a named weakness "
            "for the final review, not a pass."
        )
        return 3

    if not checks:
        print("GATE-INPUT-ERROR no --checks given — the gate did not run")
        return 2
    if not checks.exists():
        print(f"GATE-INPUT-ERROR {checks} does not exist — the gate did not run")
        return 2
    try:
        rows = read_checks(checks)
    except ValueError as exc:
        print(f"GATE-INPUT-ERROR {exc}")
        return 2
    if not rows:
        print(f"GATE-INPUT-ERROR {checks} has no check rows — the gate did not run")
        return 2
    try:
        dispositions = read_dispositions(checks.parent / "04b-dispositions.tsv")
    except ValueError as exc:
        print(f"GATE-INPUT-ERROR {exc}")
        return 2
    for check_id, command, probe in rows:
        if "$UNDER_TEST_RUN" not in command:
            print(f"GATE-INPUT-ERROR check {check_id} does not name $UNDER_TEST_RUN")
            return 2
        if probe is not None and "$UNDER_TEST_RUN" not in probe:
            print(f"GATE-INPUT-ERROR probe for {check_id} does not name $UNDER_TEST_RUN")
            return 2

    # ── 1. Flake screen: a check that cannot agree with itself on the
    # source cannot judge a rewrite. Runs BEFORE any twin comparison so a
    # flaky check never reaches it. A timeout counts as a failed run.
    src_pass: dict[str, list[bool]] = {}
    flaky_hits: list[str] = []
    all_fail: list[str] = []
    for check_id, command, _probe in rows:
        cmd = command.replace("$UNDER_TEST_RUN", source_cmd)
        verdicts: list[bool] = []
        for _ in range(max(1, flake_runs)):
            try:
                _, _, rc = _run(cmd, None, timeout)
            except subprocess.TimeoutExpired:
                rc = 1
            verdicts.append(rc == 0)
        src_pass[check_id] = verdicts
        if any(verdicts) and not all(verdicts):
            flaky_hits.append(check_id)
        elif not any(verdicts):
            all_fail.append(check_id)

    # ── 2. Twin identity: refuse a twin that IS the source.
    refusal = _twin_identity_refusal(source_cmd, twin_run)
    if refusal is not None:
        print(f"TWIN-INVALID {refusal}")
        print(
            "The twin run line names the source build; a twin that is the "
            "source verifies nothing. Point --twin-run at a different build."
        )
        return 2
    ok, detail, identical = _corpus_compare(source_cmd, twin_run, corpus, timeout)
    if not ok:
        print(f"TWIN-INVALID {detail}")
        print(
            "The twin does not behave like the source; it may not judge the "
            "oracle. Fix or redeclare the twin command."
        )
        return 2
    if identical:
        print(
            "TWIN-INVALID twin reads identically to the source on every "
            "corpus input (stdout and stderr) — it changed nothing; a twin "
            "that is the source verifies nothing"
        )
        print(
            "Rebuild the twin so its message text actually differs, or "
            "declare no twin and record the weakness."
        )
        return 2
    print(f"TWIN-VERIFIED {detail}")

    # A `flaky` disposition records that a check the flake screen judged
    # FLAKY was repaired or removed, with a reason. It is evidence about a
    # verdict the gate reached; it is not a pardon. On a check the screen did
    # NOT judge flaky it would turn a deterministic text-bound check into
    # "[remediated]", set listed=0 and write the marker — a silent pass bought
    # with one word. Refuse it as an input error, naming the check.
    judged_flaky = set(flaky_hits)
    for check_id, (disp, _reason) in dispositions.items():
        if disp == "flaky" and check_id not in judged_flaky:
            print(
                f"GATE-INPUT-ERROR disposition for {check_id} says `flaky` but "
                f"the flake screen judged it not flaky ({flake_runs} runs); a "
                f"`flaky` row may only record a check the gate itself judged "
                f"FLAKY — rewrite the check to observe an outcome, or tag it "
                f"source-internal/target-form with what it pins"
            )
            return 2

    # ── 3+4. Per-check twin verification, then classification.
    counts = {"PORTABLE": 0, "TEXT-BOUND": 0, "BROKEN": 0}
    rem_disp = {"source-internal": 0, "target-form": 0}
    flaky_kept = 0
    flaky_removed = 0
    twin_invalid = 0
    unverified = 0
    flaky_list: list[str] = []
    listed: list[str] = []
    for check_id, command, probe in rows:
        if check_id in flaky_hits:
            if check_id in dispositions and dispositions[check_id][0] == "flaky":
                flaky_removed += 1
                print(f"FLAKY {check_id} [removed: {dispositions[check_id][1]}]")
            else:
                flaky_kept += 1
                flaky_list.append(check_id)
                passed = sum(src_pass[check_id])
                print(
                    f"FLAKY {check_id} ({passed}/{len(src_pass[check_id])} "
                    f"passed) — nondeterministic on the source; it may not "
                    f"judge the rewrite until repaired or removed with a "
                    f"recorded reason"
                )
            continue
        if check_id in all_fail:
            counts["BROKEN"] += 1
            print(
                f"BROKEN {check_id} fails on the source itself on every run "
                f"(rc!=0 {len(src_pass[check_id])}/{len(src_pass[check_id])})"
            )
            continue
        if probe is not None:
            probe_src = probe.replace("$UNDER_TEST_RUN", source_cmd)
            probe_twin = probe.replace("$UNDER_TEST_RUN", twin_run)
            try:
                ps = _run(probe_src, None, timeout)
                pt = _run(probe_twin, None, timeout)
                reason = _same_behaviour(ps, pt, f"probe for {check_id}")
            except subprocess.TimeoutExpired:
                reason = f"probe for {check_id}: timed out"
            if reason is not None:
                twin_invalid += 1
                print(
                    f"TWIN-INVALID {check_id} the twin diverges on this "
                    f"check's own invocation ({reason}) — fix or redeclare "
                    f"the twin, never the check"
                )
                continue
        else:
            print(
                f"NO-PROBE {check_id} twin not verified on this check's "
                f"invocation (no probe column) — it will be judged by its "
                f"verdict alone only if it PASSES on the twin"
            )
        twin_cmd = command.replace("$UNDER_TEST_RUN", twin_run)
        try:
            _, _, t_rc = _run(twin_cmd, None, timeout)
        except subprocess.TimeoutExpired:
            t_rc = 1
        if t_rc == 0:
            counts["PORTABLE"] += 1
            print(f"PORTABLE {check_id}")
        elif probe is None:
            # Fails on the twin and was never verified on its own invocation:
            # the gate cannot tell a text-judging check from a misbehaving
            # twin, so it must not blame the check. This is the one outcome
            # the twin gate refuses to guess at.
            unverified += 1
            print(
                f"UNVERIFIED {check_id} fails on the twin and has no probe — "
                f"the gate cannot say whether the check judges text or the "
                f"twin misbehaves here. Add the probe column (the check's own "
                f"arguments and stdin, driving $UNDER_TEST_RUN, printing what "
                f"the build does) and rerun; do NOT rewrite the check yet"
            )
            continue
        elif check_id in dispositions:
            disp, _ = dispositions[check_id]
            rem_disp[disp] = rem_disp.get(disp, 0) + 1
            print(f"TEXT-BOUND {check_id} [remediated: {disp}]")
        else:
            counts["TEXT-BOUND"] += 1
            listed.append(check_id)
            print(f"TEXT-BOUND {check_id} — judges source text, not behaviour")

    record = checks.parent / "03t-twin-gate-record.yaml"
    record.write_text(
        f"gate: twin\n"
        f"flake_runs: {max(1, flake_runs)}\n"
        f"checks_total: {len(rows)}\n"
        f"portable: {counts['PORTABLE']}\n"
        f"text_bound_listed: {counts['TEXT-BOUND']}\n"
        f"text_bound_source_internal: {rem_disp['source-internal']}\n"
        f"text_bound_target_form: {rem_disp['target-form']}\n"
        f"broken: {counts['BROKEN']}\n"
        f"flaky: {flaky_kept}\n"
        f"flaky_removed: {flaky_removed}\n"
        f"flaky_list:\n" + "".join(f"  - {c}\n" for c in flaky_list) +
        f"twin_invalid: {twin_invalid}\n"
        f"unverified: {unverified}\n"
        f"weakness: none\n",
        encoding="utf-8",
    )
    clean = (
        counts["TEXT-BOUND"] == 0
        and counts["BROKEN"] == 0
        and flaky_kept == 0
        and twin_invalid == 0
        and unverified == 0
    )
    flaky_names = ", ".join(flaky_list)
    print(
        f"SUMMARY checks={len(rows)} portable={counts['PORTABLE']} "
        f"text_bound={counts['TEXT-BOUND'] + sum(rem_disp.values())} "
        f"(listed={counts['TEXT-BOUND']}, "
        f"source-internal={rem_disp['source-internal']}, "
        f"target-form={rem_disp['target-form']}) broken={counts['BROKEN']} "
        f"flaky={flaky_kept}" + (f" ({flaky_names})" if flaky_names else "") +
        f" flaky_removed={flaky_removed} twin_invalid={twin_invalid} "
        f"unverified={unverified}"
    )
    if listed:
        print("REMEDiate each listed check: rewrite it to observe an outcome a "
              "user could observe, or tag it in 04b-dispositions.tsv with a reason.")
    if clean and marker is not None:
        marker.write_text("twin gate clear\n", encoding="utf-8")
        print(f"MARKER {marker}")
    if twin_invalid:
        return 2
    return 0 if clean else 1


# ── selftest ─────────────────────────────────────────────────────────────────


CLI_SOURCE = '''\
#!/usr/bin/env python3
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fmt
import messages


def count_words(text):
    return len(text.split())


def main(argv):
    if argv[1:]:
        print(messages.USAGE, file=sys.stderr)
        return 2
    data = sys.stdin.read()
    n = count_words(data)
    print(messages.word_summary(n))
    print(f"item 'total' has {n} entries, limit {n * 2}")
    fmt.record("stdin", n)
    print('it\\'s a "quoted" word: done')
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
'''

MESSAGES_SOURCE = '''\
USAGE = "usage: wc.py reads stdin; no arguments expected"


def word_summary(n):
    return f"processed input successfully: {n} words"
'''

FMT_SOURCE = '''\
import logging
import sys

logging.basicConfig(stream=sys.stderr, level=logging.INFO)
log = logging.getLogger("fmt")


def record(name, n):
    log.info("processed %s: %d items", name, n)
    return "counted {name} entries: {n} total".format(name=name, n=n)
'''

NESTED_QUOTE_LITERAL = 'it\'s a "quoted" word: done'
PERCENT_LITERAL = "processed %s: %d items"
BRACE_LITERAL = "counted {name} entries: {n} total"
FSTRING_FIRST_CHUNK = "item 'total' has "
FSTRING_SECOND_CHUNK = " entries, limit "

# A message that is a % OPERAND, not an argument: the literal sits on the left
# of `str % args`, the most common stdlib logging / printf spelling.
PERCENT_OPERATOR_SOURCE = '''\
import sys
print("processed input successfully: %d words" % len(sys.stdin.read().split()))
'''
PERCENT_OPERATOR_LITERAL = "processed input successfully: %d words"

# A module constant that is program IDENTITY, not a message: it is compared,
# so twinning it changes which branch runs.
IDENTITY_CONSTANT_SOURCE = '''\
import sys
MODE = "FAST"
if MODE == "FAST":
    print("ran in fast mode")
else:
    print("ran in slow mode")
'''

BANNER_SOURCE = '''\
#!/usr/bin/env python3
import sys


def main(argv):
    print("wc.py: reading input", file=sys.stderr)
    data = sys.stdin.read()
    print(len(data.split()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
'''

CHECK_GREP = 'out=$(echo "hello world" | $UNDER_TEST_RUN 2>&1); echo "$out" | grep -q "processed input successfully"'
CHECK_EXIT_OK = 'echo hello | $UNDER_TEST_RUN >/dev/null 2>&1; test $? -eq 0'
CHECK_EXIT_USAGE = '$UNDER_TEST_RUN unexpected </dev/null >/dev/null 2>&1; test $? -eq 2'
PROBE_USAGE = '$UNDER_TEST_RUN unexpected </dev/null >/dev/null 2>&1; echo "probe rc=$?"'
# the probe for the text-grepping check: drives the build exactly as the
# check does, and prints what the build printed (so the gate compares the
# twin's TEXT on that invocation, not the check's own verdict)
PROBE_GREP = 'echo "hello world" | $UNDER_TEST_RUN 2>&1'


def _gate_stdout(**kwargs) -> tuple[str, int]:
    import contextlib
    import io

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = gate(**kwargs)
    return buf.getvalue(), rc


def _str_constants(tree: ast.AST) -> list[str]:
    return [
        n.value for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]


def selftest() -> int:
    import contextlib
    import io

    failures: list[str] = []
    calls = 0            # every check() invocation
    names: list[str] = []  # every name, duplicates included

    def check(name: str, cond: bool, detail: str = "") -> None:
        # One control, one name. A name printed twice lets a gutted control
        # hide behind a healthy one that shares its name, and "N controls"
        # then names no fixed set. Counted two independent ways: a reused
        # name fails HERE, and the summary line compares calls with distinct
        # names, so a removed guard still cannot report a clean count.
        nonlocal calls
        calls += 1
        names.append(name)
        if cond:
            print(f"PASS {name}")
        else:
            failures.append(f"{name}: {detail}")

    with tempfile.TemporaryDirectory(prefix="twin-selftest-") as tmp:
        root = Path(tmp)
        src = root / "proj"
        (src / "src").mkdir(parents=True)
        (src / "src" / "cli.py").write_text(CLI_SOURCE)
        (src / "src" / "messages.py").write_text(MESSAGES_SOURCE)
        (src / "src" / "fmt.py").write_text(FMT_SOURCE)
        corpus = root / "corpus"
        corpus.mkdir()
        (corpus / "in1.txt").write_text("hello world foo\n")
        (corpus / "in2.txt").write_text("one two three four five\n")

        # Every command the gate and verify run is cwd-relative; run from src
        # with the twin at an absolute path, the way the score's stage 5 will.
        wd = os.getcwd()
        os.chdir(src)
        try:
            source_cmd = "python3 src/cli.py"
            twin_dir = root / "twin"
            prepare(src, twin_dir)
            twin_run = f"python3 {twin_dir}/src/cli.py"

            # ── 7 multi-file-tree: every file altered, twin reads differently
            # AND behaves the same on the corpus. ONE control: a tree that is
            # only partly altered can still read differently, so "differs" is
            # not enough and "files exist" is not enough — each of the three
            # files must differ from its source.
            per_file = {}
            for name in ("cli.py", "messages.py", "fmt.py"):
                per_file[name] = (
                    (src / "src" / name).read_text()
                    != (twin_dir / "src" / name).read_text()
                )
            s_out, _, _ = _run(source_cmd, b"hello world foo\n")
            t_out, _, _ = _run(twin_run, b"hello world foo\n")
            ok, detail = verify(source_cmd, twin_run, corpus)
            check(
                "multi-file-tree",
                all(per_file.values())
                and t_out != s_out
                and _same_information(s_out, t_out)
                and ok,
                f"tree not fully twinned: altered={per_file} "
                f"stdout-differs={t_out != s_out} verify={ok} ({detail}) "
                f"stdout {t_out!r}",
            )

            # ── 5 fstring-interleaved-values: EVERY literal chunk transformed
            src_chunks = [
                n.value for n in ast.walk(ast.parse(CLI_SOURCE))
                if isinstance(n, ast.JoinedStr)
                for n in n.values if isinstance(n, ast.Constant)
            ]
            twin_chunks = [
                n.value for n in ast.walk(
                    ast.parse((twin_dir / "src" / "cli.py").read_text())
                )
                if isinstance(n, ast.JoinedStr)
                for n in n.values if isinstance(n, ast.Constant)
            ]
            check(
                "fstring-interleaved-values",
                len(src_chunks) >= 2
                and src_chunks == [FSTRING_FIRST_CHUNK, FSTRING_SECOND_CHUNK]
                and twin_chunks == [_different(c) for c in src_chunks]
                and all(a != b for a, b in zip(src_chunks, twin_chunks)),
                f"twin f-string chunks {twin_chunks!r} vs source {src_chunks!r}",
            )

            # ── 6 nested-quotes-preserved: both quote styles, still transformed
            twin_cli_consts = _str_constants(
                ast.parse((twin_dir / "src" / "cli.py").read_text())
            )
            check(
                "nested-quotes-preserved",
                _different(NESTED_QUOTE_LITERAL) in twin_cli_consts
                and NESTED_QUOTE_LITERAL not in twin_cli_consts,
                "nested-quote literal untouched in the twin",
            )

            # ── 12/13 percent- and brace-format kept WORKING: the literal
            # still transforms with every % conversion and {field} verbatim
            # and IN ORDER, and executing the twin's logging/format calls
            # raised nothing (the whole selftest ran the twin above).
            twin_fmt_consts = _str_constants(
                ast.parse((twin_dir / "src" / "fmt.py").read_text())
            )
            # The twin's fmt.py RAN above (gate + verify execute it) with a
            # stdlib-logging %s/%d call and a .format() call; a template that
            # no longer formats raises inside logging and loses output, which
            # multi-file-tree's corpus verify would have refused. What these
            # two controls add is the static half: the template in the twin
            # still carries every conversion / field, verbatim and in order,
            # and does still format when executed.
            d_pct = _different(PERCENT_LITERAL)
            d_br = _different(BRACE_LITERAL)
            conv = re.findall(r"%[-#0 +]*\d*(?:\.\d+)?[hlL]?[diouxXeEfFgGcrsab]", d_pct)
            fields = re.findall(r"\{[^{}]*\}", d_br)
            # "still formats" means: it executes without raising and every
            # value lands in its own slot. It does NOT mean the twin reads
            # like the source — reading differently is what a twin is for.
            try:
                pct_out = d_pct % ("VALONE", 7)
                pct_ok = "VALONE" in pct_out and "7" in pct_out
            except (ValueError, TypeError, KeyError):
                pct_ok = False
            try:
                br_out = d_br.format(name="VALONE", n=7)
                br_ok = "VALONE" in br_out and "7" in br_out
            except (KeyError, ValueError, IndexError):
                br_ok = False
            check(
                "percent-format-kept-working",
                d_pct in twin_fmt_consts
                and PERCENT_LITERAL not in twin_fmt_consts
                and conv == ["%s", "%d"]
                and pct_ok,
                f"percent literal wrong in twin: {twin_fmt_consts!r}; "
                f"conversions kept={conv} formats={pct_ok}",
            )
            check(
                "brace-format-kept-working",
                d_br in twin_fmt_consts
                and BRACE_LITERAL not in twin_fmt_consts
                and fields == ["{name}", "{n}"]
                and br_ok,
                f"brace literal wrong in twin: {twin_fmt_consts!r}; "
                f"fields kept={fields} formats={br_ok}",
            )

            # ── the honest default twin through the whole gate
            checks = root / "04b-checks.tsv"
            checks.write_text(
                f"chk-grep\t{CHECK_GREP}\t{PROBE_GREP}\n"
                f"chk-exit-ok\t{CHECK_EXIT_OK}\t{CHECK_EXIT_OK}\n"
                f"chk-exit-usage\t{CHECK_EXIT_USAGE}\t{PROBE_USAGE}\n",
                encoding="utf-8",
            )
            marker = root / "03t-twin-clear.txt"
            text, grc = _gate_stdout(
                checks=checks, source_cmd=source_cmd, twin_run=twin_run,
                corpus=corpus, weakness=None, marker=marker, timeout=30.0,
            )
            check(
                "honest-twin-classified",
                "TEXT-BOUND chk-grep" in text
                and "PORTABLE chk-exit-ok" in text
                and "PORTABLE chk-exit-usage" in text
                and "TWIN-INVALID" not in text
                and "NO-PROBE" not in text
                and "UNVERIFIED" not in text
                and grc == 1
                and not marker.exists(),
                f"gate misclassified the honest twin (rc={grc}, "
                f"marker={marker.exists()}):\n{text}",
            )

            # ── 1 twin-run-line-equals-source-refused (exact and re-spelled)
            text, rc = _gate_stdout(
                checks=checks, source_cmd=source_cmd, twin_run=source_cmd,
                corpus=corpus, weakness=None, marker=marker, timeout=30.0,
            )
            abs_src = f"python3 {src / 'src' / 'cli.py'}"
            text2, rc2 = _gate_stdout(
                checks=checks, source_cmd=source_cmd, twin_run=abs_src,
                corpus=corpus, weakness=None, marker=marker, timeout=30.0,
            )
            check(
                "twin-run-line-equals-source-refused",
                rc == 2 and "names the source build (identical command)" in text
                and rc2 == 2 and "names the source build" in text2,
                f"exact: rc={rc} {text[:120]!r}; abs: rc={rc2} {text2[:120]!r}",
            )

            # ── 10 custom-twin-same-guards: a run line the agent WROTE (it did
            # not come from prepare) that names the source file under another
            # spelling must be refused BY THE RUN-LINE GUARD. The twin must
            # read DIFFERENTLY, or the text guard (control 2) would refuse it
            # instead and this control would pass without proving anything.
            # So: source = the twin (reads reversed), "custom twin" = a
            # re-spelled path to that same twin. Only the run-line guard can
            # catch it.
            respelled = f"python3 {twin_dir}/./src/cli.py"
            text, rc = _gate_stdout(
                checks=checks, source_cmd=twin_run, twin_run=respelled,
                corpus=corpus, weakness=None, marker=marker, timeout=30.0,
            )
            check(
                "custom-twin-same-guards",
                rc == 2
                and "names the source build (resolves to the same file" in text
                and "reads identically" not in text,
                f"rc={rc}, output {text[:200]!r}",
            )

            # ── 2 twin-text-identical-refused: an untouched copy at a new path
            copy_dir = root / "twin-copy"
            shutil.copytree(src, copy_dir)
            copy_run = f"python3 {copy_dir / 'src' / 'cli.py'}"
            text, rc = _gate_stdout(
                checks=checks, source_cmd=source_cmd, twin_run=copy_run,
                corpus=corpus, weakness=None, marker=marker, timeout=30.0,
            )
            check(
                "twin-text-identical-refused",
                rc == 2 and "reads identically to the source" in text,
                f"rc={rc}, output {text[:160]!r}",
            )

            # ── 3 uncovered-divergence-twin-invalid: a twin that only
            # changes behaviour where the corpus never looks (usage path)
            bad_twin_dir = root / "twin-bad"
            shutil.copytree(twin_dir, bad_twin_dir)
            bad_cli = (bad_twin_dir / "src" / "cli.py").read_text()
            (bad_twin_dir / "src" / "cli.py").write_text(
                bad_cli.replace("return 2", "return 0")
            )
            bad_run = f"python3 {bad_twin_dir / 'src' / 'cli.py'}"
            probe_checks = root / "04b-checks-probe.tsv"
            probe_checks.write_text(
                f"chk-usage\t{CHECK_EXIT_USAGE}\t{PROBE_USAGE}\n",
                encoding="utf-8",
            )
            text, rc = _gate_stdout(
                checks=probe_checks, source_cmd=source_cmd, twin_run=bad_run,
                corpus=corpus, weakness=None, marker=marker, timeout=30.0,
            )
            check(
                "uncovered-divergence-twin-invalid",
                "TWIN-INVALID chk-usage" in text
                and "TEXT-BOUND chk-usage" not in text,
                f"rc={rc}, output {text[:200]!r}",
            )

            # ── 4 flaky-check-excluded: 1st run fails, 2nd/3rd pass
            flag = root / "flaky-marker"
            flag.unlink(missing_ok=True)
            flaky_checks = root / "04b-checks-flaky.tsv"
            flaky_cmd = (
                f'echo hi | $UNDER_TEST_RUN >/dev/null 2>&1; '
                f'test -f {flag} || {{ touch {flag}; false; }}'
            )
            flaky_checks.write_text(
                f"chk-flaky\t{flaky_cmd}\n"
                f"chk-stable\t{CHECK_EXIT_OK}\n",
                encoding="utf-8",
            )
            flaky_rec = flaky_checks.parent / "03t-twin-gate-record.yaml"
            text, rc = _gate_stdout(
                checks=flaky_checks, source_cmd=source_cmd, twin_run=twin_run,
                corpus=corpus, weakness=None, marker=marker, timeout=30.0,
                flake_runs=3,
            )
            rec = flaky_rec.read_text() if flaky_rec.exists() else ""
            check(
                "flaky-check-excluded",
                "FLAKY chk-flaky" in text
                and "PORTABLE chk-flaky" not in text
                and "PORTABLE chk-stable" in text
                and "flaky: 1" in rec
                and "  - chk-flaky" in rec,
                f"rc={rc}, output {text[:200]!r}, record {rec!r}",
            )
            flag.unlink(missing_ok=True)

            # ── 8 stderr-divergence-refused: verify reads BOTH streams
            hostile_dir = root / "hostile"
            shutil.copytree(src, hostile_dir)
            hostile_cli = (hostile_dir / "src" / "cli.py").read_text()
            (hostile_dir / "src" / "cli.py").write_text(
                hostile_cli.replace(
                    "print(messages.USAGE, file=sys.stderr)",
                    'print("usage text that is entirely different", file=sys.stderr)',
                )
            )
            hostile_run = f"python3 {hostile_dir / 'src' / 'cli.py'}"
            # usage is off-corpus; make the divergence visible on-corpus via
            # a stderr banner the corpus always triggers
            (hostile_dir / "src" / "cli.py").write_text(
                (hostile_dir / "src" / "cli.py").read_text().replace(
                    "data = sys.stdin.read()",
                    'print("reading now", file=sys.stderr)\n    data = sys.stdin.read()',
                )
            )
            ok, detail = verify(source_cmd, hostile_run, corpus)
            check(
                "stderr-divergence-refused",
                not ok and "stderr differs" in detail,
                f"a stderr-only divergence was accepted ({detail!r})",
            )

            # ── 9 honest-twin-not-refused: stdout byte-identical, stderr
            # different — the identity guard must NOT refuse this twin
            banner_src = root / "banner"
            (banner_src / "src").mkdir(parents=True)
            (banner_src / "src" / "banner.py").write_text(BANNER_SOURCE)
            banner_corpus = root / "banner-corpus"
            banner_corpus.mkdir()
            (banner_corpus / "in1.txt").write_text("hello world\n")
            bcmd = "python3 src/banner.py"
            os.chdir(banner_src)
            prepare(banner_src, root / "banner-twin")
            brtwin = f"python3 {root / 'banner-twin' / 'src' / 'banner.py'}"
            bs, _, _ = _run(bcmd, b"hello world\n")
            bt, bte, _ = _run(brtwin, b"hello world\n")
            ok, detail, identical = _corpus_compare(
                bcmd, brtwin, banner_corpus, 30.0
            )
            check(
                "honest-twin-not-refused",
                ok and not identical and bs == bt and bte != "",
                f"stdout-identical/stderr-different twin refused or wrong: "
                f"ok={ok} identical={identical} {detail!r}",
            )
            os.chdir(src)

            # ── 16 percent-operator-message-twinned: when `str % args` is
            # the ONLY message, the literal must still be twinned. On the
            # pushed tip this printed PREPARED (0/1 files altered) and handed
            # back the source itself.
            pop_src = root / "pop"
            (pop_src / "src").mkdir(parents=True)
            (pop_src / "src" / "app.py").write_text(PERCENT_OPERATOR_SOURCE)
            with contextlib.redirect_stdout(io.StringIO()) as pbuf:
                prc = prepare(pop_src, root / "pop-twin")
            pop_file = root / "pop-twin" / "src" / "app.py"
            # read the twin only if prepare made one; otherwise the assertion
            # fails and NAMES the refusal instead of the control crashing
            pop_twin = pop_file.read_text() if pop_file.exists() else ""
            pop_run = f"python3 {pop_file}"
            pop_source_cmd = f"python3 {pop_src / 'src' / 'app.py'}"
            ps_out, _, _ = _run(pop_source_cmd, b"hello world foo\n")
            pt_out, _, _ = _run(pop_run, b"hello world foo\n") if prc == 0 else ("", "", 1)
            check(
                "percent-operator-message-twinned",
                prc == 0
                and _different(PERCENT_OPERATOR_LITERAL) in pop_twin
                and PERCENT_OPERATOR_LITERAL not in pop_twin
                and pt_out != ps_out
                and _same_information(ps_out, pt_out),
                f"rc={prc} `% str` message not twinned or twin refused: "
                f"prepare said {pbuf.getvalue().strip()[:90]!r}; twin {pop_twin!r}",

            )

            # ── 17 identity-constant-untouched: a constant that is COMPARED
            # is program identity. Twinning it sends the twin down another
            # branch (behaviour change). It must be left exactly as written.
            idn_src = root / "ident"
            (idn_src / "src").mkdir(parents=True)
            (idn_src / "src" / "app.py").write_text(IDENTITY_CONSTANT_SOURCE)
            with contextlib.redirect_stdout(io.StringIO()) as ibuf:
                irc = prepare(idn_src, root / "ident-twin")
            idn_file = root / "ident-twin" / "src" / "app.py"
            idn_twin = idn_file.read_text() if idn_file.exists() else ""
            src_i, _, _ = _run(f"python3 {idn_src / 'src' / 'app.py'}", b"")
            twin_i, _, _ = _run(f"python3 {idn_file}", b"") if irc == 0 else ("", "", 1)
            # The assertion: the constant is untouched, AND the twin took the
            # SAME branch as the source. The messages themselves are honestly
            # twinned (reversed), so compare the branch, not the bytes.
            check(
                "identity-constant-untouched",
                irc == 0
                and "MODE = 'FAST'" in idn_twin
                and "MODE = 'TSAF'" not in idn_twin
                and _same_information(src_i, twin_i)
                and src_i.split()[-2:] == ["fast", "mode"]
                and sorted(twin_i.strip()) == sorted(src_i.strip()),
                f"rc={irc} identity constant twinned; twin took the other "
                f"branch: {twin_i!r} vs source {src_i!r} — {idn_twin!r}",
            )

            # ── 11 prepare-nothing-altered-refused
            quiet_src = root / "quiet"
            (quiet_src / "src").mkdir(parents=True)
            (quiet_src / "src" / "quiet.py").write_text(
                "import sys\nsys.exit(0)\n"
            )
            qbuf = io.StringIO()
            qdir = root / "quiet-twin"
            with contextlib.redirect_stdout(qbuf):
                qrc = prepare(quiet_src, qdir)
            check(
                "prepare-nothing-altered-refused",
                qrc == 2 and "PREPARE-FAIL" in qbuf.getvalue()
                and not qdir.exists(),
                f"rc={qrc}, out={qbuf.getvalue()!r}, exists={qdir.exists()}",
            )

            # ── 18 flaky-disposition-is-not-a-pardon: a `flaky` row on a
            # check the flake screen did NOT judge flaky (it is deterministic
            # and text-bound) must not clear the gate. On the working tree it
            # printed "[remediated: flaky]", set listed=0, counted it nowhere
            # and WROTE THE MARKER — a text-bound check pardoned by one word.
            pardon_checks = root / "04b-checks-pardon.tsv"
            pardon_checks.write_text(
                f"chk-grep\t{CHECK_GREP}\n", encoding="utf-8"
            )
            root.joinpath("04b-dispositions.tsv").unlink(missing_ok=True)
            pardon_dir = root / "pardon"
            pardon_dir.mkdir()
            (pardon_dir / "04b-checks.tsv").write_text(
                f"chk-grep\t{CHECK_GREP}\n", encoding="utf-8"
            )
            (pardon_dir / "04b-dispositions.tsv").write_text(
                "chk-grep\tflaky\tnondeterministic; removed\n", encoding="utf-8"
            )
            pardon_marker = pardon_dir / "03t-twin-clear.txt"
            text, rc = _gate_stdout(
                checks=pardon_dir / "04b-checks.tsv", source_cmd=source_cmd,
                twin_run=twin_run, corpus=corpus, weakness=None,
                marker=pardon_marker, timeout=30.0,
            )
            pardon_rec = pardon_dir / "03t-twin-gate-record.yaml"
            check(
                "flaky-disposition-is-not-a-pardon",
                rc != 0 and not pardon_marker.exists()
                and "[remediated: flaky]" not in text
                and "GATE-INPUT-ERROR" in text,
                f"a deterministic text-bound check was pardoned by a `flaky` "
                f"row: rc={rc} marker={pardon_marker.exists()} out={text[:220]!r}",
            )

            # ── 19 unprobed-divergence-not-text-bound: a row with NO probe
            # that fails on the twin cannot be told apart from a twin fault —
            # the gate was never shown how the check drives the build. On the
            # tree before this control it printed "NO-PROBE" and then
            # "TEXT-BOUND — judges source text", pointing the repair at a
            # check that may be right: the item-2 misdirection, alive for
            # unprobed rows. It must not be classified TEXT-BOUND.
            unprobed_checks = root / "pardon" / "04b-checks-unprobed.tsv"
            unprobed_checks.write_text(
                f"chk-usage\t{CHECK_EXIT_USAGE}\n", encoding="utf-8"
            )
            root.joinpath("pardon", "04b-dispositions.tsv").unlink(missing_ok=True)
            text, rc = _gate_stdout(
                checks=unprobed_checks, source_cmd=source_cmd,
                twin_run=bad_run, corpus=corpus, weakness=None,
                marker=pardon_marker, timeout=30.0,
            )
            check(
                "unprobed-divergence-not-text-bound",
                "NO-PROBE chk-usage" in text
                and "TEXT-BOUND chk-usage" not in text
                and rc != 0
                and not pardon_marker.exists()
                and "UNVERIFIED" in text,
                f"an unprobed divergent row was classified TEXT-BOUND: "
                f"rc={rc} out={text[:260]!r}",
            )

            # ── 15 flaky-disposition-accepted
            try:
                disp_path = root / "04b-dispositions.tsv"
                disp_path.write_text(
                    "chk-x\tflaky\tnondeterministic port bind; removed\n",
                    encoding="utf-8",
                )
                disps = read_dispositions(disp_path)
                check(
                    "flaky-disposition-accepted",
                    disps.get("chk-x")
                    == ("flaky", "nondeterministic port bind; removed"),
                    f"read_dispositions returned {disps!r}",
                )
            except ValueError as exc:
                check("flaky-disposition-accepted", False, f"raised: {exc}")

            # ── 14 three-column-row-parses
            try:
                cpath = root / "04b-checks-3col.tsv"
                cpath.write_text(
                    f"chk-a\t{CHECK_EXIT_OK}\t{PROBE_USAGE}\n"
                    f"chk-b\t{CHECK_EXIT_OK}\n",
                    encoding="utf-8",
                )
                rows = read_checks(cpath)
                check(
                    "three-column-row-parses",
                    len(rows) == 2
                    and rows[0] == ("chk-a", CHECK_EXIT_OK, PROBE_USAGE)
                    and rows[1] == ("chk-b", CHECK_EXIT_OK, None),
                    f"read_checks returned {rows!r}",
                )
            except ValueError as exc:
                check("three-column-row-parses", False, f"raised: {exc}")

            # ── empty twin command: recorded weakness, not a pass
            weakness = root / "03t-twin-weakness.yaml"
            wrc = gate(checks, source_cmd, "", None, weakness, marker, 30.0)
            check(
                "empty-twin-weakness",
                wrc == 3 and "weakness: no-twin-possible" in weakness.read_text(),
                f"rc={wrc}, weakness file content wrong",
            )
        finally:
            os.chdir(wd)
    dupes = sorted({n for n in names if names.count(n) > 1})
    for n in dupes:
        failures.append(
            f"{n}: CONTROL NAME REUSED — two checks share it "
            f"({names.count(n)} calls, {calls} calls for {len(set(names))} names)"
        )
    if failures:
        for f in failures:
            print(f"SELFTEST-FAIL {f}")
        return 1
    # The count on the face is only honest if it is computed two ways that
    # must agree. calls != distinct names means a control is hiding.
    distinct = len(set(names))
    if calls != distinct:
        reused = sorted({n for n in names if names.count(n) > 1})
        for n in reused:
            print(
                f"SELFTEST-FAIL {n}: CONTROL NAME REUSED — "
                f"{calls} checks ran under {distinct} names"
            )
        return 1
    print(f"SELFTEST PASS ({distinct} controls)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = ap.add_subparsers(dest="mode", required=True)
    p = sub.add_parser("prepare", help="build a twin of a Python source tree")
    p.add_argument("--src", type=Path, required=True)
    p.add_argument("--dst", type=Path, required=True)
    g = sub.add_parser("gate", help="run the twin gate over oracle checks")
    g.add_argument("--checks", type=Path, required=True)
    g.add_argument("--source-cmd", required=True, help="runs the SOURCE (bash -c)")
    g.add_argument("--twin-run", required=True, help="runs the TWIN (bash -c)")
    g.add_argument("--corpus", type=Path, default=None)
    g.add_argument("--weakness", type=Path, default=None)
    g.add_argument("--marker", type=Path, default=None)
    g.add_argument(
        "--flake-runs", type=int, default=3,
        help="runs per check against the source before any twin comparison "
        "(mixed verdicts = FLAKY); default 3",
    )
    g.add_argument("--timeout", type=float, default=60.0)
    sub.add_parser("selftest")
    args = ap.parse_args()

    if args.mode == "prepare":
        return prepare(args.src, args.dst)
    if args.mode == "gate":
        return gate(
            args.checks, args.source_cmd, args.twin_run, args.corpus,
            args.weakness, args.marker, args.timeout, args.flake_runs,
        )
    return selftest()


if __name__ == "__main__":
    sys.exit(main())
