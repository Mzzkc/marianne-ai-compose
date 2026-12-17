"""Clear rate limits command for Marianne CLI.

Provides `mzt clear-rate-limits` to manually clear stale rate limits
on one or all instruments. Useful when a backend's rate limit has expired
but the conductor still caches it, or when an operator wants to force
a retry after a rate limit event.
"""

from __future__ import annotations

import asyncio

import typer

from marianne.daemon.exceptions import DaemonError

from ..helpers import configure_global_logging
from ..output import console, output_error, output_json


def clear_rate_limits(
    instrument: str | None = typer.Option(
        None,
        "--instrument",
        "-i",
        help="Clear every rate limit on one instrument only (e.g. claude-cli): "
        "the instrument's own and each of its models'. Name instrument:model, "
        "as status lists it, to clear one model's limit",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        "-j",
        help="Output result as JSON",
    ),
) -> None:
    """Clear stale rate limits on instruments.

    When a backend rate limit expires but the conductor still has it cached,
    sheets may stay blocked unnecessarily. This command clears the cached
    limit so dispatch resumes immediately.

    Clears both the rate limit coordinator (used by the scheduler) and
    the baton's per-instrument state (used by the dispatch loop). A limit
    holds the model that reported it, or the whole instrument when the
    model is unknown; naming an instrument clears every hold on it.

    Examples:
        mzt clear-rate-limits                    # Clear all
        mzt clear-rate-limits -i claude-cli      # Clear one instrument
        mzt clear-rate-limits --json             # JSON output
    """
    asyncio.run(_clear_rate_limits(instrument=instrument, json_output=json_output))


async def _clear_rate_limits(
    *,
    instrument: str | None,
    json_output: bool,
) -> None:
    from marianne.daemon.detect import try_daemon_route

    configure_global_logging(console)

    params = {"instrument": instrument}
    try:
        routed, result = await try_daemon_route(
            "daemon.clear_rate_limits", params,
        )
    except (OSError, ConnectionError, DaemonError) as exc:
        output_error(
            str(exc),
            hints=["Check conductor status: mzt conductor-status"],
            json_output=json_output,
        )
        raise typer.Exit(1) from None

    if not routed:
        output_error(
            "Marianne conductor is not running",
            hints=[
                "Start the conductor: mzt start",
                "Check status: mzt conductor-status",
            ],
            json_output=json_output,
        )
        raise typer.Exit(1)

    if json_output:
        output_json(result)
        return

    cleared = result.get("cleared", 0)
    target = instrument or "all instruments"
    if cleared > 0:
        console.print(
            f"[green]Cleared {cleared} rate limit(s) on {target}[/green]",
        )
    else:
        console.print(
            f"[dim]No active rate limits on {target}[/dim]",
        )
