"""Marianne is conductor-only: the install has no conductor flag or extra (GH #628).

The cutover to a conductor-only product left an install path behind that
described the conductor as optional: a ``./setup.sh --daemon`` flag the script
never accepted, and a ``[daemon]`` extra the documents called required. A new
user met the first of them on the first command and got ``Unknown option``.

These tests keep the leftovers from coming back.
"""

from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# Text a reader or a machine could act on. CHANGELOG.md is history and names
# the removed spellings on purpose; this file names them to forbid them.
_TEXT_SUFFIXES = {
    ".md", ".yaml", ".yml", ".sh", ".toml", ".txt", ".cfg", ".ini", ".html", ".lock",
}
_EXEMPT = {"CHANGELOG.md", "tests/test_daemon_only_cutover_628.py"}

# ``--daemon`` as a flag; ``daemon`` inside a pip extras bracket
# (``.[daemon]``, ``.[dev,daemon]``); ``--extra daemon``; a lock marker.
_LEFTOVER = re.compile(
    r"--daemon\b"
    r"|\[(?:[a-z_-]+,\s*)*daemon(?:\s*,[a-z_-]+)*\]"
    r"|--extra[ =]daemon\b"
    r"|extra == 'daemon'"
)


def _tracked_text_files() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=REPO, capture_output=True, check=True
    ).stdout.decode()
    files = []
    for rel in out.split("\0"):
        if not rel or rel in _EXEMPT:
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
    ):
        assert needed in rels, needed
    assert _LEFTOVER.search('pip install -e ".[daemon]"')
    assert _LEFTOVER.search('pip install -e ".[dev,daemon]"')
    assert _LEFTOVER.search("./setup.sh --dev --daemon")
    assert _LEFTOVER.search("uv sync --extra dev --extra daemon --locked")
    assert not _LEFTOVER.search("see docs/daemon-guide.md; run mzt start")
    assert not _LEFTOVER.search("uv sync --extra dev --extra tui --locked")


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
    for extra, specs in extras.items():
        assert "watchfiles" not in names(specs), extra


def test_setup_script_parses_no_conductor_flag() -> None:
    script = (REPO / "setup.sh").read_text(encoding="utf-8")
    flags = set(re.findall(r"^\s*(--[a-z-]+)(?:\|[^)]*)?\)", script, flags=re.MULTILINE))
    assert "--dev" in flags, flags  # the parser was read, not missed
    assert "--daemon" not in flags
