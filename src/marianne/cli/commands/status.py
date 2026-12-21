"""Status commands for Marianne CLI.

This module implements job status display commands:
- `mzt status <job-id>` - Show detailed status for a specific job
- `mzt list` (list_jobs) - List scores from the conductor

★ Insight ─────────────────────────────────────
1. **Dual output modes**: Both JSON and Rich output are supported for all
   status commands. JSON mode enables scripting and CI/CD integration while
   Rich mode provides a human-friendly interactive experience.

2. **Watch mode implementation**: The status --watch flag uses a polling loop
   with screen clearing. This is simpler than event-driven updates but works
   universally across state backends (JSON files or SQLite).

3. **Circuit breaker inference**: The actual CircuitBreaker is a runtime object
   not persisted to state. We infer its likely state from failure patterns in
   the persisted sheet states to give operators visibility into retry behavior.
─────────────────────────────────────────────────
"""

from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    Progress,
    TextColumn,
)
from typing_extensions import (
    TypedDict,  # noqa: UP035  (pydantic needs typing_extensions.TypedDict on py<3.12)
)

from marianne.core.checkpoint import (
    CheckpointState,
    ErrorRecord,
    JobStatus,
    SheetState,
    SheetStatus,
    ValidationDetailDict,
)
from marianne.core.constants import SHEET_NUM_KEY
from marianne.core.logging import get_logger
from marianne.daemon.exceptions import (
    DaemonAccessDeniedError,
    DaemonNotRunningError,
    DaemonProtocolError,
    DaemonUnresponsiveError,
)
from marianne.daemon.types import JobDeadlineStatus, ScheduleStatus

from ..helpers import (
    RECORDED_JSON_KEYS,
    RECORDED_NOTE,
    ErrorMessages,
    RegistryUnavailable,
    conductor_absent,
    get_last_activity_time,
    read_recorded_jobs,
    recorded_job_or_exit,
    removed_workspace_option,
    report_daemon_access_denied,
    report_daemon_route_error,
    report_registry_unavailable,
    require_conductor,
)
from ..output import (
    StatusColors,
    console,
    create_sheet_details_table,
    create_synthesis_table,
    format_duration,
    format_relative_time,
    format_sheet_display_status,
    format_timestamp,
    format_validation_status,
    output_error,
    output_json,
)
from ..output import (
    format_error_code_for_display as _format_error_code,
)
from ..output import (
    infer_error_type as _infer_error_type,
)

_logger = get_logger("cli.status")

# Default circuit breaker failure threshold from CircuitBreakerConfig
_DEFAULT_CB_THRESHOLD: int = 5  # Must match CircuitBreakerConfig.failure_threshold default


class CircuitBreakerInference(TypedDict):
    """Inferred circuit breaker state from job failure patterns."""

    state: Literal["open", "closed"]
    consecutive_failures: int
    reason: str

def format_instrument_with_fallback(sheet: SheetState) -> str:
    """Format instrument name with fallback indicator if applicable.

    Shows the current instrument and, when fallback history exists,
    annotates with the previous instrument and reason.

    Examples:
        "claude-code"  (no fallback)
        "gemini-cli [dim](was claude-code: rate_limit_exhausted)[/dim]"
    """
    name = sheet.instrument_name or ""
    # #334: surface the per-sheet model override so two sheets sharing a
    # profile (e.g. two `instruments:` aliases over claude-code) but using
    # different models are distinguishable at a glance. Only the explicit
    # override is shown; a bare profile name means the profile default.
    if sheet.instrument_model:
        name = f"{name} ({sheet.instrument_model})"
    if sheet.instrument_resolution is not None:
        name = f"{sheet.instrument_resolution.requested} → {name}"
    if not sheet.instrument_fallback_history:
        return name
    last = sheet.instrument_fallback_history[-1]
    original = last.get("from", "")
    reason = last.get("reason", "fallback")
    # GH #434: say how long the previous instrument held the sheet. A
    # 1,800 s zero-output stall followed by a 69 s success must not read as
    # "69 s success" — the time went to the instrument that fell.
    spent = sum(
        float(a.get("duration_seconds") or 0.0)
        for a in sheet.attempt_history
        if a.get("instrument") == original
    )
    spent_str = f" after {format_duration(spent)}" if spent >= 1 else ""
    return f"{name} [dim](was {original}: {reason}{spent_str})[/dim]"


def format_dispatch_wait(sheet: SheetState) -> str | None:
    """Return a concise human label for a scheduler dispatch wait."""
    reason = getattr(sheet, "dispatch_blocked_reason", None)
    if not reason:
        return None
    details = getattr(sheet, "dispatch_blocked_details", {}) or {}
    if reason == "model_concurrency":
        model_key = details.get("model_key") or details.get("instrument") or "model"
        count = details.get("model_count")
        limit = details.get("model_limit")
        if count is not None and limit is not None:
            return f"waiting for model capacity: {model_key} ({count}/{limit})"
        return f"waiting for model capacity: {model_key}"
    if reason == "global_concurrency":
        running = details.get("global_running")
        limit = details.get("limit")
        if running is not None and limit is not None:
            return f"waiting for global capacity ({running}/{limit})"
        return "waiting for global capacity"
    if reason == "rate_limited":
        instrument = details.get("instrument") or sheet.instrument_name or "instrument"
        # A limit on one model holds that model alone (GH #640): name it.
        model = details.get("model")
        held = f"{instrument} model {model}" if model else instrument
        return f"waiting for rate limit: {held}"
    if reason == "circuit_breaker":
        instrument = details.get("instrument") or sheet.instrument_name or "instrument"
        return f"waiting for circuit breaker: {instrument}"
    if reason == "stagger":
        instrument = details.get("instrument") or sheet.instrument_name or "instrument"
        remaining = details.get("remaining_ms")
        if remaining is not None:
            return f"waiting for dispatch stagger: {instrument} ({remaining}ms)"
        return f"waiting for dispatch stagger: {instrument}"
    return f"waiting for dispatch: {reason}"


# =============================================================================
# CLI Commands
# =============================================================================


def status(
    job_id: str | None = typer.Argument(
        None,
        help="The score's run id (job id) to check status for. "
        "Omit to see all active scores.",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        "-j",
        help="Output status as JSON for machine parsing",
    ),
    watch: bool = typer.Option(
        False,
        "--watch",
        "-W",
        help="Continuously monitor status with live updates",
    ),
    watch_interval: int = typer.Option(
        5,
        "--interval",
        "-i",
        help="Refresh interval in seconds for --watch mode (default: 5)",
    ),
    _workspace: Path | None = removed_workspace_option("status"),
) -> None:
    """Show score status. Run with no arguments for an overview of all scores.

    With no arguments: shows conductor status and all active scores.
    With a score ID: shows detailed status for that specific score.

    With the conductor not running, answers from the conductor's registry,
    read-only, and says so: what it shows is the last recorded state.

    Examples:
        mzt status
        mzt status my-job
        mzt status my-job --json
        mzt status my-job --watch
    """
    if job_id is None:
        asyncio.run(_status_overview(json_output))
        return

    from ._shared import validate_job_id

    job_id = validate_job_id(job_id)
    if watch:
        asyncio.run(_status_job_watch(job_id, json_output, watch_interval))
    else:
        asyncio.run(_status_job(job_id, json_output))


def list_jobs(
    all_jobs: bool = typer.Option(
        False,
        "--all",
        "-a",
        help="Show all scores including completed, failed, and cancelled",
    ),
    status_filter: str | None = typer.Option(
        None,
        "--status",
        "-s",
        help="Filter by score status (queued, running, completed, failed, paused)",
    ),
    limit: int = typer.Option(
        20,
        "--limit",
        "-l",
        help="Maximum number of terminal (completed/failed/cancelled) scores to "
        "display; live scores (queued, running, paused) are always all shown",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Output as JSON array for machine parsing",
    ),
    _workspace: Path | None = removed_workspace_option("list"),
) -> None:
    """List scores from the conductor.

    By default shows only active scores (queued, running, paused).
    Use --all to include completed, failed, and cancelled scores.
    """
    asyncio.run(_list_jobs(all_jobs, status_filter, limit, json_output))


# =============================================================================
# Async Implementation Functions
# =============================================================================


async def _status_job(
    job_id: str,
    json_output: bool,
) -> None:
    """Asynchronously get and display status for a specific job.

    Routes through the conductor. With the conductor proven not running, reads
    the conductor's registry, read-only, and says that it did.
    """
    from marianne.daemon.detect import try_daemon_route
    from marianne.daemon.exceptions import JobSubmissionError

    params = {"job_id": job_id}
    schedule: dict[str, Any] | None = None
    deadline: dict[str, Any] | None = None
    try:
        routed, result = await try_daemon_route("job.status", params)
    except JobSubmissionError:
        # Conductor confirmed: job not found.
        output_error(
            f"Score not found: {job_id}",
            hints=["Run 'mzt list' to see available scores."],
            json_output=json_output,
        )
        raise typer.Exit(1) from None
    except (DaemonAccessDeniedError, DaemonUnresponsiveError, DaemonProtocolError) as exc:
        report_daemon_route_error(exc, json_output=json_output)
    except Exception as exc:
        # Conductor error (crash, resource exhaustion, etc.) — report truthfully.
        error_detail = f"{type(exc).__name__}: {exc}"
        _logger.error("status_conductor_error", error=error_detail, exc_info=True)
        output_error(
            f"Conductor error: {error_detail}",
            hints=[
                "Check conductor logs under the configured logging root "
                "(default: ~/.marianne/logs/conductor.log)."
            ],
            json_output=json_output,
        )
        raise typer.Exit(1) from None

    if routed and result:
        # Conductor returns CheckpointState when state file exists,
        # or JobMeta dict for queued jobs before first sheet runs.
        try:
            found_job = CheckpointState.model_validate(result)
            schedule = _public_schedule(result.get("schedule"))
            deadline = _public_deadline(result.get("deadline"))
        except Exception:  # noqa: BLE001 — structured logger reports checkpoint_model_validate_fallback
            _logger.debug("checkpoint_model_validate_fallback", exc_info=True)
            _output_meta_status(result, json_output)
            return
    elif routed and not result:
        # Conductor returned None — shouldn't happen with current protocol,
        # but handle gracefully.
        output_error(
            f"Score not found: {job_id}",
            hints=["Run 'mzt list' to see available scores."],
            json_output=json_output,
        )
        raise typer.Exit(1)
    else:
        # No conductor answered. With absence proven (not busy: GH #455) the
        # registry is the one place the last state is recorded.
        recorded = await recorded_job_or_exit(job_id, json_output=json_output)
        if not recorded.has_checkpoint:
            _output_meta_status(recorded.data, json_output, recorded=True)
            return
        try:
            found_job = CheckpointState.model_validate(recorded.data)
        except Exception:  # noqa: BLE001 — structured logger reports checkpoint_model_validate_fallback
            _logger.debug("checkpoint_model_validate_fallback", exc_info=True)
            _output_meta_status(recorded.data, json_output, recorded=True)
            return
        if json_output:
            _output_status_json(found_job, recorded=True)
            return
        console.print(f"[yellow]{RECORDED_NOTE}[/yellow]\n")
        _output_status_rich(found_job)
        return

    # Output as JSON if requested
    if json_output:
        _output_status_json(found_job, schedule=schedule, deadline=deadline)
        return

    # Display rich status output
    _output_status_rich(found_job, schedule=schedule, deadline=deadline)


async def _status_job_watch(
    job_id: str,
    json_output: bool,
    interval: int,
) -> None:
    """Continuously monitor job status with live updates.

    Routes through the conductor for each poll. Watching follows a live job, so
    it needs the conductor: a recorded state does not change.

    Args:
        job_id: Job ID to monitor.
        json_output: Output as JSON instead of rich formatting.
        interval: Refresh interval in seconds.
    """
    from marianne.daemon.detect import try_daemon_route
    from marianne.daemon.exceptions import JobSubmissionError

    console.print(f"[dim]Watching score [bold]{job_id}[/bold] (Ctrl+C to stop)[/dim]\n")

    try:
        while True:
            found_job: CheckpointState | None = None
            schedule: dict[str, Any] | None = None
            deadline: dict[str, Any] | None = None

            # Try conductor first
            params = {"job_id": job_id}
            try:
                routed, result = await try_daemon_route("job.status", params)
            except JobSubmissionError:
                # Conductor confirmed: job not found
                routed, result = True, None
            except (DaemonAccessDeniedError, DaemonUnresponsiveError, DaemonProtocolError) as exc:
                report_daemon_route_error(exc, json_output=json_output)
            except Exception as exc:  # noqa: BLE001 — structured logger reports watch_daemon_error
                # Conductor error — show the real error, not "not found"
                error_detail = f"{type(exc).__name__}: {exc}"
                _logger.warning("watch_daemon_error", error=error_detail)
                console.clear()
                output_error(
                    f"Conductor error: {error_detail}",
                    hints=[
                        "Check conductor health: mzt conductor-status",
                        "Pause or finish active scores before restarting: mzt restart",
                    ],
                )
                await asyncio.sleep(interval)
                continue

            if routed and result:
                try:
                    found_job = CheckpointState.model_validate(result)
                    schedule = _public_schedule(result.get("schedule"))
                    deadline = _public_deadline(result.get("deadline"))
                except Exception:  # noqa: BLE001 — structured logger reports watch_checkpoint_model_validate_fallback
                    _logger.debug("watch_checkpoint_model_validate_fallback", exc_info=True)
                    console.clear()
                    _output_meta_status(result, json_output)
                    await asyncio.sleep(interval)
                    continue
            elif not routed:
                require_conductor(routed, json_output=json_output)
                return  # unreachable

            # Clear screen and show status
            console.clear()

            if not found_job:
                if json_output:
                    err_msg = f"{ErrorMessages.JOB_NOT_FOUND}: {job_id}"
                    output_json({"error": err_msg})
                else:
                    output_error(
                        f"{ErrorMessages.JOB_NOT_FOUND}: {job_id}",
                        hints=["Run 'mzt list' to see available scores."],
                    )
            else:
                if json_output:
                    _output_status_json(found_job, schedule=schedule, deadline=deadline)
                else:
                    _output_status_rich(found_job, schedule=schedule, deadline=deadline)

                # Show watch mode indicator
                now = datetime.now(UTC)
                console.print(
                    f"\n[dim]Last updated: {now.strftime('%H:%M:%S')} "
                    f"| Refreshing every {interval}s | Press Ctrl+C to stop[/dim]"
                )

                # Exit watch mode if job is completed or failed
                if found_job.status in (JobStatus.COMPLETED, JobStatus.FAILED):
                    console.print(
                        f"\n[yellow]Score {found_job.status.value} - exiting watch mode[/yellow]"
                    )
                    break

            await asyncio.sleep(interval)

    except KeyboardInterrupt:
        console.print("\n[dim]Watch mode stopped[/dim]")


def _compute_elapsed(job: CheckpointState) -> float:
    """Compute elapsed seconds for a job, preferring actual duration for finished jobs."""
    if job.started_at:
        if job.completed_at:
            elapsed = (job.completed_at - job.started_at).total_seconds()
        else:
            elapsed = (datetime.now(UTC) - job.started_at).total_seconds()
        return max(elapsed, 0.0)  # Clamp: stale timestamps can go negative
    return 0.0


_ACTIVE_STATUSES = {"queued", "running", "paused"}
_RECENT_TERMINAL = {"completed", "failed", "cancelled"}


def _is_recurring_anchor(job: dict[str, Any]) -> bool:
    """Return whether a list entry represents the stable recurring score."""
    return (
        isinstance(job.get("schedule"), dict)
        and "--scheduled--" not in str(job.get("job_id", ""))
    )


def protocol_mismatch_warning(daemon_protocol_version: int) -> str | None:
    """Build a warning when the conductor speaks a different IPC version (#265).

    Args:
        daemon_protocol_version: The ``protocol_version`` the conductor
            advertised (0 when an older conductor omitted the field).

    Returns:
        A user-facing warning string, or None when versions match.
    """
    from marianne.daemon.ipc.protocol import PROTOCOL_VERSION

    if daemon_protocol_version == PROTOCOL_VERSION:
        return None
    return (
        f"Conductor speaks IPC protocol v{daemon_protocol_version}, this CLI "
        f"expects v{PROTOCOL_VERSION} — responses may not parse correctly. "
        "Restart the conductor on the installed version: wait for active "
        "scores to finish, then `mzt stop && mzt start`."
    )


async def _status_overview_recorded(json_output: bool) -> None:
    """The overview with no conductor running: the registry's last recorded state.

    Absence is proven the same way every other read proves it (a missing socket,
    or no live PID: GH #455); a busy conductor is reported busy and never read
    around. Nothing here asks the conductor, and nothing is written.
    """
    if not conductor_absent():
        report_daemon_route_error(DaemonNotRunningError(), json_output=json_output)
    try:
        jobs = await read_recorded_jobs()
    except RegistryUnavailable as exc:
        report_registry_unavailable(exc, json_output=json_output)

    active = [
        j for j in jobs
        if str(j.get("status", "")).lower() in _ACTIVE_STATUSES or _is_recurring_anchor(j)
    ]
    recent = [
        j for j in jobs
        if str(j.get("status", "")).lower() in _RECENT_TERMINAL and not _is_recurring_anchor(j)
    ][:5]

    if json_output:
        output_json({
            **RECORDED_JSON_KEYS,
            "jobs_known": True,
            "active_count": len(active),
            "active": active,
            "recent_count": len(recent),
            "recent": recent,
        })
        return

    console.print("[bold]Marianne Conductor:[/bold] [red]NOT RUNNING[/red]")
    console.print(f"[yellow]{RECORDED_NOTE}[/yellow]\n")
    if active:
        console.print("[bold]ACTIVE (as last recorded)[/bold]")
        _render_overview_jobs(active, show_elapsed=False)
    else:
        console.print("[dim]No active scores recorded.[/dim]")
    if recent:
        console.print("\n[bold]RECENT[/bold]")
        _render_overview_jobs(recent, show_elapsed=False)
    console.print("\n[dim]Use 'mzt status <score>' for a recorded score's details.[/dim]")


async def _status_overview(json_output: bool) -> None:
    """Show overview of all scores — like 'git status' for Marianne.

    Displays conductor status, active scores, and recent completions.
    """
    from marianne.daemon.detect import try_daemon_route

    # Check conductor
    try:
        routed, result = await try_daemon_route("daemon.health", {})
    except (DaemonAccessDeniedError, DaemonUnresponsiveError, DaemonProtocolError) as exc:
        report_daemon_route_error(exc, json_output=json_output)
    except Exception as exc:  # noqa: BLE001 — CLI boundary reports the error and exits unsuccessfully
        output_error(
            f"Cannot read conductor health: {exc}",
            json_output=json_output,
        )
        raise typer.Exit(1) from None

    if not routed:
        await _status_overview_recorded(json_output)
        return

    # Get job list
    try:
        jobs_routed, jobs_data = await try_daemon_route("job.list", {})
        if not jobs_routed or not isinstance(jobs_data, list):
            raise ValueError("Conductor job list is unavailable or invalid")
    except Exception as exc:  # noqa: BLE001 — CLI boundary reports the error and exits unsuccessfully
        detail = "access denied" if isinstance(exc, DaemonAccessDeniedError) else str(exc)
        if json_output:
            output_json({
                "conductor": "running",
                "jobs_known": False,
                "active_count": None,
                "recent_count": None,
                "error": f"Cannot read conductor job list: {detail}",
                "error_type": type(exc).__name__,
            })
        else:
            output_error(
                f"Conductor responded to health, but job status is unknown: {detail}"
            )
        raise typer.Exit(1) from None

    jobs: list[dict[str, Any]] = jobs_data

    # Split into active and recent
    active = [
        j
        for j in jobs
        if str(j.get("status", "")).lower() in _ACTIVE_STATUSES
        or _is_recurring_anchor(j)
    ]
    recent = [
        j for j in jobs
        if str(j.get("status", "")).lower() in _RECENT_TERMINAL
        and not _is_recurring_anchor(j)
    ]
    # Sort recent by submission time descending, limit to 5
    recent.sort(key=lambda j: j.get("submitted_at", 0) or 0, reverse=True)
    recent = recent[:5]

    health = result if isinstance(result, dict) else {}
    # #265: surface a CLI/conductor IPC protocol skew (0 = pre-versioning).
    skew_warning = protocol_mismatch_warning(
        int(health.get("protocol_version", 0) or 0)
    )

    if json_output:
        output_json({
            "conductor": "running",
            "jobs_known": True,
            "active_count": len(active),
            "active": active,
            "recent_count": len(recent),
            "recent": recent,
            "protocol_mismatch": skew_warning,
        })
        return

    # Conductor header
    uptime_str = _format_uptime(health.get("uptime_seconds"))
    console.print(
        f"[bold]Marianne Conductor:[/bold] [green]RUNNING[/green]"
        f"{f'  ({uptime_str})' if uptime_str else ''}"
    )
    if skew_warning:
        console.print(f"[yellow]⚠ {skew_warning}[/yellow]")
    console.print()

    # Active scores
    if active:
        console.print("[bold]ACTIVE[/bold]")
        _render_overview_jobs(active, show_elapsed=True)
    else:
        console.print("[dim]No active scores.[/dim]")

    # Recent completions
    if recent:
        console.print("\n[bold]RECENT[/bold]")
        _render_overview_jobs(recent, show_elapsed=False)

    total = len(active)
    summary_parts = []
    if total:
        summary_parts.append(f"{total} score{'s' if total != 1 else ''} active")
    else:
        summary_parts.append("No active scores")

    console.print(f"\n[dim]{'. '.join(summary_parts)}."
                  " Use 'mzt status <score>' for details.[/dim]")


def _render_overview_jobs(
    jobs: list[dict[str, Any]],
    *,
    show_elapsed: bool,
) -> None:
    """Render a compact list of jobs for the overview display."""
    _colors: dict[str, str] = {
        "queued": "yellow",
        "running": "green",
        "completed": "bright_green",
        "paused": "yellow",
        "failed": "red",
        "cancelled": "dim",
    }

    for dj in jobs:
        job_id = dj.get("job_id", "?")
        if isinstance(dj.get("schedule"), dict):
            job_id = f"{job_id} \\[recurring]"
            if not dj["schedule"].get("enabled", True):
                job_id = f"{job_id} \\[paused]"
        raw_status = str(dj.get("status", "unknown")).lower()
        color = _colors.get(raw_status, "white")
        status_str = f"[{color}]{raw_status.upper()}[/{color}]"

        # Build info parts
        parts = [f"  {job_id:<24s} {status_str}"]

        # Elapsed or total time
        submitted_at = dj.get("submitted_at")
        if show_elapsed and submitted_at and raw_status == "running":
            elapsed = datetime.now(UTC).timestamp() - submitted_at
            parts.append(f"  {format_duration(elapsed)} elapsed")
        elif not show_elapsed and submitted_at:
            parts.append(f"  {_format_daemon_timestamp(submitted_at)}")

        console.print("".join(parts))


def _format_uptime(seconds: float | None) -> str:
    """Format uptime seconds into a human-readable string."""
    if seconds is None:
        return ""
    s = int(seconds)
    if s < 60:
        return f"uptime {s}s"
    if s < 3600:
        return f"uptime {s // 60}m {s % 60}s"
    hours = s // 3600
    minutes = (s % 3600) // 60
    if hours < 24:
        return f"uptime {hours}h {minutes}m"
    days = hours // 24
    remaining_hours = hours % 24
    return f"uptime {days}d {remaining_hours}h"


async def _list_jobs(
    all_jobs: bool,
    status_filter: str | None,
    limit: int,
    json_output: bool = False,
) -> None:
    """List jobs from the daemon's persistent registry."""
    from marianne.daemon.detect import try_daemon_route

    try:
        routed, result = await try_daemon_route("job.list", {})
    except DaemonAccessDeniedError as exc:
        report_daemon_access_denied(exc, json_output=json_output)
    except (DaemonUnresponsiveError, DaemonProtocolError) as exc:
        report_daemon_route_error(exc, json_output=json_output)
    if not routed:
        report_daemon_route_error(DaemonNotRunningError(), json_output=json_output)

    jobs: list[dict[str, Any]] = result if isinstance(result, list) else []

    # Filter test artifacts by default — /tmp/pytest paths are test runs
    if not all_jobs and not status_filter:
        jobs = [
            j for j in jobs
            if not _is_test_artifact(j)
        ]

    # Filter: explicit --status overrides --all, otherwise default to active-only
    if status_filter:
        target = status_filter.lower()
        jobs = [j for j in jobs if str(j.get("status", "")).lower() == target]
    elif not all_jobs:
        jobs = [
            j
            for j in jobs
            if str(j.get("status", "")).lower() in _ACTIVE_STATUSES
            or _is_recurring_anchor(j)
        ]

    # Limit caps the terminal history only. A live row is never hidden by
    # paging: a conductor with 25 running jobs and a 20-row page told its
    # operator "0 RUNNING" for the ones that fell off (one venue, 20 Oct 2026).
    live = [j for j in jobs if _is_live_row(j)]
    rest = [j for j in jobs if not _is_live_row(j)]
    hidden = max(0, len(rest) - limit)
    jobs = live + rest[:limit]

    # JSON output mode (F-071): machine-parseable array
    if json_output:
        output_json(jobs)
        return

    if not jobs:
        if status_filter:
            console.print(f"[dim]No {status_filter} scores found.[/dim]")
        elif all_jobs:
            console.print("[dim]No scores found.[/dim]")
        else:
            console.print(
                "[dim]No active scores.[/dim]"
                " Use [bold]--all[/bold] to see score history."
            )
        return

    # Status color map
    _colors: dict[str, str] = {
        "queued": "yellow",
        "running": "green",
        "completed": "bright_green",
        "paused": "yellow",
        "failed": "red",
        "cancelled": "dim",
    }

    # Build rows: SCORE ID, STATUS, PROGRESS, SUBMITTED (relative)
    headers = ("SCORE ID", "STATUS", "PROGRESS", "SUBMITTED")
    rows: list[tuple[str, str, str, str]] = []
    for dj in jobs:
        raw_status = str(dj.get("status", "unknown"))
        job_id = str(dj.get("job_id", "?"))
        if isinstance(dj.get("schedule"), dict):
            job_id = f"{job_id} \\[recurring]"
            if not dj["schedule"].get("enabled", True):
                job_id = f"{job_id} \\[paused]"

        # Progress display — show completed/total and percentage
        progress_completed = dj.get("progress_completed", 0) or 0
        progress_total = dj.get("progress_total", 0) or 0
        if progress_total > 0:
            pct = int(progress_completed / progress_total * 100)
            progress_str = f"{progress_completed}/{progress_total} ({pct}%)"
        else:
            progress_str = "-"

        # Relative time for submitted_at
        submitted_at = dj.get("submitted_at")
        if submitted_at:
            submitted_dt = datetime.fromtimestamp(submitted_at, tz=UTC)
            time_str = format_relative_time(submitted_dt)
        else:
            time_str = "-"

        rows.append((
            job_id,
            raw_status,
            progress_str,
            time_str,
        ))

    widths = [len(hdr) for hdr in headers]
    for row in rows:
        for i, val in enumerate(row):
            widths[i] = max(widths[i], len(val))

    gap = "   "
    fmt = gap.join(f"{{:<{col_w}}}" for col_w in widths)

    # Header
    console.print(f"[bold]{fmt.format(*headers)}[/bold]", soft_wrap=True)

    # Rows
    for row in rows:
        color = _colors.get(row[1], "white")
        display_status = row[1].upper()
        styled = fmt.format(row[0], display_status, row[2], row[3])
        # Apply color to the status portion only
        styled = styled.replace(
            display_status,
            f"[{color}]{display_status}[/{color}]",
            1,
        )
        console.print(styled, soft_wrap=True)

    footer = f"{len(rows)} score(s)"
    if hidden:
        footer += f"; {hidden} older terminal run(s) not shown (raise --limit)"
    console.print(f"\n[dim]{footer}[/dim]")


def _is_live_row(job: dict[str, Any]) -> bool:
    """Queued, running, paused, or a recurring anchor: never paged out of `mzt list`."""
    return (
        str(job.get("status", "")).lower() in _ACTIVE_STATUSES
        or _is_recurring_anchor(job)
    )


def _is_test_artifact(job: dict[str, Any]) -> bool:
    """Check if a job is a test artifact (from pytest temp directories).

    Test artifacts pollute the list view with entries like 'chain-target'
    from '/tmp/pytest-of-user/...' workspaces. Hidden by default; shown
    with --all.
    """
    workspace = str(job.get("workspace", ""))
    return "/tmp/pytest" in workspace or "/pytest-" in workspace


def _format_daemon_timestamp(ts: float | None) -> str:
    """Format a Unix timestamp from daemon JobMeta."""
    if ts is None:
        return "-"
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d %H:%M")


# =============================================================================
# Output Formatters
# =============================================================================


def _public_schedule(raw: object) -> dict[str, Any] | None:
    """Validate and return the exact public recurrence projection."""
    if raw is None:
        return None
    try:
        schedule = ScheduleStatus.model_validate(raw).model_dump(mode="json")
        diagnostic = schedule.get("diagnostic")
        next_due = schedule["next_due_at"]
        if next_due is None:
            if diagnostic != "registry_data_error" or schedule["enabled"]:
                raise ValueError("next_due_at must be finite")
        else:
            next_due_at = float(next_due)
            if not math.isfinite(next_due_at):
                raise ValueError("next_due_at must be finite")
            # Platform timestamp ranges differ. Validate with the same conversion
            # used by human output so a payload accepted for JSON cannot later
            # crash Rich rendering on this host.
            datetime.fromtimestamp(next_due_at)
        if diagnostic is None:
            schedule.pop("diagnostic")
        return schedule
    except (OverflowError, OSError, TypeError, ValueError) as exc:
        _logger.warning(
            "schedule_status_invalid",
            error_type=type(exc).__name__,
        )
        return None


def _public_deadline(raw: object) -> dict[str, Any] | None:
    """Validate and return the conductor's deadline projection for a job.

    The conductor attaches it beside the checkpoint state; the state model
    does not carry it, so it travels separately, as the schedule does.
    """
    if raw is None:
        return None
    try:
        return JobDeadlineStatus.model_validate(raw).model_dump(mode="json", exclude_none=True)
    except (TypeError, ValueError) as exc:
        _logger.warning("deadline_status_invalid", error_type=type(exc).__name__)
        return None


# Why the conductor's RUNNING budget is not being charged, in the reader's words.
_CHARGE_HELD_LABELS = {
    "rate_limit": "waiting for a rate limit",
    "composer_decision": "waiting for a composer decision",
}

# What to do about a stopped charge that nothing ends on its own.
_CHARGE_HELD_HINTS = {
    "composer_decision": (
        "resolve it with `mzt resolve`, or `mzt cancel`; nothing times the wait out"
    ),
}


def _render_deadline_status(deadline: dict[str, Any]) -> None:
    """Say so when the job timeout is not being charged (GH #641, GH #504).

    Silent while the budget is charged: that is the ordinary case.
    """
    held_by = deadline.get("charge_held_by")
    if not held_by:
        return
    label = _CHARGE_HELD_LABELS.get(str(held_by), str(held_by))
    remaining = deadline.get("effective_remaining_seconds")
    left = (
        f" ({format_duration(float(remaining))} of the budget left)"
        if isinstance(remaining, int | float)
        else ""
    )
    # A newer conductor may name a reason this CLI has no label for; print it
    # as written, never as markup.
    hint = _CHARGE_HELD_HINTS.get(str(held_by))
    hint_text = f" ({hint})" if hint else ""
    console.print(f"\n  Job timeout: not charged while {escape(label)}{left}{hint_text}")


def _render_schedule_status(schedule: dict[str, Any]) -> None:
    """Render useful recurrence state without controller internals."""
    diagnostic = schedule.get("diagnostic")
    state = "ENABLED" if schedule["enabled"] else "PAUSED"
    if diagnostic == "registry_data_error":
        state = "DISABLED (registry data error)"
    console.print(f"\n  Recurring schedule: {state}")
    if schedule["next_due_at"] is None:
        console.print("  Next due: unavailable (durable schedule data damaged)")
    else:
        due = datetime.fromtimestamp(float(schedule["next_due_at"])).astimezone()
        console.print(f"  Next due: {due.strftime('%Y-%m-%d %H:%M %Z')}")
    drops = int(schedule["consecutive_drops"])
    if drops > 0:
        outcome = schedule.get("last_outcome") or "unknown"
        console.print(f"  Last drop: {outcome} ({drops} consecutive)")


def _output_meta_status(
    meta: dict[str, Any], json_output: bool, *, recorded: bool = False,
) -> None:
    """Render basic status from JobMeta when full CheckpointState is unavailable.

    This happens when the conductor has the job registered but the state file
    hasn't been written yet (job just started) or the workspace path doesn't
    resolve to a loadable state backend.
    """
    schedule = _public_schedule(meta.get("schedule"))
    deadline = _public_deadline(meta.get("deadline"))
    sanitized_meta = dict(meta)
    if schedule is None:
        sanitized_meta.pop("schedule", None)
    else:
        sanitized_meta["schedule"] = schedule
    if deadline is None:
        sanitized_meta.pop("deadline", None)
    else:
        sanitized_meta["deadline"] = deadline
    if recorded:
        sanitized_meta.update(RECORDED_JSON_KEYS)
    if json_output:
        output_json(sanitized_meta)
        return

    if recorded:
        console.print(f"[yellow]{RECORDED_NOTE}[/yellow]\n")
    job_id = meta.get("job_id", "unknown")
    status = meta.get("status", "unknown")
    color = {"running": "green", "queued": "blue", "failed": "red"}.get(status, "yellow")

    recurring_label = " \\[recurring]" if schedule is not None else ""
    console.print(Panel(
        f"[bold]{job_id}[/bold]{recurring_label}\n"
        f"ID: {job_id}\n"
        f"Status: [{color}]{status.upper()}[/{color}]",
        title="Score Status",
        border_style=color,
    ))

    submitted = meta.get("submitted_at")
    config_path = meta.get("config_path", "-")

    console.print(f"\n  Config: {config_path}")
    if submitted:
        console.print(f"  Submitted: {_format_daemon_timestamp(submitted)}")
    if schedule is not None:
        _render_schedule_status(schedule)
    if deadline is not None:
        _render_deadline_status(deadline)

    console.print(
        "\n[dim]Full status unavailable — state file not yet written "
        "or workspace path mismatch.[/dim]"
    )


def _loop_rows(job: CheckpointState) -> list[dict[str, Any]]:
    """One row per ``sheet.loops`` span: iteration, phase, exit reason, spend.

    A loop that ended on ``cost_limit_exceeded`` or ``max_iterations`` left
    its ``until`` unmet; nothing else in status said so (a rewrite proof,
    5 Nov 2026: the characterize loop stopped at $26.02 against a $25 cap
    with the floor unmet, and status read "$0.00").
    """
    flow = getattr(job, "flow", None)
    loops = getattr(flow, "loops", None) or {}
    rows: list[dict[str, Any]] = []
    for span, run in sorted(loops.items(), key=lambda kv: int(str(kv[0]).split("-")[0])):
        members = [job.sheets[n] for n in _span_sheets(str(span)) if n in job.sheets]
        spent = sum(getattr(s, "total_cost_usd", 0.0) or 0.0 for s in members) - (
            run.cost_baseline_usd or 0.0
        )
        rows.append({
            "span": str(span),
            "index": run.index_name,
            "iteration": run.iteration,
            "phase": run.phase,
            "completed_reason": run.completed_reason,
            "spent_usd": round(max(spent, 0.0), 4),
        })
    return rows


def _span_sheets(span: str) -> list[int]:
    start, _, end = span.partition("-")
    first = int(start)
    last = int(end) if end else first
    return list(range(first, last + 1))


def _render_loop_state(job: CheckpointState) -> None:
    rows = _loop_rows(job)
    if not rows:
        return
    console.print("\n[bold]Loops[/bold]")
    for row in rows:
        reason = row["completed_reason"]
        if row["phase"] == "completed":
            tone = "green" if reason == "condition_met" else "yellow"
            state = f"[{tone}]ended: {reason}[/{tone}] after {row['iteration']} pass(es)"
        else:
            state = f"pass {row['iteration']} ({row['phase']})"
        console.print(
            f"  sheets {row['span']} ({row['index']}): {state}, spent ${row['spent_usd']:.2f}"
        )
        if reason in ("cost_limit_exceeded", "max_iterations"):
            console.print(
                "    [dim]the loop's `until` was not met; the next stage ran on an "
                "unfinished span[/dim]"
            )


def _output_status_json(
    job: CheckpointState,
    *,
    schedule: dict[str, Any] | None = None,
    deadline: dict[str, Any] | None = None,
    recorded: bool = False,
) -> None:
    """Output job status as JSON.

    ``recorded`` marks a state read from the conductor's registry while no
    conductor runs: the output then says so, in the machine-readable keys too.
    """
    # Build a clean JSON representation
    # Use last_completed_sheet for progress since it's more reliable than counting sheets dict
    completed = job.last_completed_sheet
    total = job.total_sheets
    percent = (completed / total * 100) if total > 0 else 0.0

    # Collect recent errors for JSON output
    recent_errors_data: list[dict[str, Any]] = []
    for sheet_num, error in _collect_recent_errors(job, limit=5):
        recent_errors_data.append({
            SHEET_NUM_KEY: sheet_num,
            "timestamp": error.timestamp.isoformat() if error.timestamp else None,
            "error_type": error.error_type,
            "error_code": _format_error_code(error.error_code, None),
            "error_message": error.error_message,
        })

    # Get last activity time
    last_activity = get_last_activity_time(job)

    # Infer circuit breaker state
    cb_state = _infer_circuit_breaker_state(job)

    # Build per-sheet JSON with enhanced fields
    sheets_json: dict[str, dict[str, Any]] = {}
    for num, sheet in job.sheets.items():
        display_label, _ = format_sheet_display_status(
            sheet.status, sheet.validation_passed,
        )
        sheet_data: dict[str, Any] = {
            "status": sheet.status.value,
            "display_status": display_label,
            "attempt_count": sheet.attempt_count,
            "validation_passed": sheet.validation_passed,
            "error_message": sheet.error_message,
            "error_category": sheet.error_category,
            "error_code": sheet.error_code,
        }
        if sheet.execution_duration_seconds is not None:
            sheet_data["execution_duration_seconds"] = sheet.execution_duration_seconds
        if sheet.estimated_cost is not None:
            sheet_data["estimated_cost"] = sheet.estimated_cost
        if getattr(sheet, "total_cost_usd", 0.0):
            sheet_data["total_cost_usd"] = round(sheet.total_cost_usd, 4)
        if getattr(sheet, "cost_uncertain", False):
            sheet_data["cost_uncertain"] = True  # #373: $0 = unknown, not free
        if sheet.status == SheetStatus.IN_PROGRESS and sheet.started_at:
            elapsed = (datetime.now(UTC) - sheet.started_at).total_seconds()
            sheet_data["elapsed_seconds"] = round(elapsed, 1)
        if sheet.progress_snapshots:
            sheet_data["progress_snapshots"] = sheet.progress_snapshots
        if sheet.last_activity_at:
            sheet_data["last_activity_at"] = sheet.last_activity_at.isoformat()
        if sheet.dispatch_blocked_reason:
            sheet_data["dispatch_blocked_reason"] = sheet.dispatch_blocked_reason
            sheet_data["dispatch_blocked_at"] = (
                sheet.dispatch_blocked_at.isoformat()
                if sheet.dispatch_blocked_at
                else None
            )
            sheet_data["dispatch_blocked_details"] = sheet.dispatch_blocked_details
            sheet_data["dispatch_wait"] = format_dispatch_wait(sheet)
        if sheet.instrument_resolution is not None:
            sheet_data["instrument_resolution"] = sheet.instrument_resolution.model_dump(
                mode="json"
            )
        # GH #546: a summary of what the latest prompt was made of; the full
        # per-source receipt is in the checkpoint (hashes and sizes, no text).
        if sheet.prompt_receipt is not None:
            rcpt = sheet.prompt_receipt
            sheet_data["prompt_receipt"] = {
                "total_bytes": rcpt.total_bytes,
                "estimated_tokens": rcpt.estimated_tokens,
                "source_count": len(rcpt.sources) + rcpt.sources_omitted,
                "dropped_count": sum(1 for s in rcpt.sources if s.dropped_reason),
                "prompt_sha256": rcpt.prompt_sha256,
            }
        # GH #489: a response_format sheet's validated object, whole.
        if sheet.structured_output is not None:
            sheet_data["structured_output"] = sheet.structured_output
        if sheet.structured_output_omitted:
            sheet_data["structured_output_omitted"] = True
        sheets_json[str(num)] = sheet_data

    output: dict[str, Any] = {
        "job_id": job.job_id,
        "job_name": job.job_name,
        "status": job.status.value,
        "progress": {
            "completed": completed,
            "total": total,
            "percent": round(percent, 1),
        },
        "timing": {
            "created_at": job.created_at.isoformat() if job.created_at else None,
            "started_at": job.started_at.isoformat() if job.started_at else None,
            "updated_at": job.updated_at.isoformat() if job.updated_at else None,
            "completed_at": job.completed_at.isoformat() if job.completed_at else None,
            "last_activity": last_activity.isoformat() if last_activity else None,
        },
        "execution": {
            "current_sheet": job.current_sheet,
            "total_retry_count": job.total_retry_count,
            "rate_limit_waits": job.rate_limit_waits,
        },
        "cost": {
            "total_estimated_cost": job.total_estimated_cost,
            "total_input_tokens": _job_token_totals(job)["input"],
            "total_output_tokens": _job_token_totals(job)["output"],
            "total_cache_read_tokens": _job_token_totals(job)["cache_read"],
            "total_cache_write_tokens": _job_token_totals(job)["cache_write"],
            "cost_limit_reached": job.cost_limit_reached,
            "cost_confidence": _measured_cost_confidence(job),
        },
        "loops": _loop_rows(job),
        "circuit_breaker": cb_state,
        "hook_results_count": len(job.hook_results),
        "hooks_configured": len(
            job.config_snapshot.get("on_success", []) if job.config_snapshot else []
        ),
        "hooks_interrupted": bool(
            job.status == JobStatus.COMPLETED
            and job.config_snapshot
            and job.config_snapshot.get("on_success")
            and not job.hook_results
        ),
        "hook_failures": [
            {
                "hook_name": h.get("hook_name", h.get("name", "unknown")),
                "event": h.get("event"),
                "error": h.get("error", h.get("error_message", "")),
            }
            for h in job.hook_results
            if not h.get("success", False)
        ],
        "recent_errors": recent_errors_data,
        "error": job.error_message,
        "sheets": sheets_json,
    }
    if job.instrument_classes is not None:
        output["instrument_classes"] = {
            "digest": job.instrument_classes.digest,
            "layers": [layer.model_dump(mode="json") for layer in job.instrument_classes.layers],
        }

    # Add movement grouping when movement data is available (M3 step 31)
    if _has_movement_data(job):
        output["movements"] = _build_movement_groups(job)

    if schedule is not None:
        output["schedule"] = schedule
    if deadline is not None:
        output["deadline"] = deadline
    if recorded:
        output.update(RECORDED_JSON_KEYS)

    output_json(output)


_LARGE_SCORE_THRESHOLD = 50  # Switch to summary view above this sheet count


# =============================================================================
# Movement-Grouped Status Display (M3 step 31)
# =============================================================================


def _has_movement_data(job: CheckpointState) -> bool:
    """Check whether any sheet in the job has movement metadata populated.

    Returns True when at least one sheet has a non-None movement field,
    indicating the job was executed with sheet-first architecture entities.
    Legacy jobs (pre-instrument-plugin) will have all movements as None.
    """
    return any(s.movement is not None for s in job.sheets.values())


def _build_movement_groups(
    job: CheckpointState,
) -> list[dict[str, Any]]:
    """Build structured movement group data for JSON output or rendering.

    Groups sheets by their movement number and computes per-movement
    status, voice count, instrument, and descriptions. Movements are
    returned in sorted order.

    Args:
        job: The CheckpointState with sheet-first movement metadata.

    Returns:
        List of dicts, one per movement, with keys:
        - movement: int
        - status: str (completed, running, failed, pending, skipped)
        - sheet_count: int
        - voice_count: int (number of distinct voices, 0 for solo)
        - completed_count: int
        - instrument: str | None
        - description: str | None
        - sheets: list of sheet_num in this movement
    """
    from collections import defaultdict

    groups: dict[int, list[tuple[int, SheetState]]] = defaultdict(list)
    for sheet_num in sorted(job.sheets.keys()):
        sheet = job.sheets[sheet_num]
        mv = sheet.movement if sheet.movement is not None else 0
        groups[mv].append((sheet_num, sheet))

    # Extract descriptions from config snapshot
    descriptions: dict[int, str] = {}
    if job.config_snapshot:
        sheet_cfg = job.config_snapshot.get("sheet", {})
        raw_descs = sheet_cfg.get("descriptions", {})
        descriptions = {int(k): v for k, v in raw_descs.items()}

    result: list[dict[str, Any]] = []
    for mv_num in sorted(groups.keys()):
        mv_sheets = groups[mv_num]
        statuses = []
        voices: set[int] = set()
        instruments: set[str] = set()
        completed_count = 0

        for _sheet_num, sheet in mv_sheets:
            display_label, _ = format_sheet_display_status(
                sheet.status, sheet.validation_passed,
            )
            statuses.append(display_label)
            if sheet.voice is not None:
                voices.add(sheet.voice)
            if sheet.instrument_name:
                instruments.add(sheet.instrument_name)
            if display_label == "completed":
                completed_count += 1

        # Derive movement-level status
        if all(s == "completed" for s in statuses):
            mv_status = "completed"
        elif any(s == "failed" for s in statuses):
            mv_status = "failed"
        elif any(s in ("playing", "retrying", "waiting", "fermata") for s in statuses):
            mv_status = "running"
        elif all(s == "skipped" for s in statuses):
            mv_status = "skipped"
        else:
            mv_status = "pending"

        # Find the description — use the first sheet's description if available
        first_sheet_num = mv_sheets[0][0]
        desc = descriptions.get(first_sheet_num)

        result.append({
            "movement": mv_num,
            "status": mv_status,
            "sheet_count": len(mv_sheets),
            "voice_count": len(voices),
            "completed_count": completed_count,
            "instrument": next(iter(instruments)) if len(instruments) == 1 else None,
            "instruments": sorted(instruments) if len(instruments) > 1 else [],
            "description": desc,
            "sheets": [sn for sn, _ in mv_sheets],
        })

    return result


def _render_movement_grouped_details(
    job: CheckpointState,
    target_console: Console | None = None,
) -> None:
    """Render sheet details grouped by movement for rich status output.

    The hierarchy is:
      Movement N: Description    [status, duration]    instrument
        Voice 1: ...             [status, duration]
        Voice 2: ...             [status, duration]

    When all movements use the same instrument, the instrument column
    is suppressed to reduce noise. When there are no voices (solo
    movements), the voice sub-items are omitted.

    Args:
        job: CheckpointState with movement metadata on sheets.
        target_console: Console to print to. Uses module-level console if None.
    """
    con = target_console or console
    groups = _build_movement_groups(job)

    if not groups:
        return

    # Determine if instruments are heterogeneous
    all_instruments: set[str] = set()
    for g in groups:
        if g["instrument"]:
            all_instruments.add(g["instrument"])
        for instr in g.get("instruments", []):
            all_instruments.add(instr)
    show_instruments = len(all_instruments) > 1

    # Status icons
    icons: dict[str, str] = {
        "completed": "\u2713",
        "running": "\u25b6",
        "failed": "\u2717",
        "pending": "\u00b7",
        "skipped": "\u2298",
    }
    colors: dict[str, str] = {
        "completed": "green",
        "running": "blue",
        "failed": "red",
        "pending": "dim",
        "skipped": "dim",
    }

    con.print("\n[bold]Movements[/bold]")

    for g in groups:
        mv_num = g["movement"]
        mv_status = g["status"]
        icon = icons.get(mv_status, " ")
        color = colors.get(mv_status, "white")

        # Build the movement header line
        parts: list[str] = []
        parts.append(f"  [{color}]{icon}[/{color}]")
        parts.append(f" [bold]Movement {mv_num}[/bold]")

        if g["description"]:
            parts.append(f": {g['description']}")

        # Voice count
        if g["voice_count"] > 0:
            parts.append(f" ({g['voice_count']} voices)")

        # Status detail
        status_detail = f"[{color}]{mv_status}[/{color}]"
        if mv_status == "running" and g["sheet_count"] > 1:
            status_detail = (
                f"[{color}]{g['completed_count']}/{g['sheet_count']} complete[/{color}]"
            )
        elif mv_status == "completed":
            # Show duration if we can compute it
            durations = []
            for sn in g["sheets"]:
                sheet = job.sheets.get(sn)
                if sheet and sheet.execution_duration_seconds is not None:
                    durations.append(sheet.execution_duration_seconds)
            if durations:
                total_dur = max(durations)  # parallel: max, not sum
                status_detail += f" [dim]({format_duration(total_dur)})[/dim]"

        parts.append(f"    [{color}]{status_detail}[/{color}]" if mv_status != "completed"
                     else f"    {status_detail}")

        # Instrument (only when heterogeneous)
        if show_instruments:
            instr = g["instrument"] or ", ".join(g.get("instruments", []))
            if instr:
                parts.append(f"  [dim]{instr}[/dim]")

        con.print("".join(parts))

        # Show voice sub-items for harmonized movements
        if g["voice_count"] > 1:
            for sn in g["sheets"]:
                sheet = job.sheets.get(sn)
                if sheet is None or sheet.voice is None:
                    continue
                v_label, v_color = format_sheet_display_status(
                    sheet.status, sheet.validation_passed,
                )
                v_icon = icons.get(v_label, " ")

                voice_parts: list[str] = []
                voice_parts.append(f"      [{v_color}]{v_icon}[/{v_color}]")
                voice_parts.append(f" Voice {sheet.voice}")

                # Duration
                if sheet.status == SheetStatus.IN_PROGRESS and sheet.started_at:
                    elapsed = (
                        datetime.now(UTC) - sheet.started_at
                    ).total_seconds()
                    voice_parts.append(
                        f"  [{v_color}]{v_label}[/{v_color}]"
                        f" [dim]({format_duration(elapsed)})[/dim]"
                    )
                elif sheet.execution_duration_seconds is not None:
                    voice_parts.append(
                        f"  [{v_color}]{v_label}[/{v_color}]"
                        f" [dim]({format_duration(sheet.execution_duration_seconds)})[/dim]"
                    )
                else:
                    voice_parts.append(f"  [{v_color}]{v_label}[/{v_color}]")

                con.print("".join(voice_parts))


def _render_sheet_details(job: CheckpointState) -> None:
    """Render the sheet details table for rich status output.

    Shows elapsed time for in-progress sheets and duration for completed ones.
    When the job config includes sheet descriptions (GH#75), a Description
    column is added between the sheet number and status columns.

    For large scores (50+ sheets), shows a summary of counts-by-status
    with only non-pending/non-completed sheets listed individually.

    When sheets have movement metadata (sheet-first architecture), renders
    a movement-grouped hierarchical view instead of a flat table.
    """
    if not job.sheets:
        return

    # Movement-grouped display when movement data is available (M3 step 31)
    if _has_movement_data(job):
        _render_movement_grouped_details(job)
        return

    # Large scores get a summary view to avoid 700+ row tables (F-038)
    if len(job.sheets) >= _LARGE_SCORE_THRESHOLD:
        _render_sheet_summary(job)
        return

    # Extract descriptions from config snapshot (GH#75)
    descriptions: dict[int, str] = {}
    if job.config_snapshot:
        sheet_cfg = job.config_snapshot.get("sheet", {})
        raw_descs = sheet_cfg.get("descriptions", {})
        # Keys may be strings after JSON round-trip
        descriptions = {int(k): v for k, v in raw_descs.items()}

    has_descriptions = bool(descriptions)

    # Detect whether any sheet has instrument metadata (F-151)
    has_instruments = any(
        s.instrument_name for s in job.sheets.values()
    )

    # Detect whether any sheet has fallback history (widens instrument column)
    has_fallbacks = any(
        s.instrument_fallback_history for s in job.sheets.values()
    )

    console.print("\n[bold]Sheet Details[/bold]")
    sheet_table = create_sheet_details_table(
        has_descriptions=has_descriptions,
        has_instruments=has_instruments,
        has_fallbacks=has_fallbacks,
    )

    for sheet_num in sorted(job.sheets.keys()):
        sheet = job.sheets[sheet_num]
        display_label, sheet_color = format_sheet_display_status(
            sheet.status, sheet.validation_passed,
        )
        val_str = format_validation_status(sheet.validation_passed)

        # Build status string with elapsed time for in-progress sheets
        status_str = f"[{sheet_color}]{display_label}[/{sheet_color}]"
        if sheet.status == SheetStatus.IN_PROGRESS and sheet.started_at:
            elapsed = datetime.now(UTC) - sheet.started_at
            status_str += f" [dim]({format_duration(elapsed.total_seconds())})[/dim]"
        elif sheet.execution_duration_seconds is not None:
            status_str += f" [dim]({format_duration(sheet.execution_duration_seconds)})[/dim]"
        dispatch_wait = format_dispatch_wait(sheet)
        if dispatch_wait:
            # The label names a model; model names carry brackets.
            status_str += f" [dim]({escape(dispatch_wait)})[/dim]"

        error_str = ""
        if sheet.error_message:
            error_str = sheet.error_message[:50]
            if len(sheet.error_message) > 50:
                error_str += "..."

        row: list[str] = [str(sheet_num)]
        if has_descriptions:
            row.append(descriptions.get(sheet_num, ""))
        if has_instruments:
            row.append(format_instrument_with_fallback(sheet))

        row.extend([status_str, str(sheet.attempt_count), val_str, error_str])

        sheet_table.add_row(*row)

    console.print(sheet_table)

    # Show validation failure details for failed sheets
    failures: list[tuple[int, list[ValidationDetailDict]]] = []
    summarized_failures: list[tuple[int, list[str]]] = []
    for sheet_num in sorted(job.sheets.keys()):
        sheet = job.sheets[sheet_num]
        failed_validations = getattr(sheet, "failed_validations", []) or []
        if sheet.validation_passed is not False and not failed_validations:
            continue
        validation_details = getattr(sheet, "validation_details", []) or []
        if not validation_details and failed_validations:
            summarized_failures.append((sheet_num, list(failed_validations)))
            continue
        failed = [v for v in validation_details if not v.get("passed")]
        if failed:
            failures.append((sheet_num, failed))

    if failures or summarized_failures:
        console.print("\n[bold]Validation Failures[/bold]")
        for sheet_num, detailed_failures in failures:
            for v in detailed_failures:
                desc = v.get("description") or v.get("rule_type", "unknown")
                detail = v.get("error_message") or ""
                if detail:
                    console.print(f"  Sheet {sheet_num}: [red]{desc}[/red] — {detail}")
                else:
                    console.print(f"  Sheet {sheet_num}: [red]{desc}[/red]")
        for sheet_num, summary_failures in summarized_failures:
            console.print(
                f"  Sheet {sheet_num}: [red]{', '.join(summary_failures)}[/red]"
            )


def fermata_resolve_hint(job_id: str, sheet_num: int, reason: str | None) -> list[str]:
    """Lines telling the composer how to resolve a FERMATA'd sheet (#361).

    FERMATA pauses a sheet for a composer decision; resolution is a marker file
    the baton polls. Surface the reason + the (workspace-relative) marker path +
    the decisions inline so `mzt status` is actionable without docs.
    """
    rel = f"markers/fermata/{job_id}/sheet-{sheet_num}"
    return [
        f"  Sheet {sheet_num}: [magenta]⏸ FERMATA — awaiting composer decision[/magenta]"
        + (f" ({reason})" if reason else ""),
        f"    Resolve: [bold]mzt resolve {job_id} {sheet_num} <decision>[/bold] —",
        "      [dim]retry[/dim]   re-run the sheet from scratch",
        "      [dim]skip[/dim]    skip it, continue dependents",
        "      [dim]accept[/dim]  accept the last attempt as success",
        "      [dim]fail[/dim]    fail it, propagate to dependents",
        f"    (or create a marker file under the job workspace: [dim]{rel}.<decision>[/dim])",
    ]


def _render_fermata_hints(job: CheckpointState) -> None:
    """Show resolution instructions for any FERMATA'd sheet (#361).

    Runs for all score sizes (after the detail/summary sheet view) so a paused
    sheet's marker path + decisions are always discoverable from `mzt status`.
    """
    fermata_nums = [
        n for n in sorted(job.sheets) if job.sheets[n].status == SheetStatus.FERMATA
    ]
    if not fermata_nums:
        return
    console.print("\n[bold magenta]Awaiting Composer Decision (FERMATA)[/bold magenta]")
    for sheet_num in fermata_nums:
        for line in fermata_resolve_hint(
            job.job_id, sheet_num, job.sheets[sheet_num].fermata_reason
        ):
            console.print(line)
        # #203: surface the judgment client's most recent outcome (a defer
        # means the judge looked and handed it to you — its rationale is
        # model-generated and non-authoritative).
        judgment = job.sheets[sheet_num].last_judgment
        if judgment:
            verb = "resolved" if judgment.get("resolved") else "deferred"
            console.print(
                f"    [dim]Judge {verb}: {judgment.get('decision')} "
                f"(confidence {judgment.get('confidence', 0):.2f}) — "
                f"{judgment.get('rationale', '')}[/dim]"
            )


def _render_preflight_warnings(job: CheckpointState) -> None:
    """Show warn-only preflight notes for any sheet that has them (#202).

    Advisory only (e.g. rendered prompt estimated near/over the context window).
    These never blocked dispatch; surfacing them gives the composer visibility
    into prompt sizing before a backend token-limit failure.
    """
    flagged = [
        (n, job.sheets[n])
        for n in sorted(job.sheets)
        if getattr(job.sheets[n], "preflight_warnings", None)
    ]
    if not flagged:
        return
    console.print("\n[bold yellow]Preflight Warnings[/bold yellow]")
    for sheet_num, sheet in flagged:
        for warning in sheet.preflight_warnings:
            console.print(f"  Sheet {sheet_num}: [yellow]{warning}[/yellow]")


def _render_dispatch_waits(job: CheckpointState) -> None:
    """Show ready sheets held by scheduler capacity or provider state."""
    waits = [
        (n, job.sheets[n])
        for n in sorted(job.sheets)
        if getattr(job.sheets[n], "dispatch_blocked_reason", None)
    ]
    if not waits:
        return
    console.print("\n[bold yellow]Dispatch Waits[/bold yellow]")
    for sheet_num, sheet in waits[:20]:
        wait = format_dispatch_wait(sheet) or sheet.dispatch_blocked_reason or "waiting"
        at = (
            f" since {format_relative_time(sheet.dispatch_blocked_at)}"
            if sheet.dispatch_blocked_at
            else ""
        )
        console.print(f"  Sheet {sheet_num}: [yellow]{escape(wait)}[/yellow][dim]{at}[/dim]")
    if len(waits) > 20:
        console.print(f"  [dim]... and {len(waits) - 20} more dispatch waits[/dim]")


def _render_sheet_summary(job: CheckpointState) -> None:
    """Render a compact summary for large scores (50+ sheets).

    Instead of listing every sheet, shows counts-by-status and lists
    only sheets that are actively interesting (running, failed, retrying).
    Addresses F-038: status display unusable for large scores.
    """
    # Count sheets by status
    status_counts: dict[str, int] = {}
    interesting_sheets: list[tuple[int, Any]] = []  # (sheet_num, SheetState)

    for sheet_num in sorted(job.sheets.keys()):
        sheet = job.sheets[sheet_num]
        label, _ = format_sheet_display_status(sheet.status, sheet.validation_passed)
        status_counts[label] = status_counts.get(label, 0) + 1

        # Collect "interesting" sheets: playing, retrying, waiting, failed
        dispatch_blocked_reason = getattr(sheet, "dispatch_blocked_reason", None)
        if sheet.status in (
            SheetStatus.DISPATCHED,
            SheetStatus.IN_PROGRESS,
            SheetStatus.RETRY_SCHEDULED,
            SheetStatus.WAITING,
            SheetStatus.FERMATA,
            SheetStatus.FAILED,
        ) or dispatch_blocked_reason or (
            sheet.status == SheetStatus.COMPLETED and sheet.validation_passed is False
        ):
            interesting_sheets.append((sheet_num, sheet))

    console.print("\n[bold]Sheet Summary[/bold]")
    total = len(job.sheets)

    # Show counts as a compact line
    # Use display labels from format_sheet_display_status for color
    parts: list[str] = []
    order = [
        "completed", "playing", "retrying", "waiting", "fermata",
        "failed", "pending", "skipped", "cancelled",
    ]
    for label in order:
        count = status_counts.get(label, 0)
        if count == 0:
            continue
        color_map = {
            "completed": "bright_green",
            "playing": "green",
            "retrying": "yellow",
            "waiting": "yellow",
            "fermata": "magenta",
            "failed": "red",
            "pending": "dim",
            "skipped": "dim",
            "cancelled": "red",
        }
        color = color_map.get(label, "white")
        parts.append(f"[{color}]{count} {label}[/{color}]")

    # Add any status not in the predefined order
    for label, count in status_counts.items():
        if label not in order and count > 0:
            parts.append(f"{count} {label}")

    console.print(f"  {total} sheets: {', '.join(parts)}")

    # Show instrument breakdown when instruments are assigned (F-151)
    instrument_counts: dict[str, int] = {}
    for sheet in job.sheets.values():
        if sheet.instrument_name:
            instrument_counts[sheet.instrument_name] = (
                instrument_counts.get(sheet.instrument_name, 0) + 1
            )
    if instrument_counts:
        instr_parts = [
            f"[dim]{name}[/dim] ({count})"
            for name, count in sorted(instrument_counts.items())
        ]
        console.print(f"  Instruments: {', '.join(instr_parts)}")

    # Show interesting sheets individually
    if interesting_sheets:
        console.print("\n[bold]Active & Failed Sheets[/bold]")
        for sheet_num, sheet in interesting_sheets[:20]:  # Cap at 20
            display_label, sheet_color = format_sheet_display_status(
                sheet.status, sheet.validation_passed,
            )
            sheet_parts: list[str] = [
                f"  Sheet {sheet_num:>4d}:",
                f"[{sheet_color}]{display_label}[/{sheet_color}]",
            ]

            # Instrument + model
            if sheet.instrument_name:
                inst = sheet.instrument_name
                if sheet.instrument_model:
                    inst = f"{inst} ({sheet.instrument_model})"
                sheet_parts.append(f"[dim]{inst}[/dim]")

            # Attempts used
            attempts = sheet.attempt_count or 0
            if attempts > 1:
                sheet_parts.append(f"[dim]attempt {attempts}[/dim]")

            # Elapsed time for active sheets
            if sheet.status in (SheetStatus.DISPATCHED, SheetStatus.IN_PROGRESS):
                if sheet.started_at:
                    elapsed = datetime.now(UTC) - sheet.started_at
                    sheet_parts.append(f"[dim]{format_duration(elapsed.total_seconds())}[/dim]")
            elif sheet.execution_duration_seconds is not None:
                sheet_parts.append(f"[dim]{format_duration(sheet.execution_duration_seconds)}[/dim]")

            dispatch_wait = format_dispatch_wait(sheet)
            if dispatch_wait:
                sheet_parts.append(f"[yellow]{escape(dispatch_wait)}[/yellow]")

            # Error message for failed sheets
            if sheet.error_message:
                sheet_parts.append(f"— {sheet.error_message[:45]}...")

            console.print(" ".join(sheet_parts))

        if len(interesting_sheets) > 20:
            console.print(
                f"  [dim]... and {len(interesting_sheets) - 20} more[/dim]"
            )

    # Validation failures for completed-but-failed-validation sheets
    failures: list[tuple[int, list[ValidationDetailDict]]] = []
    summarized_failures: list[tuple[int, list[str]]] = []
    for sheet_num in sorted(job.sheets.keys()):
        sheet = job.sheets[sheet_num]
        failed_validations = getattr(sheet, "failed_validations", []) or []
        if sheet.validation_passed is not False and not failed_validations:
            continue
        validation_details = getattr(sheet, "validation_details", []) or []
        if not validation_details and failed_validations:
            summarized_failures.append((sheet_num, list(failed_validations)))
            continue
        failed = [v for v in validation_details if not v.get("passed")]
        if failed:
            failures.append((sheet_num, failed))

    if failures or summarized_failures:
        shown = failures[:10]  # Cap validation details too
        console.print("\n[bold]Validation Failures[/bold]")
        for sheet_num, detailed_failures in shown:
            for v in detailed_failures:
                desc = v.get("description") or v.get("rule_type", "unknown")
                detail = v.get("error_message") or ""
                if detail:
                    console.print(f"  Sheet {sheet_num}: [red]{desc}[/red] — {detail}")
                else:
                    console.print(f"  Sheet {sheet_num}: [red]{desc}[/red]")
        remaining_slots = max(0, 10 - len(shown))
        for sheet_num, summary_failures in summarized_failures[:remaining_slots]:
            console.print(
                f"  Sheet {sheet_num}: [red]{', '.join(summary_failures)}[/red]"
            )
        hidden_count = max(0, len(failures) - 10)
        if remaining_slots == 0:
            hidden_count += len(summarized_failures)
        else:
            hidden_count += max(0, len(summarized_failures) - remaining_slots)
        if hidden_count > 0:
            console.print(
                f"\n  [dim]... and {hidden_count} more validation failures. "
                f"Run 'mzt errors {job.job_id} --verbose' for details.[/dim]"
            )


def _render_recent_errors(job: CheckpointState) -> None:
    """Render the recent errors section with error source identity.

    Each error line includes sheet number, attempt number, and backend
    context (if available) so operators can trace exactly where the
    error occurred.
    """
    recent_errors = _collect_recent_errors(job, limit=3)
    if not recent_errors:
        return

    console.print("\n[bold red]Recent Errors[/bold red]")
    for sheet_num, error in recent_errors:
        type_style = StatusColors.get_error_color(error.error_type)

        message = error.error_message or ""
        if len(message) > 60:
            message = message[:57] + "..."

        # Build source identity: sheet + attempt + backend (if known)
        source_parts = [f"Sheet {sheet_num}", f"attempt {error.attempt_number}"]
        backend = error.context.get("backend") if error.context else None
        if backend:
            source_parts.append(str(backend))
        source_str = ", ".join(source_parts)

        code = _format_error_code(error.error_code, None)
        console.print(
            f"  [{type_style}]\u2022[/{type_style}] [{type_style}]{code}[/{type_style}]"
            f" [dim]({source_str})[/dim] - {message}"
        )

    console.print(
        f"\n[dim]  Use 'mzt errors {job.job_id}' for complete error history[/dim]"
    )


def _render_synthesis_results(job: CheckpointState) -> None:
    """Render the synthesis results table for rich status output."""
    if not job.synthesis_results:
        return

    # Bound to last 5 batches to avoid unbounded table growth
    _SYNTH_DISPLAY_LIMIT = 5
    all_batches = list(job.synthesis_results.items())
    display_batches = all_batches[-_SYNTH_DISPLAY_LIMIT:]
    hidden_count = len(all_batches) - len(display_batches)

    console.print("\n[bold]Synthesis Results[/bold]")
    if hidden_count > 0:
        console.print(
            f"  [dim]Showing last {_SYNTH_DISPLAY_LIMIT} of {len(all_batches)} batches[/dim]"
        )

    synth_table = create_synthesis_table()

    for batch_id, result in display_batches:
        sheets = result.get("sheets", [])
        sheets_str = ", ".join(str(s) for s in sheets[:4])
        if len(sheets) > 4:
            sheets_str += f" (+{len(sheets) - 4})"

        strategy = result.get("strategy", "merge")
        synth_status = result.get("status", "pending")
        synth_status_color = StatusColors.SYNTHESIS_STATUS.get(synth_status, "white")

        synth_table.add_row(
            batch_id[:12],
            sheets_str,
            strategy,
            f"[{synth_status_color}]{synth_status}[/{synth_status_color}]",
        )

    console.print(synth_table)


def _job_token_totals(job: CheckpointState) -> dict[str, int]:
    """Token totals for the job, summed from every sheet's attempt totals.

    The job-level ``total_input_tokens`` fields were never written by the
    baton (status printed 0 for every run), so the figure a reader sees is the
    sheet sum; the job fields remain as the larger of the two for old
    checkpoints a job-level tracker once filled.
    """
    sheets = list(job.sheets.values())
    totals = {
        "input": sum(getattr(s, "total_input_tokens", 0) or 0 for s in sheets),
        "output": sum(getattr(s, "total_output_tokens", 0) or 0 for s in sheets),
        "cache_read": sum(getattr(s, "total_cache_read_tokens", 0) or 0 for s in sheets),
        "cache_write": sum(getattr(s, "total_cache_write_tokens", 0) or 0 for s in sheets),
    }
    totals["input"] = max(totals["input"], job.total_input_tokens or 0)
    totals["output"] = max(totals["output"], job.total_output_tokens or 0)
    job_read = getattr(job, "total_cache_read_tokens", 0) or 0
    job_write = getattr(job, "total_cache_write_tokens", 0) or 0
    totals["cache_read"] = max(totals["cache_read"], job_read)
    totals["cache_write"] = max(totals["cache_write"], job_write)
    return totals


_COST_UNKNOWN_TEXT = "cost unknown (no sheet reported a measured cost)"


def _measured_cost_confidence(job: CheckpointState) -> float | None:
    """Lowest cost confidence among sheets that reported a measured cost.

    A sheet is measured when it carries a positive ``estimated_cost``, or
    when the baton priced it: ``total_cost_usd > 0`` and not
    ``cost_uncertain`` (``SheetState.record_attempt`` is the only writer of
    both, and nothing in src writes ``estimated_cost``). Returns ``None``
    when no sheet is measured. ``SheetState.cost_confidence`` defaults to
    1.0, so defaulting the min to 1.0 reported certainty about a cost nobody
    measured (#527).
    """
    return min(
        (s.cost_confidence for s in job.sheets.values() if _sheet_cost_is_measured(s)),
        default=None,
    )


def _sheet_cost_is_measured(sheet: SheetState) -> bool:
    if sheet.estimated_cost is not None and sheet.estimated_cost > 0:
        return True
    return sheet.total_cost_usd > 0 and not sheet.cost_uncertain


def _render_cost_summary(job: CheckpointState) -> None:
    """Render cost tracking summary — always shown for visibility.

    Cost information is displayed regardless of whether cost limits are
    enabled, so users are always aware of API spend. When cost limits
    are disabled, a warning is shown to encourage configuring them.
    """
    has_job_cost = job.total_estimated_cost > 0
    # The baton accumulates every attempt's priced cost on the sheet
    # (``total_cost_usd``); that is the figure a loop's ``cost_limit_usd`` and
    # the sheet cost cap read. ``estimated_cost`` is the last attempt's
    # figure and ``total_estimated_cost`` is only written by a job-level
    # tracker, so a run that stopped a loop at $26 showed "$0.00" here.
    sheet_accumulated = sum(getattr(s, "total_cost_usd", 0.0) or 0.0 for s in job.sheets.values())
    has_sheet_cost = sheet_accumulated > 0 or any(
        s.estimated_cost is not None and s.estimated_cost > 0
        for s in job.sheets.values()
    )

    # Extract cost limit and enabled status from config snapshot
    cost_limit: float | None = None
    cost_limits_enabled = False
    if job.config_snapshot:
        cost_limits_cfg = job.config_snapshot.get("cost_limits", {})
        if isinstance(cost_limits_cfg, dict):
            cost_limit = cost_limits_cfg.get("max_cost_per_job")
            cost_limits_enabled = bool(cost_limits_cfg.get("enabled", False))

    if cost_limit and cost_limits_enabled:
        limit_str = f"(limit: ${cost_limit:.2f})"
    elif cost_limit:
        limit_str = f"(limit: ${cost_limit:.2f}, not enforced)"
    else:
        limit_str = "(no limit set)"

    # Compute aggregate cost confidence from sheets.
    # If any sheet has low confidence (< 0.9), the overall cost is an estimate.
    # D-024: Users must know when costs are character-estimated vs API-reported.
    # #527: with no measured sheet (no positive ``estimated_cost`` and no
    # baton-priced, not cost-uncertain ``total_cost_usd``) the confidence is
    # unknown, so any total shown is an estimate, never a confident figure.
    min_confidence = _measured_cost_confidence(job)
    is_estimated = min_confidence is None or min_confidence < 0.9

    console.print("\n[bold]Cost Summary[/bold]")
    if has_job_cost:
        cost_val = job.total_estimated_cost
        if is_estimated:
            cost_display = f"~${cost_val:.2f} (est.)"
        else:
            cost_display = f"${cost_val:.2f}"
        console.print(
            f"  Cost: [yellow]{cost_display}[/yellow] {limit_str}"
        )
        tokens = _job_token_totals(job)
        console.print(f"  Input tokens:  {tokens['input']:,}")
        if tokens["cache_read"] or tokens["cache_write"]:
            share = tokens["cache_read"] / max(tokens["input"] + tokens["cache_read"], 1)
            console.print(
                f"  Cache read:    {tokens['cache_read']:,}  "
                f"({share:.0%} of input served from the prompt cache; "
                f"written {tokens['cache_write']:,})"
            )
        console.print(f"  Output tokens: {tokens['output']:,}")
        if is_estimated:
            console.print(
                "  [dim]Cost is estimated from output size — actual cost may be"
                " 10-100x higher. Use JSON output format for accurate tracking.[/dim]"
            )
        if job.cost_limit_reached:
            console.print("  [red]Cost limit reached — score was paused[/red]")
    elif has_sheet_cost:
        # Sum from individual sheets if job-level totals aren't populated
        total = sheet_accumulated or sum(
            s.estimated_cost for s in job.sheets.values() if s.estimated_cost
        )
        if is_estimated:
            cost_display = f"~${total:.2f} (est.)"
        else:
            cost_display = f"${total:.2f}"
        console.print(f"  Cost: [yellow]{cost_display}[/yellow] {limit_str} (from sheets)")
    else:
        # #527: nothing was measured, so the cost is unknown, not $0.00.
        # The phrase is long; the limit goes on its own line so it is not
        # wrapped mid-word on an 80-column terminal.
        console.print(f"  Cost: {_COST_UNKNOWN_TEXT}")
        console.print(f"  Limit: {limit_str}")

    _render_loop_state(job)

    # #373: distinguish a "cost-uncertain" $0 (instrument had no per-token
    # pricing, so cost was NOT computed) from a genuine $0 — a separate axis
    # from the character-estimate confidence above (#346).
    uncertain = sum(1 for s in job.sheets.values() if getattr(s, "cost_uncertain", False))
    if uncertain:
        console.print(
            f"  [yellow]⚠ {uncertain} sheet(s) ran on an instrument with no pricing"
            " or with unmeasured token usage — their cost is reported as $0 (unknown,"
            " not free). Add ModelCapacity pricing, or an interactive usage block, to"
            " the instrument profile for real tracking.[/yellow]"
        )

    if not cost_limits_enabled:
        console.print(
            "  [dim]Tip: Set cost_limits.enabled: true in your score"
            " to prevent unexpected charges[/dim]"
        )


def _render_hook_results(job: CheckpointState) -> None:
    """Render hook execution results if any are recorded.

    Also warns when hooks were configured but no results exist,
    indicating hooks were interrupted (e.g., daemon restart during
    cooldown) or never executed.
    """
    # Check if on_success hooks were configured
    configured_hooks: list[dict[str, Any]] = []
    if job.config_snapshot:
        configured_hooks = job.config_snapshot.get("on_success", [])

    if not job.hook_results and not configured_hooks:
        return

    if configured_hooks and not job.hook_results:
        # Only warn about missing hook results for completed jobs.
        # Running/pending jobs haven't reached hook execution yet.
        if job.status != JobStatus.COMPLETED:
            return
        console.print("\n[bold]Hook Results[/bold]")
        console.print(
            f"  [yellow]WARNING:[/yellow] {len(configured_hooks)} on_success "
            f"hook(s) configured but no results recorded"
        )
        console.print(
            "  [dim]Hooks may have been interrupted (e.g., conductor restart "
            "during cooldown)[/dim]"
        )
        for hook_cfg in configured_hooks:
            hook_type = hook_cfg.get("type", "unknown")
            desc = hook_cfg.get("description", "")
            label = f"{hook_type}: {desc}" if desc else hook_type
            job_path = hook_cfg.get("job_path", "")
            if job_path:
                console.print(f"  [yellow]\u2022[/yellow] {label} \u2192 {job_path}")
            else:
                console.print(f"  [yellow]\u2022[/yellow] {label}")
        return

    if not job.hook_results:
        return

    console.print("\n[bold]Hook Results[/bold]")

    # Show summary counts
    passed = sum(1 for h in job.hook_results if h.get("success", False))
    failed = len(job.hook_results) - passed

    console.print(f"  Total: {len(job.hook_results)} | "
                  f"[green]Passed: {passed}[/green] | "
                  f"[red]Failed: {failed}[/red]")

    # Warn if fewer results than configured hooks
    if configured_hooks and len(job.hook_results) < len(configured_hooks):
        missing = len(configured_hooks) - len(job.hook_results)
        console.print(
            f"  [yellow]WARNING:[/yellow] {missing} hook(s) did not produce results"
        )

    # Show details for failed hooks (most useful for diagnostics)
    failed_hooks = [hr for hr in job.hook_results if not hr.get("success", False)]
    for hook in failed_hooks[-3:]:  # Last 3 failures
        hook_type = hook.get("hook_type", hook.get("hook_name", "unknown"))
        desc = hook.get("description", "")
        error = hook.get("error_message", hook.get("error", ""))
        if len(error) > 80:
            error = error[:77] + "..."
        label = f"{hook_type}: {desc}" if desc else hook_type
        console.print(f"  [red]\u2022[/red] {label} \u2014 {error}")


def _render_progress_snapshots(job: CheckpointState) -> None:
    """Render progress snapshots for any in-progress sheets.

    Shows real-time execution progress: bytes received, lines processed,
    and current phase. Only displays for sheets currently executing.
    """
    for sheet_num in sorted(job.sheets.keys()):
        sheet = job.sheets[sheet_num]
        if sheet.status != SheetStatus.IN_PROGRESS:
            continue
        if not sheet.progress_snapshots:
            continue

        console.print(f"\n[bold]Live Progress — Sheet {sheet_num}[/bold]")
        latest = sheet.progress_snapshots[-1]

        phase = latest.get("phase", "unknown")
        phase_color = {"starting": "yellow", "executing": "blue", "completed": "green"}.get(
            phase, "white"
        )
        console.print(f"  Phase: [{phase_color}]{phase}[/{phase_color}]")

        bytes_recv = latest.get("bytes_received")
        if bytes_recv is not None:
            from marianne.cli.output import format_bytes
            console.print(f"  Output received: {format_bytes(bytes_recv)}")

        lines = latest.get("lines_received")
        if lines is not None:
            console.print(f"  Lines received: {lines:,}")

        elapsed = latest.get("elapsed_seconds")
        if elapsed is not None:
            console.print(f"  Elapsed: {format_duration(elapsed)}")

        if sheet.last_activity_at:
            console.print(f"  Last activity: {format_timestamp(sheet.last_activity_at)}")

        snap_count = len(sheet.progress_snapshots)
        if snap_count > 1:
            console.print(f"  [dim]({snap_count} snapshots captured)[/dim]")


def _render_now_playing(
    job: CheckpointState,
    *,
    target_console: Console | None = None,
) -> None:
    """Render 'Now Playing' section showing currently active sheets.

    Shows sheet number, description (if available), instrument, and elapsed time
    for each in-progress sheet. Helps composers understand what's executing right
    now without reading a full sheet table.

    Args:
        job: CheckpointState with sheet data.
        target_console: Console to print to. Uses module-level console if None.
    """
    con = target_console or console

    # Musicians are "playing" when DISPATCHED or IN_PROGRESS.
    # The baton uses DISPATCHED for actively executing sheets.
    _playing = (SheetStatus.DISPATCHED, SheetStatus.IN_PROGRESS)
    active: list[tuple[int, SheetState]] = []
    for sheet_num in sorted(job.sheets.keys()):
        sheet = job.sheets[sheet_num]
        if sheet.status in _playing:
            active.append((sheet_num, sheet))

    if not active:
        return

    # Extract descriptions from config snapshot
    descriptions: dict[int, str] = {}
    if job.config_snapshot:
        sheet_cfg = job.config_snapshot.get("sheet", {})
        raw_descs = sheet_cfg.get("descriptions", {})
        descriptions = {int(k): v for k, v in raw_descs.items()}

    con.print("\n[bold]Now Playing[/bold]")
    for sheet_num, sheet in active[:10]:
        parts: list[str] = [f"  \u266a Sheet {sheet_num}"]

        # Movement context
        if sheet.movement is not None:
            parts.append(f"M{sheet.movement}")

        # Description
        desc = descriptions.get(sheet_num, "")
        if desc:
            # Truncate long descriptions
            if len(desc) > 30:
                desc = desc[:27] + "..."
            parts.append(desc)

        # Instrument + model
        if sheet.instrument_name:
            inst_label = sheet.instrument_name
            if sheet.instrument_model:
                inst_label = f"{inst_label} ({sheet.instrument_model})"
            parts.append(f"[dim]{inst_label}[/dim]")

        # Elapsed time
        if sheet.started_at:
            elapsed = (datetime.now(UTC) - sheet.started_at).total_seconds()
            parts.append(f"[dim]{format_duration(elapsed)}[/dim]")

        con.print(" \u00b7 ".join(parts))

    if len(active) > 10:
        con.print(f"  [dim]... and {len(active) - 10} more active sheets[/dim]")


def _render_compact_stats(job: CheckpointState) -> None:
    """Render timing and execution stats in a compact format.

    Replaces the verbose separate Timing and Execution Stats sections with
    a compact Stats section that prioritizes relative time and useful numbers.
    """
    console.print("\n[bold]Stats[/bold]")

    # Timing line: uses relative times for context
    parts: list[str] = []
    if job.started_at:
        parts.append(f"Started: {format_relative_time(job.started_at)}")
    last_activity = get_last_activity_time(job)
    if last_activity:
        parts.append(f"Last activity: {format_relative_time(last_activity)}")

    _SEP = " \u00b7 "
    if parts:
        console.print("  " + _SEP.join(parts))

    # Execution numbers: only show non-zero stats
    exec_parts: list[str] = []
    exec_parts.append(f"Sheets: {job.last_completed_sheet}/{job.total_sheets}")
    if job.total_retry_count > 0:
        exec_parts.append(f"Retries: {job.total_retry_count}")
    if job.rate_limit_waits > 0:
        exec_parts.append(f"Rate waits: {job.rate_limit_waits}")
        if job.status == JobStatus.RUNNING:
            _show_active_rate_limits_sync()
    quota_waits = getattr(job, "quota_waits", 0)
    if quota_waits > 0:
        exec_parts.append(f"Quota waits: {quota_waits}")

    console.print("  " + _SEP.join(exec_parts))

    # F-068: Show completed timestamp for terminal jobs
    if job.completed_at and job.status.is_terminal:
        console.print(f"  Completed: {format_relative_time(job.completed_at)}")


def _output_status_rich(
    job: CheckpointState,
    *,
    schedule: dict[str, Any] | None = None,
    deadline: dict[str, Any] | None = None,
) -> None:
    """Output job status with rich formatting."""
    status_color = StatusColors.get_job_color(job.status)

    # Build header with movement context when available
    header_lines: list[str] = []

    # Movement context line — shows current movement for running jobs
    if _has_movement_data(job) and job.status == JobStatus.RUNNING:
        groups = _build_movement_groups(job)
        current_mv = next((g for g in groups if g["status"] == "running"), None)
        total_movements = len(groups)
        if current_mv is not None:
            mv_num = current_mv["movement"]
            mv_desc = current_mv.get("description") or ""
            if mv_desc:
                header_lines.append(
                    f"Movement {mv_num} of {total_movements} \u00b7 {mv_desc}"
                )
            else:
                header_lines.append(f"Movement {mv_num} of {total_movements}")

    recurring_label = " \\[recurring]" if schedule is not None else ""
    header_lines.append(f"[bold]{job.job_name}[/bold]{recurring_label}")
    if job.job_id != job.job_name:
        header_lines.append(f"ID: [cyan]{job.job_id}[/cyan]")
    header_lines.append(
        f"Status: [{status_color}]{job.status.value.upper()}[/{status_color}]"
        f" \u00b7 {format_duration(_compute_elapsed(job))} elapsed"
    )

    console.print(Panel(
        "\n".join(header_lines),
        title="Score Status",
        border_style=status_color,
    ))

    if schedule is not None:
        _render_schedule_status(schedule)
    if deadline is not None:
        _render_deadline_status(deadline)

    # Progress bar
    console.print("\n[bold]Progress[/bold]")
    with Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(bar_width=40),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TextColumn("({task.completed}/{task.total})"),
        console=console,
        transient=False,
    ) as progress:
        progress.add_task("Sheets", total=job.total_sheets, completed=job.last_completed_sheet)
        progress.refresh()

    # Now Playing — show active sheets with context
    _render_now_playing(job)

    # Parallel execution info (compact)
    if job.parallel_enabled and job.parallel_batches_executed > 0:
        console.print(
            f"\n[dim]Parallel: {job.parallel_max_concurrent} concurrent"
            f" \u00b7 {job.parallel_batches_executed} batches[/dim]"
        )

    _render_synthesis_results(job)
    _render_sheet_details(job)

    # #361: how to resolve any FERMATA'd (composer-decision) sheet.
    _render_fermata_hints(job)

    # Scheduler waits are not execution failures, but they must be visible.
    _render_dispatch_waits(job)

    # #202: warn-only preflight notes (prompt sizing vs context window).
    _render_preflight_warnings(job)

    # Progress snapshots for in-progress sheets
    _render_progress_snapshots(job)

    # Error/info message
    if job.error_message:
        if "Recovered from stale" in job.error_message or "ready to resume" in job.error_message:
            console.print(f"\n[bold cyan]Note:[/bold cyan] {job.error_message}")
        else:
            console.print(f"\n[bold red]Error:[/bold red] {job.error_message}")

    # Stats — compact line combining timing and execution stats
    _render_compact_stats(job)

    # Cost summary
    _render_cost_summary(job)

    # Hook execution results
    _render_hook_results(job)

    _render_recent_errors(job)

    # Circuit breaker state indicator
    cb_state = _infer_circuit_breaker_state(job)
    if cb_state:
        cb_color = {"open": "red", "half_open": "yellow", "closed": "green"}.get(
            cb_state["state"], "white"
        )
        reason = cb_state.get("reason", "")
        cb_source = "persisted" if reason.startswith("Persisted:") else "inferred"
        console.print(f"\n[bold]Circuit Breaker ({cb_source})[/bold]")
        console.print(f"  State: [{cb_color}]{cb_state['state'].upper()}[/{cb_color}]")
        console.print(f"  Consecutive failures: {cb_state['consecutive_failures']}")
        if reason:
            console.print(f"  [dim]{reason}[/dim]")

    # Suggest diagnose for failed jobs
    if job.status == JobStatus.FAILED:
        console.print(
            f"\n[yellow]Run 'mzt diagnose {job.job_id}' for a full diagnostic report.[/yellow]"
        )


def _show_active_rate_limits_sync() -> None:
    """Query and display active rate limits (sync wrapper).

    Used by the status display to show time-remaining info when the job
    has rate limit waits. Runs the async query in a new event loop since
    the status renderer is synchronous.

    Fail-open: never raises. If the query fails, nothing is shown.
    """
    import asyncio

    from ..output import format_rate_limit_info

    async def _query() -> list[str]:
        from ..helpers import query_rate_limits

        backends = await query_rate_limits()
        if not backends:
            return []
        return format_rate_limit_info(backends)

    try:
        # The status command may already be inside an event loop.
        # Use a fresh loop if needed.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None:
            # Already in an async context — can't use asyncio.run.
            # Fall back to creating a task (won't block, but won't show info).
            return
        lines = asyncio.run(_query())
        if lines:
            console.print("  [bold]Active limits:[/bold]")
            for line in lines:
                # The line names a model; model names carry brackets.
                console.print(f"    [yellow]{escape(line)}[/yellow]")
    except Exception:  # noqa: BLE001 — fail-open: rate-limit info is extra, never blocks status
        _logger.debug("status.rate_limit_info_unavailable", exc_info=True)


# =============================================================================
# Helper Functions
# =============================================================================


def _collect_recent_errors(
    job: CheckpointState,
    limit: int = 3,
) -> list[tuple[int, ErrorRecord]]:
    """Collect the most recent errors from sheet states.

    Args:
        job: CheckpointState to collect errors from.
        limit: Maximum number of errors to return.

    Returns:
        List of (sheet_num, ErrorRecord) tuples, sorted by timestamp descending.
    """
    all_errors: list[tuple[int, ErrorRecord]] = []

    for sheet_num, sheet in job.sheets.items():
        # Collect from error_history
        for error in sheet.error_history:
            all_errors.append((sheet_num, error))

        # If no history but has error_message, create synthetic record
        if not sheet.error_history and sheet.error_message:
            synthetic = ErrorRecord(
                error_type=_infer_error_type(sheet.error_code or sheet.error_category),
                error_code=_format_error_code(sheet.error_code, sheet.error_category),
                error_message=sheet.error_message,
                attempt_number=max(sheet.attempt_count, 1),
                stdout_tail=sheet.stdout_tail,
                stderr_tail=sheet.stderr_tail,
                context={
                    "exit_code": sheet.exit_code,
                    "exit_signal": sheet.exit_signal,
                    "exit_reason": sheet.exit_reason,
                },
            )
            if sheet.completed_at:
                synthetic.timestamp = sheet.completed_at
            all_errors.append((sheet_num, synthetic))

    # Job-level failure with no sheet error (wall deadline, admission) — GH #405.
    if not all_errors and job.error_message:
        job_error = ErrorRecord(
            error_type="permanent",
            error_code=_format_error_code(None, None),
            error_message=job.error_message,
            attempt_number=1,
            context={"terminal_reason": job.terminal_reason, "scope": "job"},
        )
        if job.completed_at:
            job_error.timestamp = job.completed_at
        all_errors.append((0, job_error))

    # Sort by timestamp (most recent first) and take limit
    all_errors.sort(key=lambda x: x[1].timestamp, reverse=True)
    return all_errors[:limit]


def _infer_circuit_breaker_state(job: CheckpointState) -> CircuitBreakerInference | None:
    """Get circuit breaker state from persisted history, falling back to inference.

    Prefers ground-truth from ``circuit_breaker_history`` (populated when
    the baton records CB transitions at runtime). Falls back to the legacy
    heuristic for state files that predate CB persistence.

    Args:
        job: CheckpointState to analyze.

    Returns:
        CircuitBreakerInference with state info, or None if no relevant data.
    """
    # --- Ground truth: persisted circuit breaker history ---
    cb_history = getattr(job, "circuit_breaker_history", None)
    if cb_history:
        latest = cb_history[-1]
        return CircuitBreakerInference(
            state=latest.get("state", "closed"),
            consecutive_failures=latest.get("consecutive_failures", 0),
            reason=f"Persisted: {latest.get('trigger', 'unknown')}",
        )

    # --- Backward-compat fallback: infer from failure patterns ---
    if not job.sheets:
        return None

    # Count consecutive failures from the end
    sorted_sheets = sorted(job.sheets.items(), key=lambda x: x[0], reverse=True)
    consecutive_failures = 0

    for _sheet_num, sheet in sorted_sheets:
        if sheet.status == SheetStatus.FAILED:
            consecutive_failures += 1
        elif sheet.status == SheetStatus.COMPLETED:
            break
        # PENDING/IN_PROGRESS don't count

    if consecutive_failures == 0:
        return None  # No failures, circuit likely closed, nothing special to show

    threshold = _DEFAULT_CB_THRESHOLD

    if consecutive_failures >= threshold:
        return CircuitBreakerInference(
            state="open",
            consecutive_failures=consecutive_failures,
            reason=f"\u2265{threshold} consecutive failures detected (inferred)",
        )
    return CircuitBreakerInference(
        state="closed",
        consecutive_failures=consecutive_failures,
        reason=f"Under threshold ({consecutive_failures}/{threshold}) (inferred)",
    )


# =============================================================================
# Clear Jobs Command
# =============================================================================


def clear(
    job: list[str] | None = typer.Option(
        None,
        "--score",
        "-j",
        help="Specific score ID(s) to clear. Can be repeated.",
    ),
    status_filter: list[str] | None = typer.Option(
        None,
        "--status",
        "-s",
        help="Status(es) to clear: failed, completed, cancelled. "
        "Can be repeated. Defaults to all terminal statuses.",
    ),
    older_than: float | None = typer.Option(
        None,
        "--older-than",
        help="Only clear scores older than this many seconds.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Skip confirmation prompt.",
    ),
) -> None:
    """Clear completed, failed, and cancelled scores from the conductor registry.

    Removes completed, failed, and/or cancelled scores from the conductor's
    tracking. Running and queued scores are never cleared.

    Examples:
        mzt clear                                 # Clear all terminal scores
        mzt clear --score conductor-fix           # Clear a specific score
        mzt clear --status failed                 # Clear only failed scores
        mzt clear --status failed -s cancelled    # Clear failed + cancelled
        mzt clear --older-than 3600               # Terminal scores older than 1h
        mzt clear -y                              # Skip confirmation
    """
    asyncio.run(_clear_jobs(job, status_filter, older_than, yes))


async def _clear_jobs(
    job_ids: list[str] | None,
    status_filter: list[str] | None,
    older_than: float | None,
    yes: bool,
) -> None:
    """Clear terminal jobs from the conductor registry."""
    from marianne.daemon.detect import try_daemon_route

    statuses = status_filter or ["completed", "failed", "cancelled"]
    # Validate status values
    valid = {"completed", "failed", "cancelled", "paused"}
    invalid = set(statuses) - valid
    if invalid:
        output_error(
            f"Invalid status(es): {', '.join(invalid)}.",
            hints=[
                f"Valid values: {', '.join(sorted(valid))}",
                "Example: mzt clear --status failed --status cancelled",
            ],
        )
        raise typer.Exit(1)

    # Confirm unless --yes
    if not yes:
        if job_ids:
            target = ", ".join(job_ids)
        else:
            target = f"all [{', '.join(statuses)}] scores"
        age_note = f" older than {older_than}s" if older_than else ""
        if not typer.confirm(f"Clear {target}{age_note}?"):
            console.print("[dim]Cancelled.[/dim]")
            raise typer.Exit(0)

    params: dict[str, Any] = {"statuses": statuses}
    if job_ids is not None:
        params["job_ids"] = job_ids
    if older_than is not None:
        params["older_than_seconds"] = older_than

    try:
        routed, result = await try_daemon_route("job.clear", params)
    except (DaemonAccessDeniedError, DaemonUnresponsiveError, DaemonProtocolError) as exc:
        report_daemon_route_error(exc, json_output=False)
    except Exception as exc:  # noqa: BLE001 — CLI boundary reports the error and exits unsuccessfully
        output_error(
            str(exc),
            hints=[
                "Check conductor status: mzt conductor-status",
                "The conductor must be running to clear scores.",
            ],
        )
        raise typer.Exit(1) from None

    if not routed:
        require_conductor(routed)
        return

    deleted = result.get("deleted", 0) if isinstance(result, dict) else 0
    if deleted:
        console.print(f"[green]Cleared {deleted} score(s).[/green]")
    else:
        console.print("[dim]No matching scores to clear.[/dim]")


# =============================================================================
# Public API
# =============================================================================

__all__ = [
    "status",
    "list_jobs",
    "clear",
]
