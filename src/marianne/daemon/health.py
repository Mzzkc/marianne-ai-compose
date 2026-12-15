"""Health check infrastructure for daemon readiness and liveness probes.

Provides ``HealthChecker`` with two probe types:

- **Liveness**: Is the daemon process alive and responsive?  Always returns
  OK if the daemon can execute the handler at all.
- **Readiness**: Is the daemon ready to accept new jobs?  Checks resource
  limits via ``ResourceMonitor`` to implement backpressure signaling.

These are registered as JSON-RPC methods (``daemon.health``, ``daemon.ready``)
so clients (CLI, orchestrators) can query them over the Unix socket.

Evolution v25: Entropy Response Activation - periodic entropy checks trigger
automatic diversity injection when pattern collapse is detected.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import TYPE_CHECKING, Any

from marianne.core.logging import get_logger
from marianne.daemon.system_probe import read_io_pressure

if TYPE_CHECKING:
    from marianne.daemon.manager import JobManager
    from marianne.daemon.monitor import ResourceMonitor
    from marianne.learning.store import GlobalLearningStore

_logger = get_logger("daemon.health")

# GH #624: the machine-readable cause recorded on a job the conductor fault
# cancelled. `mzt status` shows the human text (error_message); this value is
# for history, queries and anything that must tell a conductor fault from an
# operator cancel.
CONDUCTOR_FAULT = "conductor_fault"


def loop_fault_reason(value: object) -> str | None:
    """The loop's fault as a reason string, or ``None`` when there is no fault.

    A fault IS a reason: a non-empty ``str`` naming what ended the loop.
    Anything else means the loop is not faulted — ``None``, a missing value,
    or an object that merely answers "not None". Readiness, the cancellation
    record and the resume refusal all decide through this one function, so
    they cannot disagree, and so liveness never rests on an object's
    truthiness: a manager that stands in for the real one (a test double, a
    partially built manager) reports no adapter and must read as healthy, not
    as faulted by whatever its attributes happen to answer.
    """
    return value if isinstance(value, str) and value else None


def conductor_fault_notice(
    loop_fault: str, *, consequence: str = "", recovery: str = ""
) -> str:
    """The operator-facing reason for a conductor fault, built once (GH #624).

    Three consumers must agree on what went wrong — readiness's
    ``not_ready_reason``, the cancelled job's ``error_message`` and the
    ``mzt resume`` refusal — so the core is built here, in the libretto's three
    parts: what failed, why, what to do.

    The core states only what is true of EVERY conductor fault. What the fault
    did to jobs is not: a loop can die with nothing running. A caller that
    knows a job was cancelled by the fault says so through ``consequence``; the
    others do not, so the reason never narrates a cancellation that did not
    happen.

    Args:
        loop_fault: The adapter's one-line reason (``BatonAdapter.loop_fault``).
        consequence: What the fault did, true for THIS caller's situation —
            a statement of fact, never an instruction. Inserted between what
            failed and what to do.
        recovery: The step that FOLLOWS the restart, when there is one, as a
            continuation of the sentence ("Restart the conductor service" +
            ``recovery``). A caller that knows a job was cancelled passes
            ", then resume it"; the template owns the restart, so it is said
            once and first. Read top to bottom, the order is the order to act.
    """
    return (
        f"Conductor fault: {loop_fault}. "
        f"{consequence}"
        f"Restart the conductor service (mzt restart){recovery or ' to dispatch again'}."
    )



class HealthChecker:
    """Daemon health and readiness probes.

    Evolution v25: Entropy Response Activation - added periodic entropy
    monitoring and automatic diversity injection when collapse is detected.

    Parameters
    ----------
    manager:
        The ``JobManager`` instance for job count queries.
    monitor:
        The ``ResourceMonitor`` instance for resource threshold checks.
    learning_store:
        Optional learning store for entropy monitoring. If None, entropy
        checks are disabled.
    """

    def __init__(
        self,
        manager: JobManager,
        monitor: ResourceMonitor,
        *,
        start_time: float | None = None,
        learning_store: GlobalLearningStore | None = None,
    ) -> None:
        self._manager = manager
        self._monitor = monitor
        self._start_time = start_time or time.monotonic()
        self._learning_store = learning_store
        self._last_entropy_check = 0.0
        self._entropy_check_task: asyncio.Task[None] | None = None
        self._completed_jobs_since_check = 0

    async def liveness(self) -> dict[str, Any]:
        """Is the daemon process alive and responsive?

        This is the cheapest possible check — if the daemon can execute
        this handler and return a response, it's alive.  No resource
        checks or I/O are performed.

        Also advertises the IPC ``protocol_version`` (#265) — liveness is
        the handshake every ``mzt status`` performs, so clients detect a
        CLI/conductor protocol skew here without an extra round trip.
        """
        from marianne.daemon.ipc.protocol import PROTOCOL_VERSION

        return {
            "status": "ok",
            "pid": os.getpid(),
            "uptime_seconds": round(time.monotonic() - self._start_time, 1),
            "shutting_down": self._manager.shutting_down,
            "protocol_version": PROTOCOL_VERSION,
        }

    async def readiness(self) -> dict[str, Any]:
        """Is the daemon ready to accept new jobs?

        Checks resource thresholds via the monitor, job failure rate
        via the manager, and notification health.  Returns ``"ready"``
        when resources are within limits, the failure rate is not
        elevated, and notifications are functional; ``"not_ready"``
        otherwise.

        GH #624: the baton event loop must be alive. A loop that ended
        without a shutdown request dispatches nothing, so the conductor is
        not ready however healthy its resources look, and ``not_ready_reason``
        says why.
        """
        snapshot = await self._monitor.check_now()
        accepting = self._monitor.is_accepting_work()
        failure_elevated = self._manager.failure_rate_elevated
        notif_degraded = self._manager.notifications_degraded

        shutting_down = self._manager.shutting_down
        # The adapter owns loop liveness (single source of truth); the manager
        # exposes it. None while the loop is healthy or stopped by request.
        loop_fault = loop_fault_reason(self._manager.baton_loop_fault)
        baton_loop_alive = loop_fault is None
        is_ready = (
            accepting
            and not shutting_down
            and baton_loop_alive
            and not failure_elevated
            and not notif_degraded
        )
        return {
            "status": "ready" if is_ready else "not_ready",
            "running_jobs": self._manager.running_count,
            # GH #476: the sheets a drain would wait on, so `mzt stop` and
            # `mzt conductor-status` can name them.
            "in_flight": list(getattr(self._manager, "in_flight_sheets", []) or []),
            "memory_mb": round(snapshot.memory_usage_mb, 1),
            "child_processes": snapshot.child_process_count,
            "accepting_work": is_ready,
            "shutting_down": shutting_down,
            "failure_rate_elevated": failure_elevated,
            "notifications_degraded": notif_degraded,
            "uptime_seconds": round(time.monotonic() - self._start_time, 1),
            # GH #455: slow is not dead. The operator reading conductor-status
            # sees how late this loop wakes and whether the host is stalled on I/O.
            "event_loop_lag_ms": self._monitor.event_loop_lag_ms,
            "event_loop_lag_peak_ms": self._monitor.event_loop_lag_peak_ms,
            "io_pressure": read_io_pressure(),
            # GH #624: additive keys. Why the conductor is not ready, in the
            # libretto's three parts — what failed, why, what to do.
            "baton_loop_alive": baton_loop_alive,
            "not_ready_reason": None if loop_fault is None else conductor_fault_notice(loop_fault),
        }

    def on_job_completed(self) -> None:
        """Called by JobManager when a job completes.

        Evolution v25: Entropy Response Activation - tracks completed jobs
        to trigger entropy checks every 10 completions.
        """
        self._completed_jobs_since_check += 1

        # Check entropy every 10 completed jobs (in addition to time-based checks)
        if self._completed_jobs_since_check >= 10:
            self._completed_jobs_since_check = 0
            # Schedule async check without blocking
            if self._learning_store is not None:
                asyncio.create_task(self._check_entropy_and_respond())

    async def _check_entropy_and_respond(self) -> None:
        """Check entropy and trigger response if below threshold.

        Evolution v25: Entropy Response Activation - called periodically and
        after every 10 job completions to detect pattern collapse.
        """
        if self._learning_store is None:
            return

        try:
            # Get config from manager
            config = self._manager._config.learning
            threshold = config.entropy_threshold
            cooldown = config.entropy_check_interval_seconds

            # Check if response is needed (includes cooldown check)
            needs_response, current_entropy, reason = (
                self._learning_store.check_entropy_response_needed(
                    job_hash="daemon-entropy-check",
                    entropy_threshold=threshold,
                    cooldown_seconds=int(cooldown),
                )
            )

            if needs_response:
                _logger.warning(
                    "entropy.collapse_detected",
                    entropy=round(current_entropy, 4) if current_entropy is not None else None,
                    threshold=threshold,
                    reason=reason,
                )

                # Trigger response
                from marianne.learning.store.budget import (
                    EntropyResponseConfig,
                    EntropyTriggerContext,
                )
                trigger = EntropyTriggerContext(
                    job_hash="daemon-entropy-check",
                    entropy_at_trigger=current_entropy or 0.0,
                    threshold_used=threshold,
                )
                response_config = EntropyResponseConfig(
                    boost_budget=True,
                    revisit_quarantine=True,
                    max_quarantine_revisits=3,
                    budget_floor=0.05,
                    budget_ceiling=0.50,
                    budget_boost_amount=config.exploration_budget,
                )

                response = self._learning_store.trigger_entropy_response(
                    trigger=trigger,
                    config=response_config,
                )

                _logger.info(
                    "entropy.response_triggered",
                    response_id=response.id,
                    actions_taken=response.actions_taken,
                    budget_boosted=response.budget_boosted,
                    quarantine_revisits=response.quarantine_revisits,
                )
            else:
                _logger.debug(
                    "entropy.check_passed",
                    entropy=round(current_entropy, 4) if current_entropy is not None else None,
                    threshold=threshold,
                    reason=reason,
                )

            self._last_entropy_check = time.monotonic()

        except Exception:
            _logger.error(
                "entropy.check_failed",
                exc_info=True,
            )

    async def start_periodic_checks(self) -> None:
        """Start background task for periodic entropy checks.

        Evolution v25: Entropy Response Activation - runs entropy checks
        at configured intervals (default 1 hour).
        """
        if self._learning_store is None:
            return

        async def _check_loop() -> None:
            config = self._manager._config.learning
            interval = config.entropy_check_interval_seconds

            while not self._manager.shutting_down:
                await asyncio.sleep(interval)
                await self._check_entropy_and_respond()

        self._entropy_check_task = asyncio.create_task(_check_loop())

    async def stop_periodic_checks(self) -> None:
        """Stop the periodic entropy check task.

        Evolution v25: Entropy Response Activation - cleanly shuts down
        the entropy monitoring loop.
        """
        if self._entropy_check_task is not None:
            self._entropy_check_task.cancel()
            try:
                await self._entropy_check_task
            except asyncio.CancelledError:
                pass
            self._entropy_check_task = None


__all__ = ["HealthChecker"]
