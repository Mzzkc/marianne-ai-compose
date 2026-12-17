"""What the operator is told about a rate limit names the model that is held (GH #640).

The daemon-level mirror, the ``daemon.rate_limits`` answer, ``mzt doctor`` and the
"Active limits" lines all used to name the instrument alone, so a limit on one
provider's model read as the whole harness being limited.

A limit that named its model is filed under ``instrument:model``, the key shape
per-model concurrency caps already use. The answer's shape does not change.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from marianne.cli import app
from marianne.cli.output import format_rate_limit_info
from marianne.daemon.baton.adapter import BatonAdapter
from marianne.daemon.baton.events import RateLimitHit, ShutdownRequested
from marianne.daemon.rate_coordinator import RateLimitCoordinator
from marianne.instruments.availability import ProfileProbe

HARNESS = "harness"
MODEL_A = "provider-a-large"
MODEL_B = "provider-b-large"

runner = CliRunner()


# ---------------------------------------------------------------------------
# The daemon-level mirror
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mirror_files_a_model_limit_under_its_route() -> None:
    coordinator = RateLimitCoordinator()

    await coordinator.report_rate_limit(HARNESS, 600.0, "j1", 1, model=MODEL_A)

    assert list(coordinator.active_limits) == [f"{HARNESS}:{MODEL_A}"]
    assert coordinator.recent_events[0].model == MODEL_A


@pytest.mark.asyncio
async def test_mirror_answers_per_route() -> None:
    coordinator = RateLimitCoordinator()
    await coordinator.report_rate_limit(HARNESS, 600.0, "j1", 1, model=MODEL_A)

    assert (await coordinator.is_rate_limited(HARNESS, MODEL_A))[0] is True
    assert (await coordinator.is_rate_limited(HARNESS, MODEL_B))[0] is False
    assert (await coordinator.is_rate_limited(HARNESS))[0] is True, "unknown model: held"
    assert (await coordinator.is_rate_limited("other"))[0] is False


@pytest.mark.asyncio
async def test_mirror_instrument_wide_limit_holds_every_model() -> None:
    coordinator = RateLimitCoordinator()
    await coordinator.report_rate_limit(HARNESS, 600.0, "j1", 1)

    assert list(coordinator.active_limits) == [HARNESS]
    assert (await coordinator.is_rate_limited(HARNESS, MODEL_B))[0] is True


@pytest.mark.asyncio
async def test_mirror_clearing_an_instrument_clears_its_model_limits() -> None:
    coordinator = RateLimitCoordinator()
    await coordinator.report_rate_limit(HARNESS, 600.0, "j1", 1, model=MODEL_A)
    await coordinator.report_rate_limit(HARNESS, 600.0, "j1", 2, model=MODEL_B)
    await coordinator.report_rate_limit("other", 600.0, "j1", 3, model=MODEL_A)

    cleared = await coordinator.clear_limits(HARNESS)

    assert cleared == 2
    assert list(coordinator.active_limits) == [f"other:{MODEL_A}"]
    assert (await coordinator.is_rate_limited(HARNESS, MODEL_A))[0] is False


@pytest.mark.asyncio
async def test_mirror_forgets_an_expired_model_limit() -> None:
    coordinator = RateLimitCoordinator()
    await coordinator.report_rate_limit(HARNESS, 0.0, "j1", 1, model=MODEL_A)

    await coordinator.prune_stale()

    assert coordinator.active_limits == {}
    assert (await coordinator.is_rate_limited(HARNESS))[0] is False


# ---------------------------------------------------------------------------
# The baton tells the mirror which model
# ---------------------------------------------------------------------------


async def _run_with(reporter: Any, hit: RateLimitHit) -> BatonAdapter:
    adapter = BatonAdapter(rate_limit_reporter=reporter)
    adapter.baton.register_instrument(HARNESS)
    adapter.baton.inbox.put_nowait(hit)
    adapter.baton.inbox.put_nowait(ShutdownRequested(graceful=False))
    await asyncio.wait_for(adapter.run(), timeout=10.0)
    return adapter


@pytest.mark.asyncio
async def test_run_loop_reports_the_limited_model() -> None:
    calls: list[tuple[Any, ...]] = []

    async def reporter(*args: Any) -> None:
        calls.append(args)

    adapter = await _run_with(
        reporter,
        RateLimitHit(
            instrument=HARNESS, model=MODEL_A, wait_seconds=120.0, job_id="j1", sheet_num=1
        ),
    )

    assert calls == [(HARNESS, 120.0, "j1", 1, MODEL_A)]
    # One limit, two views: the baton holds the same route and not the instrument.
    assert HARNESS not in adapter.baton.get_rate_limited_instruments()
    assert adapter.baton.route_limited(HARNESS, MODEL_A)
    assert not adapter.baton.route_limited(HARNESS, MODEL_B)


@pytest.mark.asyncio
async def test_run_loop_reports_a_whole_instrument_limit_as_it_always_did() -> None:
    calls: list[tuple[Any, ...]] = []

    async def reporter(
        instrument: str, wait_seconds: float, job_id: str, sheet_num: int
    ) -> None:
        calls.append((instrument, wait_seconds, job_id, sheet_num))

    await _run_with(
        reporter,
        RateLimitHit(instrument=HARNESS, wait_seconds=120.0, job_id="j1", sheet_num=1),
    )

    assert calls == [(HARNESS, 120.0, "j1", 1)]


@pytest.mark.asyncio
async def test_manager_forwards_the_model_to_the_mirror(tmp_path: Path) -> None:
    from marianne.daemon.config import DaemonConfig
    from marianne.daemon.manager import JobManager

    manager = JobManager(
        DaemonConfig(
            max_concurrent_jobs=1,
            pid_file=tmp_path / "test.pid",
            state_db_path=tmp_path / "test-registry.db",
        )
    )

    await manager._on_rate_limit(HARNESS, 600.0, "j1", 1, MODEL_A)

    assert list(manager.rate_coordinator.active_limits) == [f"{HARNESS}:{MODEL_A}"]


# ---------------------------------------------------------------------------
# daemon.rate_limits: same shape, the held route as the key
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rate_limits_answer_keeps_its_shape_and_names_the_route(tmp_path: Path) -> None:
    from marianne.daemon.config import DaemonConfig
    from marianne.daemon.ipc.handler import RequestHandler
    from marianne.daemon.manager import JobManager
    from marianne.daemon.process import DaemonProcess

    config = DaemonConfig(
        max_concurrent_jobs=1,
        pid_file=tmp_path / "test.pid",
        state_db_path=tmp_path / "test-registry.db",
    )
    manager = JobManager(config)
    await manager.rate_coordinator.report_rate_limit(HARNESS, 600.0, "j1", 1, model=MODEL_A)
    await manager.rate_coordinator.report_rate_limit("other", 60.0, "j1", 2)
    handler = RequestHandler()
    DaemonProcess(config)._register_methods(handler, manager, health=None)

    answer = await handler._methods["daemon.rate_limits"]({}, None)

    assert sorted(answer["backends"]) == [f"{HARNESS}:{MODEL_A}", "other"]
    assert list(answer["backends"][f"{HARNESS}:{MODEL_A}"]) == ["seconds_remaining"]
    assert answer["active_limits"] == 2


def test_limit_line_names_the_model() -> None:
    lines = format_rate_limit_info({f"{HARNESS}:{MODEL_A}": {"seconds_remaining": 150.0}})

    assert lines == [f"Rate limit on {HARNESS}:{MODEL_A} — clears in 2m 30s"]


# ---------------------------------------------------------------------------
# mzt doctor
# ---------------------------------------------------------------------------


def _profile() -> Any:
    from marianne.core.config.instruments import (
        CliCommand,
        CliOutputConfig,
        CliProfile,
        InstrumentProfile,
    )

    return InstrumentProfile(
        name=HARNESS,
        display_name="Harness CLI",
        kind="cli",
        cli=CliProfile(
            command=CliCommand(executable="harness"),
            output=CliOutputConfig(format="text"),
        ),
    )


def _doctor(limits: dict[str, float | None], default: str | None = None) -> dict[str, Any]:
    profile = _profile().model_copy(update={"default_model": default})
    with (
        patch(
            "marianne.cli.commands.doctor._check_conductor_status",
            return_value=("running", 12345),
        ),
        patch(
            "marianne.cli.commands.doctor._active_rate_limited_instruments",
            return_value=limits,
        ),
        patch(
            "marianne.cli.commands.doctor._get_all_profiles",
            return_value={HARNESS: profile},
        ),
        patch(
            "marianne.cli.commands.doctor.probe_profile",
            return_value=ProfileProbe("ready", binary_path="/usr/bin/harness"),
        ),
    ):
        result = runner.invoke(app, ["doctor", "--json"])
    assert result.exit_code in (0, 1), result.stdout
    data: dict[str, Any] = json.loads(result.stdout)
    return data


def test_doctor_names_the_held_model_and_keeps_the_instrument_usable() -> None:
    """Another model is held; the default still runs, so the instrument counts as runnable."""
    held = _doctor({f"{HARNESS}:{MODEL_A}": 3600.0}, default=MODEL_B)
    whole = _doctor({HARNESS: 3600.0}, default=MODEL_B)

    instrument = held["instruments"][0]
    assert instrument["rate_limited"] is False, "its other models still run"
    assert instrument["rate_limited_models"] == {MODEL_A: 3600.0}
    assert instrument["default_model_rate_limited"] is False
    assert instrument["status"] == "warning"
    assert f"model {MODEL_A} rate-limited (clears in 1h 0m)" in instrument["detail"]
    # The only instrument is still usable, so "no instrument is ready" is not raised.
    assert held["errors_count"] == whole["errors_count"] - 1


@pytest.mark.parametrize("default", [MODEL_A, None])
def test_doctor_does_not_count_an_instrument_whose_default_model_is_held(
    default: str | None,
) -> None:
    """A score that names no model would be held: with the default held, or unknown."""
    held = _doctor({f"{HARNESS}:{MODEL_A}": 3600.0}, default=default)
    whole = _doctor({HARNESS: 3600.0}, default=default)

    instrument = held["instruments"][0]
    assert instrument["rate_limited"] is False
    assert instrument["default_model_rate_limited"] is True
    assert instrument["rate_limited_models"] == {MODEL_A: 3600.0}
    assert held["errors_count"] == whole["errors_count"], "not runnable, as when wholly limited"


def test_doctor_whole_instrument_limit_reads_as_before() -> None:
    data = _doctor({HARNESS: 3600.0})

    instrument = data["instruments"][0]
    assert instrument["rate_limited"] is True
    assert instrument["rate_limit_seconds_remaining"] == 3600.0
    assert instrument["rate_limited_models"] == {}
    assert "rate-limited (clears in 1h 0m)" in instrument["detail"]


def test_doctor_does_not_read_another_instruments_limit_as_this_ones_model() -> None:
    data = _doctor({f"{HARNESS}-two:{MODEL_A}": 60.0, f"{HARNESS}:": 60.0})

    assert data["instruments"][0]["rate_limited_models"] == {}
    assert data["instruments"][0]["default_model_rate_limited"] is False
    assert data["instruments"][0]["status"] == "ok"


# ---------------------------------------------------------------------------
# The conductor tells the baton each profile's default model
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_conductor_boot_gives_the_baton_every_profiles_default_model(
    tmp_path: Path,
) -> None:
    """Without it a sheet that names no model has an unknown model and any hold holds it."""
    from marianne.daemon.config import DaemonConfig
    from marianne.daemon.manager import JobManager

    manager = JobManager(
        DaemonConfig(
            max_concurrent_jobs=1,
            pid_file=tmp_path / "test.pid",
            state_db_path=tmp_path / "test-registry.db",
        )
    )
    await manager.start()
    try:
        registry = manager._instrument_registry
        adapter = manager._baton_adapter
        assert registry is not None and adapter is not None
        with_default = {p.name: p.default_model for p in registry.list_all() if p.default_model}
        assert with_default, "the builtin profiles include at least one default model"
        for name, default in with_default.items():
            assert adapter.baton.route_model(name, None) == default
        without = [p.name for p in registry.list_all() if not p.default_model]
        for name in without:
            assert adapter.baton.route_model(name, None) is None
    finally:
        await manager.shutdown(graceful=False)


def test_default_models_leave_out_a_profile_with_none() -> None:
    from types import SimpleNamespace

    from marianne.daemon.manager import JobManager

    profiles = {
        "a": SimpleNamespace(name="a", default_model=MODEL_A),
        "b": SimpleNamespace(name="b", default_model=None),
        "c": SimpleNamespace(name="c", default_model=""),
    }

    assert JobManager._default_models_from_profiles(profiles) == {"a": MODEL_A}


# ---------------------------------------------------------------------------
# mzt status: a waiting sheet shows when ITS route's hold ends
# ---------------------------------------------------------------------------


def test_status_shows_the_expiry_of_the_sheets_own_route() -> None:
    from unittest.mock import MagicMock

    from marianne.core.checkpoint import CheckpointState, JobStatus, SheetState
    from marianne.daemon.baton.core import BatonCore
    from marianne.daemon.baton.state import BatonSheetStatus, SheetExecutionState
    from marianne.daemon.manager import JobManager

    def sheet(num: int, model: str) -> SheetExecutionState:
        return SheetExecutionState(
            sheet_num=num, instrument_name=HARNESS, model=model, status=BatonSheetStatus.WAITING
        )

    held, free = sheet(1, MODEL_A), sheet(2, MODEL_B)
    baton = BatonCore()
    baton.register_instrument(HARNESS)
    baton.register_job("j1", {1: held, 2: free}, {})
    baton._handle_rate_limit_hit(
        RateLimitHit(
            instrument=HARNESS, model=MODEL_A, wait_seconds=3600.0, job_id="j1", sheet_num=1
        )
    )
    manager = MagicMock(spec=JobManager)
    manager._baton_adapter = MagicMock(_baton=baton)
    live = CheckpointState(
        job_id="j1",
        job_name="j1",
        total_sheets=2,
        status=JobStatus.RUNNING,
        sheets={1: SheetState(sheet_num=1), 2: SheetState(sheet_num=2)},
    )
    manager._live_states = {"j1": live}

    JobManager._on_baton_state_sync(manager, "j1", 1, "waiting", held)
    JobManager._on_baton_state_sync(manager, "j1", 2, "pending", free)

    assert live.sheets[1].rate_limit_expires_at is not None
    assert live.sheets[2].rate_limit_expires_at is None, "its model is not the held one"


# ---------------------------------------------------------------------------
# The wait label on a held sheet names the model
# ---------------------------------------------------------------------------


def test_status_wait_label_names_the_held_model() -> None:
    from marianne.cli.commands.status import format_dispatch_wait
    from marianne.core.checkpoint import SheetState

    sheet = SheetState(sheet_num=1, instrument_name=HARNESS)
    sheet.mark_dispatch_blocked("rate_limited", {"instrument": HARNESS, "model": MODEL_A})

    assert format_dispatch_wait(sheet) == f"waiting for rate limit: {HARNESS} model {MODEL_A}"


def test_status_wait_label_for_a_whole_instrument_is_unchanged() -> None:
    from marianne.cli.commands.status import format_dispatch_wait
    from marianne.core.checkpoint import SheetState

    sheet = SheetState(sheet_num=1, instrument_name=HARNESS)
    sheet.mark_dispatch_blocked("rate_limited", {"instrument": HARNESS})

    assert format_dispatch_wait(sheet) == f"waiting for rate limit: {HARNESS}"


def test_diagnose_wait_entry_names_the_held_model() -> None:
    from marianne.cli.commands.diagnose import _format_dispatch_wait_entry

    entry = {
        "dispatch_blocked_reason": "rate_limited",
        "dispatch_blocked_details": {"instrument": HARNESS, "model": MODEL_A},
    }

    assert _format_dispatch_wait_entry(entry) == (
        f"waiting for rate limit: {HARNESS} model {MODEL_A}"
    )


# ---------------------------------------------------------------------------
# Found by independent review of the first version of this change
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mirror_clears_one_route_by_the_name_it_lists() -> None:
    """``active_limits`` lists ``instrument:model``; that name clears that limit."""
    coordinator = RateLimitCoordinator()
    await coordinator.report_rate_limit(HARNESS, 600.0, "j1", 1, model=MODEL_A)
    await coordinator.report_rate_limit(HARNESS, 600.0, "j1", 2, model=MODEL_B)

    cleared = await coordinator.clear_limits(f"{HARNESS}:{MODEL_A}")

    assert cleared == 1
    assert list(coordinator.active_limits) == [f"{HARNESS}:{MODEL_B}"]


_BRACKETED = ("big[1m]", "model[fast]", "odd[/bold]")


def test_run_prints_bracketed_model_names_as_written() -> None:
    """Model names carry brackets (``name[1m]``); Rich must not eat or choke on them."""
    import importlib

    run_module = importlib.import_module("marianne.cli.commands.run")

    backends = {f"{HARNESS}:{name}": {"seconds_remaining": 60.0} for name in _BRACKETED}
    with run_module.console.capture() as capture:
        run_module._print_rate_limits(backends)
    shown = capture.get()

    for name in _BRACKETED:
        assert f"Rate limit on {HARNESS}:{name}" in shown


def test_status_prints_bracketed_model_names_as_written() -> None:
    import importlib
    from unittest.mock import AsyncMock

    status_module = importlib.import_module("marianne.cli.commands.status")

    backends = {f"{HARNESS}:{name}": {"seconds_remaining": 60.0} for name in _BRACKETED}
    with (
        patch("marianne.cli.helpers.query_rate_limits", new=AsyncMock(return_value=backends)),
        status_module.console.capture() as capture,
    ):
        status_module._show_active_rate_limits_sync()
    shown = capture.get()

    for name in _BRACKETED:
        assert f"Rate limit on {HARNESS}:{name}" in shown


def test_status_wait_label_prints_bracketed_model_names_as_written() -> None:
    import importlib

    from marianne.core.checkpoint import CheckpointState, JobStatus, SheetState

    status_module = importlib.import_module("marianne.cli.commands.status")
    sheets = {}
    for num, name in enumerate(_BRACKETED, start=1):
        sheet = SheetState(sheet_num=num, instrument_name=HARNESS)
        sheet.mark_dispatch_blocked("rate_limited", {"instrument": HARNESS, "model": name})
        sheets[num] = sheet
    job = CheckpointState(
        job_id="j1", job_name="j1", total_sheets=3, status=JobStatus.RUNNING, sheets=sheets
    )
    with status_module.console.capture() as capture:
        status_module._render_dispatch_waits(job)
    shown = capture.get()

    for name in _BRACKETED:
        assert f"waiting for rate limit: {HARNESS} model {name}" in shown


def test_doctor_prints_bracketed_model_names_as_written() -> None:
    limits: dict[str, float | None] = {f"{HARNESS}:{name}": 60.0 for name in _BRACKETED}
    with (
        patch(
            "marianne.cli.commands.doctor._check_conductor_status",
            return_value=("running", 12345),
        ),
        patch(
            "marianne.cli.commands.doctor._active_rate_limited_instruments",
            return_value=limits,
        ),
        patch(
            "marianne.cli.commands.doctor._get_all_profiles",
            return_value={HARNESS: _profile()},
        ),
        patch(
            "marianne.cli.commands.doctor.probe_profile",
            return_value=ProfileProbe("ready", binary_path="/usr/bin/harness"),
        ),
    ):
        result = runner.invoke(app, ["doctor"], env={"COLUMNS": "400"})
    shown = " ".join(result.stdout.split())

    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    for name in _BRACKETED:
        assert f"model {name} rate-limited" in shown


# ---------------------------------------------------------------------------
# Found by the second independent review
# ---------------------------------------------------------------------------


def _profile_with_default(default: str | None) -> Any:
    profile = _profile()
    return profile.model_copy(update={"default_model": default})


def _compile_offers(limits: dict[str, float | None], default: str | None) -> set[str]:
    from marianne.cli.commands.compile import _doctor_available_instruments

    with (
        patch(
            "marianne.cli.commands.doctor._active_rate_limited_instruments",
            return_value=limits,
        ),
        patch(
            "marianne.instruments.loader.load_all_profiles",
            return_value={HARNESS: _profile_with_default(default)},
        ),
        patch(
            "marianne.instruments.availability.probe_profile",
            return_value=ProfileProbe("ready", binary_path="/usr/bin/harness"),
        ),
    ):
        return _doctor_available_instruments()


def test_compile_does_not_offer_an_instrument_whose_default_model_is_held() -> None:
    """A compiled fleet names instruments, not models: it would run the default."""
    assert _compile_offers({f"{HARNESS}:{MODEL_A}": 600.0}, MODEL_A) == set()


def test_compile_offers_an_instrument_whose_held_model_is_not_its_default() -> None:
    assert _compile_offers({f"{HARNESS}:{MODEL_A}": 600.0}, MODEL_B) == {HARNESS}


def test_compile_does_not_offer_an_instrument_with_a_held_model_and_no_default() -> None:
    """Unknown default: the baton would hold an unnamed sheet, so compile must not pick it."""
    assert _compile_offers({f"{HARNESS}:{MODEL_A}": 600.0}, None) == set()


def test_compile_whole_instrument_limit_is_excluded_as_before() -> None:
    assert _compile_offers({HARNESS: 600.0}, MODEL_B) == set()
    assert _compile_offers({}, None) == {HARNESS}


# ---------------------------------------------------------------------------
# Found by the second-round review of the fixes
# ---------------------------------------------------------------------------


def _held_job(models: tuple[str, ...]) -> Any:
    from marianne.core.checkpoint import CheckpointState, JobStatus, SheetState

    sheets = {}
    for num, name in enumerate(models, start=1):
        sheet = SheetState(sheet_num=num, instrument_name=HARNESS)
        sheet.mark_dispatch_blocked("rate_limited", {"instrument": HARNESS, "model": name})
        sheets[num] = sheet
    return CheckpointState(
        job_id="j1",
        job_name="j1",
        total_sheets=len(models),
        status=JobStatus.RUNNING,
        sheets=sheets,
    )


def test_every_status_view_prints_bracketed_model_names_as_written() -> None:
    """The wait label carries the model into the sheet table and the summary too."""
    import importlib

    status_module = importlib.import_module("marianne.cli.commands.status")
    job = _held_job(_BRACKETED)

    for render in (status_module._render_sheet_details, status_module._render_sheet_summary):
        with status_module.console.capture() as capture:
            render(job)
        shown = capture.get()
        # The sheet table wraps the label across cell lines, so the name is
        # looked for on its own: brackets and all, nothing eaten as markup.
        for name in _BRACKETED:
            assert name in shown, (render.__name__, name)


def test_full_status_output_survives_a_bracketed_model_name() -> None:
    import importlib

    status_module = importlib.import_module("marianne.cli.commands.status")

    with status_module.console.capture() as capture:
        status_module._output_status_rich(_held_job(_BRACKETED))

    assert "odd[/bold]" in capture.get()


def test_diagnose_prints_bracketed_model_names_as_written() -> None:
    import importlib

    diagnose_module = importlib.import_module("marianne.cli.commands.diagnose")
    report = {
        "execution_timeline": [
            {
                "sheet_num": num,
                "dispatch_blocked_reason": "rate_limited",
                "dispatch_blocked_details": {"instrument": HARNESS, "model": name},
            }
            for num, name in enumerate(_BRACKETED, start=1)
        ]
    }

    with diagnose_module.console.capture() as capture:
        diagnose_module._display_diagnostic_report(_held_job(_BRACKETED), report)
    shown = capture.get()

    for name in _BRACKETED:
        assert f"waiting for rate limit: {HARNESS} model {name}" in shown
