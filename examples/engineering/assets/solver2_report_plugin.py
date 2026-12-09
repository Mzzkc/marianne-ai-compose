"""Bundled pytest adapter: one folded JSON verdict per test, written by the run hook.

Loaded with ``-p`` (absolute path with :. suffix), so no conftest or package
change is needed in the target project. The report path arrives through the
``SOLVER2_REPORT`` environment variable set by solver2_gates.py.

This module is the pytest ADAPTER. It reports facts; it does not decide gate
status. Every classification here rests on a typed, structured runner fact —
the exception's type, the phase it escaped from, and the code objects on its
traceback — never on message text. The gate tool (solver2_gates.py) owns the
status vocabulary and caps what this adapter's ``kind`` may mean.

Report schema (one entry per executed test id, written once at session end):

``nodeid``        the runner's id, exactly as ``list_tests`` yields it
``outcome``       the faithful folded outcome: ``passed`` / ``failed`` / ``skipped``
``kind``          ``passed`` / ``assertion`` / ``import-error`` / ``fixture-error`` /
                  ``error``
``phase``         the phase whose report decided the outcome
``crash_path``    file of the frame that raised ("" when nothing raised)
``failure_paths`` every file on the escaping traceback, outermost frame first
``longrepr``      diagnostic text only; NO gate decision reads it

Lifecycle fold (the runner reports up to three phases per test):

* a failure in ANY phase makes the entry ``failed`` — a clean call cannot
  outvote a failed setup or teardown;
* a skip in setup or call, or an xfail, makes the entry ``skipped`` — a test
  that produced no verdict is never recorded as passed;
* ``passed`` requires setup, call and teardown to have completed cleanly. A
  missing phase is not a pass.

Kind for a call-phase failure:

* ``assertion`` — the runner's assertion type (``AssertionError``, so plain
  asserts, helpers, matchers and unittest all qualify), or the runner's own
  ``pytest.raises`` did-not-raise report. Whether the raising code is outside
  the system under test is a ``source_roots`` question the GATE decides (it
  knows the roots; this adapter does not) — it refuses what it cannot attribute.
* ``import-error`` / ``fixture-error`` — by exception type. Labels for the
  refusal message, never a gate decision.
* ``error`` — everything else, including every ``BaseException`` family
  (``SystemExit``, ``KeyboardInterrupt``) and a deliberate ``pytest.fail``.

The adapter can prove an exception's type and origin. It cannot tell an honest
``assert`` from a hand-raised ``AssertionError``: a test that raises the type
on purpose is indistinguishable from one that asserts, and is admitted. That is
the documented limit of any runner-side gate.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import _pytest.fixtures as _fixtures
import _pytest.outcomes as _outcomes
import _pytest.raises as _raises
import pytest

KINDS = ("passed", "assertion", "import-error", "fixture-error", "error")
_LONGREPR_CHARS = 2000

# Runner internals this adapter depends on. ``_pytest`` is private API: a
# pytest upgrade can change it. Every dependency is bound once, at import, so a
# changed runner fails at load — the run hook then writes no report and the
# gate records FAILED-OTHER. It never degrades into a guess.
_FAILED_EXC: type[BaseException] = _outcomes.Failed
_FIXTURE_LOOKUP_EXC: type[BaseException] = _fixtures.FixtureLookupError
# The code object of the context manager's __exit__: identity, never a name.
_RAISES_EXIT_CODE = _raises.RaisesExc.__exit__.__code__
# Every phase the runner reports for one test. All three participate in the
# fold: a failure in ANY of them fails the test.
_ALL_PHASES = ("call", "setup", "teardown")  # GUARD-ALL-PHASES: teardown counts

# State for exactly one session, reset at configure so repeated in-process
# sessions never inherit the previous session's entries.
_PHASES: dict[str, dict[str, dict[str, Any]]] = {}
_ORDER: list[str] = []


def _tb_list(exc: BaseException) -> list[Any]:
    """The exception's traceback as a list, outermost frame first."""
    out: list[Any] = []
    tb = exc.__traceback__
    while tb is not None:
        out.append(tb)
        tb = tb.tb_next
    return out


def _exit_frames(exc: BaseException) -> list[Any]:
    """Traceback entries whose frame IS the runner's ``RaisesExc.__exit__``."""
    return [tb for tb in _tb_list(exc) if tb.tb_frame.f_code is _RAISES_EXIT_CODE]


def _is_did_not_raise(exc: BaseException) -> bool:
    """True only for the runner's own ``raises``-did-not-raise report.

    ``RaisesExc.__exit__`` calls ``fail(...)`` on exactly the branches where no
    exception escaped the ``with`` block. That frame is identified by code
    object identity plus ``exc_type`` — the frame's own first argument — being
    ``None``. Nothing else is read: no message text, no line number, no file
    or function name. Every other failure that passes through ``__exit__`` (a
    ``match``/``check`` mismatch raises ``AssertionError``) has ``exc_type``
    set, so it cannot be mistaken for this report.
    """
    return any(tb.tb_frame.f_locals.get("exc_type", False) is None for tb in _exit_frames(exc))


def _raises_statement_path(exc: BaseException) -> str | None:
    """File of the ``with pytest.raises(...)`` statement when ``exc`` escaped
    through the runner's ``RaisesExc.__exit__``; ``None`` otherwise.

    The ``with`` statement's frame is the one that CALLED ``__exit__``. The
    expectation lives there — in the test — so it, never the runner's own
    ``raises.py``, is the origin recorded for provenance. Both failures of the
    construct are attributed this way: did-not-raise, and a ``match``/``check``
    mismatch (which the runner raises as ``AssertionError`` from inside
    ``__exit__``).
    """
    frames = _tb_list(exc)
    for index, tb in enumerate(frames):
        if tb.tb_frame.f_code is _RAISES_EXIT_CODE:
            caller = frames[index - 1] if index > 0 else None
            if caller is None:
                return None
            return str(caller.tb_frame.f_code.co_filename)
    return None


def _classify_call(exc: BaseException) -> str:
    """Kind of one call-phase failure, from the exception object alone.

    Order is deliberate, and every branch is one typed fact:

    1. The runner's did-not-raise report is decided FIRST. It has the runner's
       ``Failed`` type — the same type ``pytest.fail`` raises — and is told
       apart from it only by its structured origin.
    2. The runner's assertion type. ``isinstance``, so a subclass qualifies:
       plain asserts, helpers, custom matchers and unittest all raise it.
    3. Import and fixture-lookup errors by type (labels; the gate refuses the
       phase regardless).
    4. A ``Failed`` that is NOT the did-not-raise report is ``pytest.fail``.
       It proves only that ``fail`` was called, so it is an error — refused on
       purpose, here, not by falling through.
    5. Everything else — every other ``Exception`` and every
       ``BaseException`` family such as ``SystemExit`` — is an error. THIS
       DEFAULT IS THE GUARD: nothing is an assertion unless a branch above
       proved it.
    """
    if _is_did_not_raise(exc):
        return "assertion"  # GUARD-DID-NOT-RAISE: the runner's own report
    if isinstance(exc, AssertionError):
        return "assertion"  # GUARD-ASSERTION-TYPE: the runner's assertion type
    if isinstance(exc, ImportError):
        return "import-error"
    if isinstance(exc, _FIXTURE_LOOKUP_EXC):
        return "fixture-error"
    if isinstance(exc, _FAILED_EXC):
        return "error"  # GUARD-FAIL-IS-ERROR: pytest.fail is never an assertion
    return "error"  # GUARD-NON-ASSERT-FALLBACK: unknown means error


def _classify_non_call(exc: BaseException) -> str:
    """Kind of a setup- or teardown-phase failure: a label, never a decision."""
    if isinstance(exc, _FIXTURE_LOOKUP_EXC):
        return "fixture-error"
    if isinstance(exc, ImportError):
        return "import-error"
    if isinstance(exc, AssertionError):
        return "assertion"
    return "error"


def _origin(exc: BaseException) -> tuple[str, list[str]]:
    """``(crash_path, failure_paths)``: where the expectation lives, and every
    file on the escaping traceback (outermost frame first).

    ``crash_path`` is the innermost frame — the statement that raised — except
    for a failure of the ``raises`` construct, which belongs to the ``with``
    statement. The gate never trusts ``crash_path`` alone: ``failure_paths``
    carries the whole chain, so an assertion raised inside the system under
    test and re-raised or merely propagated through a helper is still refused.
    """
    paths = [str(tb.tb_frame.f_code.co_filename) for tb in _tb_list(exc)]
    through_raises = _raises_statement_path(exc)
    if through_raises is not None:
        return through_raises, paths
    return (paths[-1] if paths else ""), paths


def _diagnostic(report: Any) -> str:
    """Capped failure text for humans. Never read by any classification."""
    try:
        return str(getattr(report, "longrepr", "") or "")[:_LONGREPR_CHARS]
    except Exception:  # noqa: BLE001 — diagnostics must never break a verdict
        return ""


def _record_phase(nodeid: str, report: Any, exc: BaseException | None) -> None:
    when = str(report.when)
    record: dict[str, Any] = {
        "phase": when,
        "outcome": str(report.outcome),
        "kind": "",
        "longrepr": "",
    }
    if nodeid not in _PHASES:
        _PHASES[nodeid] = {}
        _ORDER.append(nodeid)
    record["longrepr"] = _diagnostic(report)
    if report.outcome == "skipped":
        # A skip and an xfail are the same fact for a gate: no verdict.
        record["kind"] = "skipped"  # GUARD-SKIP-IS-NOT-PASS: no verdict
    elif report.outcome == "failed" and exc is not None:
        record["kind"] = _classify_call(exc) if when == "call" else _classify_non_call(exc)
        crash, paths = _origin(exc)
        record["crash_path"] = crash
        record["paths"] = paths
    elif report.outcome == "passed" and hasattr(report, "wasxfail"):
        # xpass (strict=False): the runner says "passed", the marker says the
        # test was EXPECTED to fail. That is not a pass.
        record["kind"] = "skipped"  # no trustworthy verdict
        record["outcome"] = "skipped"  # GUARD-XPASS-IS-NOT-PASS: no verdict
    _PHASES[nodeid][when] = record


def _fold(nodeid: str, phases: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Fold one test's phase records into its single final entry."""
    entry: dict[str, Any] = {
        "nodeid": nodeid,
        "outcome": "failed",
        "kind": "error",
        "phase": "",
        "crash_path": "",
        "failure_paths": [],
        "longrepr": "",
    }
    failed = [
        phases[name]
        for name in _ALL_PHASES
        if name in phases and phases[name]["outcome"] == "failed"
    ]
    if failed:
        # The call phase decides the kind; a failing setup or teardown can
        # neither outvote a failed call nor be washed out by a clean call.
        deciding = failed[0]
        entry["kind"] = str(deciding.get("kind") or "error")
        entry["phase"] = str(deciding["phase"])
        entry["crash_path"] = str(deciding.get("crash_path", ""))
        entry["failure_paths"] = [str(p) for p in deciding.get("paths", [])]
        entry["longrepr"] = str(deciding.get("longrepr", ""))
        if len(failed) > 1:
            # More than one phase failed: the test infrastructure failed too,
            # so this is not a clean single-phase expectation failure.
            entry["kind"] = "error"  # GUARD-MULTIPHASE-IS-ERROR: teardown counts
            entry["lifecycle"] = "multi-phase failure"
        elif deciding["phase"] != "call":
            entry["lifecycle"] = f"{deciding['phase']} failed"
        return entry
    skipped = [
        phases[name]
        for name in _ALL_PHASES
        if name in phases and phases[name]["outcome"] == "skipped"
    ]
    if skipped:
        entry["outcome"] = "skipped"
        entry["kind"] = "skipped"
        entry["phase"] = str(skipped[0]["phase"])
        entry["longrepr"] = str(skipped[0].get("longrepr", ""))
        return entry
    if all(name in phases and phases[name]["outcome"] == "passed" for name in _ALL_PHASES):
        entry["outcome"] = "passed"
        entry["kind"] = "passed"
        entry["phase"] = "call"
        return entry
    # Missing phases (a crash mid-test, a runner that reports only some
    # phases): no trustworthy verdict.
    entry["lifecycle"] = "incomplete lifecycle"
    return entry


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: Any, call: Any) -> Any:
    """Read the typed exception while the runner still holds it.

    ``call.excinfo`` exists only here: the logreport the old adapter used
    carries text, never a type.
    """
    del item
    outcome = yield
    report = outcome.get_result()
    _record_phase(report.nodeid, report, call.excinfo.value if call.excinfo else None)


def pytest_sessionfinish(session: Any, exitstatus: Any) -> None:
    del session, exitstatus
    raw = os.environ.get("SOLVER2_REPORT")
    if not raw:
        return
    entries = [_fold(nodeid, _PHASES[nodeid]) for nodeid in _ORDER]
    path = Path(raw)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries, indent=2), encoding="utf-8")


def pytest_configure(config: Any) -> None:
    """Reset per-session state and register the marker."""
    _PHASES.clear()
    _ORDER.clear()
    config.addinivalue_line("markers", "solver2: collected by solver2 gates")
