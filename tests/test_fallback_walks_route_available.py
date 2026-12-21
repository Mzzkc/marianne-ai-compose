"""Both dispatch-time fallback walks move a sheet only onto a route that can run.

A sheet whose current route cannot run (rate-limited, breaker open) walks its
fallback chain at dispatch. Two walks did it, each blind to the other's
condition (the rate-limit walk and the breaker walk), and neither asked whether
the route it landed on could run at all:

- a chain whose every entry was limited was consumed: each step spent an entry,
  the sheet ended on the last one with nothing left, and clearing the first
  entry alone then dispatched nothing;
- the rate-limit walk landed on a circuit-open instrument or on a profile that
  is not loaded; the breaker walk landed on a rate-limited route and stopped,
  leaving a healthy later entry idle;
- the skip named the instrument the sheet had left, not the one that blocked;
- a sheet walked onto a route that cannot run was granted a fresh retry budget
  by ``advance_fallback``.

The rule these tests pin: one predicate (``_route_available``) decides, a sheet
moves only onto the first later entry that passes it, and a chain with no such
entry is left exactly as it was.

The last class characterises, and does not change, what the baton does with an
attempt's result that arrives after the sheet was moved by another job's rate
limit while its musician was still running.
"""

from __future__ import annotations

from typing import Any

import pytest
import structlog

from marianne.daemon.baton.core import BatonCore
from marianne.daemon.baton.dispatch import DispatchConfig, dispatch_ready
from marianne.daemon.baton.events import RateLimitHit, SheetAttemptResult
from marianne.daemon.baton.state import (
    BatonSheetStatus,
    CircuitBreakerState,
    SheetExecutionState,
)

A, B, C = "inst-a", "inst-b", "inst-c"
MODEL_ONE = "model-one"
MODEL_TWO = "model-two"


async def _accept(job_id: str, sheet_num: int, sheet: SheetExecutionState) -> bool:
    return True


def _sheet(
    num: int = 1,
    fallbacks: list[str] | None = None,
    *,
    configs: list[dict[str, Any]] | None = None,
    model: str | None = None,
) -> SheetExecutionState:
    chain = [B, C] if fallbacks is None else fallbacks
    return SheetExecutionState(
        sheet_num=num,
        instrument_name=A,
        model=model,
        fallback_chain=list(chain),
        fallback_configs=configs if configs is not None else [],
        max_retries=3,
        max_completion=5,
        status=BatonSheetStatus.PENDING,
    )


def _baton(sheet: SheetExecutionState, job_id: str = "j1") -> BatonCore:
    baton = BatonCore()
    baton.register_job(job_id, {sheet.sheet_num: sheet}, {})
    for name in (A, B, C):
        baton.register_instrument(name)
    return baton


def _config(
    baton: BatonCore,
    *,
    limited: set[str] | None = None,
    open_: set[str] | None = None,
    loaded: set[str] | None = None,
) -> DispatchConfig:
    """A dispatch config whose holds the baton's own instrument state agrees with.

    ``build_dispatch_config`` reads the instruments, so in the conductor the two
    never disagree; a test that set only the config would model a state that
    cannot occur.
    """
    for name in limited or ():
        baton._instruments[name].rate_limited = True
    for name in open_ or ():
        baton._instruments[name].circuit_breaker = CircuitBreakerState.OPEN
    return DispatchConfig(
        max_concurrent_sheets=10,
        rate_limited_instruments=set(limited or ()),
        open_circuit_breakers=set(open_ or ()),
        profile_loaded=frozenset(loaded) if loaded is not None else None,
    )


def _untouched(sheet: SheetExecutionState, fallbacks: list[str]) -> None:
    """The sheet is where it started and its chain is whole."""
    assert sheet.instrument_name == A
    assert sheet.current_instrument_index == 0
    assert sheet.fallback_chain == fallbacks
    assert sheet.instrument_fallback_history == []
    assert sheet.status is BatonSheetStatus.PENDING


class TestAllLimitedChainIsNotConsumed:
    """FB-2."""

    @pytest.mark.asyncio
    async def test_every_entry_limited_leaves_the_sheet_where_it_started(self) -> None:
        sheet = _sheet()
        baton = _baton(sheet)

        result = await dispatch_ready(baton, _config(baton, limited={A, B, C}), _accept)

        assert result.dispatched_sheets == []
        _untouched(sheet, [B, C])
        assert sheet.dispatch_blocked_reason == "rate_limited"
        assert sheet.dispatch_blocked_details["instrument"] == A
        assert result.skipped_reasons == {f"rate_limited:{A}": 1}

    @pytest.mark.asyncio
    async def test_clearing_the_first_entry_alone_dispatches_the_sheet(self) -> None:
        sheet = _sheet()
        baton = _baton(sheet)
        await dispatch_ready(baton, _config(baton, limited={A, B, C}), _accept)

        result = await dispatch_ready(baton, _config(baton, limited={B, C}), _accept)

        assert ("j1", 1) in result.dispatched_sheets
        assert sheet.instrument_name == A

    @pytest.mark.asyncio
    async def test_a_later_entry_clearing_is_reachable(self) -> None:
        sheet = _sheet()
        baton = _baton(sheet)
        await dispatch_ready(baton, _config(baton, limited={A, B, C}), _accept)

        result = await dispatch_ready(baton, _config(baton, limited={A, B}), _accept)

        assert ("j1", 1) in result.dispatched_sheets
        assert sheet.instrument_name == C

    @pytest.mark.asyncio
    async def test_a_limited_first_fallback_is_stepped_over_to_a_healthy_one(self) -> None:
        sheet = _sheet()
        baton = _baton(sheet)

        result = await dispatch_ready(baton, _config(baton, limited={A, B}), _accept)

        assert ("j1", 1) in result.dispatched_sheets
        assert sheet.instrument_name == C
        assert [h["to"] for h in sheet.instrument_fallback_history] == [B, C]


class TestWalksAreNotBlindToEachOther:
    """FB-1 and FB-3: each walk checks the other's condition, and the route is whole."""

    @pytest.mark.asyncio
    async def test_rate_limit_walk_does_not_land_on_an_open_breaker(self) -> None:
        sheet = _sheet(fallbacks=[B])
        baton = _baton(sheet)

        result = await dispatch_ready(baton, _config(baton, limited={A}, open_={B}), _accept)

        assert result.dispatched_sheets == []
        _untouched(sheet, [B])
        assert sheet.dispatch_blocked_reason == "rate_limited"
        assert sheet.dispatch_blocked_details["instrument"] == A

    @pytest.mark.asyncio
    async def test_rate_limit_walk_steps_over_an_open_breaker_to_a_healthy_entry(self) -> None:
        sheet = _sheet()
        baton = _baton(sheet)

        result = await dispatch_ready(baton, _config(baton, limited={A}, open_={B}), _accept)

        assert ("j1", 1) in result.dispatched_sheets
        assert sheet.instrument_name == C

    @pytest.mark.asyncio
    async def test_breaker_walk_does_not_stop_on_a_rate_limited_route(self) -> None:
        sheet = _sheet()
        baton = _baton(sheet)

        result = await dispatch_ready(baton, _config(baton, open_={A}, limited={B}), _accept)

        assert ("j1", 1) in result.dispatched_sheets, (
            f"a healthy {C} sat idle: {result.skipped_reasons}"
        )
        assert sheet.instrument_name == C

    @pytest.mark.asyncio
    async def test_breaker_walk_names_the_blocker_when_nothing_can_run(self) -> None:
        sheet = _sheet()
        baton = _baton(sheet)

        result = await dispatch_ready(baton, _config(baton, open_={A}, limited={B, C}), _accept)

        assert result.dispatched_sheets == []
        _untouched(sheet, [B, C])
        assert sheet.dispatch_blocked_reason == "circuit_breaker"
        assert sheet.dispatch_blocked_details == {"instrument": A}
        assert result.skipped_reasons == {f"circuit_breaker:{A}": 1}

    @pytest.mark.asyncio
    async def test_every_entry_circuit_open_is_not_consumed(self) -> None:
        sheet = _sheet()
        baton = _baton(sheet)

        result = await dispatch_ready(baton, _config(baton, open_={A, B, C}), _accept)

        assert result.dispatched_sheets == []
        _untouched(sheet, [B, C])
        assert result.skipped_reasons == {f"circuit_breaker:{A}": 1}

    @pytest.mark.asyncio
    async def test_breaker_walk_still_walks_two_open_breakers_to_a_healthy_entry(self) -> None:
        sheet = _sheet()
        baton = _baton(sheet)

        result = await dispatch_ready(baton, _config(baton, open_={A, B}), _accept)

        assert ("j1", 1) in result.dispatched_sheets
        assert sheet.instrument_name == C
        assert [h["reason"] for h in sheet.instrument_fallback_history] == [
            "unavailable",
            "unavailable",
        ]

    @pytest.mark.asyncio
    async def test_each_step_is_recorded_with_why_that_entry_was_left(self) -> None:
        sheet = _sheet()
        baton = _baton(sheet)

        await dispatch_ready(baton, _config(baton, limited={A}, open_={B}), _accept)

        assert [(h["from"], h["to"], h["reason"]) for h in sheet.instrument_fallback_history] == [
            (A, B, "rate_limit"),
            (B, C, "unavailable"),
        ]


class TestWalksOnlyLandOnLoadedProfiles:
    """FB-5 and its budget."""

    @pytest.mark.asyncio
    async def test_rate_limit_walk_does_not_land_on_an_unloaded_profile(self) -> None:
        sheet = _sheet()
        baton = _baton(sheet)

        result = await dispatch_ready(baton, _config(baton, limited={A}, loaded={A, C}), _accept)

        assert ("j1", 1) in result.dispatched_sheets
        assert sheet.instrument_name == C

    @pytest.mark.asyncio
    async def test_breaker_walk_does_not_land_on_an_unloaded_profile(self) -> None:
        sheet = _sheet()
        baton = _baton(sheet)

        result = await dispatch_ready(baton, _config(baton, open_={A}, loaded={A, C}), _accept)

        assert ("j1", 1) in result.dispatched_sheets
        assert sheet.instrument_name == C

    @pytest.mark.asyncio
    async def test_no_loaded_entry_leaves_the_sheet_and_its_retry_budget_alone(self) -> None:
        """The budget fault is unreachable: no walk lands on a route that cannot run.

        ``advance_fallback`` resets ``normal_attempts``. That is right after a real
        failure, and it was a fresh budget for free when the walk stepped a sheet
        that had spent two of three attempts onto a profile nobody loaded.
        """
        sheet = _sheet(fallbacks=[B])
        sheet.normal_attempts = 2
        baton = _baton(sheet)

        result = await dispatch_ready(baton, _config(baton, limited={A}, loaded={A}), _accept)

        assert result.dispatched_sheets == []
        _untouched(sheet, [B])
        assert sheet.normal_attempts == 2
        assert sheet.can_retry

    @pytest.mark.asyncio
    async def test_a_walk_onto_a_route_that_can_run_still_grants_its_own_budget(self) -> None:
        """Fresh budget per instrument stays: it is the design for a route that runs."""
        sheet = _sheet(fallbacks=[B])
        sheet.normal_attempts = 2
        baton = _baton(sheet)

        await dispatch_ready(baton, _config(baton, limited={A}), _accept)

        assert sheet.instrument_name == B
        assert sheet.normal_attempts == 0
        assert sheet.fallback_attempts == {A: 2}


class TestRoutesAreInstrumentPlusModel:
    @pytest.mark.asyncio
    async def test_another_model_on_the_same_instrument_is_the_available_route(self) -> None:
        sheet = _sheet(
            fallbacks=[A, B],
            configs=[{"model": MODEL_TWO}, {}],
            model=MODEL_ONE,
        )
        baton = _baton(sheet)
        baton._instruments[B].circuit_breaker = CircuitBreakerState.OPEN
        config = DispatchConfig(
            max_concurrent_sheets=10,
            rate_limited_models={A: frozenset({MODEL_ONE})},
            open_circuit_breakers={B},
        )

        result = await dispatch_ready(baton, config, _accept)

        assert ("j1", 1) in result.dispatched_sheets
        assert (sheet.instrument_name, sheet.model) == (A, MODEL_TWO)

    @pytest.mark.asyncio
    async def test_a_held_model_with_no_other_route_names_the_route(self) -> None:
        sheet = _sheet(fallbacks=[B], model=MODEL_ONE)
        baton = _baton(sheet)
        baton._instruments[B].circuit_breaker = CircuitBreakerState.OPEN
        config = DispatchConfig(
            max_concurrent_sheets=10,
            rate_limited_models={A: frozenset({MODEL_ONE})},
            open_circuit_breakers={B},
        )

        result = await dispatch_ready(baton, config, _accept)

        assert result.dispatched_sheets == []
        assert sheet.instrument_name == A
        assert sheet.dispatch_blocked_details == {"instrument": A, "model": MODEL_ONE}


class TestRateLimitAdvanceLogsTheMovedSheet:
    """The in-flight branch logged the reporting event's job, not the moved sheet's."""

    @pytest.mark.asyncio
    async def test_log_names_the_moved_sheets_own_job_and_route(self) -> None:
        baton = BatonCore()
        baton.register_job("j1", {1: _sheet(1, [B])}, {})
        baton.register_job("j2", {4: _sheet(4, [C])}, {})
        for sheet in (baton._jobs["j1"].sheets[1], baton._jobs["j2"].sheets[4]):
            sheet.status = BatonSheetStatus.DISPATCHED
        for name in (A, B, C):
            baton.register_instrument(name)

        with structlog.testing.capture_logs() as logs:
            baton._handle_rate_limit_hit(
                RateLimitHit(instrument=A, wait_seconds=600.0, job_id="j1", sheet_num=1)
            )

        moved = {
            (entry["extra"]["job_id"], entry["extra"]["sheet_num"]): entry["extra"]
            for entry in logs
            if entry["event"] == "baton.rate_limit.fallback_advanced"
        }
        assert set(moved) == {("j1", 1), ("j2", 4)}
        assert moved[("j1", 1)]["from_instrument"] == A
        assert moved[("j1", 1)]["fallback_instrument"] == B
        assert moved[("j2", 4)]["from_instrument"] == A
        assert moved[("j2", 4)]["fallback_instrument"] == C


class TestWhatAStepRecords:
    """One step of the walk, as the rest of the baton and its observers see it."""

    @pytest.mark.asyncio
    async def test_a_step_for_a_rate_limit_emits_a_fallback_event_with_that_reason(self) -> None:
        sheet = _sheet()
        baton = _baton(sheet)

        await dispatch_ready(baton, _config(baton, limited={A}), _accept)

        events = [
            (e.from_instrument, e.to_instrument, e.reason)
            for e in baton._fallback_events
            if (e.job_id, e.sheet_num) == ("j1", 1)
        ]
        assert events == [(A, B, "rate_limit")]

    @pytest.mark.asyncio
    async def test_a_step_for_an_open_breaker_emits_a_fallback_event_with_that_reason(
        self,
    ) -> None:
        sheet = _sheet()
        baton = _baton(sheet)

        await dispatch_ready(baton, _config(baton, open_={A}), _accept)

        events = [
            (e.from_instrument, e.to_instrument, e.reason)
            for e in baton._fallback_events
            if (e.job_id, e.sheet_num) == ("j1", 1)
        ]
        assert events == [(A, B, "unavailable")]

    @pytest.mark.asyncio
    async def test_each_reason_keeps_its_own_log_event_name(self) -> None:
        limited_sheet = _sheet()
        limited = _baton(limited_sheet)
        broken_sheet = _sheet()
        broken = _baton(broken_sheet)

        with structlog.testing.capture_logs() as logs:
            await dispatch_ready(limited, _config(limited, limited={A}), _accept)
            await dispatch_ready(broken, _config(broken, open_={A}), _accept)

        moves = [
            (entry["event"], entry["extra"]["at"])
            for entry in logs
            if entry["event"]
            in ("baton.rate_limit.fallback_advanced", "baton.sheet.instrument_fallback")
        ]
        assert moves == [
            ("baton.rate_limit.fallback_advanced", "dispatch"),
            ("baton.sheet.instrument_fallback", "dispatch"),
        ]

    @pytest.mark.asyncio
    async def test_a_sheet_refused_by_the_backend_after_its_move_is_left_pending(self) -> None:
        """The step leaves the sheet PENDING; only an accepted dispatch changes that."""
        sheet = _sheet()
        baton = _baton(sheet)
        sheet.status = BatonSheetStatus.READY

        async def refuse(job_id: str, sheet_num: int, moved: SheetExecutionState) -> bool:
            return False

        await dispatch_ready(baton, _config(baton, limited={A}), refuse)

        assert sheet.instrument_name == B
        assert sheet.status is BatonSheetStatus.PENDING


class TestTheCurrentRouteIsJudgedAsMainJudgedIt:
    """Which condition is named when the current route has more than one."""

    @pytest.mark.asyncio
    async def test_a_route_both_limited_and_circuit_open_is_named_rate_limited(self) -> None:
        sheet = _sheet(fallbacks=[])
        baton = _baton(sheet)

        result = await dispatch_ready(baton, _config(baton, limited={A}, open_={A}), _accept)

        assert sheet.dispatch_blocked_reason == "rate_limited"
        assert result.skipped_reasons == {f"rate_limited:{A}": 1}

    @pytest.mark.asyncio
    async def test_an_unregistered_current_instrument_walks_to_its_fallback(self) -> None:
        sheet = _sheet()
        baton = _baton(sheet)
        del baton._instruments[A]

        result = await dispatch_ready(baton, _config(baton), _accept)

        assert sheet.instrument_name == B
        assert [num for _job, num in result.dispatched_sheets] == [1]
        assert sheet.instrument_fallback_history[-1]["reason"] == "unavailable"

    @pytest.mark.asyncio
    async def test_an_unregistered_current_instrument_with_no_fallback_is_named(self) -> None:
        sheet = _sheet(fallbacks=[])
        baton = _baton(sheet)
        del baton._instruments[A]

        result = await dispatch_ready(baton, _config(baton), _accept)

        assert result.dispatched_sheets == []
        assert result.skipped_reasons == {f"circuit_breaker:{A}": 1}


class TestOriginalAttemptResultAfterACrossJobMove:
    """Characterisation, not a specification: what the baton does today.

    A limit reported by job j1's sheet moves job j2's healthy, still-running
    sheet to its fallback (PENDING on ``B``) while its musician keeps running on
    ``A``. When that musician's result arrives the baton does not discard it and
    does not look at which route produced it:

    - the result is ACCEPTED as the sheet's result (a success completes the
      sheet, even though the sheet now names ``B``);
    - the attempt is recorded in the history under the instrument that ran it
      (``A``), but a failure is charged to the sheet's NEW budget (the
      ``normal_attempts`` that ``advance_fallback`` had just reset) and to the
      reporting instrument's health (``A``'s failure count), not to ``B``;
    - a rate-limited result finds the sheet already advanced past ``A``, so the
      sheet stays PENDING on ``B`` and a fresh hold on ``A`` is raised.

    While the musician is still running, dispatch refuses to start the sheet a
    second time: it is blocked on ``active_execution``.
    """

    async def _moved(self) -> tuple[BatonCore, SheetExecutionState]:
        baton = BatonCore()
        baton.register_job("j1", {1: _sheet(1, [B])}, {})
        baton.register_job("j2", {1: _sheet(1, [B])}, {})
        for name in (A, B):
            baton.register_instrument(name)
        baton._jobs["j1"].sheets[1].status = BatonSheetStatus.DISPATCHED
        sheet = baton._jobs["j2"].sheets[1]
        sheet.status = BatonSheetStatus.DISPATCHED
        await baton.handle_event(
            RateLimitHit(instrument=A, wait_seconds=600.0, job_id="j1", sheet_num=1)
        )
        assert sheet.instrument_name == B
        assert sheet.status is BatonSheetStatus.PENDING
        return baton, sheet

    @pytest.mark.asyncio
    async def test_dispatch_will_not_start_the_moved_sheet_while_its_musician_runs(self) -> None:
        baton, sheet = await self._moved()
        config = DispatchConfig(
            max_concurrent_sheets=10,
            active_executions={("j2", 1): (A, None)},
        )

        result = await dispatch_ready(baton, config, _accept)

        assert ("j2", 1) not in result.dispatched_sheets
        assert sheet.dispatch_blocked_reason == "active_execution"
        assert sheet.instrument_name == B

    @pytest.mark.asyncio
    async def test_a_success_from_the_original_attempt_is_accepted(self) -> None:
        baton, sheet = await self._moved()

        await baton.handle_event(
            SheetAttemptResult(
                job_id="j2",
                sheet_num=1,
                instrument_name=A,
                attempt=1,
                execution_success=True,
                validation_pass_rate=100.0,
            )
        )

        assert sheet.status is BatonSheetStatus.COMPLETED
        assert sheet.instrument_name == B
        assert [h["instrument"] for h in sheet.attempt_history] == [A]

    @pytest.mark.asyncio
    async def test_a_failure_from_the_original_attempt_is_charged_to_the_new_budget(self) -> None:
        baton, sheet = await self._moved()
        assert sheet.normal_attempts == 0

        await baton.handle_event(
            SheetAttemptResult(
                job_id="j2",
                sheet_num=1,
                instrument_name=A,
                attempt=1,
                execution_success=False,
                error_classification="EXECUTION_ERROR",
            )
        )

        assert sheet.normal_attempts == 1
        assert sheet.status is BatonSheetStatus.RETRY_SCHEDULED
        assert sheet.instrument_name == B
        assert [h["instrument"] for h in sheet.attempt_history] == [A]
        assert baton._instruments[A].consecutive_failures == 1
        assert baton._instruments[B].consecutive_failures == 0

    @pytest.mark.asyncio
    async def test_a_rate_limited_result_from_the_original_attempt_leaves_it_pending(self) -> None:
        baton, sheet = await self._moved()

        await baton.handle_event(
            SheetAttemptResult(
                job_id="j2",
                sheet_num=1,
                instrument_name=A,
                attempt=1,
                execution_success=False,
                rate_limited=True,
                rate_limit_wait_seconds=60.0,
            )
        )

        assert sheet.status is BatonSheetStatus.PENDING
        assert sheet.instrument_name == B
        assert sheet.normal_attempts == 0
        assert [h["instrument"] for h in sheet.attempt_history] == [A]
