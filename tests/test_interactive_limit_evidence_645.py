"""GH #645: the evidence for a declared provider limit must survive.

Two parts, both about being able to answer "why did Marianne say this route
was limited?" after the fact:

1. A later session with the same name (a fallback attempt runs under the same
   ``mzt-{job}-s{sheet}-a{attempt}`` name as the attempt it replaces) must not
   destroy the transcript or the supervisor report of the earlier one.
2. The ``interactive_provider_error_screen`` log line names the pattern that
   matched and a capped tail of the screen text it matched in.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
import structlog.testing

from marianne.core.checkpoint import CheckpointState, JobStatus
from marianne.execution.instruments.interactive import backend as backend_module
from marianne.execution.instruments.interactive.backend import (
    InteractiveCliBackend,
    rotate_earlier_session_evidence,
    session_name,
)
from tests.test_interactive_mode import (
    READY_SCREEN,
    FakeTmux,
    make_interactive_config,
    make_profile,
    run_driver,
)


def _backend(tmp_path: Path, fake: FakeTmux) -> InteractiveCliBackend:
    profile = make_profile(interactive=make_interactive_config())
    backend = InteractiveCliBackend(
        profile, working_directory=tmp_path, tmux=fake,  # type: ignore[arg-type]
    )
    backend.configure_interactive(max_nudges=1)
    return backend


@pytest.fixture
def log_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "interactive-logs"
    directory.mkdir()
    monkeypatch.setattr(backend_module, "_TRANSCRIPT_DIR", directory)
    return directory


class TestEarlierSessionEvidenceSurvives:
    async def test_second_session_with_the_same_name_keeps_the_first_transcript(
        self, tmp_path: Path, log_dir: Path,
    ) -> None:
        """The limited attempt's transcript is moved aside, not overwritten."""
        name = session_name("job-1", 1, 1)
        transcript = log_dir / f"{name}.log"
        transcript.write_text("FIRST ATTEMPT LIMIT SCREEN", encoding="utf-8")
        report = log_dir / f"{name}.supervisor.json"
        report.write_text('{"first": true}', encoding="utf-8")

        backend = _backend(tmp_path, FakeTmux([READY_SCREEN]))
        backend.set_attempt_identity("job-1", 1, 1)
        await backend.execute("do it", timeout_seconds=5.0)

        assert (log_dir / f"{name}.log.1").read_text(encoding="utf-8") == (
            "FIRST ATTEMPT LIMIT SCREEN"
        )
        assert (log_dir / f"{name}.supervisor.json.1").read_text(encoding="utf-8") == (
            '{"first": true}'
        )

    async def test_every_earlier_session_is_kept_in_order(
        self, tmp_path: Path, log_dir: Path,
    ) -> None:
        """Three sessions of one name: the two earlier ones survive, oldest first."""
        name = session_name("job-1", 1, 1)
        transcript = log_dir / f"{name}.log"

        for body in ("attempt one", "attempt two"):
            transcript.write_text(body, encoding="utf-8")
            backend = _backend(tmp_path, FakeTmux([READY_SCREEN]))
            backend.set_attempt_identity("job-1", 1, 1)
            await backend.execute("do it", timeout_seconds=5.0)

        assert (log_dir / f"{name}.log.1").read_text(encoding="utf-8") == "attempt one"
        assert (log_dir / f"{name}.log.2").read_text(encoding="utf-8") == "attempt two"

    async def test_first_session_and_empty_leftovers_rotate_nothing(
        self, tmp_path: Path, log_dir: Path,
    ) -> None:
        """No earlier evidence, or an empty file, leaves no rotated copy."""
        name = session_name("job-1", 1, 1)
        (log_dir / f"{name}.log").write_bytes(b"")

        backend = _backend(tmp_path, FakeTmux([READY_SCREEN]))
        backend.set_attempt_identity("job-1", 1, 1)
        await backend.execute("do it", timeout_seconds=5.0)

        assert not (log_dir / f"{name}.log.1").exists()
        assert not (log_dir / f"{name}.supervisor.json.1").exists()

    async def test_other_sessions_are_untouched(
        self, tmp_path: Path, log_dir: Path,
    ) -> None:
        other = log_dir / f"{session_name('job-1', 2, 1)}.log"
        other.write_text("another sheet", encoding="utf-8")

        backend = _backend(tmp_path, FakeTmux([READY_SCREEN]))
        backend.set_attempt_identity("job-1", 1, 1)
        await backend.execute("do it", timeout_seconds=5.0)

        assert other.read_text(encoding="utf-8") == "another sheet"
        assert not Path(f"{other}.1").exists()


class TestProviderErrorScreenLogCarriesEvidence:
    async def test_log_names_the_pattern_and_a_capped_screen_tail(
        self, tmp_path: Path,
    ) -> None:
        pattern = r"Usage limit reached"
        padding = "filler line that is not part of the evidence\n" * 40
        quota_screen = (
            padding
            + "API Error: Request rejected (429) [1308][Usage limit reached for 5 hour]\n"
            + padding
            + "❯ \nstatus line\n0 tokens"
        )
        cfg = make_interactive_config(rate_limit_screen_patterns=[pattern])

        def screen() -> str:
            if any("Enter" in keys for keys in fake.sent_keys):
                return quota_screen
            return READY_SCREEN

        fake = FakeTmux([screen])
        with structlog.testing.capture_logs() as logs:
            result = await run_driver(fake, tmp_path, config=cfg)

        assert result.outcome == "provider_error"
        entries = [e for e in logs if e["event"] == "interactive_provider_error_screen"]
        assert len(entries) == 1
        entry = entries[0]
        assert entry["kind"] == "rate_limit"
        assert entry["pattern"] == pattern
        tail = entry["screen_tail"]
        assert "Usage limit reached for 5 hour" in tail
        # Capped: a few hundred characters around the match, never the screen.
        assert len(tail) <= 600
        assert len(tail) < len(quota_screen) / 4


class TestRotatedEvidenceIsCapped:
    """Item 6 of the review: rotated copies never pile up without end."""

    MAX_ROTATED = 5

    def _rotated(self, log_dir: Path, name: str) -> list[str]:
        return sorted(
            (p.name for p in log_dir.glob(f"{name}.log.*")),
            key=lambda n: int(n.rsplit(".", 1)[1]),
        )

    def test_only_the_newest_few_rotated_transcripts_are_kept(
        self, tmp_path: Path,
    ) -> None:
        name = session_name("job-1", 1, 1)
        log = tmp_path / f"{name}.log"
        for generation in range(1, 13):
            log.write_text(f"generation {generation}", encoding="utf-8")
            rotate_earlier_session_evidence(log)

        kept = self._rotated(tmp_path, name)
        assert len(kept) == self.MAX_ROTATED
        # Oldest dropped, newest kept, still oldest first by number.
        contents = [(tmp_path / n).read_text(encoding="utf-8") for n in kept]
        assert contents == [f"generation {g}" for g in range(8, 13)]

    def test_the_cap_applies_to_each_file_separately(self, tmp_path: Path) -> None:
        name = session_name("job-1", 1, 1)
        log = tmp_path / f"{name}.log"
        report = tmp_path / f"{name}.supervisor.json"
        for generation in range(1, 9):
            log.write_text(f"log {generation}", encoding="utf-8")
            report.write_text(f"report {generation}", encoding="utf-8")
            rotate_earlier_session_evidence(log, report)

        assert len(list(tmp_path.glob(f"{name}.log.*"))) == self.MAX_ROTATED
        assert len(list(tmp_path.glob(f"{name}.supervisor.json.*"))) == self.MAX_ROTATED

    def test_a_gap_in_the_numbers_never_reuses_or_overwrites_a_newer_copy(
        self, tmp_path: Path,
    ) -> None:
        name = session_name("job-1", 1, 1)
        log = tmp_path / f"{name}.log"
        (tmp_path / f"{name}.log.1").write_text("old one", encoding="utf-8")
        (tmp_path / f"{name}.log.3").write_text("old three", encoding="utf-8")
        log.write_text("current", encoding="utf-8")

        rotate_earlier_session_evidence(log)

        assert (tmp_path / f"{name}.log.3").read_text(encoding="utf-8") == "old three"
        assert (tmp_path / f"{name}.log.4").read_text(encoding="utf-8") == "current"


def _stream_state(started_at: datetime | None = None) -> CheckpointState:
    return CheckpointState(
        job_id="alpha", job_name="alpha", status=JobStatus.COMPLETED, total_sheets=1,
        started_at=started_at,
    )


class TestDashboardStreamListsRotatedTranscripts:
    """The dashboard stream has its own copy of the discovery and the order."""

    def test_rotated_copies_are_listed_in_numeric_order_before_the_current_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from marianne.dashboard.routes.stream import _append_interactive_log_sources

        monkeypatch.setenv("HOME", str(tmp_path))
        log_dir = tmp_path / ".marianne" / "interactive-logs"
        log_dir.mkdir(parents=True)
        for name in (
            "mzt-alpha-s1-a1.log", "mzt-alpha-s1-a1.log.1", "mzt-alpha-s1-a1.log.2",
            "mzt-alpha-s1-a1.log.9", "mzt-alpha-s1-a1.log.10", "mzt-alpha-s1-a2.log",
            "mzt-alpha-s1-a1.supervisor.json", "mzt-alpha-s1-a1.log.bak",
        ):
            (log_dir / name).write_text("screen\n")
        sources: list = []

        _append_interactive_log_sources(sources, set(), "alpha", _stream_state())

        assert [s.path.name for s in sources] == [
            "mzt-alpha-s1-a1.log.1", "mzt-alpha-s1-a1.log.2", "mzt-alpha-s1-a1.log.9",
            "mzt-alpha-s1-a1.log.10", "mzt-alpha-s1-a1.log", "mzt-alpha-s1-a2.log",
        ]


class TestEvidenceTailIsCapped:
    """Item 4/7 of the review: the logged tail is a few hundred characters of
    screen text around the match, whatever the screen holds."""

    async def _log_for(self, tmp_path: Path, region_text: str, pattern: str) -> dict:
        cfg = make_interactive_config(rate_limit_screen_patterns=[pattern])
        screen_text = f"{region_text}\n❯ \nstatus line\n0 tokens"

        def screen() -> str:
            return screen_text if any("Enter" in k for k in fake.sent_keys) else READY_SCREEN

        fake = FakeTmux([screen])
        with structlog.testing.capture_logs() as logs:
            result = await run_driver(fake, tmp_path, config=cfg)
        assert result.outcome == "provider_error"
        return next(e for e in logs if e["event"] == "interactive_provider_error_screen")

    async def test_text_far_from_the_match_is_not_logged(self, tmp_path: Path) -> None:
        """A long line with something that must not be logged a thousand
        characters away on either side of the match."""
        before = "SECRET-BEFORE " + "a" * 1500
        after = "b" * 1500 + " SECRET-AFTER"
        entry = await self._log_for(
            tmp_path, f"{before} Usage limit reached {after}", r"Usage limit reached",
        )
        tail = entry["screen_tail"]
        assert "Usage limit reached" in tail
        assert "SECRET-BEFORE" not in tail
        assert "SECRET-AFTER" not in tail

    async def test_the_window_after_the_match_is_a_few_hundred_characters(
        self, tmp_path: Path,
    ) -> None:
        """Text 340 characters after the match is outside the window (the cap
        alone would let it in when the window is widened: 200 before + match +
        340 is under 600)."""
        entry = await self._log_for(
            tmp_path,
            "a" * 400 + " Usage limit reached " + "b" * 340 + " FAR-AFTER " + "c" * 400,
            r"Usage limit reached",
        )
        assert "FAR-AFTER" not in entry["screen_tail"]
        assert entry["screen_tail"].endswith("b" * 100)

    async def test_a_very_long_match_is_cut_to_the_cap(self, tmp_path: Path) -> None:
        entry = await self._log_for(
            tmp_path, "Usage limit reached " + "x" * 3000, r"Usage limit reached x*",
        )
        assert len(entry["screen_tail"]) <= 600
        assert entry["screen_tail"].startswith("Usage limit reached")


class TestRotationNeverReplacesAnExistingFile:
    """A rotated transcript is claimed by name exclusively: two sessions of one
    name rotating at the same moment must not overwrite each other's copy."""

    @staticmethod
    def _concurrent_rotation_after_listing(
        monkeypatch: pytest.MonkeyPatch, directory: Path, name: str, content: str,
    ) -> None:
        """After the first listing of ``<name>.*`` (what rotation reads to pick
        its number), another session lands its copy under the number this
        rotation is about to use."""
        original = Path.glob
        state = {"done": False}

        def glob(self: Path, pattern: str, **kwargs: object):  # type: ignore[no-untyped-def]
            found = list(original(self, pattern, **kwargs))  # type: ignore[arg-type]
            if not state["done"] and pattern == f"{name}.*":
                state["done"] = True
                numbers = [int(p.name.rsplit(".", 1)[1]) for p in found]
                landed = directory / f"{name}.{max(numbers, default=0) + 1}"
                landed.write_text(content, encoding="utf-8")
            return iter(found)

        monkeypatch.setattr(Path, "glob", glob)

    def test_a_copy_that_lands_after_the_listing_is_not_overwritten(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        name = f"{session_name('job-1', 1, 1)}.log"
        log = tmp_path / name
        log.write_text("this rotation's evidence", encoding="utf-8")
        self._concurrent_rotation_after_listing(
            monkeypatch, tmp_path, name, "the other session's evidence",
        )

        rotate_earlier_session_evidence(log)

        assert (tmp_path / f"{name}.1").read_text(encoding="utf-8") == (
            "the other session's evidence"
        )
        assert (tmp_path / f"{name}.2").read_text(encoding="utf-8") == (
            "this rotation's evidence"
        )
        assert not log.exists()

    def test_the_claim_is_released_when_another_rotation_already_moved_the_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Both sessions listed, one moved the transcript away first: the other
        has nothing left to keep and leaves no empty placeholder behind."""
        name = f"{session_name('job-1', 1, 1)}.log"
        log = tmp_path / name
        log.write_text("evidence", encoding="utf-8")
        original = Path.glob

        def glob(self: Path, pattern: str, **kwargs: object):  # type: ignore[no-untyped-def]
            found = list(original(self, pattern, **kwargs))  # type: ignore[arg-type]
            if pattern == f"{name}.*" and log.exists():
                log.rename(tmp_path / f"{name}.1")
            return iter(found)

        monkeypatch.setattr(Path, "glob", glob)

        rotate_earlier_session_evidence(log)

        assert sorted(p.name for p in tmp_path.iterdir()) == [f"{name}.1"]
        assert (tmp_path / f"{name}.1").read_text(encoding="utf-8") == "evidence"


class TestOnlyPlainRotationNumbersCount:
    """A rotation number is an ASCII 1-9 followed by ASCII digits."""

    ODD_SUFFIXES = ["٣", "01", "0", "1x", "bak", "-1", "1.bak", "١٢"]

    def test_other_files_are_not_rotation_numbers_and_are_never_deleted(
        self, tmp_path: Path,
    ) -> None:
        name = f"{session_name('job-1', 1, 1)}.log"
        for suffix in self.ODD_SUFFIXES:
            (tmp_path / f"{name}.{suffix}").write_text(f"odd {suffix}", encoding="utf-8")
        log = tmp_path / name

        for generation in range(1, 8):
            log.write_text(f"generation {generation}", encoding="utf-8")
            rotate_earlier_session_evidence(log)

        for suffix in self.ODD_SUFFIXES:
            assert (tmp_path / f"{name}.{suffix}").read_text(encoding="utf-8") == (
                f"odd {suffix}"
            )
        kept = sorted(
            (p for p in tmp_path.glob(f"{name}.*") if p.name.rsplit(".", 1)[1].isascii()
             and p.name.rsplit(".", 1)[1] in {str(n) for n in range(1, 20)}),
            key=lambda p: int(p.name.rsplit(".", 1)[1]),
        )
        assert [p.read_text(encoding="utf-8") for p in kept] == [
            f"generation {g}" for g in range(3, 8)
        ]
        assert kept[0].name.endswith(".3")

    def test_the_first_rotation_is_number_one_beside_odd_names(
        self, tmp_path: Path,
    ) -> None:
        name = f"{session_name('job-1', 1, 1)}.log"
        (tmp_path / f"{name}.٣").write_text("arabic three", encoding="utf-8")
        (tmp_path / f"{name}.01").write_text("zero one", encoding="utf-8")
        log = tmp_path / name
        log.write_text("current", encoding="utf-8")

        rotate_earlier_session_evidence(log)

        assert (tmp_path / f"{name}.1").read_text(encoding="utf-8") == "current"

    def test_listing_ignores_the_same_odd_names(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """`mzt logs` and the dashboard stream list exactly the plain rotation
        numbers, not the look-alikes."""
        from marianne.core.log_sources import discover_job_log_sources
        from marianne.dashboard.routes.stream import _append_interactive_log_sources

        monkeypatch.setenv("HOME", str(tmp_path))
        log_dir = tmp_path / ".marianne" / "interactive-logs"
        log_dir.mkdir(parents=True)
        for name in (
            "mzt-alpha-s1-a1.log", "mzt-alpha-s1-a1.log.1", "mzt-alpha-s1-a1.log.12",
            "mzt-alpha-s1-a1.log.٣", "mzt-alpha-s1-a1.log.01", "mzt-alpha-s1-a1.log.0",
        ):
            (log_dir / name).write_text("screen\n")
        expected = ["mzt-alpha-s1-a1.log.1", "mzt-alpha-s1-a1.log.12", "mzt-alpha-s1-a1.log"]

        sources: list = []
        _append_interactive_log_sources(sources, set(), "alpha", _stream_state())
        assert [s.path.name for s in sources] == expected

        found = discover_job_log_sources(
            "alpha", _stream_state(), db_path=tmp_path / "missing.db",
            conductor_log_path=tmp_path / "missing-conductor.log",
            interactive_log_root=log_dir,
        )
        assert [s.path.name for s in found if s.kind == "interactive_transcript"] == expected


class TestLogNamesEveryKind:
    """The log line says which kind of provider error ended the sheet, for all
    four kinds the driver recognises (a kind the loop skipped would end as an
    ordinary stop with no evidence)."""

    @pytest.mark.parametrize(
        ("kind", "field"),
        [
            ("rate_limit", "rate_limit_screen_patterns"),
            ("auth", "auth_error_screen_patterns"),
            ("crash", "crash_screen_patterns"),
            ("capacity", "capacity_screen_patterns"),
        ],
    )
    async def test_each_kind_is_logged_with_its_pattern(
        self, tmp_path: Path, kind: str, field: str,
    ) -> None:
        pattern = r"ZEVIDENCE-WORDS"
        cfg = make_interactive_config(**{field: [pattern]})

        def screen() -> str:
            if any("Enter" in keys for keys in fake.sent_keys):
                return "Provider says: ZEVIDENCE-WORDS\n❯ \nstatus line\n0 tokens"
            return READY_SCREEN

        fake = FakeTmux([screen])
        with structlog.testing.capture_logs() as logs:
            result = await run_driver(fake, tmp_path, config=cfg)

        assert result.outcome == "provider_error"
        [entry] = [e for e in logs if e["event"] == "interactive_provider_error_screen"]
        assert entry["kind"] == kind
        assert entry["pattern"] == pattern
