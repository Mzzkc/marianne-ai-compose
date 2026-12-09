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


def _classify_error(report: Any) -> str:
    """Classify a setup-phase failure by its traceback text."""
    text = str(getattr(report, "longrepr", "") or "")
    lowered = text.lower()
    if "import" in lowered and ("modulenotfounderror" in lowered or "importerror" in lowered):
        return "import-error"
    if "fixture" in lowered and "error" in lowered:
        return "fixture-error"
    return "error"


def pytest_runtest_logreport(report: Any) -> None:
    if report.when == "setup":
        if report.failed:
            _ENTRIES.append(
                {
                    "nodeid": report.nodeid,
                    "outcome": "failed",
                    "kind": _classify_error(report),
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
        # Only a failed assert in the call phase counts as an assertion
        # failure. Anything else that raises inside the test body (an import,
        # a missing fixture path, a plain exception) must NOT pose as one.
        text = str(getattr(report, "longrepr", "") or "")
        lowered = text.lower()
        if "modulenotfounderror" in lowered or "importerror" in lowered:
            kind = "import-error"
        elif "fixture" in lowered and "error" in lowered:
            kind = "fixture-error"
        else:
            kind = "assertion"
        _ENTRIES.append(
            {
                "nodeid": report.nodeid,
                "outcome": "failed",
                "kind": kind,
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
