#!/usr/bin/env python3
"""Deterministic RED / FREEZE+CHECK / GREEN+REVERT gates for a test-driven fix loop.

Issue-solver v2 step 1 (GH #612). Three commands, no model, usable as a ``cli``
sheet exactly like ``assets/differential_compare.py``:

* ``red``     — run each new test against the untouched source and record
  PASSED / FAILED-AS-ASSERTED / FAILED-OTHER per test. REFUSES the gate when
  any new test passes, when any fails for a reason other than its own
  assertion (collection / import / fixture error, timeout, or a run that
  produced no verdict), or when an acceptance criterion in the criteria file
  has no failing test mapped to it.
* ``freeze`` / ``check`` — hash-pin the test files AND every other input the
  assertions read: ancestor ``conftest.py`` files, modules the tests import
  from the project, static fixtures and golden documents named by path or
  fixture loader, discovered from source structure, never hand-listed. The
  system under test is NOT pinned; it is captured as a git diff
  (``state/source.patch``) plus the HEAD sha at freeze time. ``check``
  re-derives the same set and refuses if any pinned input was modified,
  removed, or joined by a new file the tests could read.
* ``green``   — every test recorded red is now green AND no test green before
  the fix is red now (baseline is recorded at RED time).
* ``revert``  — in a scratch copy of the project, reverse-apply the frozen
  source diff and require every new test to fail again. A test that still
  passes with the fix removed is SURVIVED — the fix was not what made it
  pass — and fails the gate.

Language-neutral by construction: every test interaction goes through a
project profile (JSON) that supplies three hooks — ``list_tests``,
``run_test`` (one test id; the shipped pytest profile routes classification
through a report file the bundled pytest plugin writes), and ``classify``
(mapping a report entry to a status). See ``profiles/pytest_profile.json``
and the README for what a non-pytest project must supply.

Output: one line per finding or per test, prefixed ``RED``/``PIN``/``GREEN``/
``SURVIVED``/``RE-FAILED``, then a ``SUMMARY`` line that names the command.
Exit 0 when the gate holds, 1 when it is refused, 2 when an input is missing
or empty ("did not run" never passes: the refusal names the input).
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPORT_ENV = "SOLVER2_REPORT"
EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_INPUT = 2
_EVIDENCE_CHARS = 4000


class InputError(Exception):
    """A named input is missing, empty or malformed — exit 2, never a pass."""


# ── profiles ────────────────────────────────────────────────────────────────


class Profile:
    """The three hooks every project must supply, plus its source roots.

    ``list_tests`` and ``run_test`` are shell commands run through
    ``bash -c`` from the project root; ``{test_id}`` substitutes the test id
    and ``{test_cwd}`` the project root. ``classify`` maps one report entry
    (the JSON object the ``run_test`` hook writes for a test, see
    ``classify_report``) to a status. ``source_roots`` name the trees a fix
    may touch (the system under test): everything the tests read OUTSIDE
    those roots is pinned at freeze time.
    """

    def __init__(self, data: dict[str, Any], path: Path) -> None:
        for key in ("list_tests", "run_test", "classify", "source_roots"):
            if key not in data:
                raise InputError(
                    f"profile '{path}': missing required key '{key}' — a profile must "
                    "supply list_tests, run_test, classify and source_roots"
                )
        if not isinstance(data["source_roots"], list) or not data["source_roots"]:
            raise InputError(
                f"profile '{path}': 'source_roots' must be a non-empty list of paths "
                "a fix may touch (the system under test)"
            )
        self.data = data
        self.path = path

    @classmethod
    def load(cls, path: Path) -> Profile:
        _require(path, "profile")
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise InputError(f"profile '{path}' is not valid JSON: {exc}") from exc
        if not isinstance(raw, dict):
            raise InputError(f"profile '{path}' must be a JSON object")
        return cls(raw, path)

    @property
    def list_tests(self) -> str:
        return str(self.data["list_tests"])

    @property
    def run_test(self) -> str:
        return str(self.data["run_test"])

    @property
    def source_roots(self) -> list[str]:
        return [str(r) for r in self.data["source_roots"]]

    @property
    def plugin_path(self) -> Path | None:
        """Optional pytest plugin the run hook loads (``plugin_relpath``,
        resolved against the profile's own directory). The tool puts its
        directory on PYTHONPATH and substitutes ``{plugin}`` in the hook with
        the module name — the profile never hard-codes a path."""
        rel = self.data.get("plugin_relpath")
        return (self.path.parent / str(rel)).resolve() if rel else None

    def classify(self, entry: dict[str, Any]) -> tuple[str, str]:
        """Apply the profile's classify hook to one report entry.

        Returns ``(status, reason)`` with status one of
        ``PASSED``/``FAILED-AS-ASSERTED``/``FAILED-OTHER``. The hook is a
        Python expression over the entry (attributes: ``outcome``, ``kind``,
        ``nodeid``); the shipped pytest profile classifies by failure kind,
        not output heuristics, so an import error can never pose as an
        assertion failure. Unknown outcomes classify FAILED-OTHER — never
        upward to a pass.
        """
        expression = str(self.data["classify"])
        allowed = set(entry)
        # eval is safe here by construction: the profile is operator-supplied
        # config that already carries arbitrary shell hooks (list_tests,
        # run_test run through bash -c), so evaluating its own classify
        # expression adds no authority the profile does not already have.
        # Builtins are stripped, the namespace holds only the report entry's
        # string fields, and dunder/lambda/import shapes are refused below.
        if re.search(r"__[a-z]", expression) or re.search(r"(^|\W)(lambda|import)\b", expression):
            return "FAILED-OTHER", "classify hook refused for safety"
        try:
            value = eval(  # noqa: S307 — see comment above
                expression, {"__builtins__": {}}, {k: entry.get(k) for k in allowed}
            )
        except Exception:  # noqa: BLE001 — a broken hook must never pass a gate
            return "FAILED-OTHER", "classify hook raised"
        if value not in ("PASSED", "FAILED-AS-ASSERTED", "FAILED-OTHER"):
            return "FAILED-OTHER", f"classify hook returned {value!r}"
        reason = ""
        if value != "PASSED":
            reason = str(entry.get("kind") or "unknown")
        return str(value), reason


STATUSES = ("PASSED", "FAILED-AS-ASSERTED", "FAILED-OTHER")
_REPORT_KINDS = ("passed", "assertion", "import-error", "fixture-error", "error")
_REPORT_OUTCOMES = ("passed", "failed", "skipped")


def _is_under(path: Path, root: Path) -> bool:
    """True when ``path`` is ``root`` or lies beneath it — by path ancestry
    on resolved paths, never by string prefix (``calc2/`` is not ``calc/``)."""
    try:
        resolved = path.resolve()
        base = root.resolve()
    except OSError:
        return True  # an unresolvable path is unknown: never attributed outside
    return resolved == base or base in resolved.parents


def sut_paths(project_root: Path, source_roots: list[str]) -> list[Path]:
    """The system-under-test trees, resolved against the project root."""
    return [(project_root / Path(root)).resolve() for root in source_roots]


def assertion_provenance(
    entry: dict[str, Any], project_root: Path, source_roots: list[str]
) -> tuple[bool, str]:
    """May this ``kind: assertion`` entry be trusted as the TEST's expectation?

    The adapter proves the exception's TYPE; only the tool knows which trees a
    fix may touch. An assertion raised inside a source root is the system
    under test's invariant firing before the test's own expectation evaluated,
    so it is never "failed as asserted". The whole propagation chain is
    examined, not only the raising frame: an application frame under a source
    root that carries an assertion raised by an external helper is the same
    defect wearing a helper's file name.

    Returns ``(trusted, why_not)``. Unknown or missing provenance is refused:
    an entry that cannot be attributed is never admitted.
    """
    roots = sut_paths(project_root, source_roots)
    raw_paths = entry.get("failure_paths")
    paths: list[str] = []
    for raw in raw_paths if isinstance(raw_paths, list) else []:
        if not isinstance(raw, str) or not raw:
            return False, "provenance has a non-path entry"
        paths.append(raw)
    crash = entry.get("crash_path")
    if not isinstance(crash, str) or not crash:
        return False, "provenance is missing a crash path"
    if not paths:
        return False, "provenance is missing the failure path list"
    if crash not in paths:
        # the recorded origin must be a frame the runner actually reported
        return False, "provenance crash path is not on the reported traceback"
    for raw in paths:
        path = Path(raw)
        if not path.is_absolute():
            path = project_root / path
        for root in roots:
            if _is_under(path, root):
                # GUARD-SUT-PROVENANCE: an application frame under a source
                # root carries the escaping assertion.
                return False, f"assertion escapes inside the system under test ({root.name}/)"
    return True, ""


def bound_status(
    status: str, entry: dict[str, Any], project_root: Path, source_roots: list[str]
) -> tuple[str, str]:
    """Cap a profile's classify result with the tool's conservative bounds.

    A profile maps runner facts to a status; the tool decides whether the
    facts SUPPORT the status. Whatever the expression says:

    * ``PASSED`` needs ``outcome == passed``, ``kind == passed`` and a
      complete call-phase pass — a skip, an xfail or a missing phase is never
      a pass;
    * ``FAILED-AS-ASSERTED`` needs ``outcome == failed``, ``kind == assertion``
      in the ``call`` phase, and provenance outside every source root;
    * anything else, including unknown kinds/outcomes, is ``FAILED-OTHER``.
    """
    outcome = entry.get("outcome")
    kind = entry.get("kind")
    phase = entry.get("phase")
    if status == "PASSED":
        if outcome == "passed" and kind == "passed" and phase == "call":
            return "PASSED", ""
        return "FAILED-OTHER", _bound_reason(entry, "reported not a clean pass")
    if status == "FAILED-AS-ASSERTED":
        if outcome == "skipped":
            return "FAILED-OTHER", "skipped (no verdict)"
        if outcome != "failed" or kind != "assertion":
            return "FAILED-OTHER", _bound_reason(entry, "not a failed assertion")
        if phase != "call":
            return "FAILED-OTHER", f"assertion outside the call phase ({phase})"
        if entry.get("lifecycle"):
            # GUARD-LIFECYCLE-REFUSAL: an assertion in a test whose lifecycle
            # was not clean (a second phase failed, a phase is missing) is
            # never the test's own single expectation failing.
            return "FAILED-OTHER", f"{entry['lifecycle']}"
        trusted, why_not = assertion_provenance(entry, project_root, source_roots)
        if not trusted:
            return "FAILED-OTHER", f"error ({why_not})"
        return "FAILED-AS-ASSERTED", ""
    if status == "FAILED-OTHER":
        return "FAILED-OTHER", str(kind or "unknown")
    return "FAILED-OTHER", f"classify hook returned {status!r}"


def _bound_reason(entry: dict[str, Any], lead: str) -> str:
    outcome = entry.get("outcome")
    kind = entry.get("kind")
    return f"{lead}: outcome={outcome!r} kind={kind!r} phase={entry.get('phase')!r}"


def classify_report(
    report_path: Path,
    test_id: str,
    profile: Profile,
    run_note: str,
    project_root: Path | None = None,
) -> tuple[str, str]:
    """Read one test's verdict from the report file the run hook wrote.

    The report is a JSON array with exactly ONE final entry for the test id
    (the bundled pytest adapter folds every lifecycle phase into it). A run
    that produced no report, no entry, a duplicate entry, or a malformed
    entry is FAILED-OTHER: a captured rc is not an enforced rc, and absence
    of a verdict is never a pass (learning 51). The profile's classify hook
    maps the entry's facts to a status, and ``bound_status`` caps that result
    so no expression can call a skip a pass or a SUT assertion a test's.
    """
    if not report_path.is_file():
        return "FAILED-OTHER", f"{run_note}: no report file was written"
    try:
        entries = json.loads(report_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return "FAILED-OTHER", f"{run_note}: report file is not valid JSON"
    if not isinstance(entries, list):
        return "FAILED-OTHER", f"{run_note}: report is not a JSON array"
    matches = [
        entry for entry in entries if isinstance(entry, dict) and entry.get("nodeid") == test_id
    ]
    if not matches:
        return "FAILED-OTHER", f"{run_note}: no report entry for this test id"
    if len(matches) > 1:
        return "FAILED-OTHER", f"{run_note}: {len(matches)} report entries for this test id"
    entry = matches[0]
    if entry.get("outcome") not in _REPORT_OUTCOMES:
        return "FAILED-OTHER", f"{run_note}: unknown report outcome {entry.get('outcome')!r}"
    if entry.get("kind") not in _REPORT_KINDS and entry.get("outcome") != "skipped":
        return "FAILED-OTHER", f"{run_note}: unknown report kind {entry.get('kind')!r}"
    status, _reason = profile.classify(entry)
    root = project_root if project_root is not None else Path.cwd()
    return bound_status(status, entry, root, profile.source_roots)


# ── small shared helpers ────────────────────────────────────────────────────


def _require(path: Path, noun: str) -> None:
    if not path.exists():
        raise InputError(f"{noun} '{path}' does not exist — the gate did not run")
    if path.is_file() and path.stat().st_size == 0:
        raise InputError(f"{noun} '{path}' is empty — the gate did not run")


def _load_json(path: Path, noun: str) -> Any:
    _require(path, noun)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise InputError(f"{noun} '{path}' is not valid JSON: {exc}") from exc


def _write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _run_shell(command: str, project_root: Path, timeout: float) -> tuple[str, int, str]:
    """Run a hook through bash; returns (stdout, rc, note). A timeout is a
    named failure, never a silent pass."""
    try:
        proc = subprocess.run(
            ["bash", "-c", command],
            capture_output=True,
            text=True,
            cwd=project_root,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return "", 124, "timeout"
    out = proc.stdout
    if len(out) > _EVIDENCE_CHARS:
        out = out[:_EVIDENCE_CHARS] + "\n<truncated>"
    return out, proc.returncode, ""


def _run_one_test(
    test_id: str,
    profile: Profile,
    project_root: Path,
    state_dir: Path,
    report_dir: Path,
    timeout: float,
) -> tuple[str, str, str, int]:
    """Run one test id through the profile's hook; returns
    (status, reason, evidence, rc). The report path is absolute because the
    hook may run in a different tree (revert's scratch copy)."""
    report_path = (report_dir / f"{_stable_hash(test_id)}.json").resolve()
    if report_path.exists():
        report_path.unlink()
    env = dict(os.environ)
    env[REPORT_ENV] = str(report_path)
    plugin = profile.plugin_path
    if plugin is not None:
        env["PYTHONPATH"] = os.pathsep.join([str(plugin.parent), env.get("PYTHONPATH", "")]).rstrip(
            os.pathsep
        )
    command = profile.run_test.format(
        test_id=test_id,
        test_cwd=str(project_root),
        plugin=plugin.stem if plugin is not None else "",
    )
    full = f"{REPORT_ENV}={report_path} {command}"
    try:
        proc = subprocess.run(
            ["bash", "-c", command],
            capture_output=True,
            text=True,
            cwd=project_root,
            env=env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return "FAILED-OTHER", "timeout", full, 124
    stdout = proc.stdout
    if len(stdout) > _EVIDENCE_CHARS:
        stdout = stdout[:_EVIDENCE_CHARS] + "\n<truncated>"
    status, reason = classify_report(report_path, test_id, profile, full, project_root)
    evidence = full + (f"\n{stdout}" if stdout else "")
    return status, reason, evidence, proc.returncode


def _scratch_dir(state_dir: Path) -> Path:
    base = os.environ.get("MARIANNE_SCRATCH") or os.environ.get("TMPDIR") or "/tmp"
    root = Path(base) / "solver2-gates"
    root.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="revert-", dir=root))
    _write_json(state_dir / "last_scratch.json", {"scratch": str(scratch)})
    return scratch


def _stable_hash(text: str) -> str:
    """Deterministic across runs (built-in hash() is not)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


# ── pin discovery (freeze / check) ──────────────────────────────────────────

_FIXTURE_RE = re.compile(
    r"""(?:"|')(?P<q>[^"'\n]{1,400}?\.(?:json|yaml|yml|toml|csv|txt|md))(?:"|')"""
)


def _load_module_mapping(project_root: Path) -> dict[str, Path]:
    """Map 'pkg.mod' -> file for every python file under the project root."""
    mapping: dict[str, Path] = {}
    for path in project_root.rglob("*.py"):
        rel = path.relative_to(project_root)
        parts = list(rel.with_suffix("").parts)
        if parts and parts[-1] == "__init__":
            parts = parts[:-1]
        if not parts:
            continue
        if "__pycache__" in parts or ".git" in parts:
            continue
        mapping[".".join(parts)] = path
    return mapping


def _import_pins(module: str, project_root: Path, mapping: dict[str, Path]) -> list[Path]:
    """Every project file behind 'from a.b import c' / 'import a.b.c'."""
    pins: list[Path] = []
    target = module
    for candidate in (module, module.rsplit(".", 1)[0] if "." in module else None):
        if candidate and candidate in mapping:
            target = candidate
            break
    parts = target.split(".")
    for depth in range(1, len(parts) + 1):
        prefix = ".".join(parts[:depth])
        if prefix in mapping:
            path = mapping[prefix]
            pins.append(path)
            pins.extend(_conftest_chain(path.parent, project_root))
    return pins


def _conftest_chain(directory: Path, project_root: Path) -> list[Path]:
    """Every conftest.py from `directory` up to (and including) the project
    root — pytest runs them all before the test."""
    pins: list[Path] = []
    current: Path | None = directory.resolve()
    root = project_root.resolve()
    while current is not None and (current == root or root in current.parents):
        conftest = current / "conftest.py"
        if conftest.is_file():
            pins.append(conftest)
        current = current.parent if current != root else None
    return pins


def _literal_pins(source: str, project_root: Path) -> list[Path]:
    """Static fixtures and golden documents the test names by path."""
    pins: list[Path] = []
    for match in _FIXTURE_RE.finditer(source):
        raw = match.group("q")
        candidate: Path | None = None
        raw_path = Path(raw)
        if raw_path.is_absolute():
            resolved = raw_path.resolve()
            root = project_root.resolve()
            if root == resolved or root in resolved.parents:
                candidate = resolved
        else:
            local = project_root / raw_path
            if local.is_file():
                candidate = local.resolve()
        if candidate is not None and candidate.is_file():
            pins.append(candidate)
    return pins


def _read_py(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _iter_py_files(directory: Path) -> list[Path]:
    return [
        p
        for p in sorted(directory.rglob("*.py"))
        if "__pycache__" not in p.parts and ".git" not in p.parts
    ]


def _find_import_targets(source: str, local_top: set[str]) -> list[str]:
    """Top-level import names inside `source` that this project owns."""
    targets: list[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return targets
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top in local_top:
                    targets.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            top = node.module.split(".")[0]
            if top in local_top:
                targets.append(node.module)
                # 'from pkg import mod' reads pkg/mod.py too, not just pkg/__init__
                for alias in node.names:
                    if alias.name != "*":
                        targets.append(f"{node.module}.{alias.name}")
    return targets


def discover_pins(project_root: Path, test_ids: list[str], source_roots: list[str]) -> list[Path]:
    """Every input the new tests read, outside the source roots.

    Discovered from source structure: the test file itself, its ancestor
    conftest chain, every project module the tests import (transitively),
    and static fixture / golden documents named by path or fixture loader.
    Never a hand-listed set. Dynamic imports (importlib, __import__) are
    outside AST discovery and belong to the project profile if it needs
    them — an honest boundary, not a silent trust.
    """
    if not test_ids:
        raise InputError("test list is empty — the gate did not run")
    root = project_root.resolve()
    sut = {(root / Path(s).resolve()).relative_to(root) for s in source_roots}

    def in_sut(path: Path) -> bool:
        try:
            rel = path.resolve().relative_to(root)
        except ValueError:
            return True  # outside the project entirely: never pin it
        return any(rel == part or part in rel.parents for part in sut)

    mapping = _load_module_mapping(root)
    local_top = {name.split(".")[0] for name in mapping}

    test_paths: list[Path] = []
    for test_id in test_ids:
        candidate = root / test_id.split("::", 1)[0]
        if not candidate.is_file():
            raise InputError(
                f"test id '{test_id}' does not name a file under the project — the gate did not run"
            )
        test_paths.append(candidate)

    pins: set[Path] = set()
    for path in test_paths:
        pins.add(path)
        pins.update(_conftest_chain(path.parent, root))
    for conftest in list(pins):
        if conftest.name == "conftest.py":
            pins.update(_literal_pins(_read_py(conftest), root))

    queue = list(test_paths)
    seen_modules: set[Path] = set()
    while queue:
        path = queue.pop()
        if path in seen_modules:
            continue
        seen_modules.add(path)
        # The module file itself is an input the assertions read (GH #518:
        # a pin set over test modules alone is a gate a builder walks around).
        pins.add(path)
        source = _read_py(path)
        pins.update(_literal_pins(source, root))
        for module in _find_import_targets(source, local_top):
            for imported in _import_pins(module, root, mapping):
                if imported not in seen_modules:
                    queue.append(imported)

    # conftest.py files above directories the tests' imports live in can hold
    # fixtures the tests use; sweep those directories' chains too (once).
    for path in list(seen_modules):
        pins.update(_conftest_chain(path.parent, root))

    return sorted(p for p in pins if not in_sut(p))


# ── git surface (freeze / check / revert) ───────────────────────────────────


def _git(project_root: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-C", str(project_root), *args],
        capture_output=True,
        text=True,
    )
    if check and proc.returncode != 0:
        raise InputError(f"git {' '.join(args)} failed in '{project_root}': {proc.stderr.strip()}")
    return proc.stdout


def _current_source_diff(project_root: Path, source_roots: list[str]) -> str:
    """Unified diff of the source roots' tracked files vs HEAD."""
    args = ["diff", "HEAD", "--"] + list(source_roots)
    return _git(project_root, *args)


_IGNORED_DIRNAMES = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".venv"}


def _untracked_outside(project_root: Path, allowed_prefixes: list[Path]) -> list[str]:
    """Untracked files (any new readable input) outside allowed prefixes.

    Cache and virtualenv byproducts are not inputs the tests read; everything
    else untracked is named, because an unread input is a hole in the pin set.
    """
    lines = _git(project_root, "status", "--porcelain=v1", "--untracked-files=all")
    offenders: list[str] = []
    for line in lines.splitlines():
        if not line.startswith("??"):
            continue
        raw = line[3:].strip().strip('"')
        parts = Path(raw).parts
        if any(part in _IGNORED_DIRNAMES for part in parts):
            continue
        path = (project_root / raw).resolve()
        if any(p == path or p in path.parents for p in allowed_prefixes):
            continue
        offenders.append(raw)
    return sorted(offenders)


# ── subcommands ─────────────────────────────────────────────────────────────


def load_test_ids(path: Path) -> list[str]:
    _require(path, "test list")
    ids = [line.strip() for line in path.read_text(encoding="utf-8").splitlines()]
    ids = [i for i in ids if i and not i.startswith("#")]
    if not ids:
        raise InputError(f"test list '{path}' has no test ids — the gate did not run")
    return ids


def cmd_red(args: argparse.Namespace) -> int:
    profile = Profile.load(args.profile)
    test_ids = load_test_ids(args.tests)
    project_root = args.project_root.resolve()
    if not project_root.is_dir():
        raise InputError(f"project root '{project_root}' is not a directory")
    criteria = _load_json(args.criteria, "criteria file")
    if not isinstance(criteria, dict) or not criteria:
        raise InputError(f"criteria file '{args.criteria}' must map criterion ids to test ids")
    report_dir = args.state / "reports"
    report_dir.mkdir(parents=True, exist_ok=True)

    listed = _run_shell(profile.list_tests, project_root, args.timeout)
    if listed[1] != 0:
        raise InputError(f"profile list_tests hook failed (rc={listed[1]}): {profile.list_tests}")
    listed_ids = {line.strip() for line in listed[0].splitlines() if "::" in line}
    for test_id in test_ids:
        if test_id not in listed_ids:
            raise InputError(
                f"test id '{test_id}' is not yielded by the profile's list_tests hook "
                f"({profile.list_tests}) — the gate did not run"
            )

    command = f"red --tests {args.tests} --criteria {args.criteria} --profile {args.profile}"
    statuses: dict[str, dict[str, str]] = {}
    refusals: list[str] = []
    for test_id in test_ids:
        status, reason, evidence, rc = _run_one_test(
            test_id, profile, project_root, args.state, report_dir, args.timeout
        )
        statuses[test_id] = {"status": status, "reason": reason, "evidence": evidence}
        if status == "PASSED":
            refusals.append(f"RED REFUSED: '{test_id}' PASSES before the fix — {evidence}")
            print(f"RED {test_id} PASSED (refused)")
        elif status == "FAILED-AS-ASSERTED":
            print(f"RED {test_id} FAILED-AS-ASSERTED")
        else:
            refusals.append(
                f"RED REFUSED: '{test_id}' FAILED-OTHER ({reason}) — a new test must "
                f"fail at its own assertion — {evidence}"
            )
            print(f"RED {test_id} FAILED-OTHER ({reason}) (refused)")

    # baseline: every id the lister yields, with its pre-fix status
    baseline: dict[str, str] = {}
    extra_ids = sorted(listed_ids - set(test_ids))
    for test_id in extra_ids:
        status, reason, evidence, _rc = _run_one_test(
            test_id, profile, project_root, args.state, report_dir, args.timeout
        )
        baseline[test_id] = status
        note = f" ({reason})" if reason else ""
        print(f"RED baseline {test_id} {status}{note}")
        if status == "FAILED-OTHER":
            refusals.append(
                f"RED REFUSED: baseline test '{test_id}' FAILED-OTHER "
                f"({reason}) — the untouched source must be sound outside "
                f"the bug — {evidence}"
            )

    # criteria coverage: every criterion needs at least one failing test
    reverse: dict[str, list[str]] = {}
    for test_id, record in statuses.items():
        if record["status"].startswith("FAILED"):
            reverse[test_id] = [
                cid
                for cid, tids in criteria.items()
                if test_id in tids or any(t == test_id for t in tids)
            ]
    failing = set(reverse)
    for criterion, mapped in criteria.items():
        if not isinstance(mapped, list):
            raise InputError(
                f"criteria file '{args.criteria}': criterion '{criterion}' must map to "
                "a list of test ids"
            )
        if not any(t in failing for t in mapped):
            refusals.append(
                f"RED REFUSED: acceptance criterion '{criterion}' has no failing test "
                f"mapped to it (mapped: {mapped or 'none'}; failing: {sorted(failing) or 'none'})"
            )
            print(f"RED criterion {criterion} UNCOVERED (refused)")

    args.state.mkdir(parents=True, exist_ok=True)
    _write_json(
        args.state / "red.json",
        {
            "command": command,
            "test_ids": test_ids,
            "statuses": statuses,
            "baseline": baseline,
            "criteria": criteria,
            "profile": str(args.profile),
        },
    )
    refused = len(refusals)
    for line in refusals:
        print(line)
    n_asserted = sum(1 for r in statuses.values() if r["status"] == "FAILED-AS-ASSERTED")
    print(
        f"SUMMARY gate=red new={len(test_ids)} baseline={len(baseline)} "
        f"failed_as_asserted={n_asserted} "
        f"refused={refused} command='{command}'"
    )
    return EXIT_REFUSED if refusals else EXIT_OK


def _load_red(state_dir: Path) -> dict[str, Any]:
    red: dict[str, Any] = _load_json(state_dir / "red.json", "red state")
    for key in ("test_ids", "statuses", "baseline", "profile"):
        if key not in red:
            raise InputError(f"red state '{state_dir / 'red.json'}' lacks '{key}'")
    return red


def cmd_freeze(args: argparse.Namespace) -> int:
    red = _load_red(args.state)
    profile = Profile.load(Path(str(red["profile"])))
    project_root = args.project_root.resolve()
    test_ids = [str(t) for t in red["test_ids"]]
    command = f"freeze --state {args.state} (profile {red['profile']})"

    pins = discover_pins(project_root, test_ids, profile.source_roots)
    if not pins:
        raise InputError(
            "pin discovery found no inputs outside the source roots — the profile's "
            "source_roots may cover the whole project, leaving nothing pinned"
        )
    head = _git(project_root, "rev-parse", "HEAD").strip()
    diff = _current_source_diff(project_root, profile.source_roots)
    untracked = _untracked_outside(project_root, [args.state.resolve()])
    if untracked:
        print(
            f"PIN REFUSED: untracked files outside the state dir could be unread "
            f"inputs the pins missed: {untracked}"
        )
        print(f"SUMMARY gate=freeze pinned=0 refused=1 command='{command}'")
        return EXIT_REFUSED

    (args.state / "source.patch").write_text(diff, encoding="utf-8")
    pin_map: dict[str, str] = {}
    for pin in pins:
        pin_map[str(pin.relative_to(project_root))] = _sha256(pin)
    _write_json(
        args.state / "pins.json",
        {
            "command": command,
            "config": {
                "profile_path": str(red["profile"]),
                "freeze_cwd": str(project_root),
                "source_roots": profile.source_roots,
                "list_tests": profile.list_tests,
            },
            "source_head": head,
            "source_patch_sha": _sha256(args.state / "source.patch"),
            "pins": pin_map,
        },
    )
    print(
        f"SUMMARY gate=freeze pinned={len(pin_map)} source_head={head[:12]} "
        f"patch_bytes={len(diff)} command='{command}'"
    )
    return EXIT_OK


def _load_pins(state_dir: Path) -> dict[str, Any]:
    pins: dict[str, Any] = _load_json(state_dir / "pins.json", "pin set")
    for key in ("pins", "config", "source_head", "source_patch_sha"):
        if key not in pins:
            raise InputError(f"pin set '{state_dir / 'pins.json'}' lacks '{key}'")
    return pins


def cmd_check(args: argparse.Namespace) -> int:
    red = _load_red(args.state)
    pins_state = _load_pins(args.state)
    profile = Profile.load(Path(str(red["profile"])))
    project_root = args.project_root.resolve()
    config = pins_state["config"]
    expected_cwd = str(config.get("freeze_cwd", ""))
    if expected_cwd and Path(expected_cwd).resolve() != project_root:
        raise InputError(
            f"pin set was frozen in '{expected_cwd}' but check runs in "
            f"'{project_root}' — pinned paths are not comparable"
        )
    command = f"check --state {args.state} (profile {red['profile']})"

    discovered = discover_pins(
        project_root, [str(t) for t in red["test_ids"]], profile.source_roots
    )
    discovered_map = {str(p.relative_to(project_root)): _sha256(p) for p in discovered}
    frozen: dict[str, str] = {str(k): str(v) for k, v in pins_state["pins"].items()}

    refusals = 0
    for rel in sorted(set(frozen) | set(discovered_map)):
        was, now = frozen.get(rel), discovered_map.get(rel)
        if now is None:
            print(f"PIN REFUSED: {rel} is gone (pinned at freeze)")
            refusals += 1
        elif was is None:
            print(
                f"PIN REFUSED: {rel} is a new input the tests can read (not in the "
                "freeze set) — move it under a source root or re-run freeze"
            )
            refusals += 1
        elif was != now:
            print(f"PIN REFUSED: {rel} changed after freeze (sha256 differs)")
            refusals += 1

    patch = args.state / "source.patch"
    if not patch.is_file():
        raise InputError(f"frozen source patch '{patch}' does not exist — the gate did not run")
    if _sha256(patch) != str(pins_state["source_patch_sha"]):
        print("PIN REFUSED: the frozen source patch itself changed after freeze")
        refusals += 1

    print(f'SUMMARY gate=check pinned={len(frozen)} refused={refusals} command="{command}"')
    return EXIT_REFUSED if refusals else EXIT_OK


def _apply_patch_str(tree: Path, dest: Path, patch_text: str) -> tuple[bool, str]:
    dest.write_text(patch_text, encoding="utf-8")
    return _apply_patch_reverse(tree, dest)


def _apply_patch_forward(tree: Path, patch_path: Path) -> tuple[bool, str]:
    proc = subprocess.run(
        ["git", "apply", str(patch_path)],
        cwd=tree,
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0, proc.stderr.strip()


def _apply_patch_reverse(tree: Path, patch_path: Path) -> tuple[bool, str]:
    proc = subprocess.run(
        ["git", "apply", "--reverse", str(patch_path)],
        cwd=tree,
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0, proc.stderr.strip()


def cmd_green(args: argparse.Namespace) -> int:
    red = _load_red(args.state)
    profile = Profile.load(Path(str(red["profile"])))
    project_root = args.project_root.resolve()
    statuses: dict[str, dict[str, str]] = {
        str(k): {"status": str(v.get("status", "")), "reason": str(v.get("reason", ""))}
        for k, v in red["statuses"].items()
    }
    baseline: dict[str, str] = {str(k): str(v) for k, v in red["baseline"].items()}
    report_dir = args.state / "reports"
    report_dir.mkdir(parents=True, exist_ok=True)
    command = f"green --state {args.state} (profile {red['profile']})"

    refusals = 0
    for test_id in statuses:
        status, reason, evidence, _rc = _run_one_test(
            test_id, profile, project_root, args.state, report_dir, args.timeout
        )
        if status != "PASSED":
            refusals += 1
            print(
                f"GREEN REFUSED: '{test_id}' is {status}"
                + (f" ({reason})" if reason else "")
                + f" — every red test must pass — {evidence}"
            )
        else:
            print(f"GREEN {test_id} PASSED")
    for test_id, before in sorted(baseline.items()):
        status, reason, evidence, _rc = _run_one_test(
            test_id, profile, project_root, args.state, report_dir, args.timeout
        )
        if before == "PASSED" and status != "PASSED":
            refusals += 1
            print(
                f"GREEN REFUSED: baseline '{test_id}' was PASSED before the fix and is "
                f"{status} now — no green test may turn red — {evidence}"
            )
        elif status == "FAILED-OTHER":
            refusals += 1
            print(
                f"GREEN REFUSED: baseline '{test_id}' FAILED-OTHER ({reason}) — "
                f"the run produced no trustworthy verdict — {evidence}"
            )
        else:
            print(f"GREEN baseline {test_id} {status}")
    print(
        f"SUMMARY gate=green new={len(statuses)} baseline={len(baseline)} "
        f"refused={refusals} command='{command}'"
    )
    return EXIT_REFUSED if refusals else EXIT_OK


def cmd_revert(args: argparse.Namespace) -> int:
    red = _load_red(args.state)
    pins_state = _load_pins(args.state)
    profile = Profile.load(Path(str(red["profile"])))
    project_root = args.project_root.resolve()
    patch_path = args.state / "source.patch"
    if not patch_path.is_file():
        raise InputError(
            f"frozen source patch '{patch_path}' does not exist — the gate did not run"
        )
    command = f"revert --state {args.state} (profile {red['profile']})"

    # HEAD drift check: the tree's history must not have moved past the freeze
    # point, or the frozen base patch no longer describes this repository.
    head = _git(project_root, "rev-parse", "HEAD").strip()
    frozen_head = str(pins_state["source_head"])
    if head != frozen_head:
        print(
            f"REVERT REFUSED: HEAD moved since freeze (freeze={frozen_head[:12]}, "
            f"now={head[:12]}) — the frozen base no longer describes this tree; "
            "re-run red + freeze on the fixed tree"
        )
        print(f"SUMMARY gate=revert reverted=0 survived=0 refused=1 command='{command}'")
        return EXIT_REFUSED
    untracked = _untracked_outside(project_root, [args.state.resolve()])
    if untracked:
        print(
            "REVERT REFUSED: untracked files outside the state dir survive the "
            f"reverse-apply and can keep tests green: {untracked}"
        )
        print(f"SUMMARY gate=revert reverted=0 survived=0 refused=1 command='{command}'")
        return EXIT_REFUSED

    # The fix is the CURRENT source diff (freeze ran before the fix existed);
    # the frozen patch is the base state the fix was applied on top of.
    current = _current_source_diff(project_root, profile.source_roots)
    if not current.strip():
        print(
            "REVERT REFUSED: the current source diff is empty — there is no fix to "
            "remove; run revert after the fix is in the working tree"
        )
        print(f"SUMMARY gate=revert reverted=0 survived=0 refused=1 command='{command}'")
        return EXIT_REFUSED

    scratch = _scratch_dir(args.state)
    shutil.copytree(project_root, scratch / "tree", ignore=shutil.ignore_patterns("__pycache__"))
    tree = scratch / "tree"
    shutil.rmtree(tree / ".git", ignore_errors=True)
    _git(tree, "init", "-q")
    _git(tree, "add", "-A")
    _git(
        tree,
        "-c",
        "user.name=solver2-gates",
        "-c",
        "user.email=revert@invalid",
        "commit",
        "-qm",
        "fixed state",
    )
    # Remove the fix, then restore any pre-freeze base changes the fix sat on.
    ok, err = _apply_patch_str(tree, scratch / "fix.patch", current)
    if not ok:
        print(f"REVERT REFUSED: reverse-applying the fix failed in the scratch copy: {err}")
        print(f"SUMMARY gate=revert reverted=0 survived=0 refused=1 command='{command}'")
        return EXIT_REFUSED
    base = patch_path.read_text(encoding="utf-8")
    if base.strip():
        ok, err = _apply_patch_forward(tree, patch_path)
        if not ok:
            print(f"REVERT REFUSED: re-applying the frozen base patch failed: {err}")
            print(f"SUMMARY gate=revert reverted=0 survived=0 refused=1 command='{command}'")
            return EXIT_REFUSED

    report_dir = args.state / "reports"
    report_dir.mkdir(parents=True, exist_ok=True)
    test_ids = [str(t) for t in red["test_ids"]]
    survived: list[str] = []
    refailed = 0
    for test_id in test_ids:
        status, reason, evidence, _rc = _run_one_test(
            test_id, profile, tree, args.state, report_dir, args.timeout
        )
        if status == "PASSED":
            survived.append(test_id)
            print(
                f"SURVIVED {test_id} — still passes with the fix removed; the fix was "
                f"not what made it pass — {evidence}"
            )
        else:
            refailed += 1
            note = f" ({reason})" if reason else ""
            print(f"RE-FAILED {test_id}{note}")
    refused = len(survived)
    print(
        f"SUMMARY gate=revert reverted={refailed} survived={len(survived)} "
        f"refused={refused} scratch='{tree}' "
        f"command='{command}'"
    )
    return EXIT_REFUSED if refused else EXIT_OK


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = ap.add_subparsers(dest="gate", required=True)

    def common(sp: argparse.ArgumentParser, state: bool = True) -> None:
        sp.add_argument("--project-root", type=Path, default=Path.cwd())
        if state:
            sp.add_argument("--state", type=Path, required=True)

    p_red = sub.add_parser("red", help="new tests must fail at their own assertions")
    p_red.add_argument("--tests", type=Path, required=True)
    p_red.add_argument("--criteria", type=Path, required=True)
    p_red.add_argument("--profile", type=Path, required=True)
    p_red.add_argument("--timeout", type=float, default=120.0)
    p_red.set_defaults(fn=cmd_red)
    common(p_red)

    p_freeze = sub.add_parser("freeze", help="hash-pin every input the tests read")
    p_freeze.set_defaults(fn=cmd_freeze)
    common(p_freeze)

    p_check = sub.add_parser("check", help="refuse if any pinned input changed")
    p_check.set_defaults(fn=cmd_check)
    common(p_check)

    p_green = sub.add_parser("green", help="red tests green, green tests stay green")
    p_green.add_argument("--timeout", type=float, default=120.0)
    p_green.set_defaults(fn=cmd_green)
    common(p_green)

    p_revert = sub.add_parser("revert", help="fix removed must fail the new tests again")
    p_revert.add_argument("--timeout", type=float, default=120.0)
    p_revert.set_defaults(fn=cmd_revert)
    common(p_revert)

    args = ap.parse_args(argv)
    try:
        return int(args.fn(args))
    except InputError as exc:
        print(f"INPUT ERROR: {exc}", file=sys.stderr)
        return EXIT_INPUT


if __name__ == "__main__":
    sys.exit(main())
