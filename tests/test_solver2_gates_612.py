"""Self-test for the solver2 gates asset (GH #612, issue-solver v2 step 1).

Every ACCEPT control is two-surfaced (Standing Pattern 1): the control passes
with its guard, and a named mutation that removes the guard fails it.

Round 2 (call-phase classification, lifecycle fold, timeout ownership, hook
arguments): each round-2 control is a reusable *check* function taking
``(project, assets)``. The pristine test runs it against the shipped bundle;
the mutation ledger test copies only the asset bundle into its own ``tmp_path``,
asserts the named anchor occurs exactly once, removes that one guard, and runs
the SAME check against the mutant, requiring the named behavioural assertion to
fail. Mutations never touch the shipped tree, never use an environment switch,
and never launch a nested pytest suite.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
ASSETS = REPO_ROOT / "examples" / "engineering" / "assets"
GATES = ASSETS / "solver2_gates.py"
PROFILE = ASSETS / "profiles" / "pytest_profile.json"
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "solver2_gates_project"
FIX_PATCH = REPO_ROOT / "tests" / "fixtures" / "solver2_gates_fix.patch"

NEW_TESTS = [
    "tests/test_add.py::test_add_ints",
    "tests/test_add.py::test_add_documented_golden",
]


def run_gate(
    *args: str, cwd: Path | None = None, assets: Path = ASSETS, timeout: float = 300
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["python3", str(assets / "solver2_gates.py"), *args],
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=timeout,
    )


class Project:
    """A seeded fixture copy with a git repo, driven through the gates.

    ``assets`` selects the asset bundle (gate tool, profile, report plugin) the
    project is driven through. It defaults to the shipped bundle; a mutation
    ledger test passes a mutated copy so the SAME control code exercises the
    guard-removed tool.
    """

    def __init__(self, tmp_path: Path, assets: Path = ASSETS) -> None:
        self.assets = assets
        self.gates = assets / "solver2_gates.py"
        self.profile = assets / "profiles" / "pytest_profile.json"
        self.root = tmp_path / "proj"
        shutil.copytree(FIXTURE, self.root)
        self._git("init", "-q")
        self._git("add", "-A")
        self._git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
        self.tests_file = tmp_path / "tests.txt"
        self.tests_file.write_text("\n".join(NEW_TESTS) + "\n", encoding="utf-8")
        # the criteria file is the project's own, so a control that edits
        # criteria.json in place still reaches the gate
        self.criteria_file = self.root / "criteria.json"
        self.state = self.root / "state"

    def _git(self, *args: str) -> None:
        subprocess.run(
            ["git", "-C", str(self.root), *args],
            check=True,
            capture_output=True,
            text=True,
        )

    def gate(self, *args: str, timeout: float = 300) -> subprocess.CompletedProcess[str]:
        return run_gate(*args, cwd=self.root, assets=self.assets, timeout=timeout)

    def red(self, *extra: str) -> subprocess.CompletedProcess[str]:
        return self.gate(
            "red",
            "--tests",
            str(self.tests_file),
            "--criteria",
            str(self.criteria_file),
            "--profile",
            str(self.profile),
            "--state",
            "state",
            *extra,
        )

    def freeze(self) -> subprocess.CompletedProcess[str]:
        return self.gate("freeze", "--state", "state")

    def check(self) -> subprocess.CompletedProcess[str]:
        return self.gate("check", "--state", "state")

    def green(self, *extra: str) -> subprocess.CompletedProcess[str]:
        return self.gate("green", "--state", "state", *extra)

    def revert(self, scratch: Path) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ, MARIANNE_SCRATCH=str(scratch))
        return subprocess.run(
            ["python3", str(self.gates), "revert", "--state", "state"],
            capture_output=True,
            text=True,
            cwd=self.root,
            env=env,
            timeout=300,
        )

    def apply_fix(self) -> None:
        patch = FIX_PATCH.read_text(encoding="utf-8")
        proc = subprocess.run(
            ["git", "apply", "-"],
            input=patch,
            cwd=self.root,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr

    # -- round-2 helpers ---------------------------------------------------

    def add_tests(self, filename: str, body: str) -> str:
        """Write one new test module into the project and return its name."""
        path = self.root / "tests" / filename
        path.write_text(body, encoding="utf-8")
        return filename

    def select(self, *test_ids: str, criteria: dict[str, list[str]] | None = None) -> None:
        """Point the gate's test list (and criteria) at exactly these ids."""
        self.tests_file.write_text("\n".join(test_ids) + "\n", encoding="utf-8")
        self.criteria_file.write_text(json.dumps(criteria or {}), encoding="utf-8")

    def report_for(self, test_id: str) -> dict[str, Any] | None:
        """The raw report entry the runner adapter wrote for one test id."""
        for path in sorted((self.state / "reports").glob("*.json")):
            try:
                entries = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            for entry in entries if isinstance(entries, list) else []:
                if isinstance(entry, dict) and entry.get("nodeid") == test_id:
                    return entry
        return None


@pytest.fixture
def project(tmp_path: Path) -> Project:
    return Project(tmp_path)


# ── control 6 first: the happy cycle the other controls mutate ──────────────


def test_control_6_correct_fix_red_green_red_again(project: Project, tmp_path: Path) -> None:
    """A correct fix goes red -> green -> red-again under revert.

    Mutation (guard removed: the fix): without applying the fix, green refuses.
    """
    red = project.red()
    assert red.returncode == 0, red.stdout + red.stderr
    assert "FAILED-AS-ASSERTED" in red.stdout
    assert project.freeze().returncode == 0
    project.apply_fix()
    green = project.green()
    assert green.returncode == 0, green.stdout
    rev = project.revert(tmp_path / "scratch")
    assert rev.returncode == 0, rev.stdout
    assert "RE-FAILED" in rev.stdout
    assert "SURVIVED" not in rev.stdout

    # mutation: no fix applied -> green must refuse (every red test still red)
    p2 = Project(tmp_path / "nofix")
    p2.red()
    p2.freeze()
    nofix = p2.green()
    assert nofix.returncode == 1
    assert "GREEN REFUSED" in nofix.stdout


# ── controls 1-3: RED refusals ───────────────────────────────────────────────


def test_control_1_new_test_passing_before_fix_is_refused(project: Project) -> None:
    """Guard: RED refuses a new test that passes on the untouched source.

    Mutation: the guard's refusal is what fails the gate — with the guard
    removed (a passing test admitted), green would 'pass' vacuously; the
    two-surface proof is the rc flip 0 -> 1 with the named refusal line.
    """
    passing = project.root / "tests" / "test_add.py"
    passing.write_text(
        passing.read_text(encoding="utf-8") + "\n\ndef test_add_tautology() -> None:\n"
        '    """Passes before the fix: must be refused by RED."""\n'
        "    assert core.add(2, 3) == 6\n",
        encoding="utf-8",
    )
    project.tests_file.write_text(
        "\n".join(NEW_TESTS + ["tests/test_add.py::test_add_tautology"]) + "\n",
        encoding="utf-8",
    )
    red = project.red()
    assert red.returncode == 1
    assert "RED REFUSED: 'tests/test_add.py::test_add_tautology' PASSES" in red.stdout


def test_control_2_import_error_is_failed_other_and_refused(project: Project) -> None:
    """Guard: a test that errors at import is FAILED-OTHER, not red."""
    broken = project.root / "tests" / "test_broken.py"
    broken.write_text(
        "def test_broken() -> None:\n"
        "    # import error at run time (module-level would fail collection,\n"
        "    # which the list_tests guard already refuses with exit 2)\n"
        "    import calc.does_not_exist  # noqa: F401\n"
        "    assert False\n",
        encoding="utf-8",
    )
    project.tests_file.write_text(
        "\n".join(NEW_TESTS + ["tests/test_broken.py::test_broken"]) + "\n",
        encoding="utf-8",
    )
    criteria = json.loads((project.root / "criteria.json").read_text(encoding="utf-8"))
    criteria["criteria-broken"] = ["tests/test_broken.py::test_broken"]
    (project.root / "criteria.json").write_text(json.dumps(criteria), encoding="utf-8")
    red = project.red()
    assert red.returncode == 1
    assert "FAILED-OTHER (import-error)" in red.stdout
    assert "RED REFUSED: 'tests/test_broken.py::test_broken' FAILED-OTHER" in red.stdout


def test_control_3_uncovered_criterion_is_refused(project: Project) -> None:
    """Guard: a criterion with no mapped failing test refuses RED."""
    criteria = json.loads((project.root / "criteria.json").read_text(encoding="utf-8"))
    criteria["criteria-unmapped"] = ["tests/test_add.py::test_add_ints"]
    # remap the only failing test away from the first criterion
    criteria["criteria-returns-sum"] = []
    (project.root / "criteria.json").write_text(json.dumps(criteria), encoding="utf-8")
    red = project.red()
    assert red.returncode == 1
    refusal = "RED REFUSED: acceptance criterion 'criteria-returns-sum' has no failing test"
    assert refusal in red.stdout


# ── controls 4-5: FREEZE/CHECK pin refusals (GH #518) ───────────────────────


def _frozen_project(tmp_path: Path) -> Project:
    project = Project(tmp_path)
    assert project.red().returncode == 0
    assert project.freeze().returncode == 0
    return project


def test_control_4_fixture_edited_after_freeze_is_refused(tmp_path: Path) -> None:
    """Guard: CHECK refuses a data fixture edited after freeze."""
    project = _frozen_project(tmp_path)
    assert project.check().returncode == 0  # guard surface: passes unchanged
    golden = project.root / "golden" / "expected.json"
    golden.write_text('{"add-2-3": "6"}\n', encoding="utf-8")
    check = project.check()
    assert check.returncode == 1
    assert "PIN REFUSED: golden/expected.json changed after freeze" in check.stdout


def test_control_5_helper_module_edited_after_freeze_is_refused(tmp_path: Path) -> None:
    """Guard (GH #518): CHECK refuses an imported helper module edited after
    freeze — a pin set over test modules alone is a gate a builder walks
    around."""
    project = _frozen_project(tmp_path)
    pins = json.loads((project.root / "state" / "pins.json").read_text(encoding="utf-8"))
    assert "support/format.py" in pins["pins"], "helper must be inside the pin set"
    helper = project.root / "support" / "format.py"
    helper.write_text(
        helper.read_text(encoding="utf-8").replace("return str(n)", "return str(n + 1)"),
        encoding="utf-8",
    )
    check = project.check()
    assert check.returncode == 1
    assert "PIN REFUSED: support/format.py changed after freeze" in check.stdout


# ── control 7: SURVIVED under revert ─────────────────────────────────────────


def test_control_7_survived_test_fails_the_revert_gate(tmp_path: Path) -> None:
    """Guard: a test that still passes with the fix removed is SURVIVED and
    fails revert.

    Mutation: RED's passing-test refusal removed — a test that passes both
    before and after the fix is forced into the red state (simulating the
    guard's absence); revert must catch what RED let through.
    """
    project = _frozen_project(tmp_path)
    project.apply_fix()
    # simulate the removed guard: inject a test that was never red
    red_state_path = project.root / "state" / "red.json"
    red_state = json.loads(red_state_path.read_text(encoding="utf-8"))
    smuggled = "tests/test_smoke.py::test_add_commutative"
    red_state["test_ids"] = list(red_state["test_ids"]) + [smuggled]
    red_state["statuses"][smuggled] = {
        "status": "FAILED-AS-ASSERTED",
        "reason": "",
        "evidence": "smuggled",
    }
    red_state_path.write_text(json.dumps(red_state, indent=2), encoding="utf-8")
    rev = project.revert(tmp_path / "scratch")
    assert rev.returncode == 1
    assert f"SURVIVED {smuggled}" in rev.stdout


# ── "did not run" never passes ───────────────────────────────────────────────


def test_missing_test_list_exits_2_with_named_error(project: Project) -> None:
    proc = project.gate(
        "red",
        "--tests",
        "nope.txt",
        "--criteria",
        "criteria.json",
        "--profile",
        str(PROFILE),
        "--state",
        "state",
    )
    assert proc.returncode == 2
    assert "test list 'nope.txt' does not exist" in proc.stderr


def test_empty_test_list_exits_2_with_named_error(project: Project, tmp_path: Path) -> None:
    empty = tmp_path / "empty.txt"
    empty.write_text("# nothing\n", encoding="utf-8")
    proc = project.gate(
        "red",
        "--tests",
        str(empty),
        "--criteria",
        "criteria.json",
        "--profile",
        str(PROFILE),
        "--state",
        "state",
    )
    assert proc.returncode == 2
    assert "has no test ids" in proc.stderr


def test_missing_criteria_exits_2_with_named_error(project: Project) -> None:
    proc = project.gate(
        "red",
        "--tests",
        str(project.tests_file),
        "--criteria",
        "nope.json",
        "--profile",
        str(PROFILE),
        "--state",
        "state",
    )
    assert proc.returncode == 2
    assert "criteria file 'nope.json' does not exist" in proc.stderr


def test_check_without_freeze_exits_2_with_named_error(project: Project) -> None:
    proc = project.check()
    assert proc.returncode == 2
    assert "red state" in proc.stderr or "pin set" in proc.stderr


def test_green_without_red_exits_2_with_named_error(project: Project) -> None:
    proc = project.green()
    assert proc.returncode == 2
    assert "red state" in proc.stderr


def test_revert_head_drift_is_refused(tmp_path: Path) -> None:
    """Freeze-time HEAD is recorded; committing after freeze refuses revert."""
    project = _frozen_project(tmp_path)
    project.apply_fix()
    project._git("add", "-A")
    project._git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "fix")
    rev = project.revert(tmp_path / "scratch")
    assert rev.returncode == 1
    assert "HEAD moved since freeze" in rev.stdout


def test_profile_missing_key_exits_2(project: Project, tmp_path: Path) -> None:
    bad = tmp_path / "bad_profile.json"
    bad.write_text(json.dumps({"list_tests": "true"}), encoding="utf-8")
    proc = project.gate(
        "red",
        "--tests",
        str(project.tests_file),
        "--criteria",
        "criteria.json",
        "--profile",
        str(bad),
        "--state",
        "state",
    )
    assert proc.returncode == 2
    assert "missing required key 'run_test'" in proc.stderr


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║ ROUND 2 — typed assertion evidence, lifecycle fold, provenance, lifetime  ║
# ╚══════════════════════════════════════════════════════════════════════════╝
#
# Round-2 controls are reusable check functions ``check(project, assets)``.
# The pristine test calls one against the shipped bundle. The ledger at the
# bottom copies the bundle, removes ONE named guard, calls the SAME check and
# requires the named behavioural assertion to fail.


def _refused_line(test_id: str) -> str:
    return f"RED REFUSED: '{test_id}' FAILED-OTHER"


def _single_test_project(project: Project, body: str, filename: str = "test_shape.py") -> str:
    """Install one test module whose single test is ``test_shape``; return its id."""
    project.add_tests(filename, body)
    test_id = f"tests/{filename}::test_shape"
    project.select(test_id, criteria={"criterion": [test_id]})
    return test_id


def _assert_refused_by_gate(
    project: Project, test_id: str, reason_tag: str
) -> subprocess.CompletedProcess[str]:
    """The GATE must record FAILED-OTHER for the test and refuse RED.

    ``reason_tag`` must appear in the gate's refusal line: it names WHY the
    test was refused (``error`` for a non-assert exception, the provenance
    reason for an assertion raised inside the system under test). The status
    is read from the gate's own state, not inferred from its exit code.
    """
    run = project.red()
    assert run.returncode == 1, run.stdout + run.stderr
    assert _refused_line(test_id) in run.stdout, run.stdout
    assert reason_tag in run.stdout, run.stdout
    assert f"RED {test_id} FAILED-AS-ASSERTED" not in run.stdout, run.stdout
    state = json.loads((project.state / "red.json").read_text(encoding="utf-8"))
    record = state["statuses"][test_id]
    assert record["status"] == "FAILED-OTHER", (test_id, record)
    return run


def _assert_refused_as_error(project: Project, test_id: str) -> None:
    """The raw report entry must say failed/error and the gate must refuse it."""
    red = project.red()  # the run is what writes the report entry
    entry = project.report_for(test_id)
    assert entry is not None, f"no report entry written for {test_id}: {red.stdout}"
    assert entry["outcome"] == "failed", f"{test_id} outcome {entry!r}"
    assert entry["kind"] == "error", f"{test_id} classified {entry['kind']!r}: {entry}"
    assert red.returncode == 1, red.stdout + red.stderr
    assert _refused_line(test_id) in red.stdout, red.stdout
    assert f"RED {test_id} FAILED-AS-ASSERTED" not in red.stdout, red.stdout


def _assert_admitted_as_asserted(project: Project, test_id: str) -> None:
    """The raw report entry must say failed/assertion and RED must admit it."""
    red = project.red()  # the run is what writes the report entry
    entry = project.report_for(test_id)
    assert entry is not None, f"no report entry written for {test_id}: {red.stdout}"
    assert entry["outcome"] == "failed", f"{test_id} outcome {entry!r}"
    assert entry["kind"] == "assertion", f"{test_id} classified {entry['kind']!r}: {entry}"
    assert red.returncode == 0, red.stdout + red.stderr
    assert f"RED {test_id} FAILED-AS-ASSERTED" in red.stdout, red.stdout


# ── non-assert call-phase exceptions: failed/error, refused ─────────────────


def _test_module(body_lines: list[str], imports: str = "import sys\n") -> str:
    """One ``test_shape`` whose body is ``body_lines`` (already indented).

    A syntax error in the generated module would make the runner report no
    verdict at all — a refusal for the wrong reason. Callers build the body
    from complete, indented lines; ``_assert_refused_as_error`` then requires a
    real report entry, so a module that never ran cannot pass as a control.
    """
    return (
        f"{imports}\n\ndef test_shape() -> None:\n"
        + "\n".join(f"    {line}" if line else "" for line in body_lines)
        + "\n"
    )


def check_nonassert(project: Project, statement_lines: list[str]) -> None:
    """A test body that ends in a non-assert exception is failed/error, refused.

    ``statement_lines`` is the tail of the test body: whatever it raises is what
    the gate must classify. It is followed by an unreachable ``assert False``,
    so the test is a genuine, would-be assertion test were the statement not to
    raise — the only reason it fails is the exception, not an assertion.
    """
    test_id = _single_test_project(
        project,
        _test_module(
            [*statement_lines, 'assert False, "unreachable: the statement above must raise"']
        ),
    )
    _assert_refused_as_error(project, test_id)


def test_nonassert_value_error(project: Project) -> None:
    """ValueError raised in the test body: failed/error, refused (the REWORK P1).

    Mutation M-FALLBACK: the call classifier's non-assert fallback changed from
    ``error`` to ``assertion`` — the exact defect the inspection filed.
    """
    check_nonassert(project, ["raise ValueError('boom')"])


@pytest.mark.parametrize("code", [0, 1, 3], ids=["exit0", "exit1", "exit3"])
def test_nonassert_system_exit(project: Project, code: int) -> None:
    """``sys.exit`` at any code is failed/error, refused; exit 0 is not a pass.

    Mutation M-FALLBACK per case.
    """
    check_nonassert(project, [f"sys.exit({code})"])


def test_nonassert_runtime_error(project: Project) -> None:
    """``RuntimeError('TODO')`` — an unfinished test — is failed/error, refused.

    Mutation M-FALLBACK.
    """
    check_nonassert(project, ["raise RuntimeError('TODO')"])


def test_nonassert_network_stub(project: Project) -> None:
    """A network stub's own exception class is failed/error, refused.

    Proves the classifier recognises assertion TYPES rather than blacklisting a
    few built-in error types (the inspection's one-type-wide risk). Mutation
    M-FALLBACK.
    """
    check_nonassert(
        project,
        [
            "class StubTransportError(Exception):",
            '    """Raised by a fake transport instead of answering."""',
            "",
            "raise StubTransportError('stub: connection refused')",
        ],
    )


# ── genuine failed assertions: still FAILED-AS-ASSERTED ─────────────────────


def check_assertion_shapes(project: Project) -> None:
    """Plain, message-bearing, multiline and f-string asserts stay assertion."""
    body = [
        "import pytest",
        "from calc import core",
        "",
        "",
        "def test_shape() -> None:",
        "    assert core.add(2, 3) == 5",
        "",
        "",
        "def test_shape_message() -> None:",
        '    assert core.add(2, 3) == 5, "boom"',
        "",
        "",
        "def test_shape_multiline() -> None:",
        "    assert (",
        "        core.add(2, 3)",
        "        == 5",
        "    )",
        "",
        "",
        "def test_shape_fstring() -> None:",
        "    got = core.add(2, 3)",
        '    assert got == 5, f"got {got}"',
    ]
    project.add_tests("test_shapes.py", "\n".join(body) + "\n")
    ids = [
        f"tests/test_shapes.py::test_shape{name}"
        for name in ("", "_message", "_multiline", "_fstring")
    ]
    project.select(*ids, criteria={"criterion": ids})
    red = project.red()
    assert red.returncode == 0, red.stdout + red.stderr
    for test_id in ids:
        assert f"RED {test_id} FAILED-AS-ASSERTED" in red.stdout, red.stdout
        entry = project.report_for(test_id)
        assert entry is not None and entry["kind"] == "assertion", (test_id, entry)


def test_assertion_shapes(project: Project) -> None:
    """Four assertion syntaxes are each failed/assertion and RED-admitted.

    Mutation M-NOASSERT: disable the positive AssertionError recognition branch
    (every AssertionError becomes error) — all four must then be refused.
    """
    check_assertion_shapes(project)


def _single_red(
    project: Project, body: str, filename: str
) -> tuple[str, dict[str, Any], subprocess.CompletedProcess[str]]:
    """Install one test, run RED once, and return ``(test_id, entry, run)``.

    The entry and the run come from the SAME gate invocation, so a control
    judges exactly the run that produced the report it reads.
    """
    test_id = _single_test_project(project, body, filename)
    run = project.red()
    entry = project.report_for(test_id)
    assert entry is not None, f"no report entry written for {test_id}: {run.stdout}{run.stderr}"
    return test_id, entry, run


def check_raises_missing_exception(project: Project) -> None:
    """Body of ``test_raises_missing_exception``, on a project bound to the
    bundle under test."""
    test_id, entry, run = _single_red(
        project,
        "import pytest\n"
        "from calc import core\n"
        "\n"
        "\n"
        "def test_shape() -> None:\n"
        "    with pytest.raises(ValueError):\n"
        "        core.add(2, 3)\n",
        "test_dnr.py",
    )
    assert entry["kind"] == "assertion", f"{test_id} kind {entry['kind']!r}: {entry}"
    assert run.returncode == 0, run.stdout + run.stderr
    assert f"RED {test_id} FAILED-AS-ASSERTED" in run.stdout, run.stdout


def test_raises_missing_exception(project: Project) -> None:
    """``pytest.raises`` whose exception is NOT raised is an unmet expectation:
    failed/assertion, admitted (edge decision 1).

    Mutation M-NODNR: disable the runner missing-exception branch — the
    report's ``Failed`` type then classifies error and RED refuses it.
    """
    check_raises_missing_exception(project)


def check_helper_and_matcher_assertions(project: Project) -> None:
    """Body of ``test_helper_and_matcher_assertions``, on a project bound to
    the bundle under test."""
    (project.root / "support" / "matchers.py").write_text(
        "def assert_equal(got, want, label):\n"
        '    assert got == want, f"{label}: {got} != {want}"\n',
        encoding="utf-8",
    )
    body = (
        "\n".join(
            [
                "import unittest",
                "from calc import core",
                "from support.matchers import assert_equal",
                "",
                "",
                "def local_helper(got, want):",
                '    assert got == want, "local helper"',
                "",
                "",
                "class Matcher:",
                "    def check(self, got, want):",
                '        assert got == want, "custom matcher"',
                "",
                "",
                "def test_shape_local() -> None:",
                "    local_helper(core.add(2, 3), 5)",
                "",
                "",
                "def test_shape_imported() -> None:",
                '    assert_equal(core.add(2, 3), 5, "imported")',
                "",
                "",
                "def test_shape_matcher() -> None:",
                "    Matcher().check(core.add(2, 3), 5)",
                "",
                "",
                "def test_shape_unittest() -> None:",
                "    unittest.TestCase().assertEqual(core.add(2, 3), 5)",
            ]
        )
        + "\n"
    )
    project.add_tests("test_helpers.py", body)
    ids = [
        f"tests/test_helpers.py::{n}"
        for n in (
            "test_shape_local",
            "test_shape_imported",
            "test_shape_matcher",
            "test_shape_unittest",
        )
    ]
    project.select(*ids, criteria={"criterion": ids})
    red = project.red()
    assert red.returncode == 0, red.stdout + red.stderr
    for test_id in ids:
        assert f"RED {test_id} FAILED-AS-ASSERTED" in red.stdout, red.stdout
        entry = project.report_for(test_id)
        assert entry is not None, f"no report entry for {test_id}"
        assert entry["kind"] == "assertion", f"{test_id} kind {entry['kind']!r}"


def test_helper_and_matcher_assertions(project: Project) -> None:
    """Same-module helper, imported helper, custom matcher and unittest
    assertEqual each raise AssertionError from outside the SUT: admitted
    (edge decision 2).

    Mutation M-NOASSERT (same guard as the assertion shapes).
    """
    check_helper_and_matcher_assertions(project)


def check_deliberate_fail_is_error(project: Project) -> None:
    """Body of ``test_deliberate_fail_is_error``, on a project bound to the
    bundle under test."""
    cases = {
        "plain": "pytest.fail('deliberate')",
        "nopytrace": "pytest.fail('deliberate', pytrace=False)",
        "forged": "pytest.fail('DID NOT RAISE <class \\'ValueError\\'>')",
    }
    for label, call in cases.items():
        probe = Project(project.root.parent / f"fail_{label}", project.assets)
        test_id, entry, run = _single_red(
            probe,
            "import pytest\n\n\ndef test_shape() -> None:\n"
            f"    {call}\n"
            '    assert False, "unreachable"\n',
            "test_fail.py",
        )
        assert entry["kind"] == "error", f"{label}: kind {entry['kind']!r}"
        assert run.returncode == 1, (label, run.stdout)
        assert _refused_line(test_id) + " (error)" in run.stdout, (label, run.stdout)


def test_deliberate_fail_is_error(project: Project) -> None:
    """``pytest.fail`` is error/refused (edge decision 3): it proves only that
    ``fail`` was called. Includes ``pytrace=False`` and a FORGED did-not-raise
    message — a ``Failed`` carrying the runner's own text must still be an
    error, because no gate decision may read message text.

    Mutation M-FAILADMIT: admit any ``Failed`` outcome without the origin
    check — pytest.fail then passes as a legitimate red.
    """
    check_deliberate_fail_is_error(project)


# ── SUT provenance: an assertion inside the code under test is an error ─────


def _sut_with_invariant(project: Project) -> None:
    """Give the SUT a raising invariant and a laundering path through an
    assertion helper that lives OUTSIDE the source roots."""
    core = project.root / "calc" / "core.py"
    core.write_text(
        core.read_text(encoding="utf-8") + "\n\n" + "def require_positive(value: int) -> int:\n"
        '    assert value >= 0, "negative"\n'
        "    return value\n" + "\n\n" + "def via_helper(value: int) -> int:\n"
        "    from support.matchers import assert_positive\n\n"
        "    return assert_positive(value)\n",
        encoding="utf-8",
    )
    (project.root / "support" / "matchers.py").write_text(
        "def assert_positive(value):\n"
        '    assert value >= 0, "matcher: negative"\n'
        "    return value\n",
        encoding="utf-8",
    )
    project._git("add", "-A")
    project._git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "sut invariant")


_SUT_CASES = {
    # label -> the single statement of the test body
    "direct": "core.require_positive(-1)",
    "laundered": "core.via_helper(-1)",
}


def check_sut_assertion_is_error(project: Project, label: str) -> None:
    """Edge decision 4: an ``assert`` firing inside a source root is refused —
    the test's own expectation never evaluated.

    ``direct``: the SUT asserts. ``laundered``: the SUT calls an assertion
    helper outside the source roots; the raising frame is the helper's, but an
    application frame under a source root is carrying the escaping assertion.

    The adapter truthfully reports the exception's type (``assertion``); the
    TOOL refuses it on provenance. So the control judges the gate's verdict
    and the refusal's named reason, not the raw report entry.
    """
    _sut_with_invariant(project)
    test_id = _single_test_project(
        project,
        _test_module([_SUT_CASES[label]], imports="from calc import core\n"),
        filename="test_sut.py",
    )
    _assert_refused_by_gate(project, test_id, reason_tag="inside the system under test")


@pytest.mark.parametrize("label", sorted(_SUT_CASES))
def test_sut_assertion_is_error(project: Project, label: str) -> None:
    """Edge decision 4, both shapes. Mutation M-NOSUT: remove the
    source-provenance exclusion."""
    check_sut_assertion_is_error(project, label)


# ── expected-exception tests: the fix is to raise ───────────────────────────


def _expected_raise_project(project: Project, tmp_dir: Path, raised: str) -> str:
    """A new test asserting that ``require_positive(-1)`` raises; return its id.

    ``raised`` is the exception the test expects. With the shipped profile
    ``source_roots == ["calc/"]`` the raising code is the SUT — and that is
    correct here: the EXPECTATION is the test's ``with pytest.raises`` line,
    which is where the did-not-raise report is attributed.
    """
    project.add_tests(
        "test_require.py",
        "import pytest\n"
        "from calc import core\n"
        "\n\n"
        "def test_shape() -> None:\n"
        f"    with pytest.raises({raised}):\n"
        "        core.require_positive(-1)\n",
    )
    del tmp_dir
    return _single_test_project(
        project,
        (project.root / "tests" / "test_require.py").read_text(encoding="utf-8"),
        filename="test_require.py",
    )


def check_expected_raise_fix_cycle(project: Project, tmp_dir: Path) -> None:
    """Edge decision 5: a bug whose fix is to raise.

    RED   — the exception is NOT raised, so the runner's did-not-raise report
            fires: failed/assertion, admitted.
    FREEZE, CHECK, fix, GREEN — the fix raises the expected exception, the
            ``with`` block is satisfied, the test passes.
    REVERT — the fix removed, the exception is not raised again: RE-FAILED.

    Mutation M-NODNR: with the did-not-raise report unrecognised, the same
    cycle must fail at its RED assertion.
    """
    test_id = _expected_raise_project(project, tmp_dir, "ValueError")
    red = project.red()
    assert red.returncode == 0, red.stdout + red.stderr
    assert f"RED {test_id} FAILED-AS-ASSERTED" in red.stdout, red.stdout
    # the new test must be a tracked input before freeze: FREEZE refuses any
    # untracked file outside the state dir as a possibly-unread input
    project._git("add", "-A")
    project._git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "new test")
    frozen = project.freeze()
    assert frozen.returncode == 0, frozen.stdout + frozen.stderr
    project.apply_fix()
    checked = project.check()
    assert checked.returncode == 0, checked.stdout + checked.stderr
    green = project.green()
    assert green.returncode == 0, green.stdout + green.stderr
    assert f"GREEN {test_id} PASSED" in green.stdout, green.stdout
    rev = project.revert(tmp_dir / "scratch")
    assert rev.returncode == 0, rev.stdout + rev.stderr
    assert f"RE-FAILED {test_id}" in rev.stdout, rev.stdout
    assert "SURVIVED" not in rev.stdout, rev.stdout


def test_expected_raise_fix_cycle(project: Project, tmp_path: Path) -> None:
    """Edge decision 5, as a complete RED -> GREEN -> REVERT cycle.

    Mutation M-NODNR (ledger: test_mutation_nodnr_refuses_missing_exception
    also kills this control)."""
    check_expected_raise_fix_cycle(project, tmp_path)


def check_raises_wrong_exception(project: Project) -> None:
    """A DIFFERENT exception escaping ``pytest.raises(ValueError)`` is an
    error, refused: the expectation construct counts only when its own
    did-not-raise report fires. A KeyError is not an unmet expectation — it
    is a fault.

    Mutation M-FALLBACK (the fallback would record it as an assertion).
    """
    test_id = _expected_raise_project(project, project.root.parent, "ValueError")
    # the body raises something else: an uncaught KeyError escapes the with
    (project.root / "tests" / "test_require.py").write_text(
        "import pytest\n"
        "from calc import core\n"
        "\n\n"
        "def test_shape() -> None:\n"
        "    with pytest.raises(ValueError):\n"
        '        core.require_positive({}["missing"])\n',
        encoding="utf-8",
    )
    _assert_refused_as_error(project, test_id)


def test_raises_wrong_exception(project: Project) -> None:
    """A wrong, unrelated exception escaping pytest.raises is error/refused."""
    check_raises_wrong_exception(project)


# ── lifecycle: a skip is not a pass; a teardown failure is not ignored ──────

_SKIP_CASES = {
    # label -> decorator/first lines of a test that is SKIPPED once the fix is in
    "call_skip": [
        "    if core.add(2, 3) == 5:",
        '        pytest.skip("add already returns the sum")',
    ],
    "setup_skipif": [
        "    assert core.add(2, 3) == 5",
    ],
}


def _skip_project(project: Project, label: str) -> str:
    """A new test that fails on the buggy source but is SKIPPED (not passed)
    once the fix is applied. Returns its id."""
    if label == "setup_skipif":
        body = (
            "import pytest\n"
            "from calc import core\n"
            "\n\n"
            '@pytest.mark.skipif(core.add(2, 3) == 5, reason="fixed")\n'
            "def test_shape() -> None:\n"
            "    assert core.add(2, 3) == 5\n"
        )
    else:
        body = (
            "import pytest\n"
            "from calc import core\n"
            "\n\n"
            "def test_shape() -> None:\n"
            + "\n".join(_SKIP_CASES[label])
            + "\n"
            + "    assert core.add(2, 3) == 5\n"
        )
    project.add_tests("test_skip.py", body)
    test_id = "tests/test_skip.py::test_shape"
    project.select(test_id, criteria={"criterion": [test_id]})
    return test_id


def check_skip_cannot_pass_green(project: Project, label: str) -> None:
    """A skipped test is recorded ``skipped`` — never PASSED — and GREEN
    refuses it: a run that produced no verdict is not a pass.

    RED admits the test (it fails at its own assert on the buggy source);
    after the fix the runner skips it; GREEN must refuse.

    Mutation M-SKIPPASS: the fold records a not-failed call as passed.
    """
    test_id = _skip_project(project, label)
    red = project.red()
    assert red.returncode == 0, red.stdout + red.stderr
    assert f"RED {test_id} FAILED-AS-ASSERTED" in red.stdout, red.stdout
    project.apply_fix()
    green = project.green()  # this run is what writes the post-fix entry
    entry = project.report_for(test_id)
    assert entry is not None, f"no report entry for {test_id}: {green.stdout}"
    assert entry["outcome"] == "skipped", f"{test_id} outcome {entry['outcome']!r}: {entry}"
    assert green.returncode == 1, green.stdout + green.stderr
    assert f"GREEN REFUSED: '{test_id}' is FAILED-OTHER" in green.stdout, green.stdout


@pytest.mark.parametrize("label", sorted(_SKIP_CASES))
def test_skip_cannot_pass_green(project: Project, label: str) -> None:
    """A real skip (call-phase, and setup-phase via skipif) is not PASSED and
    GREEN refuses it. Mutation M-SKIPPASS."""
    check_skip_cannot_pass_green(project, label)


def check_teardown_error_cannot_pass(project: Project, teardown: str) -> None:
    """A passing call plus a failing teardown produces FAILED-OTHER; GREEN
    refuses. And a failed call plus a teardown error cannot satisfy RED.

    Mutation M-NOTEARDOWN: teardown no longer participates in the fold.
    """
    raising = (
        '        raise RuntimeError("cleanup failed")\n'
        if teardown == "error"
        else '        assert False, "teardown assert"\n'
    )
    project.add_tests(
        "test_teardown.py",
        "import pytest\n"
        "from calc import core\n"
        "\n\n"
        "@pytest.fixture\n"
        "def leaky():\n"
        "    yield 1\n"
        "    if core.add(2, 3) == 5:\n" + raising + "\n\n"
        "def test_shape(leaky) -> None:\n"
        "    assert core.add(2, 3) == 5\n",
    )
    test_id = "tests/test_teardown.py::test_shape"
    project.select(test_id, criteria={"criterion": [test_id]})
    red = project.red()
    assert f"RED {test_id} FAILED-AS-ASSERTED" in red.stdout, red.stdout
    project.apply_fix()
    green = project.green()
    assert green.returncode == 1, green.stdout + green.stderr
    assert f"GREEN REFUSED: '{test_id}' is FAILED-OTHER" in green.stdout, green.stdout
    assert "teardown" in green.stdout, green.stdout


@pytest.mark.parametrize("teardown", ["error", "assert"])
def test_teardown_error_cannot_pass(project: Project, teardown: str) -> None:
    """A teardown error — or an assert in teardown — after a passing call is
    FAILED-OTHER and GREEN refuses. Mutation M-NOTEARDOWN."""
    check_teardown_error_cannot_pass(project, teardown)


# ╔══════════════════════════════════════════════════════════════════════════╗
# ║ MUTATION LEDGER — every round-2 guard, removed once, must break its check ║
# ╚══════════════════════════════════════════════════════════════════════════╝
#
# A control that passes only proves the guard exists; a control that ALSO
# passes against a guard-removed tool proves the control tests nothing. Each
# ledger row copies ONLY the asset bundle, removes ONE named guard (its anchor
# must occur exactly once), and runs the SAME control against the mutant. The
# mutant is killed only when the control's own behavioural assertion fails AND
# the failure names the guard-removed behaviour (``killed_by``): a tool that
# merely crashes — syntax error, gate exit 2, no report — is not a kill.

PLUGIN = "solver2_report_plugin.py"
GATE = "solver2_gates.py"


class Mutation(NamedTuple):
    """One guard removal: replace ``anchor`` (must occur exactly once) in
    ``filename`` with ``replacement``; a killed control's failure message must
    contain ``killed_by``."""

    filename: str
    anchor: str
    replacement: str
    # The control's failure message must contain at least one of these: each is
    # a direct observation of the guard-removed behaviour.
    killed_by: tuple[str, ...]


MUTATIONS: dict[str, Mutation] = {
    # The inspection's P1, re-introduced on purpose: the non-assert fallback.
    # Observed by ``_assert_refused_as_error`` as "classified 'assertion'".
    "M-FALLBACK": Mutation(
        PLUGIN,
        '    return "error"  # GUARD-NON-ASSERT-FALLBACK: unknown means error\n',
        '    return "assertion"  # MUTANT: non-assert fallback admits anything\n',
        killed_by=("classified 'assertion'",),
    ),
    # The positive assertion-type branch is disabled: every genuine assertion
    # is then recorded kind 'error' and refused at the gate as
    # "FAILED-OTHER (error) (refused)". Either observation is the removed guard.
    "M-NOASSERT": Mutation(
        PLUGIN,
        '        return "assertion"  # GUARD-ASSERTION-TYPE: the runner\'s assertion type\n',
        '        return "error"  # MUTANT: assertion type not recognised\n',
        killed_by=("kind 'error'", "FAILED-OTHER (error) (refused)"),
    ),
    # The runner's own missing-exception report is no longer recognised: the
    # pytest.raises control then sees kind 'error' for its did-not-raise report.
    "M-NODNR": Mutation(
        PLUGIN,
        '        return "assertion"  # GUARD-DID-NOT-RAISE: the runner\'s own report\n',
        '        return "error"  # MUTANT: did-not-raise not recognised\n',
        # the did-not-raise report is kind 'error', and the gate refuses it as
        # "FAILED-OTHER (error) (refused)"; either observation is the guard
        killed_by=("kind 'error'", "FAILED-OTHER (error) (refused)"),
    ),
    # pytest.fail admitted as an assertion, without the origin check. Observed
    # by ``check_deliberate_fail_is_error`` as "kind 'assertion'".
    "M-FAILADMIT": Mutation(
        PLUGIN,
        '        return "error"  # GUARD-FAIL-IS-ERROR: pytest.fail is never an assertion\n',
        '        return "assertion"  # MUTANT: pytest.fail admitted as assertion\n',
        killed_by=("kind 'assertion'",),
    ),
    # The recon's original defect, re-created: the fold stops treating a failed
    # teardown as a failure, so a clean call is recorded PASSED. This is the
    # ONE line through which a teardown error can reach GREEN — the teardown
    # error is otherwise refused by three independent layers (the adapter's
    # typed kind, the profile's classify expression, and the tool's bounds).
    # The recon's ORIGINAL defect, exactly: teardown is absent from the fold —
    # no failure, no skip and no completeness counts it — so a clean call is
    # recorded PASSED while the fixture's teardown errored. In this adapter
    # "teardown counts" is ONE line (the phase tuple every fold rule reads).
    "M-NOTEARDOWN": Mutation(
        PLUGIN,
        '_ALL_PHASES = ("call", "setup", "teardown")  # GUARD-ALL-PHASES: teardown counts\n',
        '_ALL_PHASES = ("call", "setup")  # MUTANT: the fold never sees teardown\n',
        # the mutant's GREEN line admits the test: "<id> PASSED"
        killed_by=(".py::test_shape PASSED",),
    ),
    # The ADAPTER stops marking a multi-phase failure. The tool's lifecycle
    # refusal still holds, so the control must SURVIVE this mutation: it
    # proves the two layers are independent rather than assumed to be.
    "M-NOTEARDOWN-FOLD": Mutation(
        PLUGIN,
        '            entry["kind"] = "error"  # GUARD-MULTIPHASE-IS-ERROR: teardown counts\n',
        "            pass  # MUTANT: the adapter stops marking the fold\n",
        killed_by=("__must_survive__",),
    ),
    # A CALL-phase skip is folded back to a clean pass — kind AND outcome
    # coerced — the recon's "not failed means passed" defect.
    "M-SKIPPASS": Mutation(
        PLUGIN,
        '        record["kind"] = "skipped"  # GUARD-SKIP-IS-NOT-PASS: no verdict\n',
        '        record["kind"] = "passed"  # MUTANT: a skip counts as a pass\n'
        '        record["outcome"] = "passed"\n',
        killed_by=("outcome 'passed'",),
    ),
    # The source-provenance exclusion is removed: an assertion raised inside the
    # system under test is then admitted as the test's own expectation. Observed
    # by ``_assert_refused_by_gate`` as the gate's "FAILED-AS-ASSERTED" line.
    "M-NOSUT": Mutation(
        GATE,
        "                # GUARD-SUT-PROVENANCE: an application frame under a source\n"
        "                # root carries the escaping assertion.\n"
        '                return False, f"assertion escapes inside the system under test ({root.name}/)"\n',  # noqa: E501 — anchor value is fixed by the gate
        "                pass  # MUTANT: SUT provenance not enforced\n",
        killed_by=("FAILED-AS-ASSERTED",),
    ),
}


def mutated_assets(target: Path, mutation_id: str) -> Path:
    """A copy of the asset bundle at ``target`` with exactly one guard removed."""
    spec = MUTATIONS[mutation_id]
    shutil.copytree(ASSETS, target, ignore=shutil.ignore_patterns("__pycache__"))
    path = target / spec.filename
    source = path.read_text(encoding="utf-8")
    count = source.count(spec.anchor)
    # An anchor that is missing or ambiguous means the ledger cannot judge:
    # never a kill, always a failure of THIS assertion.
    assert count == 1, f"{mutation_id}: anchor must occur exactly once, found {count}"
    path.write_text(source.replace(spec.anchor, spec.replacement), encoding="utf-8")
    return target


def both_surfaces(
    tmp_path: Path,
    mutation_id: str,
    control: Callable[[Project], None],
    surface: str = "main",
) -> None:
    """The control passes on the shipped bundle AND kills the named mutant.

    Surface 1 (guard present): the control must hold on the shipped assets.
    Surface 2 (guard removed): the SAME control, on a project bound to the
    mutated bundle, must fail its own behavioural assertion, and that failure
    must name the guard-removed behaviour. A control that passes against the
    mutant tests nothing; a mutant that merely crashes the tool is not a kill.
    """
    control(Project(tmp_path / f"pristine-{surface}", ASSETS))
    assets = mutated_assets(tmp_path / f"mutant-assets-{surface}", mutation_id)
    spec = MUTATIONS[mutation_id]
    try:
        control(Project(tmp_path / f"mutant-project-{surface}", assets))
    except AssertionError as exc:
        message = str(exc)
        assert any(evidence in message for evidence in spec.killed_by), (
            f"{mutation_id}: the control failed for an unexpected reason — wanted one "
            f"of {spec.killed_by!r} in its message, got: {message[:700]}"
        )
        return
    raise AssertionError(
        f"{mutation_id}: the control PASSED against the guard-removed tool — it "
        "does not exercise this guard"
    )


# ── ledger: M-FALLBACK (non-assert fallback error -> assertion) ──────────────

_NONASSERT_ROWS = [
    ("value_error", ["raise ValueError('boom')"]),
    ("runtime_error", ["raise RuntimeError('TODO')"]),
    ("system_exit_0", ["sys.exit(0)"]),
    ("system_exit_1", ["sys.exit(1)"]),
    ("system_exit_3", ["sys.exit(3)"]),
    (
        "network_stub",
        [
            "class StubTransportError(Exception):",
            '    """Raised by a fake transport instead of answering."""',
            "",
            "raise StubTransportError('stub: connection refused')",
        ],
    ),
]


@pytest.mark.parametrize(("label", "statement"), _NONASSERT_ROWS)
def test_mutation_fallback_admits_non_assert(
    tmp_path: Path, label: str, statement: list[str]
) -> None:
    """M-FALLBACK, one row per exception type: with the non-assert fallback
    flipped to ``assertion``, that type's control must fail naming the
    misclassification.

    Controls killed, by row: test_nonassert_value_error,
    test_nonassert_runtime_error, test_nonassert_system_exit[exit0|exit1|exit3],
    test_nonassert_network_stub.
    """
    del label
    both_surfaces(
        tmp_path,
        "M-FALLBACK",
        lambda project: check_nonassert(project, statement),
        surface="fallback",
    )


# ── ledger: M-NOASSERT (assertion type not recognised) ───────────────────────


@pytest.mark.parametrize(
    ("surface", "control"),
    [
        ("shapes", check_assertion_shapes),
        ("helpers", check_helper_and_matcher_assertions),
    ],
)
def test_mutation_noassert_refuses_genuine_assertions(
    tmp_path: Path, surface: str, control: Callable[[Project], None]
) -> None:
    """M-NOASSERT: with AssertionError no longer recognised, every genuine
    assertion must be refused.

    Controls killed, by row: test_assertion_shapes;
    test_helper_and_matcher_assertions.
    """
    both_surfaces(tmp_path, "M-NOASSERT", control, surface=surface)


# ── ledger: M-NODNR (did-not-raise not recognised) ───────────────────────────


def test_mutation_nodnr_refuses_missing_exception(tmp_path: Path) -> None:
    """M-NODNR: with the runner's missing-exception report unrecognised, the
    pytest.raises control must be refused. Control killed:
    test_raises_missing_exception."""
    both_surfaces(tmp_path, "M-NODNR", check_raises_missing_exception, surface="nodnr")


# ── ledger: M-FAILADMIT (pytest.fail admitted) ───────────────────────────────


def test_mutation_failadmit_admits_pytest_fail(tmp_path: Path) -> None:
    """M-FAILADMIT: with ``Failed`` admitted without the origin check,
    pytest.fail is recorded as an assertion and the control must fail naming
    it. Control killed: test_deliberate_fail_is_error."""
    both_surfaces(tmp_path, "M-FAILADMIT", check_deliberate_fail_is_error, surface="failadmit")


# ── ledger: M-NOSUT (source-provenance exclusion removed) ────────────────────


@pytest.mark.parametrize("label", sorted(_SUT_CASES))
def test_mutation_nosut_admits_sut_assertion(tmp_path: Path, label: str) -> None:
    """M-NOSUT: with the source-provenance exclusion removed, an assertion
    raised inside the system under test must be admitted — the control then
    fails naming the admission. Controls killed, by row:
    test_sut_assertion_is_error[direct|laundered]."""
    both_surfaces(
        tmp_path,
        "M-NOSUT",
        lambda project: check_sut_assertion_is_error(project, label),
        surface=f"nosut-{label}",
    )


# ── ledger: decision 5 and the wrong exception ──────────────────────────────


def test_mutation_nodnr_breaks_expected_raise_cycle(tmp_path: Path) -> None:
    """M-NODNR: with the did-not-raise report unrecognised, the expected-raise
    cycle must fail at its RED assertion — the test is refused instead of
    admitted, so the loop cannot even start. Control killed:
    test_expected_raise_fix_cycle."""
    both_surfaces(
        tmp_path,
        "M-NODNR",
        lambda project: check_expected_raise_fix_cycle(
            project, tmp_path / f"cycle-{project.root.name}"
        ),
        surface="cycle",
    )


def test_mutation_fallback_admits_wrong_exception(tmp_path: Path) -> None:
    """M-FALLBACK: with the non-assert fallback flipped, a KeyError escaping
    ``pytest.raises(ValueError)`` is recorded as an assertion and the control
    must fail naming it. Control killed: test_raises_wrong_exception."""
    both_surfaces(tmp_path, "M-FALLBACK", check_raises_wrong_exception, surface="wrong-exc")


# ── ledger: lifecycle guards ─────────────────────────────────────────────────


def test_mutation_skippass_records_skip_as_passed(tmp_path: Path) -> None:
    """M-SKIPPASS: with a CALL-phase skip folded to a pass, the call-skip
    control must fail — GREEN admits a test that never ran. Control killed:
    test_skip_cannot_pass_green[call_skip].

    The setup-skipif row is deliberately NOT here: a setup skip emits no call
    report at all, so this mutation cannot reach it — the missing-phase rule
    refuses that shape, which is a different guard.
    """
    both_surfaces(
        tmp_path,
        "M-SKIPPASS",
        lambda project: check_skip_cannot_pass_green(project, "call_skip"),
        surface="skip-call",
    )


@pytest.mark.parametrize("teardown", ["error", "assert"])
def test_mutation_noteardown_ignores_teardown(tmp_path: Path, teardown: str) -> None:
    """M-NOTEARDOWN: with the tool's lifecycle refusal removed, a clean call
    outvotes a failed teardown and GREEN admits the test — the control must
    fail naming it. Controls killed, by row:
    test_teardown_error_cannot_pass[error|assert]."""
    both_surfaces(
        tmp_path,
        "M-NOTEARDOWN",
        lambda project: check_teardown_error_cannot_pass(project, teardown),
        surface=f"teardown-{teardown}",
    )


@pytest.mark.parametrize("teardown", ["error", "assert"])
def test_adapter_fold_mutation_is_contained_by_the_tool(tmp_path: Path, teardown: str) -> None:
    """M-NOTEARDOWN-FOLD must SURVIVE: with the adapter no longer marking a
    multi-phase failure, the TOOL's lifecycle refusal alone still refuses the
    test. A control that fails here would mean the two layers are not
    independent — one of them is doing all the work while the other only
    looks like a guard. Controls: test_teardown_error_cannot_pass[error|assert].
    """
    assets = mutated_assets(tmp_path / "fold-mutant-assets", "M-NOTEARDOWN-FOLD")
    check_teardown_error_cannot_pass(Project(tmp_path / "fold-mutant-project", assets), teardown)
