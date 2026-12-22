"""An unknown dated clock waits briefly, then invokes the backend afresh."""

import asyncio
from types import SimpleNamespace

import pytest

from marianne.core.config.instruments import InstrumentProfile
from marianne.daemon.baton.core import BatonCore
from marianne.daemon.baton.dispatch import DispatchConfig, dispatch_ready
from marianne.daemon.baton.events import RateLimitExpired, RateLimitHit, SheetAttemptResult
from marianne.daemon.baton.state import BatonSheetStatus, SheetExecutionState
from marianne.daemon.baton.timer import TimerWheel
from marianne.execution.instruments.cli_backend import PluginCliBackend

MESSAGE = "Usage limit reached for 5 hour. Your limit will reset at 2099-12-09 07:34:25"


@pytest.mark.parametrize("refusals", [1, 2])
async def test_unknown_clock_expires_into_fresh_invocation(monkeypatch, refusals):
    clock = [1000.0]
    # Replace module references, not the global clock used by asyncio itself.
    fake_time = SimpleNamespace(monotonic=lambda: clock[0])
    monkeypatch.setattr("marianne.daemon.baton.core.time", fake_time)
    monkeypatch.setattr("marianne.daemon.baton.timer.time", fake_time)
    profile = InstrumentProfile.model_validate(
        {
            "name": "clock",
            "display_name": "Clock",
            "kind": "cli",
            "cli": {
                "command": {"executable": "unused"},
                "output": {"format": "text"},
                "errors": {"rate_limit_patterns": ["Your limit will reset at"]},
            },
        }
    )

    class Backend(PluginCliBackend):
        calls = 0

        async def execute(self, prompt, **kwargs):
            self.calls += 1
            # Test-owned transport; production output parsing remains real.
            return self._parse_output(
                "" if self.calls <= refusals else "answer",
                MESSAGE if self.calls <= refusals else "",
                exit_code=1 if self.calls <= refusals else 0,
            )

    backend = Backend(profile)
    inbox = asyncio.Queue()
    timer = TimerWheel(inbox)
    baton = BatonCore(inbox=inbox, timer=timer)
    baton.register_instrument("clock")
    sheet = SheetExecutionState(sheet_num=1, instrument_name="clock")
    baton.register_job("j", {1: sheet}, {})
    config = DispatchConfig(time_fn=lambda: clock[0])
    results = []

    async def invoke(job, num, state):
        results.append(await backend.execute("work"))
        return True

    drain = asyncio.create_task(timer.run())
    try:
        for attempt in range(1, refusals + 2):
            assert (await dispatch_ready(baton, config, invoke)).dispatched_count == 1
            result = results[-1]
            await baton.handle_event(
                SheetAttemptResult(
                    job_id="j",
                    sheet_num=1,
                    instrument_name="clock",
                    attempt=attempt,
                    execution_success=result.success,
                    validation_pass_rate=100 if result.success else 0,
                    rate_limited=result.rate_limited,
                    rate_limit_wait_seconds=result.rate_limit_wait_seconds,
                )
            )
            if result.success:
                assert sheet.status == BatonSheetStatus.COMPLETED
                break
            assert result.rate_limit_wait_seconds == 60
            hit = inbox.get_nowait()
            assert isinstance(hit, RateLimitHit)
            await baton.handle_event(hit)
            assert sheet.status == BatonSheetStatus.WAITING
            # Each refusal in a row waits twice as long as the one before it.
            wait = 60 * 2 ** (attempt - 1)
            assert timer.snapshot()[0][0] == clock[0] + wait
            clock[0] += wait - 1
            assert (await dispatch_ready(baton, config, invoke)).dispatched_count == 0
            assert backend.calls == attempt
            assert inbox.empty()
            clock[0] += 1
            timer._wake.set()
            expiry = await asyncio.wait_for(inbox.get(), timeout=1)
            assert isinstance(expiry, RateLimitExpired)
            await baton.handle_event(expiry)
            assert sheet.status == BatonSheetStatus.PENDING
        assert backend.calls == refusals + 1
        assert results[-1].stdout == "answer"
    finally:
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)
