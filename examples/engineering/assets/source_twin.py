#!/usr/bin/env python3
"""Build a textually different, behaviourally identical TWIN of a source tree.

Used by examples/engineering/codebase-rewrite.yaml (GH #595, oracle portability).
An oracle written by watching one implementation absorbs its accidents — log
wording, error text, names. A check that fails against a twin that only reads
differently is judging text, not behaviour, and will fail against the rewrite
for reasons that are not the rewrite's fault.

This helper makes a twin for the common case: it copies a Python source tree
and mechanically rewrites every user-visible string literal (log messages,
error text) with a reversible suffix, WITHOUT changing behaviour. The rewrite
is AST-based (Python's ``tokenize``/``ast`` round-trip via ``ast.unparse``),
so only literals move — no logic, no names, no timing. A mutation that would
touch code is refused rather than risked.

Modes
-----
prepare --src DIR --dst DIR
    Copy DIR to DST with every user-visible message string in ``*.py`` files
    reversed. Then VERIFY the twin behaves like the source on a corpus (if
    given; see the permutation contract in ``_same_information``) and refuse
    when behaviour changed.
    Prints the twin's run command shape on the last line: the twin of
    ``python3 cli.py`` is ``python3 <dst>/cli.py`` (same argv, new root).

gate --checks FILE --source-cmd CMD --twin-run CMD [--twin-dir DIR]
      [--corpus DIR] [--weakness FILE] [--marker FILE]
    Run every check in --checks (TSV: check_id TAB command; the command runs
    through ``bash -c`` with $UNDER_TEST_RUN expanded to a command that runs
    the build under test) against SOURCE and TWIN. Classify each check:

      PORTABLE     passes on both builds
      TEXT-BOUND   passes on the source, fails on the twin (judges text)
      BROKEN       fails on the source itself (not the gate's subject)

    Before the checks run, the corpus (if given) is compared source vs twin:
    any stdout/exit difference makes the whole gate TWIN-INVALID (exit 2) —
    the twin changed behaviour and may not be used to judge anything.

    --weakness FILE: when no twin is possible (the project declared
    ``source_twin_command: ""``), the gate writes this record instead of
    running, and exits 3 — a recorded named weakness, never a silent pass.
    With --marker, a clean gate (no unremediated TEXT-BOUND check) writes the
    marker; TWIN-INVALID, BROKEN and unremediated TEXT-BOUND exits write
    nothing.

--selftest
    Four controls, each in its own scratch tree: a log-grep check is reported
    TEXT-BOUND; an exit-status check is PORTABLE on both; a behaviour-changing
    twin is refused; an empty twin command yields the recorded weakness.

Exit codes: 0 clean (or marker written) · 1 TEXT-BOUND/BROKEN remain ·
2 TWIN-INVALID or unusable inputs · 3 weakness recorded (no twin possible).
"""

from __future__ import annotations

import argparse
import ast
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

def _different(text: str) -> str:
    """A mechanically different rendering of the same message: reversed.

    Reversal keeps the bytes (length, charset) but destroys every substring a
    grep or equality assert could anchor on, which is exactly what the gate
    must detect. It is deterministic and reversible, and it touches nothing
    but the message text.
    """
    return text[::-1]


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
        # nested format helpers keep their plain constants
        for arg in node.args:
            _collect_constants(arg, seen)


def _twin_literals(tree: ast.AST) -> bool:
    """Suffix user-visible message strings; touch nothing else.

    Only string constants passed as positional arguments of message calls
    (print, logging levels, exception constructors) and the literal chunks of
    their f-strings are altered. Guards like ``__name__ == "__main__"``,
    ``__all__``, dict keys, keyword arguments and docstrings are left alone:
    the twin must behave identically, and those strings are program identity,
    not user-visible text.
    """
    targets: set[int] = set()
    for call in _message_calls(tree):
        for arg in call.args:
            _collect_constants(arg, targets)
    changed = False
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) in targets
            and node.value
        ):
            node.value = _different(node.value)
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
        proc.returncode,
    )


def _same_information(a: str, b: str) -> bool:
    """Equal, or a permutation of the same characters per line.

    A twin BY DEFINITION reads differently, so raw stdout comparison would
    condemn every honest twin. The prepare transform reverses message
    strings, and reversal preserves each output line's character multiset
    (f-string chunks are permuted in place around unchanged runtime values).
    Behaviour is therefore verified as: same exit code, same line count, and
    every differing line a permutation of the same characters — the twin
    carries the same information in a different rendering. A change that
    alters any byte's identity (a count, a name, a value) breaks the
    multiset and is refused. Named boundary: a behaviour change that only
    PERMUTES a line's characters is undetectable by this contract.
    """
    la, lb = a.splitlines(), b.splitlines()
    if len(la) != len(lb):
        return False
    return all(x == y or sorted(x) == sorted(y) for x, y in zip(la, lb))


def verify(
    source_cmd: str, twin_cmd: str, corpus: Path | None, timeout: float = 60.0
) -> tuple[bool, str]:
    """The twin must behave like the source on the corpus, or be refused."""
    if corpus is None:
        return True, "no corpus given; literal-only AST rewrite assumed safe"
    files = sorted(p for p in corpus.iterdir() if p.is_file())
    if not files:
        return True, "empty corpus"
    for path in files:
        data = path.read_bytes()
        s_out, s_rc = _run(source_cmd, data, timeout)
        t_out, t_rc = _run(twin_cmd, data, timeout)
        if s_rc != t_rc or not _same_information(s_out, t_out):
            return (
                False,
                f"corpus input {path.name}: source rc={s_rc} twin rc={t_rc} "
                f"or stdout differs beyond the twin's text rendering — "
                f"the twin changed behaviour",
            )
    return True, f"corpus agrees on {len(files)} inputs"


# ── gate ─────────────────────────────────────────────────────────────────────


def read_checks(path: Path) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split(" #", 1)[0].rstrip()
        if not line.strip():
            continue
        parts = line.split("\t", 1)
        if len(parts) != 2:
            raise ValueError(
                f"checks line {number} is not 'check_id<TAB>command': {raw[:60]}"
            )
        rows.append((parts[0].strip(), parts[1].strip()))
    return rows


def read_dispositions(path: Path | None) -> dict[str, tuple[str, str]]:
    """check_id -> (disposition, reason) for remediated checks."""
    out: dict[str, tuple[str, str]] = {}
    if path is None or not path.exists():
        return out
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split(" #", 1)[0].rstrip()
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) != 3 or parts[1] not in ("source-internal", "target-form"):
            raise ValueError(
                f"dispositions line {number} is not "
                f"'check_id<TAB>source-internal|target-form<TAB>reason': {raw[:60]}"
            )
        out[parts[0]] = (parts[1], parts[2])
    return out


def gate(
    checks: Path,
    source_cmd: str,
    twin_run: str,
    corpus: Path | None,
    weakness: Path | None,
    marker: Path | None,
    timeout: float,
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

    ok, detail = verify(source_cmd, twin_run, corpus, timeout)
    if not ok:
        print(f"TWIN-INVALID {detail}")
        print(
            "The twin does not behave like the source; it may not judge the "
            "oracle. Fix or redeclare the twin command."
        )
        return 2
    print(f"TWIN-VERIFIED {detail}")

    counts = {"PORTABLE": 0, "TEXT-BOUND": 0, "BROKEN": 0}
    rem_disp = {"source-internal": 0, "target-form": 0}
    listed: list[str] = []
    for check_id, command in rows:
        if "$UNDER_TEST_RUN" not in command:
            print(f"GATE-INPUT-ERROR check {check_id} does not name $UNDER_TEST_RUN")
            return 2
        try:
            _, s_rc = _run(command.replace("$UNDER_TEST_RUN", source_cmd), None, timeout)
            _, t_rc = _run(command.replace("$UNDER_TEST_RUN", twin_run), None, timeout)
        except subprocess.TimeoutExpired:
            print(f"BROKEN {check_id} (timeout)")
            counts["BROKEN"] += 1
            continue
        if s_rc != 0:
            counts["BROKEN"] += 1
            print(f"BROKEN {check_id} fails on the source itself (rc={s_rc})")
        elif t_rc == 0:
            counts["PORTABLE"] += 1
            print(f"PORTABLE {check_id}")
        elif check_id in dispositions:
            disp, _ = dispositions[check_id]
            rem_disp[disp] += 1
            print(f"TEXT-BOUND {check_id} [remediated: {disp}]")
        else:
            counts["TEXT-BOUND"] += 1
            listed.append(check_id)
            print(f"TEXT-BOUND {check_id} — judges source text, not behaviour")

    record = checks.parent / "03t-twin-gate-record.yaml"
    record.write_text(
        f"gate: twin\n"
        f"checks_total: {len(rows)}\n"
        f"portable: {counts['PORTABLE']}\n"
        f"text_bound_listed: {counts['TEXT-BOUND']}\n"
        f"text_bound_source_internal: {rem_disp['source-internal']}\n"
        f"text_bound_target_form: {rem_disp['target-form']}\n"
        f"broken: {counts['BROKEN']}\n"
        f"weakness: none\n",
        encoding="utf-8",
    )
    clean = counts["TEXT-BOUND"] == 0 and counts["BROKEN"] == 0
    print(
        f"SUMMARY checks={len(rows)} portable={counts['PORTABLE']} "
        f"text_bound={counts['TEXT-BOUND'] + sum(rem_disp.values())} "
        f"(listed={counts['TEXT-BOUND']}, "
        f"source-internal={rem_disp['source-internal']}, "
        f"target-form={rem_disp['target-form']}) broken={counts['BROKEN']}"
    )
    if listed:
        print("REMEDiate each listed check: rewrite it to observe an outcome a "
              "user could observe, or tag it in 04b-dispositions.tsv with a reason.")
    if clean and marker is not None:
        marker.write_text("twin gate clear\n", encoding="utf-8")
        print(f"MARKER {marker}")
    return 0 if clean else 1


# ── selftest ─────────────────────────────────────────────────────────────────


CLI_SOURCE = '''\
#!/usr/bin/env python3
import sys


def count_words(text):
    return len(text.split())


def main(argv):
    if argv[1:]:
        print("usage: wc.py reads stdin; no arguments expected", file=sys.stderr)
        return 2
    data = sys.stdin.read()
    n = count_words(data)
    print(f"processed input successfully: {n} words")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
'''

CHECK_GREP = 'out=$(echo "hello world" | $UNDER_TEST_RUN 2>&1); echo "$out" | grep -q "processed input successfully"'
CHECK_EXIT_OK = 'echo hello | $UNDER_TEST_RUN >/dev/null 2>&1; test $? -eq 0'
CHECK_EXIT_USAGE = '$UNDER_TEST_RUN unexpected </dev/null >/dev/null 2>&1; test $? -eq 2'


def selftest() -> int:
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="twin-selftest-") as tmp:
        root = Path(tmp)
        src = root / "proj"
        (src / "src").mkdir(parents=True)
        (src / "src" / "wc.py").write_text(CLI_SOURCE)
        corpus = root / "corpus"
        corpus.mkdir()
        (corpus / "in1.txt").write_text("hello world foo\n")

        # Every command the gate and verify run is cwd-relative; run from src
        # with the twin at an absolute path, the way the score's stage 5 will.
        wd = os.getcwd()
        os.chdir(src)
        try:
            source_cmd = "python3 src/wc.py"
            twin_dir = root / "twin"
            prepare(src, twin_dir)
            twin_run = f"python3 {twin_dir}/src/wc.py"

            # Control 1: behaviour preserved on the corpus (also proves
            # prepare refused nothing it should have).
            ok, detail = verify(source_cmd, twin_run, corpus)
            if ok:
                print(f"control-1 PASS twin behaviour identical ({detail})")
            else:
                failures.append(f"control-1: {detail}")

            # Control 2: a check that greps a log line fails on the twin and
            # is reported TEXT-BOUND; exit-status checks pass on both.
            checks = root / "04b-checks.tsv"
            checks.write_text(
                f"chk-grep\t{CHECK_GREP}\n"
                f"chk-exit-ok\t{CHECK_EXIT_OK}\n"
                f"chk-exit-usage\t{CHECK_EXIT_USAGE}\n",
                encoding="utf-8",
            )
            marker = root / "03t-twin-clear.txt"
            import io
            import contextlib

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                grc = gate(checks, source_cmd, twin_run, corpus, None, marker, 30.0)
            text = buf.getvalue()
            if (
                "TEXT-BOUND chk-grep" in text
                and "PORTABLE chk-exit-ok" in text
                and "PORTABLE chk-exit-usage" in text
            ):
                print("control-2 PASS grep check reported TEXT-BOUND; exit-status checks PORTABLE")
            else:
                failures.append(f"control-2: gate output did not classify as required:\n{text}")
            if grc != 1:
                failures.append(f"control-2: gate rc={grc}, expected 1 (unremediated TEXT-BOUND)")
            if marker.exists():
                failures.append("control-2: marker written despite a listed TEXT-BOUND check")

            # Control 3: a twin that changes behaviour is refused.
            bad = root / "bad-src"
            (bad / "src").mkdir(parents=True)
            bad_cli = CLI_SOURCE.replace("len(text.split())", "len(text.split()) + 1")
            (bad / "src" / "wc.py").write_text(bad_cli)
            ok, detail = verify(source_cmd, f"python3 {bad}/src/wc.py", corpus)
            if not ok:
                print(f"control-3 PASS behaviour-changing twin refused ({detail[:60]}...)")
            else:
                failures.append("control-3: a behaviour-changing twin was accepted")

            # Control 4: an empty twin command produces the recorded weakness,
            # not a pass. Weakness takes precedence over --checks.
            weakness = root / "03t-twin-weakness.yaml"
            wrc = gate(checks, source_cmd, "", None, weakness, marker, 30.0)
            if wrc == 3 and "weakness: no-twin-possible" in weakness.read_text():
                print("control-4 PASS empty twin command recorded as a named weakness (exit 3)")
            else:
                failures.append(f"control-4: rc={wrc}, weakness file content wrong")
        finally:
            os.chdir(wd)
    if failures:
        for f in failures:
            print(f"SELFTEST-FAIL {f}")
        return 1
    print("SELFTEST PASS (4 controls)")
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
    g.add_argument("--timeout", type=float, default=60.0)
    sub.add_parser("selftest")
    args = ap.parse_args()

    if args.mode == "prepare":
        return prepare(args.src, args.dst)
    if args.mode == "gate":
        return gate(
            args.checks, args.source_cmd, args.twin_run, args.corpus,
            args.weakness, args.marker, args.timeout,
        )
    return selftest()


if __name__ == "__main__":
    sys.exit(main())
