"""GH #624 — the baton event loop survives one handler exception.

On main (``47bc025a``) ``BatonAdapter.run()`` guards the whole event loop with a
single ``except asyncio.CancelledError``. Any other exception raised while ONE
event is handled leaves the loop, runs the ``finally`` (which sets
``_shutdown_event`` and logs ``adapter.stopped`` at info), and ends the task.
Every in-flight job is then cancelled and recorded as an ordinary operator
cancellation, nothing dispatches for the rest of the process life, and
``mzt conductor-status`` keeps printing ``Ready · Accepting work``.

Three behaviours are pinned here:

1. an exception in one event's handler is logged at error with its traceback
   and the event type, and the loop goes on to the next event — bounded, so a
   handler that fails the same way repeatedly does not spin;
2. an unrequested loop end is logged at error and makes readiness false, with
   the reason rendered by ``mzt conductor-status``;
3. jobs cancelled by that fault record the cause, and ``mzt resume`` refuses
   instead of accepting and re-cancelling.

Rules this file follows, each forced by a fact about main:

- The fault is injected at an UNGUARDED handler (``_handle_stale_check``). The
  rate-limit reporter is individually fail-open and pinned so by
  ``tests/test_cross_job_rate_reporting_206.py``; a fault there survives on
  main and proves nothing.
- Tests coordinate on tasks and events, never on time.
- Log capture uses the rendering idiom (``format_exc_info`` + ``JSONRenderer``).
  ``structlog.testing.capture_logs`` keeps ``exc_info: True`` as a boolean, so
  it can prove a handler ASKED for a traceback but never that one was
  rendered. An unrelated ERROR (``adapter.dispatch.no_backend_pool``) exists
  on a bare adapter with no fault, so no test asserts "some error was logged";
  each selects its record by event name.
- A red test must fail on main at ITS OWN assertion, not with ``AttributeError``
  for something that does not exist there. New state is read through
  ``getattr`` in the tests that are red on main.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import structlog
import typer

from marianne.core.sheet import Sheet
from marianne.daemon.baton import adapter as adapter_mod
from marianne.daemon.baton.adapter import BatonAdapter
from marianne.daemon.baton.events import FermataCheck, RateLimitHit, ShutdownRequested, StaleCheck
from marianne.daemon.manager import DaemonJobStatus, JobManager, JobMeta

# ---------------------------------------------------------------------------
# Log capture
# ---------------------------------------------------------------------------


@pytest.fixture
def rendered_logs(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """Capture marianne log records with their tracebacks rendered to text.

    Yields the live list of parsed records, so everything logged so far is
    readable while the task under test is still running.
    """
    structlog.configure(
        processors=[structlog.processors.format_exc_info, structlog.processors.JSONRenderer()],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )
    # INFO, never DEBUG at root: DEBUG floods the capture with aiosqlite SQL.
    caplog.set_level(logging.INFO)
    parsed: list[dict[str, Any]] = []

    class _Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            try:
                payload = json.loads(record.getMessage())
            except (TypeError, ValueError):
                return  # plain stdlib text, not a structlog record
            payload["_level"] = record.levelno
            parsed.append(payload)

    collector = _Collector(level=logging.INFO)
    root = logging.getLogger()
    root.addHandler(collector)
    try:
        yield parsed
    finally:
        root.removeHandler(collector)


def _events(logs: list[dict[str, Any]], event: str) -> list[dict[str, Any]]:
    return [entry for entry in logs if entry.get("event") == event]


def _threshold() -> int:
    """The skip bound, read defensively so a red test fails at its own assertion."""
    return getattr(adapter_mod, "_HANDLER_FAILURE_SKIP_THRESHOLD", 8)


def _says(text: str, phrase: str) -> bool:
    """Does the operator-facing ``text`` contain ``phrase``?

    Case-insensitive on purpose: these phrases are pinned so the operator is
    TOLD the thing, and a phrase that begins a sentence is capitalised. Pinning
    the case pinned where a phrase happened to sit, not what it says.
    """
    return phrase.casefold() in text.casefold()


# ---------------------------------------------------------------------------
# Adapter-loop driver
# ---------------------------------------------------------------------------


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


def _stale(job_id: str = "j1") -> StaleCheck:
    return StaleCheck(job_id=job_id, sheet_num=1)


def _hit(job_id: str = "j1", instrument: str = "claude-code") -> RateLimitHit:
    return RateLimitHit(instrument=instrument, wait_seconds=60.0, job_id=job_id, sheet_num=1)


class _LoopDriver:
    """Drives the real ``BatonAdapter.run()`` as a task, without a clock.

    "Still running" is established by letting the event loop turn until the
    inbox has drained, then reading the task; "ended" by reading the task.
    """

    def __init__(self, adapter: BatonAdapter) -> None:
        self.adapter = adapter
        self.task: asyncio.Task[None] | None = None
        self._reap: list[asyncio.Task[None]] = []
        # Every task this driver starts is reaped when the test ends. Without
        # that, a loop that DIED leaves a finished task holding an exception,
        # and pytest's asyncio teardown retrieves it and reports the OSError
        # against whatever line the test last awaited — a test then fails for
        # a reason that is not its assertion. Reaping here is what lets a red
        # test fail at its own `assert`.
        _LOOP_TASKS_TO_REAP.append(self._reap)

    def enqueue(self, *events: Any) -> None:
        for event in events:
            self.adapter.baton.inbox.put_nowait(event)

    def start(self) -> asyncio.Task[None]:
        """NOT a coroutine: never ``await`` the returned task. Awaiting it is
        awaiting the loop, so a loop that dies raises its exception into the
        test body instead of failing the test's own assertion."""
        self.task = asyncio.create_task(self.adapter.run(), name="baton-loop")
        self._reap.append(self.task)
        return self.task

    async def drain(self, rounds: int = 40) -> None:
        """Let the loop turn until the inbox is empty and the loop is idle.

        The loop takes one event per iteration and awaits the inbox between
        them; ``sleep(0)`` lets each queued iteration run to completion.

        On main the loop DIES on the first failing event, so the inbox never
        drains; that is reported by the test's own assertion afterwards, so
        this returns (it does not fail) once the loop task has ended.
        """
        for _ in range(rounds):
            await asyncio.sleep(0)
            if self.task is not None and self.task.done():
                return
            if self.adapter.baton.inbox.qsize() == 0:
                await asyncio.sleep(0)
                return
        pytest.fail("the loop did not drain its inbox")

    @property
    def done(self) -> bool:
        assert self.task is not None
        return self.task.done()

    async def until_done(self, rounds: int = 400) -> None:
        """Let the loop turn until the task has ended on its own."""
        assert self.task is not None
        for _ in range(rounds):
            await asyncio.sleep(0)
            if self.task.done():
                return
        pytest.fail("the loop task did not end")

    async def finish(self) -> BaseException | None:
        """Cancel the task if it is still running; return what it holds.

        Never raises what the task holds: a dead loop is an observation for
        the caller's assertion, not an exception in the test body.
        """
        assert self.task is not None
        if not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.task.cancelled():
            return asyncio.CancelledError()
        exc = self.task.exception()
        assert exc is None or isinstance(exc, BaseException)
        return exc


_LOOP_TASKS_TO_REAP: list[list[asyncio.Task[None]]] = []


@pytest.fixture(autouse=True)
async def _reap_loop_tasks() -> AsyncIterator[None]:
    """Retrieve or cancel every loop task a test started, before pytest does."""
    _LOOP_TASKS_TO_REAP.clear()
    yield
    for group in _LOOP_TASKS_TO_REAP:
        for task in group:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    _LOOP_TASKS_TO_REAP.clear()


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    path = tmp_path / "ws"
    path.mkdir()
    return path


@pytest.fixture
def stale_raiser(ws: Path):
    """A bare adapter whose StaleCheck handler raises a realistic fault.

    ``fails_first`` limits how many of the first StaleCheck events raise; the
    rest are handled normally. ``None`` (default) raises every time.
    ``succeeds_at`` names call numbers (1-based) that are handled NORMALLY
    instead of raising — a handler that recovers, then fails again.
    """

    def build(
        *,
        fails_first: int | None = None,
        succeeds_at: tuple[int, ...] = (),
    ) -> tuple[BatonAdapter, list[str]]:
        adapter = BatonAdapter()
        adapter.register_job("j1", [_make_sheet(ws)], dependencies={})
        calls: list[str] = []

        async def raising_stale(event: StaleCheck) -> None:
            calls.append("StaleCheck")
            call_number = len(calls)
            if call_number in succeeds_at:
                return
            if fails_first is None or call_number <= fails_first:
                raise OSError(5, "Input/output error", "watched-dir-vanished")

        # An UNGUARDED handler: the injection seam the issue itself names.
        adapter._handle_stale_check = raising_stale  # type: ignore[method-assign]
        return adapter, calls

    return build


# ===========================================================================
# Behaviour 1 — the loop survives one handler exception
# ===========================================================================


class TestHandlerExceptionSurvives:
    async def test_handler_exception_is_logged_with_traceback_and_event_type(
        self, stale_raiser, rendered_logs: list[dict[str, Any]]
    ) -> None:
        adapter, _ = stale_raiser()
        driver = _LoopDriver(adapter)
        driver.enqueue(_stale(), ShutdownRequested(graceful=False))
        driver.start()
        await driver.until_done()

        failures = _events(rendered_logs, "adapter.event_handler_failed")
        assert failures, "no adapter.event_handler_failed record was logged"
        record = failures[0]
        assert record["_level"] == logging.ERROR
        assert record.get("event_type") == "StaleCheck"
        assert "OSError" in (record.get("exception") or "")
        assert "watched-dir-vanished" in (record.get("exception") or "")

    async def test_loop_processes_later_events_after_handler_exception(self, stale_raiser) -> None:
        adapter, _ = stale_raiser()
        driver = _LoopDriver(adapter)
        # The witness: a later event the loop only reaches if it survived.
        driver.enqueue(_stale(), ShutdownRequested(graceful=False))
        driver.start()
        await driver.until_done()

        held = await driver.finish()
        assert held is None, f"the loop ended by escaping {held!r}"
        assert adapter.baton._shutting_down is True, "the witness was never handled"

    async def test_loop_task_does_not_end_on_handler_exception(self, stale_raiser) -> None:
        adapter, _ = stale_raiser()
        driver = _LoopDriver(adapter)
        driver.enqueue(_stale())
        driver.start()
        await driver.drain()

        # On main the task is done() here, holding the OSError.
        assert driver.done is False, "the loop task ended without a shutdown request"
        assert getattr(adapter, "loop_fault", None) is None
        assert isinstance(await driver.finish(), asyncio.CancelledError)

    async def test_state_from_a_healthy_event_is_persisted_after_a_failed_one(
        self, stale_raiser
    ) -> None:
        """After a failed event, the NEXT event's post-event cycle still runs.

        The plan's D2: the failed event's own bookkeeping is skipped (its state
        is of unknown consistency), and the next event runs the full cycle.
        This pins the second half — the cycle is not lost for good.
        """
        adapter, _ = stale_raiser()
        persisted: list[str] = []
        adapter._persist_callback = persisted.append  # type: ignore[assignment]
        # The loop's INITIAL dispatch persists every dirty job before any event
        # is handled (that is true on main too), so start with the failing
        # event NOT yet queued, let that initial persist happen, then clear the
        # record: only the healthy event's persist may put "j1" back.
        driver = _LoopDriver(adapter)
        driver.start()
        await driver.drain()
        persisted.clear()

        driver.enqueue(_stale(), _hit(), ShutdownRequested(graceful=False))
        await driver.drain()

        assert "j1" in persisted, (  # noqa: SIM300 — reads as the sentence it checks
            "state changed by the healthy event was never persisted: the loop"
            " died on the failed event"
        )
        await driver.finish()

    async def test_repeated_handler_failure_is_logged_every_time_and_bounded(
        self, stale_raiser, rendered_logs: list[dict[str, Any]]
    ) -> None:
        """A handler failing the same way repeatedly is invoked a BOUNDED number of times.

        The bound is ``threshold + 1`` invocations: the (threshold + 1)th is
        the handler's one chance to recover, so it is still invoked. Every
        event after it is logged at warning and never reaches the handler.
        Nothing is quiet — each of the 40 occurrences produces a record.
        """
        threshold = _threshold()
        invoked_bound = threshold + 1
        total = 40
        adapter, calls = stale_raiser()
        driver = _LoopDriver(adapter)
        driver.enqueue(*[_stale() for _ in range(total)], ShutdownRequested(graceful=False))
        driver.start()
        await driver.drain()

        failures = _events(rendered_logs, "adapter.event_handler_failed")
        skipped = _events(rendered_logs, "adapter.event_handler_skipped")
        # Bounded: the handler stops being retried for that event type …
        assert len(calls) == invoked_bound, (
            f"a handler failing the same way {total} times was invoked {len(calls)}"
            f" times (expected the bound, {invoked_bound})"
        )
        # … and never quiet: every occurrence is logged, as a failure or a skip.
        assert len(failures) == invoked_bound, (
            f"{len(failures)} adapter.event_handler_failed records, expected {invoked_bound}"
        )
        assert len(skipped) == total - invoked_bound, (
            f"{len(skipped)} adapter.event_handler_skipped records,"
            f" expected {total - invoked_bound}"
        )
        # Each record carries the running count, so the trend is visible.
        assert [entry.get("consecutive_failures") for entry in failures] == list(
            range(1, invoked_bound + 1)
        )
        assert [entry.get("consecutive_failures") for entry in skipped] == list(
            range(invoked_bound + 1, total + 1)
        )
        assert all(entry["_level"] == logging.ERROR for entry in failures)
        assert all(entry["_level"] == logging.WARNING for entry in skipped)
        await driver.finish()

    async def test_failure_counter_resets_after_a_successful_event(
        self, stale_raiser, rendered_logs: list[dict[str, Any]]
    ) -> None:
        """A SUCCESS of the failing handler type clears ITS OWN bound.

        Discriminating on purpose: the bound is reached first (so a skip is
        due), then the same handler succeeds once, then it fails again. Those
        later failures must be INVOKED — the success of this very handler
        type is evidence it recovered. (A success of some OTHER event type is
        not: see the next test.)
        """
        threshold = _threshold()
        recover_at = threshold + 1  # the (threshold + 1)th invocation is the one still allowed
        adapter, calls = stale_raiser(succeeds_at=(recover_at,))
        driver = _LoopDriver(adapter)
        # `threshold` failures reach the bound; the next StaleCheck is the
        # handler's chance to recover and it SUCCEEDS; then two more failures
        # must be invoked again, because the bound was cleared.
        later = 2
        driver.enqueue(
            *[_stale() for _ in range(recover_at + later)],
            ShutdownRequested(graceful=False),
        )
        driver.start()
        await driver.drain()

        assert not _events(rendered_logs, "adapter.event_handler_skipped"), (
            "a StaleCheck was skipped although the handler had just succeeded"
        )
        assert len(calls) == recover_at + later, (
            f"the handler ran {len(calls)} times, expected {recover_at + later}:"
            " failures after a success of the same type were skipped"
        )
        assert len(_events(rendered_logs, "adapter.event_handler_failed")) == threshold + later
        await driver.finish()

    async def test_a_different_event_type_is_still_handled_while_one_is_skipped(
        self, stale_raiser, rendered_logs: list[dict[str, Any]]
    ) -> None:
        """While one event type is past its bound, another type is still handled.

        And handling that other type does NOT lift the bound on the failing
        one: its success says nothing about the failing handler, and if it
        cleared the bound an inbox alternating the two would invoke the broken
        handler on every occurrence, forever.
        """
        threshold = _threshold()
        invoked_bound = threshold + 1
        adapter, calls = stale_raiser()
        seen: list[str] = []
        original = adapter._handle_fermata_check

        async def recording_fermata(event: FermataCheck) -> None:
            seen.append(type(event).__name__)
            await original(event)

        adapter._handle_fermata_check = recording_fermata  # type: ignore[method-assign]
        driver = _LoopDriver(adapter)
        driver.enqueue(
            # Enough failures to pass the bound, then one MORE of the failing
            # type (skipped), then a different type, then a last failing one.
            *[_stale() for _ in range(invoked_bound + 1)],
            FermataCheck(job_id="j1", sheet_num=1),
            _stale(),
            ShutdownRequested(graceful=False),
        )
        driver.start()
        await driver.drain()

        skipped = _events(rendered_logs, "adapter.event_handler_skipped")
        # Precondition: StaleCheck really is past its bound in this run, and
        # it got there by FAILING (not by never being invoked).
        assert len(calls) == invoked_bound, f"fixture: the failing handler ran {len(calls)} times"
        assert skipped, "precondition failed: StaleCheck never reached its skip bound"
        assert seen == ["FermataCheck"], "a different event type was skipped with the failing one"
        # The other type being handled does not lift the bound on the failing one.
        assert len(calls) == invoked_bound, (
            "handling another event type lifted the skip: the failing handler ran"
            f" {len(calls)} times"
        )
        assert len(skipped) == 2, (
            f"expected the failing type skipped twice around the other type, got {len(skipped)}"
        )
        await driver.finish()


class TestGuardDoesNotEatCancellation:
    """Controls: green on main and on the branch. Never counted as red evidence."""

    async def test_cancelled_error_is_not_swallowed_by_the_guard(
        self, rendered_logs: list[dict[str, Any]]
    ) -> None:
        """Cancelling ``run()`` from outside ends it cancelled; nothing is logged as a fault.

        A HEALTHY adapter and an outside cancel while the loop waits on an empty
        inbox. That state is identical on main and on the branch, so this pins
        exactly one thing: the per-event guard does not treat cancellation as a
        handler failure. It is not a test of behaviour 1.
        """
        adapter = BatonAdapter()
        driver = _LoopDriver(adapter)  # no events: the loop parks on inbox.get()
        task = driver.start()
        # Let the loop start and reach the empty-inbox wait.
        for _ in range(200):
            await asyncio.sleep(0)
            if "adapter.started" in [entry.get("event") for entry in rendered_logs]:
                break
        task.cancel()
        held = await driver.finish()

        assert isinstance(held, asyncio.CancelledError), (
            f"cancelling the loop did not end it cancelled: it holds {held!r}"
        )
        assert not _events(rendered_logs, "adapter.event_handler_failed"), (
            "the guard logged a cancelled loop as a handler failure"
        )

    def test_timer_wheel_restart_pattern_is_unchanged(self) -> None:
        """``_timer_with_restart`` still catches ``Exception`` and re-raises ``CancelledError``.

        Source-level on purpose: it is the pattern the per-event guard is
        modelled on, and this pins that it is not edited to match the new code.
        """
        source = Path(inspect.getsourcefile(adapter_mod) or "")
        loop = next(
            node
            for node in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "_timer_with_restart"
        )

        def _name(node: ast.expr) -> str | None:
            # ``except asyncio.CancelledError`` is an Attribute; ``except Exception`` a Name.
            if isinstance(node, ast.Name):
                return node.id
            if isinstance(node, ast.Attribute):
                return node.attr
            return None

        handlers: list[tuple[str | None, list[ast.stmt]]] = [
            (_name(handler.type), handler.body)
            for node in ast.walk(loop)
            if isinstance(node, ast.Try)
            for handler in node.handlers
            if handler.type is not None
        ]
        bodies = dict(handlers)
        assert "CancelledError" in bodies, f"no CancelledError handler: {sorted(bodies)}"
        assert "Exception" in bodies, f"no Exception handler: {sorted(bodies)}"

        def _is_bare_raise(stmt: ast.stmt) -> bool:
            return isinstance(stmt, ast.Raise) and stmt.exc is None

        assert any(_is_bare_raise(stmt) for stmt in bodies["CancelledError"]), (
            "the CancelledError arm of _timer_with_restart no longer re-raises"
        )
        assert not any(_is_bare_raise(stmt) for stmt in bodies["Exception"]), (
            "the Exception arm of _timer_with_restart now re-raises"
        )


# ===========================================================================
# Behaviours 2 and 3 — a REAL JobManager, because readiness, the cancellation
# record and resume are the manager's and no bare adapter has them.
#
# ``manager.start()`` boots the real baton loop on a tmp_path registry. Its
# startup orphan sweep kills every ``mzt-*`` tmux session on the tmux socket
# named by MARIANNE_TMUX_SOCKET (default: the production ``marianne`` socket),
# so the fixture pins that name to a private one FIRST — and suppresses the
# sweep outright, so this file can never touch any socket a live conductor or
# agent session uses even if the variable were inherited already set.
# ===========================================================================

_PRE_EXISTING_READINESS_KEYS = frozenset(
    {
        "status",
        "running_jobs",
        "in_flight",
        "memory_mb",
        "child_processes",
        "accepting_work",
        "shutting_down",
        "failure_rate_elevated",
        "notifications_degraded",
        "uptime_seconds",
        "event_loop_lag_ms",
        "event_loop_lag_peak_ms",
        "io_pressure",
    }
)


class _ManagerRig:
    """A started JobManager plus helpers to crash its baton loop like #624.

    ``crash_loop`` replaces the unguarded ``_handle_stale_check`` with one
    that raises and queues a StaleCheck for a registered job, so the real
    loop, the real done-callback path and the real job task all take the
    production route through the fault.
    """

    def __init__(self, manager: Any) -> None:
        self.manager = manager

    @property
    def adapter(self) -> BatonAdapter:
        adapter = self.manager._baton_adapter
        assert adapter is not None, "manager started without a baton adapter"
        return adapter

    def fault(self) -> OSError:
        return OSError(5, "Input/output error", "watched-dir-vanished")

    @staticmethod
    def hostile_fault() -> OSError:
        """A fault whose message carries text rich would read as markup."""
        return OSError(5, "Input/output error", "[/etc/passwd] gone [bold red]")

    async def crash_loop(self, job_id: str = "j1", fault: OSError | None = None) -> None:
        """End the real baton loop WITHOUT a shutdown request, and prove it ended.

        WHERE the fault is injected matters. Behaviour 1 guards the handler
        of one event, so a raising HANDLER no longer ends the loop once that
        fix exists: a test that killed the loop through a handler would be
        green on the branch for the wrong reason — because nothing crashed —
        and would pass with behaviours 2 and 3 unimplemented. The fault
        therefore goes into ``_check_completions``: per-event bookkeeping that
        runs AFTER the handler, outside that guard, where the loop must still
        end — and must now be seen ending.

        The loop ending is asserted here, so no caller can pass by accident.
        """
        if fault is None:
            fault = self.fault()

        def raising_check_completions() -> None:
            raise fault

        self.adapter._check_completions = raising_check_completions  # type: ignore[method-assign]
        # A benign event the handler processes normally; the fault is after it.
        self.adapter.baton.inbox.put_nowait(FermataCheck(job_id=job_id, sheet_num=1))
        loop_task = self.manager._baton_loop_task
        assert loop_task is not None
        for _ in range(2000):
            await asyncio.sleep(0)
            if loop_task.done():
                break
        assert loop_task.done(), (
            "fixture: the baton loop did NOT end — the fault seam is outside the"
            " loop's per-event path, so this test would prove nothing"
        )
        assert self.adapter.baton._shutting_down is False, (
            "fixture: the loop ended by a shutdown REQUEST; that is not GH #624"
        )

    async def loop_fault(self) -> str | None:
        """The liveness reason, read defensively so red tests reach their assertion."""
        return getattr(self.adapter, "loop_fault", None)

    async def readiness(self) -> dict[str, Any]:
        from marianne.daemon.health import HealthChecker

        checker = HealthChecker(self.manager, self.manager._monitor)
        ready: dict[str, Any] = await checker.readiness()
        return ready


async def _start_manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Boot a real JobManager on a private registry, HOME and tmux socket."""
    import os

    from marianne.daemon.config import DaemonConfig
    from marianne.daemon.manager import JobManager

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MARIANNE_WORKSPACE_ROOT", str(tmp_path / "wsroot"))
    monkeypatch.setenv("MARIANNE_TMUX_SOCKET", f"mzt-624-{os.getpid()}-{id(tmp_path) & 0xFFFF:x}")
    monkeypatch.delenv("MARIANNE_MAILBOX", raising=False)

    config = DaemonConfig(
        max_concurrent_jobs=2,
        pid_file=tmp_path / "daemon.pid",
        state_db_path=tmp_path / "state.db",
    )

    manager = JobManager(config)
    # Never let a test reach any real tmux server (see the block comment above).
    monkeypatch.setattr(manager, "_sweep_orphan_interactive_sessions", _no_sweep)
    await asyncio.wait_for(manager.start(), timeout=30.0)
    return manager


async def _no_sweep() -> None:
    return None


async def _register_waiting_job(manager: Any, job_id: str, workspace: Path) -> tuple[Any, Any]:
    """Put a job through the manager's own task wrapper, as a submission does.

    The job starts QUEUED (``_run_managed_task`` returns at once for anything
    else), goes RUNNING through the wrapper itself, and then waits on the
    adapter's completion event exactly as a real sheet wait does.

    Its ONE sheet is handed to the adapter as ``WAITING`` (rate-limit hold), so
    nothing in it is dispatchable: this test must cancel a job, never run one.
    ``_forbid_dispatch`` is the hard backstop on that — if the sheet status
    reasoning above is ever wrong, the test fails loudly instead of starting a
    real musician.
    """
    committed = await manager._registry.register_job(
        job_id,
        workspace / "score.yaml",
        workspace,
    )
    # A running job always has a checkpoint in the registry (the manager
    # persists one on every baton state change); a resume loads it from
    # there, so the fixture writes a real one the same way.
    from marianne.core.checkpoint import CheckpointState, JobStatus, SheetState, SheetStatus

    held_state = SheetState(sheet_num=1, status=SheetStatus.WAITING)
    checkpoint = CheckpointState(job_id=job_id, job_name=job_id, total_sheets=1)
    checkpoint.status = JobStatus.RUNNING
    checkpoint.sheets = {1: held_state}
    await manager._registry.save_checkpoint(job_id, checkpoint.model_dump_json())
    meta = JobMeta(
        job_id=committed.job_id,
        config_path=Path(committed.config_path),
        workspace=Path(committed.workspace),
        submitted_at=committed.submitted_at,
        status=DaemonJobStatus.QUEUED,
    )
    manager._job_meta[job_id] = meta
    adapter = manager._baton_adapter
    assert adapter is not None
    _forbid_dispatch(adapter)
    adapter.register_job(
        job_id,
        [_make_sheet(workspace)],
        dependencies={},
        live_sheets={1: held_state},
    )

    async def _wait_as_a_job_would() -> None:
        await adapter.wait_for_completion(job_id)

    task = asyncio.create_task(
        manager._run_managed_task(job_id, _wait_as_a_job_would()),
        name=f"job-{job_id}",
    )
    manager._jobs[job_id] = task
    # Let the wrapper take the job QUEUED -> RUNNING. That transition awaits
    # real I/O (registry write, admission), so wait on the CONDITION with a
    # generous turn budget — never a fixed number of turns and never a clock.
    for _ in range(20_000):
        if meta.status is DaemonJobStatus.RUNNING:
            break
        if task.done():
            raise AssertionError(
                f"fixture: the job task ended before RUNNING: {task.exception()!r}"
            )
        await asyncio.sleep(0)
    assert meta.status is DaemonJobStatus.RUNNING, f"fixture: job is {meta.status}"
    return task, meta


_REFUSED_DISPATCHES: list[str] = []


async def _refuse_dispatch(job_id: str, sheet_num: int, state: Any) -> bool:
    _REFUSED_DISPATCHES.append(f"{job_id}:{sheet_num}:{getattr(state, 'status', None)}")
    raise AssertionError(
        f"TEST BUG: the #624 fixture tried to dispatch a real musician "
        f"({job_id} sheet {sheet_num}, status {getattr(state, 'status', None)!r})"
    )


def _forbid_dispatch(adapter: Any) -> None:
    """Make any attempt to start a musician from this adapter fail the test.

    Every musician launch goes through the adapter's ``_dispatch_callback``
    (the loop passes the bound ``self._dispatch_callback`` into
    ``dispatch_ready`` at call time). The product catches a raising callback
    (``baton.dispatch.callback_failed``) and treats the sheet as failed to
    dispatch — so the raise alone prevents the launch but does NOT fail the
    test; ``running_rig`` asserts on ``_REFUSED_DISPATCHES`` at teardown.
    """
    adapter._dispatch_callback = _refuse_dispatch  # type: ignore[method-assign]


def _cancel_waiter_if_live(task: Any) -> None:
    if not task.done():
        task.cancel()


@pytest.fixture
async def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_ManagerRig]:
    manager = await _start_manager(tmp_path, monkeypatch)
    try:
        yield _ManagerRig(manager)
    finally:
        await manager.shutdown(graceful=False)


@pytest.fixture
async def running_rig(
    rig: _ManagerRig, tmp_path: Path
) -> AsyncIterator[tuple[_ManagerRig, Any, Any]]:
    """A rig with one job RUNNING, held on a WAITING sheet like a rate-limit hold."""
    job_ws = tmp_path / "job"
    job_ws.mkdir()
    _REFUSED_DISPATCHES.clear()
    task, meta = await _register_waiting_job(rig.manager, "j1", job_ws)
    try:
        yield rig, task, meta
    finally:
        _cancel_waiter_if_live(task)
        refused = list(_REFUSED_DISPATCHES)
        _REFUSED_DISPATCHES.clear()
        assert not refused, f"TEST BUG: this test tried to dispatch a real musician: {refused}"


async def _until_task_settled(task: Any, timeout: float = 20.0) -> None:
    """Wait for the job task to end, on the TASK — not on a count of loop turns.

    The task's cancellation arm awaits real I/O (a registry write), so a fixed
    number of turns is a timing assumption. ``wait_for`` on a done-callback is
    a condition with a safety limit, not a clock the test depends on.
    """
    if task.done():
        return
    waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    task.add_done_callback(lambda _t: waiter.done() or waiter.set_result(None))
    try:
        await asyncio.wait_for(waiter, timeout)
    except TimeoutError:
        pytest.fail(f"the job task did not settle within {timeout:.0f}s: {task!r}")
    # Retrieve the outcome so nothing is left for pytest's teardown to report.
    await asyncio.gather(task, return_exceptions=True)


# ---------------------------------------------------------------------------
# Behaviour 2 — an unrequested loop end is logged and makes readiness false
# ---------------------------------------------------------------------------


def _render_conductor_status(
    process_module: Any, rig: _ManagerRig, ready: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> str:
    """Run the real ``get_conductor_status`` over a real readiness document.

    Only the transport changes: ``asyncio.run`` is replaced by a function that
    hands back this document instead of probing a socket. The PID-file probes
    are pointed at the rig's own (private) pid file.
    """
    tmp_pid_file = rig.manager._config.pid_file

    def _fake_run(coro: Any) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        # NOT async: the command unpacks the return value of asyncio.run.
        coro.close()
        return {"uptime_seconds": 12.0, "shutting_down": False}, ready, {}

    monkey = pytest.MonkeyPatch()
    try:
        monkey.setattr(process_module, "_resolve_live_pid_file", lambda default: tmp_pid_file)
        monkey.setattr(process_module, "_read_pid", lambda path: 4242)
        monkey.setattr(process_module, "_pid_alive", lambda pid: True)
        monkey.setattr(process_module.asyncio, "run", _fake_run)
        capsys.readouterr()
        process_module.get_conductor_status()
    finally:
        monkey.undo()
    return capsys.readouterr().out


class TestManagerSeesTheLoopFault:
    async def test_manager_logs_loop_fault_with_exception_at_error(
        self, running_rig: tuple[_ManagerRig, Any, Any], rendered_logs: list[dict[str, Any]]
    ) -> None:
        rig, task, _ = running_rig
        await rig.crash_loop()
        await _until_task_settled(task)

        records = _events(rendered_logs, "manager.baton_loop_ended_unexpectedly")
        assert records, "no manager.baton_loop_ended_unexpectedly record was logged"
        assert records[0]["_level"] == logging.ERROR
        assert "OSError" in (records[0].get("exception") or "")

    async def test_readiness_false_after_loop_ends_unrequested(
        self, running_rig: tuple[_ManagerRig, Any, Any]
    ) -> None:
        rig, task, _ = running_rig
        before = await rig.readiness()
        assert before["accepting_work"] is True, (
            "fixture: the manager was not ready before the fault"
        )
        await rig.crash_loop()
        await _until_task_settled(task)

        ready = await rig.readiness()
        assert ready["accepting_work"] is False, (
            "the baton loop ended without a shutdown request and the conductor"
            " still reports accepting_work=True"
        )
        assert ready["status"] == "not_ready"
        assert ready.get("baton_loop_alive", "absent") is False, (
            "baton_loop_alive is missing or True"
        )

    async def test_readiness_carries_why(self, running_rig: tuple[_ManagerRig, Any, Any]) -> None:
        rig, task, _ = running_rig
        await rig.crash_loop()
        await _until_task_settled(task)

        reason = (await rig.readiness()).get("not_ready_reason") or ""
        assert _says(reason, "Conductor fault"), (
            f"not_ready_reason does not name the fault: {reason!r}"
        )
        assert _says(reason, "without a shutdown request"), reason
        assert _says(reason, "restart the conductor"), reason
        assert _says(reason, "OSError"), reason

    async def test_readiness_reason_does_not_narrate_a_cancellation_that_never_happened(
        self, rig: _ManagerRig
    ) -> None:
        """The reason says what happened to THIS conductor, not a canned story.

        ``not_ready_reason`` is the one place an operator looks when the
        conductor goes not-ready. With no job running when the loop died, a
        reason that reads "Running jobs were cancelled by this fault" describes
        something that did not happen — and sends the operator looking for
        cancelled work that does not exist.
        """
        assert not rig.manager.in_flight_sheets, "fixture: a job is running"
        await rig.crash_loop()

        reason = (await rig.readiness()).get("not_ready_reason") or ""
        assert reason, "a faulted conductor gives no reason"
        assert _says(reason, "Conductor fault"), reason
        assert _says(reason, "without a shutdown request"), reason
        assert _says(reason, "restart the conductor"), reason
        assert "cancelled" not in reason.casefold(), (
            "no job was running, yet the reason claims jobs were cancelled:"
            f" {reason!r}"
        )

    async def test_conductor_status_does_not_say_accepting_work(
        self, running_rig: tuple[_ManagerRig, Any, Any], capsys: pytest.CaptureFixture[str]
    ) -> None:
        import marianne.daemon.process as process_module

        rig, task, _ = running_rig
        await rig.crash_loop()
        await _until_task_settled(task)
        # The REAL readiness document of this crashed conductor, handed to the
        # REAL command. Only the transport is replaced.
        ready = await rig.readiness()
        out = _render_conductor_status(process_module, rig, ready, capsys)
        assert "Accepting work" not in out, f"conductor-status still says Accepting work:\n{out}"
        assert "Conductor fault" in out, f"conductor-status does not say why:\n{out}"

    async def test_conductor_status_fault_line_is_not_doubled(
        self, running_rig: tuple[_ManagerRig, Any, Any], capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The fault is named ONCE. The reason already starts "Conductor fault:".

        A pin found by reading the real panel: the first render prepended the
        label to a reason that carried it, and the operator read "Conductor
        fault: Conductor fault: …".
        """
        import marianne.daemon.process as process_module

        rig, task, _ = running_rig
        await rig.crash_loop()
        await _until_task_settled(task)
        ready = await rig.readiness()
        out = _render_conductor_status(process_module, rig, ready, capsys)
        assert out.count("Conductor fault:") == 1, (
            f"the fault label appears {out.count('Conductor fault:')} times:\n{out}"
        )

    async def test_conductor_status_survives_brackets_in_the_fault_message(
        self, running_rig: tuple[_ManagerRig, Any, Any], capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The reason carries an exception's own text, and must not crash the command.

        rich reads ``[...]`` as markup. A fault message naming a bracketed path
        raised MarkupError inside conductor-status — the one command an
        operator runs to learn why the conductor is faulted.
        """
        import marianne.daemon.process as process_module

        rig, task, _ = running_rig
        await rig.crash_loop(fault=_ManagerRig.hostile_fault())
        await _until_task_settled(task)
        ready = await rig.readiness()
        out = _render_conductor_status(process_module, rig, ready, capsys)
        assert "[/etc/passwd] gone [bold red]" in out, (
            f"the fault's own text is not shown verbatim:\n{out}"
        )
        assert "Accepting work" not in out

    async def test_loop_end_with_no_recorded_reason_is_still_logged(
        self,
        running_rig: tuple[_ManagerRig, Any, Any],
        monkeypatch: pytest.MonkeyPatch,
        rendered_logs: list[dict[str, Any]],
    ) -> None:
        """A dead loop is logged even when the adapter recorded no reason.

        The manager and the baton keep SEPARATE shutdown flags. The adapter
        settles ``loop_fault`` from the baton's; the manager's callback is
        skipped on the manager's. If they ever disagree, the loop is gone,
        no shutdown was requested and the reason is ``None`` — and the
        callback must still say so. Returning early there is the GH #624
        failure one layer up: nothing dispatches and nothing is logged.
        """
        rig, task, _ = running_rig
        await rig.crash_loop()
        await _until_task_settled(task)

        # The disagreement, made real on a loop that HAS died unrequested: the
        # adapter reports no fault although the manager is not shutting down.
        monkeypatch.setattr(type(rig.adapter), "loop_fault", property(lambda _self: None))
        assert rig.manager.shutting_down is False, "fixture: the manager is shutting down"
        assert rig.manager._baton_loop_task is not None
        assert rig.manager._baton_loop_task.done(), "fixture: the loop has not ended"

        # Replay the real callback on the real, finished loop task, and judge
        # ONLY what that call logs. The crash itself already logged the fault
        # while the adapter still reported one; a test that read the whole
        # capture passed on that earlier record and proved nothing.
        rendered_logs.clear()
        rig.manager._on_baton_loop_done(rig.manager._baton_loop_task)

        records = _events(rendered_logs, "manager.baton_loop_ended_unexpectedly")
        assert records, (
            "the baton loop ended without a shutdown request and the manager logged"
            " nothing: a dead loop must be reported even with no recorded reason"
        )
        assert records[-1]["_level"] == logging.ERROR
        assert "OSError" in (records[-1].get("exception") or ""), (
            "the record does not carry the exception that ended the loop"
        )

    async def test_loop_that_returns_without_a_request_is_logged(
        self, rig: _ManagerRig, rendered_logs: list[dict[str, Any]]
    ) -> None:
        """A loop that simply RETURNED, with no shutdown requested, is a fault too.

        ``log_task_exception`` logs nothing for a task that completed normally.
        A baton loop only returns after ``ShutdownRequested``, so a clean
        return while the manager is not shutting down means nothing will
        dispatch from here on — and it must not pass in silence because there
        is no exception to report.
        """
        manager = rig.manager
        assert manager.shutting_down is False, "fixture: the manager is shutting down"

        # A loop task that ended cleanly: no exception, not cancelled.
        async def _returns_at_once() -> None:
            return None

        loop_task = asyncio.create_task(_returns_at_once(), name="baton-loop")
        await loop_task
        assert not loop_task.cancelled() and loop_task.exception() is None

        rendered_logs.clear()
        manager._on_baton_loop_done(loop_task)

        records = _events(rendered_logs, "manager.baton_loop_ended_unexpectedly")
        assert records, (
            "the baton loop returned without a shutdown request and the manager"
            " logged nothing: a clean return dispatches nothing from then on"
        )
        assert records[-1]["_level"] == logging.ERROR


# ---------------------------------------------------------------------------
# Behaviour 2 — controls
# ---------------------------------------------------------------------------


class TestRequestedShutdownIsNotAFault:
    """Controls: green on main and on the branch. Never counted as red evidence."""

    async def test_requested_shutdown_keeps_readiness_reason_free(self, rig: _ManagerRig) -> None:
        manager = rig.manager
        await manager.shutdown(graceful=False)
        assert manager.shutting_down is True
        assert await rig.loop_fault() is None, "a requested shutdown was recorded as a loop fault"
        # Readiness after shutdown: no reason, because nothing went wrong.
        reason = (await rig.readiness()).get("not_ready_reason")
        assert not reason, f"a requested shutdown produced not_ready_reason={reason!r}"

    async def test_readiness_keys_additive(self, rig: _ManagerRig) -> None:
        keys = set(await rig.readiness())
        assert keys >= _PRE_EXISTING_READINESS_KEYS, (
            f"readiness lost pre-existing keys: {sorted(_PRE_EXISTING_READINESS_KEYS - keys)}"
        )
        assert keys - _PRE_EXISTING_READINESS_KEYS <= {"baton_loop_alive", "not_ready_reason"}, (
            f"readiness grew unexpected keys: {sorted(keys - _PRE_EXISTING_READINESS_KEYS)}"
        )

    def test_daemon_guide_names_a_dead_loop_among_the_not_ready_causes(self) -> None:
        """The operator's guide must not conclude a faulted conductor is ready.

        ``docs/daemon-guide.md`` states, as a closed list, when readiness is
        `not_ready` and when `daemon.ready` returns `ready`. The baton loop
        dying is a fifth cause; a list that omits it reads as a contract the
        code no longer keeps. Pin, not red evidence: a control against the doc
        and the code drifting apart again.
        """
        doc = Path(__file__).parent.parent / "docs" / "daemon-guide.md"
        text = doc.read_text(encoding="utf-8")
        for needle in (
            "baton event loop has stopped without a shutdown request",
            "`baton_loop_alive`",
            "`not_ready_reason`",
        ):
            assert needle in text, f"docs/daemon-guide.md no longer names {needle!r}"


# ---------------------------------------------------------------------------
# Behaviour 3 — the cancellation records the cause; resume is honest
# ---------------------------------------------------------------------------


def _job_record(manager: Any, job_id: str) -> Any:
    return manager._job_meta.get(job_id)


async def _registry_record(manager: Any, job_id: str) -> Any:
    return await manager._registry.get_job(job_id)


class TestCancelledByTheLoopFault:
    async def test_job_cancelled_by_loop_fault_records_conductor_fault(
        self, running_rig: tuple[_ManagerRig, Any, Any]
    ) -> None:
        rig, task, meta = running_rig
        await rig.crash_loop()
        await _until_task_settled(task)

        assert task.cancelled(), (
            f"the job task was not cancelled by the fault: {task.exception()!r}"
        )
        assert meta.status is DaemonJobStatus.CANCELLED
        assert meta.terminal_reason == "conductor_fault", (
            f"a job cancelled by the conductor fault is recorded with terminal_reason="
            f"{meta.terminal_reason!r}"
        )
        assert "Conductor fault" in (meta.error_message or ""), (
            f"the job's error_message does not name the conductor fault: {meta.error_message!r}"
        )

    async def test_cancellation_log_does_not_claim_a_shutdown_for_a_fault(
        self, running_rig: tuple[_ManagerRig, Any, Any], rendered_logs: list[dict[str, Any]]
    ) -> None:
        """The log must not say "shutting down" about a crash.

        ``wait_for_completion`` raises ``CancelledError("baton adapter shutting
        down while waiting for job …")`` whenever the adapter's shutdown event
        wins — and the loop's ``finally`` sets that event when the loop CRASHES
        too. The manager logs that text as ``job.cancelled_during_execution``.
        So beside the recorded cause, the log still told the operator a
        shutdown was in progress when none was requested.
        """
        rig, task, _ = running_rig
        await rig.crash_loop()
        await _until_task_settled(task)

        records = _events(rendered_logs, "job.cancelled_during_execution")
        assert records, "the job's cancellation was not logged"
        reasons = " | ".join(str(record.get("reason") or "") for record in records)
        assert "shutting down" not in reasons, (
            f"a job cancelled by the CONDUCTOR FAULT is logged as a shutdown: {reasons!r}"
        )
        assert any(record.get("terminal_reason") == "conductor_fault" for record in records), (
            "the cancellation record does not carry terminal_reason=conductor_fault:"
            f" {records!r}"
        )

    async def test_fault_cancellation_record_survives_the_registry(
        self, running_rig: tuple[_ManagerRig, Any, Any]
    ) -> None:
        rig, task, _ = running_rig
        await rig.crash_loop()
        await _until_task_settled(task)

        record = await _registry_record(rig.manager, "j1")
        assert record is not None
        assert record.status is DaemonJobStatus.CANCELLED, f"registry status is {record.status}"
        assert record.terminal_reason == "conductor_fault", (
            f"the registry does not carry the cause: terminal_reason={record.terminal_reason!r}"
        )

    async def test_status_output_shows_conductor_fault_for_the_job(
        self, running_rig: tuple[_ManagerRig, Any, Any], capsys: pytest.CaptureFixture[str]
    ) -> None:
        """`mzt status <job>` renders the cause the conductor recorded.

        ``mzt status`` reads ``error_message`` off the live checkpoint state
        (``cli/commands/status.py``), and a hand-registered job has none, so
        this drives the REAL renderer with the REAL message the manager wrote
        for the job, on a real ``CheckpointState``. It pins the rendering link;
        the link from the fault to the message is SC16.
        """
        from marianne.cli.commands.status import _output_status_rich
        from marianne.core.checkpoint import CheckpointState, JobStatus

        rig, task, meta = running_rig
        await rig.crash_loop()
        await _until_task_settled(task)
        assert meta.error_message, "no error_message was recorded for the job (SC16)"

        live = CheckpointState(job_id="j1", job_name="j1", total_sheets=1)
        live.status = JobStatus.CANCELLED
        live.error_message = meta.error_message
        capsys.readouterr()
        _output_status_rich(live)
        out = capsys.readouterr().out
        assert "Error:" in out, f"`mzt status` prints no cause for the cancelled job:\n{out}"
        assert "Conductor fault" in out

    async def test_status_renders_the_managers_own_live_state_after_the_fault(
        self, running_rig: tuple[_ManagerRig, Any, Any], capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Nothing is copied by hand: the manager writes its live state, the renderer reads it.

        The test above pins the renderer on a state this test built. This one
        closes the chain it skipped. A job submitted for real has a live
        ``CheckpointState`` (the manager creates it on submission and on
        resume) and ``mzt status <job>`` renders THAT object. So the job gets
        a live state here, as a submission would give it; the real
        ``_set_job_status`` populates it when the fault cancels the job; and
        the real renderer prints it. If the manager wrote the cause to its
        metadata and its registry but not to its live state, only this test
        would see it — and the operator, who reads `mzt status`, would not.
        """
        from marianne.cli.commands.status import _output_status_rich
        from marianne.core.checkpoint import CheckpointState, JobStatus, SheetState, SheetStatus

        rig, task, meta = running_rig
        # The live state a submission creates for a running job.
        live = CheckpointState(job_id="j1", job_name="j1", total_sheets=1)
        live.status = JobStatus.RUNNING
        live.sheets = {1: SheetState(sheet_num=1, status=SheetStatus.WAITING)}
        rig.manager._live_states["j1"] = live
        assert live.error_message is None and live.terminal_reason is None

        await rig.crash_loop()
        await _until_task_settled(task)

        # Written by the manager's own _set_job_status, not by this test.
        assert rig.manager._live_states["j1"] is live, "the live state was replaced"
        assert live.status is JobStatus.CANCELLED
        assert live.terminal_reason == "conductor_fault", (
            f"the manager did not write the cause to its live state: {live.terminal_reason!r}"
        )
        assert live.error_message == meta.error_message, (
            "the live state's message differs from the metadata's"
        )

        capsys.readouterr()
        _output_status_rich(live)
        out = capsys.readouterr().out
        assert "Error:" in out, f"`mzt status` prints no cause for the cancelled job:\n{out}"
        assert "Conductor fault" in out

    async def test_operator_cancel_is_not_labelled_a_conductor_fault(
        self, running_rig: tuple[_ManagerRig, Any, Any]
    ) -> None:
        rig, task, meta = running_rig
        await rig.manager.cancel_job("j1", source="operator")
        await _until_task_settled(task)

        assert meta.status is DaemonJobStatus.CANCELLED
        assert meta.terminal_reason != "conductor_fault", (
            "an operator cancel was labelled a conductor fault"
        )
        assert "Conductor fault" not in (meta.error_message or "")

    async def test_operator_cancel_on_a_healthy_conductor_stays_an_operator_cancel(
        self, running_rig: tuple[_ManagerRig, Any, Any]
    ) -> None:
        """Control: the operator cancels a HEALTHY conductor; a later crash does not relabel it.

        Driven through the real ``cancel_job``. What keeps the cancel
        unlabelled is that the loop is healthy when the job's cancellation arm
        reads the fault — NOT an ordering between cancel_job's status write and
        that arm, which this trace showed can go either way.
        """
        rig, task, meta = running_rig
        assert await rig.loop_fault() is None, "fixture: the loop is not healthy"

        assert await rig.manager.cancel_job("j1", source="operator") is True
        await _until_task_settled(task)
        assert meta.terminal_reason != "conductor_fault"
        assert "Conductor fault" not in (meta.error_message or "")

        # The loop dies only now, after the operator's cancel has settled.
        await rig.crash_loop()
        assert meta.status is DaemonJobStatus.CANCELLED
        assert meta.terminal_reason != "conductor_fault", (
            "an operator's cancel was relabelled as a conductor fault because the"
            f" loop crashed after it: terminal_reason={meta.terminal_reason!r}"
        )
        assert "Conductor fault" not in (meta.error_message or "")

    async def test_cancel_of_a_job_the_fault_already_cancelled_is_recorded_as_the_fault(
        self, running_rig: tuple[_ManagerRig, Any, Any]
    ) -> None:
        """Pinned on purpose: the loop is ALREADY dead when the operator cancels.

        The fault cancelled the job's waiter first — the adapter's shutdown
        event was set by the dying loop — so the job was ended by the fault,
        and the record says so even though an operator cancel arrived after.
        The cancel itself still succeeds and the job is CANCELLED either way;
        only the cause names the fault that got there first. This is the one
        case where an operator's cancel does not read as theirs, so it is a
        test rather than a surprise.
        """
        rig, task, meta = running_rig
        await rig.crash_loop()
        assert await rig.loop_fault() is not None, "fixture: the loop did not crash"

        cancelled = await rig.manager.cancel_job("j1", source="operator")
        await _until_task_settled(task)

        assert cancelled is True, "the operator's cancel did not succeed"
        assert meta.status is DaemonJobStatus.CANCELLED
        assert meta.terminal_reason == "conductor_fault", (
            "a job the fault had already cancelled is recorded as an operator"
            f" cancel: terminal_reason={meta.terminal_reason!r}"
        )
        # The cause survives WHOLE, in the metadata, the live state and the
        # registry: a reason without its message would silence `mzt status`
        # while `mzt errors` still showed one.
        assert "Conductor fault" in (meta.error_message or ""), (
            "the operator's later cancel erased the fault's message:"
            f" error_message={meta.error_message!r}"
        )
        live = rig.manager._live_states.get("j1")
        if live is not None:
            assert live.terminal_reason == "conductor_fault"
            assert "Conductor fault" in (live.error_message or "")
        record = await rig.manager._registry.get_job("j1")
        assert record is not None
        assert record.terminal_reason == "conductor_fault", (
            f"the registry lost the cause: {record.terminal_reason!r}"
        )

    async def test_resume_refused_while_loop_is_faulted(
        self, running_rig: tuple[_ManagerRig, Any, Any]
    ) -> None:
        rig, task, _ = running_rig
        await rig.crash_loop()
        await _until_task_settled(task)

        response = await rig.manager.resume_job("j1")
        assert response.status == "rejected", (
            f"resume after the loop died unrequested answered {response.status!r}:"
            f" {response.message!r}"
        )
        assert _says(response.message or "", "Conductor fault"), response.message
        assert _says(response.message or "", "restart the conductor"), response.message

    async def test_resume_accepted_again_once_a_healthy_loop_exists(
        self, running_rig: tuple[_ManagerRig, Any, Any]
    ) -> None:
        # Control. A CANCELLED job with NO loop fault resumes exactly as today.
        rig, task, meta = running_rig
        await rig.manager.cancel_job("j1", source="operator")
        await _until_task_settled(task)
        assert await rig.loop_fault() is None

        response = await rig.manager.resume_job("j1")
        try:
            assert response.status == "accepted", response.message
        finally:
            # The resume task is real; stop it the way the fixture does.
            resumed = rig.manager._jobs.get("j1")
            _cancel_waiter_if_live(resumed)


class TestResumeAfterConductorRestart:
    """The recovery the fault notice promises must work: restart, then resume."""

    async def test_fault_record_survives_a_restart_and_resume_is_accepted(
        self,
        running_rig: tuple[_ManagerRig, Any, Any],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """After a conductor restart the loop is healthy and the SAME job resumes.

        The notice tells the operator: "restart the conductor service … then
        resume". This pins that the advice is true. The restart is a second
        JobManager opened on the first one's registry — what `mzt start` does
        after a stop — and the job keeps its fault record across it, so the
        cause stays visible in history once the conductor is back.
        """
        rig, task, _ = running_rig
        first = rig.manager
        await rig.crash_loop()
        await _until_task_settled(task)
        refused = await first.resume_job("j1")
        assert refused.status == "rejected", "precondition: resume must be refused while faulted"

        # Restart: same registry, a fresh conductor. The first is shut down
        # exactly as `mzt stop` would; its waiter is already settled.
        config = first._config
        await first.shutdown(graceful=False)

        second = JobManager(config)
        # Never let the restarted conductor reach a real tmux server either.
        monkeypatch.setattr(second, "_sweep_orphan_interactive_sessions", _no_sweep)
        await asyncio.wait_for(second.start(), timeout=30.0)
        _REFUSED_DISPATCHES.clear()
        try:
            # The loop is healthy again …
            assert getattr(second._baton_adapter, "loop_fault", None) is None, (
                "the restarted conductor inherited the previous conductor's loop fault"
            )
            # … the fault record is still there, so the cause is not erased …
            record = await second._registry.get_job("j1")
            assert record is not None
            assert record.terminal_reason == "conductor_fault", (
                f"the fault record did not survive the restart: {record.terminal_reason!r}"
            )
            # … and the resume the notice promises is accepted, not refused.
            adapter = second._baton_adapter
            assert adapter is not None
            _forbid_dispatch(adapter)
            response = await second.resume_job("j1")
            try:
                assert response.status == "accepted", (
                    f"resume after a conductor restart was {response.status!r}:"
                    f" {response.message!r} — the notice's advice does not work"
                )
            finally:
                _cancel_waiter_if_live(second._jobs.get("j1"))
        finally:
            await second.shutdown(graceful=False)


class TestResumeRejectionReachesTheCli:
    """Control: the CLI renders a conductor refusal. Green on main and on the branch."""

    async def test_resume_rejection_reaches_the_cli(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The conductor's refusal reaches the operator, and the command exits 1."""
        import importlib

        # ``from marianne.cli.commands.resume import ...`` and even
        # ``importlib.import_module`` are fine, but ``marianne.cli.commands.resume`` as an
        # ATTRIBUTE is the click command FUNCTION (it shadows the module in the package
        # namespace), so the module is taken from sys.modules by name.
        resume_module = importlib.import_module("marianne.cli.commands.resume")
        assert not callable(resume_module), "resolved the resume command, not its module"
        from marianne.daemon import detect

        refusal = (
            "Conductor fault: the baton event loop stopped without a shutdown"
            " request. Restart the conductor service, then resume."
        )

        async def _refuse(method: str, params: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
            assert method == "job.resume"
            assert params["job_id"] == "j1"
            return True, {"status": "rejected", "message": refusal, "job_id": "j1"}

        shown: list[str] = []
        # resume.py does `from marianne.daemon.detect import try_daemon_route` INSIDE the
        # function body, so the name is looked up on `detect` at call time.
        monkeypatch.setattr(detect, "try_daemon_route", _refuse)
        # `from ..output import console, output_error` binds output_error into resume's
        # namespace at import, so that bound name is the one to replace.
        monkeypatch.setattr(
            resume_module, "output_error", lambda message, hints=(): shown.append(message)
        )
        with pytest.raises(typer.Exit) as exc:
            await resume_module._resume_job("j1", None, False, False, False, False, False)
        assert exc.value.exit_code == 1
        assert shown == [refusal], f"the conductor's refusal did not reach the operator: {shown!r}"
