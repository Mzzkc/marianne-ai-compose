"""Marianne is conductor-only: the install has no conductor flag or extra (GH #628).

The cutover to a conductor-only product left an install path behind that
described the conductor as optional: a ``./setup.sh --daemon`` flag the script
stopped accepting in April 2026, and a ``[daemon]`` extra the documents called
required. A new user met the first of them on the first command and got
``Unknown option``.

These tests keep the leftovers from coming back.
"""

from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# Text a reader or a machine could act on, including Python (help text and
# error hints are where an install line gets printed). CHANGELOG.md is history
# and names the removed spellings on purpose; this file names them to forbid
# them. Submodules are separate repositories and are not scanned from here.
_TEXT_SUFFIXES = {
    ".md", ".yaml", ".yml", ".sh", ".toml", ".txt", ".cfg", ".ini", ".html", ".lock",
    ".py",
}
_EXEMPT = {"CHANGELOG.md", "tests/test_daemon_only_cutover_628.py"}

# ``--daemon`` as a flag; ``daemon`` inside a pip or uv extras bracket in any
# position, spacing or case (``.[daemon]``, ``.[dev, Daemon]``,
# ``marianne-ai-compose[daemon]``); the bare ``[daemon]`` prose uses to name
# the extra; ``--extra daemon`` / ``--extras daemon``; a lock marker. A YAML
# list that merely contains the word (``layers: [core, daemon]``) is not an
# extras bracket and does not match.
_EXTRAS_BRACKET = r"\[\s*(?:[\w-]+\s*,\s*)*daemon\s*(?:,\s*[\w-]+\s*)*\]"
_LEFTOVER = re.compile(
    r"--daemon\b"
    rf"|(?:\.|marianne(?:-ai-compose)?){_EXTRAS_BRACKET}"
    r"|\[daemon\]"
    r"|--extras?[ =][\"']?daemon\b"
    r"|extra == ['\"]daemon['\"]",
    re.IGNORECASE,
)

_SKIPPED_DIRS = {
    ".git", ".venv", "venv", "node_modules", "site", "build", "dist",
    "__pycache__", ".mypy_cache", ".ruff_cache", ".pytest_cache",
}


def _candidate_paths() -> list[str]:
    """Tracked files, or every file in the tree when this is not a checkout.

    A source archive has no ``.git``; the guard still has to run there, so it
    walks the tree instead of skipping.
    """
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z"], cwd=REPO, capture_output=True, check=True
        ).stdout.decode()
        return [rel for rel in out.split("\0") if rel]
    except (OSError, subprocess.CalledProcessError):
        found: list[str] = []
        for path in REPO.rglob("*"):
            rel = path.relative_to(REPO)
            if not _SKIPPED_DIRS.intersection(rel.parts) and path.is_file():
                found.append(rel.as_posix())
        return found


def _tracked_text_files() -> list[Path]:
    files = []
    for rel in _candidate_paths():
        if rel in _EXEMPT:
            continue
        path = REPO / rel
        if path.suffix in _TEXT_SUFFIXES and path.is_file():
            files.append(path)
    return files


def test_the_census_reads_the_documents_it_guards() -> None:
    """Guard the guard: an empty or misdirected file list would pass vacuously."""
    rels = {p.relative_to(REPO).as_posix() for p in _tracked_text_files()}
    for needed in (
        "README.md",
        "docs/getting-started.md",
        "setup.sh",
        "pyproject.toml",
        "uv.lock",
        ".github/workflows/ci.yml",
        "examples/getting-started/hello-local.yaml",
        "src/marianne/cli/commands/doctor.py",
        "CONTRIBUTING.md",
        "docs/daemon-guide.md",
    ):
        assert needed in rels, needed
    for leftover in (
        'pip install -e ".[daemon]"',
        'pip install -e ".[dev,daemon]"',
        'pip install -e ".[ tui, Daemon ]"',
        "pip install marianne-ai-compose[daemon]",
        "The `[daemon]` extra provides watchfiles",
        "./setup.sh --dev --daemon",
        "uv sync --extra dev --extra daemon --locked",
        "uv sync --extras daemon",
        'uv sync --extra "daemon"',
        "{ name = \"watchfiles\", marker = \"extra == 'daemon'\" }",
    ):
        assert _LEFTOVER.search(leftover), leftover
    for legitimate in (
        "see docs/daemon-guide.md; run mzt start",
        "uv sync --extra dev --extra tui --locked",
        "layers: [core, execution, daemon]",
        'pip install -e ".[dev]"',
        "the conductor (daemon) is always running",
    ):
        assert not _LEFTOVER.search(legitimate), legitimate


def test_no_tracked_document_names_a_conductor_flag_or_extra() -> None:
    hits: list[str] = []
    for path in _tracked_text_files():
        for lineno, line in enumerate(
            path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1
        ):
            if _LEFTOVER.search(line):
                hits.append(f"{path.relative_to(REPO).as_posix()}:{lineno}: {line.strip()[:100]}")
    assert not hits, "conductor install leftovers:\n" + "\n".join(hits)


def test_the_conductor_packages_are_base_dependencies() -> None:
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    extras = project.get("optional-dependencies", {})
    assert "daemon" not in extras, "the conductor is not optional: no [daemon] extra"

    def names(specs: list[str]) -> set[str]:
        return {re.split(r"[<>=!~\[; ]", spec, maxsplit=1)[0].lower() for spec in specs}

    base = names(project["dependencies"])
    assert {"watchfiles", "psutil"} <= base
    # Unconditional: an environment marker could switch either one off.
    for spec in project["dependencies"]:
        if names([spec]) & {"watchfiles", "psutil"}:
            assert ";" not in spec, spec
    for extra, specs in extras.items():
        assert "watchfiles" not in names(specs), extra


def test_setup_script_parses_no_conductor_flag() -> None:
    script = (REPO / "setup.sh").read_text(encoding="utf-8")
    # The parser was read, not missed: its known arms are there.
    assert re.search(r"^\s*--dev\)", script, flags=re.MULTILINE)
    assert re.search(r"^\s*--docs\)", script, flags=re.MULTILINE)
    # No arm, alias, help line or variable for a conductor flag, in any form
    # (``--daemon)``, ``-d|--daemon)``, ``DAEMON_MODE``).
    assert not re.search(r"daemon", script, flags=re.IGNORECASE)
