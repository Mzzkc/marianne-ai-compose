"""Bundled pytest plugin: one JSON outcome per test, written by the run hook.

Loaded with ``-p`` (absolute path with :. suffix), so no conftest or package
change is needed in the target project. The report path arrives through the
``SOLVER2_REPORT`` environment variable set by solver2_gates.py; entries are
``{"nodeid", "outcome", "kind", "longrepr"}`` where kind is one of
``assertion`` / ``collection-error`` / ``import-error`` / ``fixture-error`` /
``error`` / ``timeout`` / ``unknown`` — the pytest profile classifies by kind,
never by output heuristics, so an import error cannot pose as an assertion
failure.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

_ENTRIES: list[dict[str, str]] = []


def _exception_message(report: Any) -> str:
    """The exception message only — never the path-bearing traceback body.

    ``longrepr`` text includes the traceback's location line, whose file path
    can contain words like ``fixtures``; substring-scanning it misclassifies
    assertion failures whose tests merely live under such a path. The pytest
    ``reprcrash.message`` (the ``E`` line) carries the exception message
    without the path, so classification reads only that.
    """
    longrepr = getattr(report, "longrepr", None)
    crash = getattr(longrepr, "reprcrash", None)
    if crash is not None:
        return str(getattr(crash, "message", "") or "")
    text = str(longrepr or "").strip()
    return text.splitlines()[-1] if text else ""


def _classify_setup(message: str) -> str:
    """Classify a setup-phase failure by its exception message."""
    lowered = message.lower()
    if "no module named" in lowered or "importerror" in lowered:
        return "import-error"
    if "fixture" in lowered and "not found" in lowered:
        return "fixture-error"
    return "error"


def _classify_call(message: str) -> str:
    """Classify a call-phase failure by its exception message.

    Only a failed assert in the call phase counts as an assertion failure.
    Anything else that raises inside the test body (an import, a missing
    fixture, a plain exception) must NOT pose as one.
    """
    lowered = message.lower()
    if "no module named" in lowered or "importerror" in lowered:
        return "import-error"
    if "fixture" in lowered and "not found" in lowered:
        return "fixture-error"
    return "assertion"


def pytest_runtest_logreport(report: Any) -> None:
    if report.when == "setup":
        if report.failed:
            _ENTRIES.append(
                {
                    "nodeid": report.nodeid,
                    "outcome": "failed",
                    "kind": _classify_setup(_exception_message(report)),
                    "longrepr": str(report.longrepr or "")[:2000],
                }
            )
        return
    if report.when == "call":
        if not report.failed:
            _ENTRIES.append(
                {"nodeid": report.nodeid, "outcome": "passed", "kind": "passed", "longrepr": ""}
            )
            return
        text = str(getattr(report, "longrepr", "") or "")
        _ENTRIES.append(
            {
                "nodeid": report.nodeid,
                "outcome": "failed",
                "kind": _classify_call(_exception_message(report)),
                "longrepr": text[:2000],
            }
        )


def pytest_collection_modifyitems(session: Any, config: Any, items: Any) -> None:
    del session, config, items  # collection count is not needed by the report


def pytest_sessionfinish(session: Any, exitstatus: Any) -> None:
    del session, exitstatus
    raw = os.environ.get("SOLVER2_REPORT")
    if not raw:
        return
    path = Path(raw)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_ENTRIES, indent=2), encoding="utf-8")


def pytest_configure(config: Any) -> None:
    config.addinivalue_line("markers", "solver2: collected by solver2 gates")
