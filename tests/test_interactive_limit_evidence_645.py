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

from pathlib import Path

import pytest
import structlog.testing

from marianne.execution.instruments.interactive import backend as backend_module
from marianne.execution.instruments.interactive.backend import (
    InteractiveCliBackend,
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
