"""Idle-based stale detection in the baton adapter (#349/#350/#352-v1/#198).

`StaleDetectionConfig.idle_timeout_seconds` / `check_interval_seconds` were
parsed + validated but never consumed (#349), and the `StaleCheck` handler only
escalated when the musician task was *dead* — an alive-but-idle process was
rescheduled every hardcoded 60s forever, blocking the pipeline until the
`sheet_timeout` net fired (#350).

A 4-model thinking-lab review converged on this design (archived at
~/lab-archives/2026-05-30-stale-detection-349-350):

* **Activity signal = workspace mtime poll** (Option 3). `sheet.workspace` is
  per-job, so observer-events (Option 1) and mtime-poll have identical
  (job-level) granularity — and mtime-poll is self-contained (no baton→observer
  coupling, no observer-availability false-positive) and trivially testable.
  Idle = ``now - max(newest_workspace_mtime, dispatch_time)``. True per-sheet
  granularity + pure-stdout activity are deferred to #352 (stdout streaming).
* **Escalation** (3 branches): dead → existing synthetic STALE inject;
  alive + enabled + idle≥timeout → mark+cancel; alive + enabled + not-idle →
  reschedule at ``check_interval_seconds``; alive + disabled → existing 60s
  reschedule (pure no-op path). The ``sheet_timeout + 60`` safety net is kept.
* **Kill sequence** (load-bearing, unanimous): set a per-sheet marker *before*
  ``task.cancel()`` and inject NO result in the handler; ``_on_musician_done``
  reads the marker → classifies the synthetic ``SheetAttemptResult`` as
  ``STALE`` (else ``CANCELLED``) — exactly one result, no double-fire.

Tests are deterministic: real ``tmp_path`` workspaces with ``os.utime``-backdated
mtimes drive idle calculation against the real wall clock (no sleeps, no
time-patching).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import structlog.testing

from marianne.core.config.execution import StaleDetectionConfig
from marianne.core.sheet import Sheet
from marianne.daemon.baton.adapter import BatonAdapter
from marianne.daemon.baton.events import SheetAttemptResult, StaleCheck
from marianne.daemon.baton.state import BatonSheetStatus

_KEY = ("j1", 1)


def _drain_sars(adapter: BatonAdapter) -> list[SheetAttemptResult]:
    """Drain the baton inbox and return only the SheetAttemptResults.

    The baton's StaleCheck logging path also enqueues internal events (e.g.
    DispatchRetry); the stale-detection contract is about the synthetic
    *result* events, so filter to those.
    """
    out: list[SheetAttemptResult] = []
    inbox = adapter.baton.inbox
    while not inbox.empty():
        ev = inbox.get_nowait()
        if isinstance(ev, SheetAttemptResult):
            out.append(ev)
    return out


def _stale_check(adapter: BatonAdapter) -> StaleCheck:
    return StaleCheck(
        job_id="j1",
        sheet_num=1,
        event_generation=adapter.baton.get_job_generation("j1"),
    )


def _make_sheet(workspace: Path) -> Sheet:
    return Sheet(
        num=1,
        movement=1,
        voice=None,
        voice_count=1,
        workspace=workspace,
        instrument_name="claude-code",
        prompt_template="test",
        timeout_seconds=600.0,
    )


def _backdate(workspace: Path, seconds_ago: float) -> None:
    """Backdate the workspace dir and every child so its newest mtime is old."""
    t = time.time() - seconds_ago
    for p in [workspace, *workspace.rglob("*")]:
        os.utime(p, (t, t))


async def _sleep_forever() -> None:
    await asyncio.sleep(3600)


def _alive_task() -> asyncio.Task[None]:
    return asyncio.create_task(_sleep_forever())


async def _cancel_and_collect(task: asyncio.Task[None]) -> None:
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def _setup(
    tmp_path: Path,
    *,
    enabled: bool,
    idle_timeout: float = 60.0,
    check_interval: float = 10.0,
) -> tuple[BatonAdapter, Path, list[tuple[float, object]]]:
    adapter = BatonAdapter()
    ws = tmp_path / "job-ws"
    ws.mkdir()
    sheet = _make_sheet(ws)
    adapter.register_job(
        "j1",
        [sheet],
        dependencies={},
        stale_detection=StaleDetectionConfig(
            enabled=enabled,
            idle_timeout_seconds=idle_timeout,
            check_interval_seconds=check_interval,
        ),
    )
    state = adapter.baton.get_sheet_state("j1", 1)
    assert state is not None
    state.status = BatonSheetStatus.DISPATCHED

    # Record (delay, event) for every timer schedule.
    scheduled: list[tuple[float, object]] = []
    orig = adapter._timer_wheel.schedule

    def _rec(delay: float, event: object) -> object:
        scheduled.append((delay, event))
        return orig(delay, event)  # type: ignore[arg-type]

    adapter._timer_wheel.schedule = _rec  # type: ignore[assignment]
    return adapter, ws, scheduled


class TestIdleCensusExcludesConductorWrites:
    """GH #413: the idle census must ignore what the conductor itself writes.

    Live case 2026-10-09: a hung opencode musician sat 78 min with zero
    writes while the baton logged 121 ``stale_check.dispatched`` lines and
    never struck, because ``.marianne-observer.jsonl`` (observer recorder,
    many appends a minute) and ``logs/marianne.log`` (a symlink to the daemon
    log, followed by ``Path.stat``) kept the workspace's newest mtime at
    "now".
    """

    def test_observer_jsonl_and_daemon_log_symlink_do_not_count(
        self, tmp_path: Path
    ) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "agent-output.md").write_text("x")
        _backdate(ws, 500.0)
        old = BatonAdapter._newest_workspace_mtime(ws)

        # Conductor-written artifacts, all fresh.
        (ws / ".marianne-observer.jsonl").write_text("{}\n")
        daemon_log = tmp_path / "conductor.log"
        daemon_log.write_text("fresh")
        (ws / "logs").mkdir()
        (ws / "logs" / "marianne.log").symlink_to(daemon_log)
        receipts = ws / ".marianne" / "context-receipts"
        receipts.mkdir(parents=True)
        (receipts / "sheet-0001.yaml").write_text("r")
        # Even a fresh symlink OUTSIDE the owned dirs must not import the
        # target's mtime.
        (ws / "latest.log").symlink_to(daemon_log)

        assert BatonAdapter._newest_workspace_mtime(ws) == old

    def test_musician_write_still_counts(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "a.txt").write_text("x")
        _backdate(ws, 500.0)
        old = BatonAdapter._newest_workspace_mtime(ws)
        (ws / "cycle-state").mkdir()
        (ws / "cycle-state" / "work.md").write_text("progress")
        assert BatonAdapter._newest_workspace_mtime(ws) > old

    async def test_idle_check_strikes_despite_fresh_conductor_files(
        self, tmp_path: Path
    ) -> None:
        """End to end through _handle_stale_check: alive-but-idle is deferred
        with a strike instead of being treated as active."""
        adapter, ws, _ = _setup(tmp_path, enabled=True, idle_timeout=60.0)
        (ws / "out.txt").write_text("x")
        _backdate(ws, 200.0)
        adapter._stale_dispatch_time[_KEY] = time.time() - 200.0
        (ws / ".marianne-observer.jsonl").write_text("{}\n")  # fresh
        task = _alive_task()
        adapter._active_tasks[_KEY] = task
        adapter._active_pids[_KEY] = (os.getpid(), os.getpid())  # alive

        await adapter._handle_stale_check(_stale_check(adapter))

        assert adapter._stale_idle_strikes.get(_KEY) == 1
        await _cancel_and_collect(task)


class _MidWalk:
    """Run ``action`` once, at the moment the walk lists a chosen directory.

    Installed over ``os.scandir``. Calls by file descriptor (``shutil.rmtree``
    makes them) never trigger. Deterministic: no thread and no sleep.
    """

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        trigger: Callable[[Path], bool],
        action: Callable[[Path], None],
    ) -> None:
        self._trigger = trigger
        self._action = action
        self._scandir = os.scandir
        self.fired_on: Path | None = None
        monkeypatch.setattr(os, "scandir", self._on_scandir)

    def _on_scandir(self, path: object = ".") -> object:
        if self.fired_on is None and isinstance(path, (str, os.PathLike)):
            listed = Path(os.fspath(path))
            if self._trigger(listed):
                self.fired_on = listed
                self._action(listed)
        return self._scandir(path)  # type: ignore[call-overload]


class _RacingScandir(_MidWalk):
    """Delete sibling directories mid-walk (GH #627).

    The first time a direct child of ``root`` is listed, every OTHER child
    directory of ``root`` is removed. The walk has already listed ``root`` by
    then, so it still holds the removed names and will try to descend into
    them: the same window a compiler or test runner opens many times a second
    in a job's scratch root. Correct for whichever sibling the walk happens
    to enter first.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
        siblings = [p for p in root.iterdir() if p.is_dir() and not p.is_symlink()]
        self.removed: list[Path] = []

        def remove_the_others(opened: Path) -> None:
            for sibling in siblings:
                if sibling != opened:
                    shutil.rmtree(sibling)
                    self.removed.append(sibling)

        super().__init__(monkeypatch, lambda opened: opened in siblings, remove_the_others)


def _interrupt_walk(monkeypatch: pytest.MonkeyPatch, root: Path, after: int = 1) -> list[Path]:
    """Make the census walk of ``root`` raise ``FileNotFoundError`` after
    ``after`` entries, as Python 3.11's ``Path.rglob`` does when a directory
    it has listed is removed before it is entered.

    Python 3.12 skips such a directory without raising, so a real deletion
    race cannot exercise the guard there; this does, on every version.
    Returns the list of entries the walk was given before it was cut short.
    """
    real = Path.rglob
    seen: list[Path] = []

    def cut_short(self: Path, pattern: str) -> Iterator[Path]:
        if self != root:
            yield from real(self, pattern)
            return
        for index, child in enumerate(real(self, pattern)):
            if index >= after:
                raise FileNotFoundError(2, "No such file or directory", str(child))
            seen.append(child)
            yield child

    monkeypatch.setattr(Path, "rglob", cut_short)
    return seen


def _churning_workspace(ws: Path) -> None:
    """Three sibling build directories, each with a nested file, all old."""
    for name in ("build-a", "build-b", "build-c"):
        (ws / ".marianne-scratch" / name / "deps").mkdir(parents=True)
        (ws / ".marianne-scratch" / name / "deps" / "unit.o").write_text("x")


class TestIdleCensusSurvivesAVanishingDirectory:
    """GH #627: the census walk is an activity signal and must never raise.

    The walk is the one main always had (``Path.rglob``). On Python 3.11 a
    directory removed under it raises ``FileNotFoundError`` from the walk; on
    3.12 the walk skips it. Either way nothing propagates: an error stops the
    walk and is reported to the caller with what was seen so far.

    Two kinds of test, because of that difference. The real-race tests delete
    directories mid-walk and hold on every Python. The interrupted-walk tests
    inject the error, so the guard is exercised on every Python too.

    Live case 2026-12-14: a sheet compiled in ``.marianne-scratch``. The
    census listed a directory, the compiler removed a child, and the descent
    raised ``FileNotFoundError`` out of ``_handle_stale_check``. That ended the
    baton loop and cancelled thirty running jobs.
    """

    def test_a_directory_removed_after_its_parent_was_listed_never_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The real race, on whatever Python runs this: two listed directories
        are gone before the walk can enter them."""
        ws = tmp_path / "ws"
        ws.mkdir()
        _churning_workspace(ws)
        _backdate(ws, 500.0)
        quiet = BatonAdapter._newest_workspace_mtime(ws)
        assert quiet > 0.0

        racing = _RacingScandir(monkeypatch, ws / ".marianne-scratch")

        newest, interrupted = BatonAdapter._workspace_census(ws)  # must not raise

        assert len(racing.removed) == 2
        assert not any(p.exists() for p in racing.removed)
        # 3.11 reports the walk as cut short; 3.12 skips the gap and finishes.
        assert interrupted is None or isinstance(interrupted, FileNotFoundError)
        assert newest >= quiet  # nothing seen was lost

    def test_an_interrupted_walk_reports_its_error_and_what_it_saw(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "a.txt").write_text("x")
        (ws / "b.txt").write_text("x")
        _backdate(ws, 500.0)
        whole, none = BatonAdapter._workspace_census(ws)
        assert none is None and whole > 0.0

        seen = _interrupt_walk(monkeypatch, ws, after=1)
        newest, interrupted = BatonAdapter._workspace_census(ws)

        assert isinstance(interrupted, FileNotFoundError)
        assert len(seen) == 1
        assert newest == seen[0].lstat().st_mtime  # the lower bound it had

    async def test_idle_by_an_interrupted_census_is_unknown_not_a_strike(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Everything the walk reached is old, and the walk was cut short.
        That is not evidence of idleness: no strike, no kill, the held strikes
        untouched, the cadence kept. A vanishing directory is ordinary during
        a build, so it is logged at info."""
        adapter, ws, scheduled = _setup(
            tmp_path, enabled=True, idle_timeout=60.0, check_interval=10.0
        )
        _churning_workspace(ws)
        _backdate(ws, _LONG_AGO)
        adapter._stale_dispatch_time[_KEY] = time.time() - _LONG_AGO
        adapter._stale_idle_strikes[_KEY] = 2  # one short of the kill
        task = _alive_task()
        adapter._active_tasks[_KEY] = task
        _musician_is_alive(adapter)
        _interrupt_walk(monkeypatch, ws, after=1)

        with structlog.testing.capture_logs() as logs:
            await adapter._handle_stale_check(_stale_check(adapter))

        assert [d for d, e in scheduled if isinstance(e, StaleCheck)] == [10.0]
        assert adapter._stale_idle_strikes[_KEY] == 2
        assert _KEY not in adapter._stale_markers
        assert not task.cancelled()
        events = [(e["event"], e["log_level"]) for e in logs if "census" in e["event"]]
        assert events == [("adapter.stale_check.census_interrupted", "info")]
        interrupted = next(e for e in logs if "census_interrupted" in e["event"])
        assert interrupted["extra"]["part"] == "workspace"
        assert interrupted["extra"]["error"].startswith("FileNotFoundError")
        await _cancel_and_collect(task)

    async def test_a_real_deletion_race_never_leaves_the_handler(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The incident itself, through the handler, on whatever Python runs
        this: the check returns and schedules exactly one next check."""
        adapter, ws, scheduled = _setup(
            tmp_path, enabled=True, idle_timeout=60.0, check_interval=10.0
        )
        _churning_workspace(ws)
        _backdate(ws, _LONG_AGO)
        adapter._stale_dispatch_time[_KEY] = time.time() - _LONG_AGO
        task = _alive_task()
        adapter._active_tasks[_KEY] = task
        _musician_is_alive(adapter)
        racing = _RacingScandir(monkeypatch, ws / ".marianne-scratch")

        await adapter._handle_stale_check(_stale_check(adapter))  # must not raise

        assert len(racing.removed) == 2
        assert [d for d, e in scheduled if isinstance(e, StaleCheck)] == [10.0]
        assert not task.cancelled()
        await _cancel_and_collect(task)

    async def test_the_same_idle_sheet_with_a_whole_census_is_struck(
        self, tmp_path: Path
    ) -> None:
        """The control for the test above: nothing vanishes, so the sheet is
        idle by a complete census and takes its third strike."""
        adapter, ws, scheduled = _setup(
            tmp_path, enabled=True, idle_timeout=60.0, check_interval=10.0
        )
        _churning_workspace(ws)
        _backdate(ws, _LONG_AGO)
        adapter._stale_dispatch_time[_KEY] = time.time() - _LONG_AGO
        adapter._stale_idle_strikes[_KEY] = 2
        task = _alive_task()
        adapter._active_tasks[_KEY] = task
        _musician_is_alive(adapter)

        await adapter._handle_stale_check(_stale_check(adapter))
        await asyncio.sleep(0)  # let the cancellation reach the task

        assert _KEY in adapter._stale_markers  # third strike: the backstop kill
        assert task.cancelled() or task.cancelling()
        await _cancel_and_collect(task)

    def test_a_workspace_removed_after_the_first_check_reads_as_no_activity(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "out.txt").write_text("x")
        # Remove the workspace as the walk opens it: after the existence
        # check, before the first listing.
        mid = _MidWalk(monkeypatch, lambda opened: opened == ws, shutil.rmtree)

        newest, interrupted = BatonAdapter._workspace_census(ws)  # must not raise
        assert newest == 0.0
        # 3.11 reports the listing failure; 3.12 treats the missing root as empty.
        assert interrupted is None or isinstance(interrupted, FileNotFoundError)
        assert mid.fired_on == ws and not ws.exists()
        assert BatonAdapter._workspace_census(ws) == (0.0, None)  # absent: not an error

    async def test_a_stale_check_on_a_churning_workspace_schedules_the_next_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """End to end through _handle_stale_check: it returns, the sheet is
        neither struck nor killed, and the idle cadence continues."""
        adapter, ws, scheduled = _setup(
            tmp_path, enabled=True, idle_timeout=_NEVER_IDLE, check_interval=10.0
        )
        _churning_workspace(ws)
        task = _alive_task()
        adapter._active_tasks[_KEY] = task
        adapter._active_pids[_KEY] = (os.getpid(), os.getpid())
        racing = _RacingScandir(monkeypatch, ws / ".marianne-scratch")

        await adapter._handle_stale_check(_stale_check(adapter))

        assert len(racing.removed) == 2
        assert [d for d, e in scheduled if isinstance(e, StaleCheck)] == [10.0]
        assert _KEY not in adapter._stale_markers
        assert _KEY not in adapter._stale_idle_strikes
        assert not task.cancelled()
        await _cancel_and_collect(task)

    def test_conductor_owned_names_are_skipped_only_at_the_top(
        self, tmp_path: Path
    ) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "out.txt").write_text("x")
        _backdate(ws, 500.0)
        old = BatonAdapter._newest_workspace_mtime(ws)

        (ws / "logs").mkdir()
        (ws / "logs" / "nested").mkdir()
        (ws / "logs" / "nested" / "conductor.txt").write_text("fresh")
        assert BatonAdapter._newest_workspace_mtime(ws) == old

        # A musician's own ``logs`` directory deeper in the tree is activity.
        (ws / "project").mkdir()
        (ws / "project" / "logs").mkdir()
        (ws / "project" / "logs" / "build.log").write_text("fresh")
        assert BatonAdapter._newest_workspace_mtime(ws) > old

    def test_a_symlinked_directory_is_neither_counted_nor_entered(
        self, tmp_path: Path
    ) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "out.txt").write_text("x")
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "fresh.txt").write_text("y")
        (ws / "link").symlink_to(outside, target_is_directory=True)
        t = time.time() - 500.0
        os.utime(ws / "out.txt", (t, t))

        assert BatonAdapter._newest_workspace_mtime(ws) == pytest.approx(t, abs=1e-3)

    def test_a_new_empty_directory_counts_as_activity(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "out.txt").write_text("x")
        _backdate(ws, 500.0)
        old = BatonAdapter._newest_workspace_mtime(ws)
        (ws / "cycle-state").mkdir()
        assert BatonAdapter._newest_workspace_mtime(ws) > old


# A path no filesystem call can resolve: ENAMETOOLONG for any user, with no
# state on disk (a mode-000 fixture would pass for root).
_UNRESOLVABLE = Path("/" + "/".join(["d" * 200] * 30))

class _Unprintable:
    """A score variable ``str()`` refuses.

    The live case is an integer past Python's int-to-str digit limit (what
    ``project_root: 0xfff…`` loads as); this stands in for it without
    depending on the interpreter's configured cap.
    """

    def __str__(self) -> str:
        raise ValueError("cannot be rendered")


_UNPRINTABLE = _Unprintable()

# Idle arithmetic that no clock step can flip: "idle" files are 20 years old,
# "active" files are stamped 20 years ahead, and a timeout nothing reaches.
_LONG_AGO = 20 * 365 * 86400.0
_NEVER_IDLE = 100 * 365 * 86400.0


def _stamp_ahead(path: Path) -> None:
    t = time.time() + _LONG_AGO
    os.utime(path, (t, t))


def _musician_is_alive(adapter: BatonAdapter) -> None:
    """Pin the subprocess probe to "alive" (no dependence on /proc)."""
    adapter._active_pids[_KEY] = (424242, 424242)
    adapter._process_is_alive = lambda pid: True  # type: ignore[assignment]


class TestStaleCheckPathsNeverRaise:
    """GH #627: nothing a stale check asks the filesystem may end the loop.

    The walk's ``is_dir`` pre-check and the watch-path resolver each raised on
    a path that cannot be resolved: Python 3.11 ``Path.is_dir`` returns False
    for a missing path or an embedded NUL, and raises for a name that is too
    long or a parent that cannot be searched. ``expanduser`` raises for an
    unknown user, and ``str`` of a score variable can raise too. Each is text
    a score author or a musician controls, evaluated on the baton loop.

    Detectors (red on main): the unresolvable root; the unresolvable,
    unknown-user and unrenderable watch paths; a valid watch path deciding
    idleness beside unusable ones; and the three census-failure tests. The
    NUL, file, FIFO and symlinked-root tests pass on main as well: they pin
    behaviour the rewrite must keep, they do not detect the defect.
    """

    def test_walk_of_an_unresolvable_root_reads_as_no_activity(self) -> None:
        newest, interrupted = BatonAdapter._workspace_census(_UNRESOLVABLE)
        assert newest == 0.0
        assert isinstance(interrupted, OSError)  # it could not be read, and says so
        assert BatonAdapter._newest_workspace_mtime(_UNRESOLVABLE) == 0.0

    def test_walk_of_a_root_with_an_embedded_nul_reads_as_no_activity(self) -> None:
        assert BatonAdapter._newest_workspace_mtime(Path("/tmp/a\0b")) == 0.0

    def test_walk_of_a_file_reads_as_no_activity(self, tmp_path: Path) -> None:
        target = tmp_path / "not-a-dir"
        target.write_text("x")
        assert BatonAdapter._newest_workspace_mtime(target) == 0.0

    def test_walk_follows_a_root_that_is_a_symlink_to_a_directory(
        self, tmp_path: Path
    ) -> None:
        real = tmp_path / "real"
        real.mkdir()
        (real / "out.txt").write_text("x")
        link = tmp_path / "link"
        link.symlink_to(real, target_is_directory=True)
        assert BatonAdapter._newest_workspace_mtime(link) == (
            BatonAdapter._newest_workspace_mtime(real)
        )
        assert BatonAdapter._newest_workspace_mtime(link) > 0.0

    @pytest.mark.parametrize(
        "bad",
        ["unresolvable", "~no-such-user-627/build", "/tmp/a\0b", "{{ project_root }}/build"],
    )
    def test_one_unusable_watch_path_is_skipped_and_the_rest_kept(
        self, tmp_path: Path, bad: str
    ) -> None:
        """Each kind alone, so each is judged for its own reason."""
        good = tmp_path / "project"
        good.mkdir()
        entry = str(_UNRESOLVABLE) if bad == "unresolvable" else bad
        cfg = StaleDetectionConfig(enabled=True, watch_paths=[entry, str(good)])
        sheet = _make_sheet(tmp_path / "ws")
        if "project_root" in bad:
            sheet.variables["project_root"] = _UNPRINTABLE
        assert BatonAdapter._stale_watch_dirs(cfg, sheet) == [good]

    async def test_a_valid_watch_path_among_unusable_ones_still_decides_idleness(
        self, tmp_path: Path
    ) -> None:
        """The resolver ran and kept the usable root: its write is why the
        sheet is not struck. The same sheet without that root is struck."""
        struck: dict[bool, int | None] = {}
        for with_valid in (True, False):
            case = tmp_path / ("with" if with_valid else "without")
            case.mkdir()
            adapter, ws, scheduled = _setup(
                case, enabled=True, idle_timeout=60.0, check_interval=10.0
            )
            (ws / "out.txt").write_text("x")
            _backdate(ws, _LONG_AGO)
            project = ws.parent / "project"
            project.mkdir()
            (project / "built.o").write_text("x")
            _stamp_ahead(project / "built.o")
            paths = [str(_UNRESOLVABLE), "~no-such-user-627/build"]
            if with_valid:
                paths.append(str(project))
            adapter._stale_configs["j1"] = adapter._stale_configs["j1"].model_copy(
                update={"watch_paths": paths}
            )
            adapter._stale_dispatch_time[_KEY] = time.time() - _LONG_AGO
            task = _alive_task()
            adapter._active_tasks[_KEY] = task
            _musician_is_alive(adapter)

            await adapter._handle_stale_check(_stale_check(adapter))

            struck[with_valid] = adapter._stale_idle_strikes.get(_KEY)
            assert [d for d, e in scheduled if isinstance(e, StaleCheck)] == [10.0]
            assert not task.cancelled()
            await _cancel_and_collect(task)
        assert struck == {True: None, False: 1}

    async def test_idle_with_an_unreadable_census_is_unknown_and_decides_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Nothing readable shows activity and the census raised: idleness is
        unknown. The failure is reported with its traceback, the strike count
        is left exactly as it was, nothing is killed, and the cadence goes on."""
        adapter, ws, scheduled = _setup(
            tmp_path, enabled=True, idle_timeout=60.0, check_interval=10.0
        )
        adapter._stale_dispatch_time[_KEY] = time.time() - _LONG_AGO
        adapter._stale_idle_strikes[_KEY] = 2  # one short of the kill
        task = _alive_task()
        adapter._active_tasks[_KEY] = task
        _musician_is_alive(adapter)

        def broken(_root: Path) -> tuple[float, OSError | None]:
            raise RuntimeError("census exploded")

        monkeypatch.setattr(BatonAdapter, "_workspace_census", staticmethod(broken))
        with structlog.testing.capture_logs() as logs:
            await adapter._handle_stale_check(_stale_check(adapter))

        assert [d for d, e in scheduled if isinstance(e, StaleCheck)] == [10.0]
        assert adapter._stale_idle_strikes[_KEY] == 2
        assert _KEY not in adapter._stale_markers
        assert not task.cancelled()
        failed = [e for e in logs if e["event"] == "adapter.stale_check.census_failed"]
        assert len(failed) == 1
        assert failed[0]["log_level"] == "error"
        assert failed[0]["exc_info"] is True
        assert failed[0]["extra"]["part"] == "workspace"
        await _cancel_and_collect(task)

    @pytest.mark.parametrize("broken_part", ["watched_root", "watch_paths"])
    async def test_activity_in_a_readable_part_counts_when_another_part_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken_part: str
    ) -> None:
        """The workspace shows a fresh write; a watched root (or the watch-path
        resolver) raises. The sheet is active: its strikes are reset, exactly
        as if the failing part were absent, and the failure is still reported."""
        adapter, ws, scheduled = _setup(
            tmp_path, enabled=True, idle_timeout=60.0, check_interval=10.0
        )
        (ws / "out.txt").write_text("x")
        _stamp_ahead(ws / "out.txt")
        project = tmp_path / "project"
        project.mkdir()
        adapter._stale_configs["j1"] = adapter._stale_configs["j1"].model_copy(
            update={"watch_paths": [str(project)]}
        )
        adapter._stale_dispatch_time[_KEY] = time.time() - _LONG_AGO
        adapter._stale_idle_strikes[_KEY] = 2
        task = _alive_task()
        adapter._active_tasks[_KEY] = task
        _musician_is_alive(adapter)

        if broken_part == "watched_root":
            real = BatonAdapter._workspace_census

            def walk(root: Path) -> tuple[float, OSError | None]:
                if root == project:
                    raise RuntimeError("watched root exploded")
                return real(root)

            monkeypatch.setattr(BatonAdapter, "_workspace_census", staticmethod(walk))
        else:

            def resolver(*_args: object) -> list[Path]:
                raise RuntimeError("resolver exploded")

            monkeypatch.setattr(BatonAdapter, "_stale_watch_dirs", staticmethod(resolver))

        with structlog.testing.capture_logs() as logs:
            await adapter._handle_stale_check(_stale_check(adapter))

        assert [d for d, e in scheduled if isinstance(e, StaleCheck)] == [10.0]
        assert _KEY not in adapter._stale_idle_strikes  # reset: the sheet is active
        assert _KEY not in adapter._stale_markers
        assert not task.cancelled()
        failed = [e for e in logs if e["event"] == "adapter.stale_check.census_failed"]
        assert len(failed) == 1 and failed[0]["exc_info"] is True
        await _cancel_and_collect(task)

    async def test_a_resolver_that_fails_while_being_iterated_is_caught(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The watch-path result is consumed inside the guard: a resolver that
        yields one root and then raises is reported as ``watch_paths`` and the
        check goes on, exactly like one that raises at once."""
        adapter, ws, scheduled = _setup(
            tmp_path, enabled=True, idle_timeout=60.0, check_interval=10.0
        )
        (ws / "out.txt").write_text("x")
        _stamp_ahead(ws / "out.txt")
        project = tmp_path / "project"
        project.mkdir()
        adapter._stale_dispatch_time[_KEY] = time.time() - _LONG_AGO
        task = _alive_task()
        adapter._active_tasks[_KEY] = task
        _musician_is_alive(adapter)

        def lazy(*_args: object) -> Iterator[Path]:
            yield project
            raise RuntimeError("resolver exploded lazily")

        monkeypatch.setattr(BatonAdapter, "_stale_watch_dirs", staticmethod(lazy))
        with structlog.testing.capture_logs() as logs:
            await adapter._handle_stale_check(_stale_check(adapter))

        assert [d for d, e in scheduled if isinstance(e, StaleCheck)] == [10.0]
        failed = [e for e in logs if e["event"] == "adapter.stale_check.census_failed"]
        assert [e["extra"]["part"] for e in failed] == ["watch_paths"]
        assert not task.cancelled()
        await _cancel_and_collect(task)

    async def test_a_failing_watched_root_does_not_hide_a_later_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two watched roots: the first raises, the second holds a fresh
        write. The second is still read, so the sheet is active."""
        adapter, ws, scheduled = _setup(
            tmp_path, enabled=True, idle_timeout=60.0, check_interval=10.0
        )
        (ws / "out.txt").write_text("x")
        _backdate(ws, _LONG_AGO)
        first = tmp_path / "first"
        first.mkdir()
        second = tmp_path / "second"
        second.mkdir()
        (second / "built.o").write_text("x")
        _stamp_ahead(second / "built.o")
        adapter._stale_configs["j1"] = adapter._stale_configs["j1"].model_copy(
            update={"watch_paths": [str(first), str(second)]}
        )
        adapter._stale_dispatch_time[_KEY] = time.time() - _LONG_AGO
        adapter._stale_idle_strikes[_KEY] = 2
        task = _alive_task()
        adapter._active_tasks[_KEY] = task
        _musician_is_alive(adapter)
        real = BatonAdapter._workspace_census

        def walk(root: Path) -> tuple[float, OSError | None]:
            if root == first:
                raise RuntimeError("first watched root exploded")
            return real(root)

        monkeypatch.setattr(BatonAdapter, "_workspace_census", staticmethod(walk))
        with structlog.testing.capture_logs() as logs:
            await adapter._handle_stale_check(_stale_check(adapter))

        assert [d for d, e in scheduled if isinstance(e, StaleCheck)] == [10.0]
        assert _KEY not in adapter._stale_idle_strikes
        assert not task.cancelled()
        failed = [e for e in logs if e["event"] == "adapter.stale_check.census_failed"]
        assert [e["extra"]["part"] for e in failed] == ["watch_paths[0]"]
        await _cancel_and_collect(task)

    async def test_a_watched_directory_created_during_the_workspace_walk_is_seen(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The workspace is walked before the watch paths are resolved: a
        watched directory the musician creates meanwhile still counts."""
        adapter, ws, scheduled = _setup(
            tmp_path, enabled=True, idle_timeout=60.0, check_interval=10.0
        )
        (ws / "out.txt").write_text("x")
        _backdate(ws, _LONG_AGO)
        project = tmp_path / "project"  # does not exist yet
        adapter._stale_configs["j1"] = adapter._stale_configs["j1"].model_copy(
            update={"watch_paths": [str(project)]}
        )
        adapter._stale_dispatch_time[_KEY] = time.time() - _LONG_AGO
        task = _alive_task()
        adapter._active_tasks[_KEY] = task
        _musician_is_alive(adapter)
        real = BatonAdapter._workspace_census

        def walk(root: Path) -> tuple[float, OSError | None]:
            result = real(root)
            if root == ws and not project.exists():
                project.mkdir()
                (project / "built.o").write_text("x")
                _stamp_ahead(project / "built.o")
            return result

        monkeypatch.setattr(BatonAdapter, "_workspace_census", staticmethod(walk))
        await adapter._handle_stale_check(_stale_check(adapter))

        assert project.is_dir()
        assert [d for d, e in scheduled if isinstance(e, StaleCheck)] == [10.0]
        assert _KEY not in adapter._stale_idle_strikes  # active, not struck
        assert not task.cancelled()
        await _cancel_and_collect(task)

    @pytest.mark.timeout(20)
    def test_walk_of_a_fifo_returns_without_blocking(self, tmp_path: Path) -> None:
        fifo = tmp_path / "pipe"
        os.mkfifo(fifo)
        assert BatonAdapter._newest_workspace_mtime(fifo) == 0.0


class TestIdleEscalation:
    async def test_idle_fires_after_timeout(self, tmp_path: Path) -> None:
        adapter, ws, _ = _setup(tmp_path, enabled=True, idle_timeout=60.0)
        (ws / "out.txt").write_text("x")
        _backdate(ws, 200.0)  # last activity 200s ago > 60s timeout
        adapter._stale_dispatch_time[_KEY] = time.time() - 200.0
        task = _alive_task()
        adapter._active_tasks[_KEY] = task
        # #344: a kill now requires the subprocess to be DEAD (idle + alive is
        # deferred). Model a dead subprocess so the idle→STALE kill still fires.
        adapter._active_pids[_KEY] = (123, 123)
        adapter._process_is_alive = lambda pid: False  # type: ignore[assignment]

        await adapter._handle_stale_check(_stale_check(adapter))

        assert _KEY in adapter._stale_markers
        await _cancel_and_collect(task)  # let cancellation settle
        assert task.cancelled()

    async def test_idle_cancel_injects_exactly_one_stale_result(
        self, tmp_path: Path
    ) -> None:
        adapter, ws, _ = _setup(tmp_path, enabled=True, idle_timeout=30.0)
        _backdate(ws, 100.0)
        adapter._stale_dispatch_time[_KEY] = time.time() - 100.0
        task = _alive_task()
        adapter._active_tasks[_KEY] = task
        # #344: dead subprocess → idle kill fires (alive would defer).
        adapter._active_pids[_KEY] = (123, 123)
        adapter._process_is_alive = lambda pid: False  # type: ignore[assignment]

        await adapter._handle_stale_check(_stale_check(adapter))
        await _cancel_and_collect(task)

        # done-callback (normally wired via add_done_callback) injects the result
        adapter._on_musician_done("j1", 1, task)

        sars = _drain_sars(adapter)
        assert len(sars) == 1  # exactly one synthetic result — no double-fire
        sar = sars[0]
        assert sar.error_classification == "STALE"
        assert sar.execution_success is False
        assert sar.job_id == "j1"
        assert sar.sheet_num == 1
        assert _KEY not in adapter._stale_markers  # marker consumed

    async def test_activity_resets_idle_clock(self, tmp_path: Path) -> None:
        adapter, ws, scheduled = _setup(
            tmp_path, enabled=True, idle_timeout=60.0, check_interval=10.0
        )
        adapter._stale_dispatch_time[_KEY] = time.time() - 200.0
        # Fresh write → newest mtime is ~now → not idle.
        (ws / "fresh.txt").write_text("progress")
        task = _alive_task()
        adapter._active_tasks[_KEY] = task

        await adapter._handle_stale_check(_stale_check(adapter))

        assert _KEY not in adapter._stale_markers
        assert not task.cancelled()
        # Rescheduled at check_interval_seconds (not the hardcoded 60s).
        stale_delays = [d for d, e in scheduled if isinstance(e, StaleCheck)]
        assert 10.0 in stale_delays
        await _cancel_and_collect(task)

    async def test_busy_sheet_never_killed(self, tmp_path: Path) -> None:
        adapter, ws, _ = _setup(
            tmp_path, enabled=True, idle_timeout=10.0, check_interval=2.0
        )
        adapter._stale_dispatch_time[_KEY] = time.time()
        task = _alive_task()
        adapter._active_tasks[_KEY] = task

        for i in range(5):
            (ws / f"step-{i}.txt").write_text(str(i))  # fresh activity each cycle
            await adapter._handle_stale_check(_stale_check(adapter))
            assert not task.cancelled()

        assert _KEY not in adapter._stale_markers
        await _cancel_and_collect(task)


class TestDisabledIsNoOp:
    async def test_disabled_never_kills_and_reschedules_60s(
        self, tmp_path: Path
    ) -> None:
        adapter, ws, scheduled = _setup(tmp_path, enabled=False)
        _backdate(ws, 9999.0)  # extremely idle
        adapter._stale_dispatch_time[_KEY] = time.time() - 9999.0
        task = _alive_task()
        adapter._active_tasks[_KEY] = task

        await adapter._handle_stale_check(_stale_check(adapter))

        assert _KEY not in adapter._stale_markers
        assert not task.cancelled()
        # Legacy behavior preserved: reschedule at the hardcoded 60s.
        stale_delays = [d for d, e in scheduled if isinstance(e, StaleCheck)]
        assert 60.0 in stale_delays
        await _cancel_and_collect(task)

    async def test_no_stale_config_defaults_to_disabled(self, tmp_path: Path) -> None:
        """A job registered without stale_detection behaves as before (no-op)."""
        adapter = BatonAdapter()
        ws = tmp_path / "ws"
        ws.mkdir()
        adapter.register_job("j1", [_make_sheet(ws)], dependencies={})
        state = adapter.baton.get_sheet_state("j1", 1)
        assert state is not None
        state.status = BatonSheetStatus.DISPATCHED
        _backdate(ws, 9999.0)
        task = _alive_task()
        adapter._active_tasks[_KEY] = task

        await adapter._handle_stale_check(_stale_check(adapter))

        assert not task.cancelled()
        assert _KEY not in adapter._stale_markers
        await _cancel_and_collect(task)


class TestKillSequenceClassification:
    async def test_plain_cancel_is_classified_cancelled(
        self, tmp_path: Path
    ) -> None:
        """A cancellation with no stale marker keeps the existing CANCELLED path."""
        adapter, _, _ = _setup(tmp_path, enabled=True)
        task = _alive_task()
        adapter._active_tasks[_KEY] = task
        await _cancel_and_collect(task)

        adapter._on_musician_done("j1", 1, task)

        sars = _drain_sars(adapter)
        assert len(sars) == 1
        assert sars[0].error_classification == "CANCELLED"

    async def test_dead_task_path_preserved(self, tmp_path: Path) -> None:
        """No live task + DISPATCHED state → existing dead→STALE injection."""
        adapter, _, _ = _setup(tmp_path, enabled=True)
        # No entry in _active_tasks → task is None (dead).
        await adapter._handle_stale_check(_stale_check(adapter))

        sars = _drain_sars(adapter)
        assert len(sars) == 1
        assert sars[0].error_classification == "STALE"


class TestInitialScheduling:
    async def test_enabled_schedules_idle_check_and_dispatch_time(
        self, tmp_path: Path
    ) -> None:
        adapter, _ws, scheduled = _setup(
            tmp_path, enabled=True, idle_timeout=300.0, check_interval=30.0
        )
        adapter._schedule_stale_detection("j1", 1)

        delays = [d for d, e in scheduled if isinstance(e, StaleCheck)]
        # Idle cadence at check_interval AND the sheet_timeout+60 safety net.
        assert 30.0 in delays
        assert 660.0 in delays  # 600s sheet timeout + 60s buffer
        assert _KEY in adapter._stale_dispatch_time

    async def test_disabled_schedules_only_safety_net(self, tmp_path: Path) -> None:
        adapter, _ws, scheduled = _setup(tmp_path, enabled=False)
        adapter._schedule_stale_detection("j1", 1)

        delays = [d for d, e in scheduled if isinstance(e, StaleCheck)]
        assert delays == [660.0]  # only sheet_timeout + 60, no idle cadence
        assert _KEY not in adapter._stale_dispatch_time
