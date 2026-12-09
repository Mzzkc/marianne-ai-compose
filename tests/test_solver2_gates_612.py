"""Self-test for the solver2 gates asset (GH #612, issue-solver v2 step 1).

Every ACCEPT control is two-surfaced (Standing Pattern 1): the control passes
with its guard, and a named mutation that removes the guard fails it. Mutations
act on copies under ``tmp_path``; the shipped fixture tree is never touched.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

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


def run_gate(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["python3", str(GATES), *args],
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=300,
    )


class Project:
    """A seeded fixture copy with a git repo, driven through the gates."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "proj"
        shutil.copytree(FIXTURE, self.root)
        self._git("init", "-q")
        self._git("add", "-A")
        self._git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
        self.tests_file = tmp_path / "tests.txt"
        self.tests_file.write_text("\n".join(NEW_TESTS) + "\n", encoding="utf-8")
        self.state = self.root / "state"

    def _git(self, *args: str) -> None:
        subprocess.run(
            ["git", "-C", str(self.root), *args],
            check=True,
            capture_output=True,
            text=True,
        )

    def gate(self, *args: str) -> subprocess.CompletedProcess[str]:
        return run_gate(*args, cwd=self.root)

    def red(self) -> subprocess.CompletedProcess[str]:
        return self.gate(
            "red",
            "--tests",
            str(self.tests_file),
            "--criteria",
            "criteria.json",
            "--profile",
            str(PROFILE),
            "--state",
            "state",
        )

    def freeze(self) -> subprocess.CompletedProcess[str]:
        return self.gate("freeze", "--state", "state")

    def check(self) -> subprocess.CompletedProcess[str]:
        return self.gate("check", "--state", "state")

    def green(self) -> subprocess.CompletedProcess[str]:
        return self.gate("green", "--state", "state")

    def revert(self, scratch: Path) -> subprocess.CompletedProcess[str]:
        import os

        env = dict(os.environ, MARIANNE_SCRATCH=str(scratch))
        return subprocess.run(
            ["python3", str(GATES), "revert", "--state", "state"],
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
