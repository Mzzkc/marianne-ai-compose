"""Baton musician — single-attempt sheet execution.

The musician is the bridge between the baton's dispatch decision and the
backend's execution. It plays ONE attempt, runs validations, records
outcomes, and reports back via SheetAttemptResult into the baton's inbox.

The musician NEVER retries. It NEVER decides completion mode, escalation,
or rate limit recovery. It reports; the conductor (baton) decides.

The 6-step flow:
    1. Build prompt (render template + inject context)
    2. Configure backend (timeout, working directory)
    3. Play: ``backend.execute(prompt, timeout_seconds=sheet.timeout)``
    4. Listen: run validations on output (if execution succeeded)
    5. Record: capture output with credential redaction
    6. Report: put ``SheetAttemptResult`` into baton inbox

Design decisions:
    - The musician is a free function, not a class. No state to manage.
    - Exceptions from the backend are caught and reported, never re-raised.
      The baton must never crash because a backend threw.
    - Credential redaction happens before the result is put in the inbox.
      No unscanned output ever reaches the baton.
    - F-018 contract: when execution succeeds with no validations,
      ``validation_pass_rate`` is set to 100.0. The default 0.0 would
      cause unnecessary retries.
    - F-104: Full Jinja2 prompt rendering with preamble, variable expansion,
      prelude/cadenza injection, and validation requirements. The musician
      renders the template at execution time because cross-sheet context
      only exists after earlier sheets complete.

See: ``docs/plans/2026-03-26-baton-design.md`` — Single-Attempt Musician
"""

from __future__ import annotations

import asyncio
import json
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import jinja2

from marianne.core.config.job import InjectionCategory, InjectionItem
from marianne.core.constants import (
    SHEET_NUM_KEY,
    STRUCTURED_OUTPUT_MAX_BYTES,
    TRUNCATE_STDOUT_TAIL_CHARS,
)
from marianne.core.errors.classifier import ErrorClassifier
from marianne.core.errors.codes import ErrorCategory, ErrorCode
from marianne.core.logging import get_logger
from marianne.core.prompt_receipt import PromptReceipt, build_receipt
from marianne.core.sheet import Sheet
from marianne.core.tokens import estimate_tokens, get_effective_window_size
from marianne.daemon.baton.events import SheetAttemptResult
from marianne.daemon.baton.prompt import injection_over_max_bytes as _over_max_bytes
from marianne.daemon.baton.state import AttemptContext
from marianne.daemon.technique_router import ClassifiedOutput, OutputKind, TechniqueRouter
from marianne.execution.base import Backend, ExecutionResult, SheetRequestState
from marianne.execution.code_mode import (
    CodeExecutionResult,
    CodeExecutionStatus,
    CodeModeExecutor,
    render_code_mode_error,
)
from marianne.prompts.preamble import build_preamble
from marianne.utils.credential_scanner import redact_credentials

_logger = get_logger("daemon.baton.musician")

if TYPE_CHECKING:
    from marianne.daemon.baton.prompt import RenderedPrompt

# #202: warn-only preflight — fraction of the effective context window above
# which the rendered prompt earns an advisory warning. Heuristic estimate, so
# this only WARNS (never blocks): a wrong over-estimate must never false-reject
# a runnable sheet, and an actually-oversized prompt fails loudly at the backend.
_PREFLIGHT_WARN_RATIO = 0.9


async def sheet_task(
    *,
    job_id: str,
    sheet: Sheet,
    backend: Backend,
    attempt_context: AttemptContext,
    inbox: asyncio.Queue[SheetAttemptResult],
    total_sheets: int = 1,
    total_movements: int = 1,
    rendered_prompt: str | None = None,
    preamble: str | None = None,
    memory_manifest: str | None = None,
    cost_per_1k_input: float | None = None,
    cost_per_1k_output: float | None = None,
    cost_per_1k_cache_read: float | None = None,
    cost_per_1k_cache_write: float | None = None,
    instrument_override: str | None = None,
    technique_router: TechniqueRouter | None = None,
    code_executor: CodeModeExecutor | None = None,
    context_delivery: RenderedPrompt | None = None,
    event_generation: int | None = None,
) -> None:
    """Execute a single sheet attempt and report the result.

    This is the musician's entire job. Play once, report in full detail.
    The conductor (baton) decides what happens next.

    Args:
        job_id: The job this sheet belongs to.
        sheet: The sheet to execute (prompt, validations, timeout, etc.).
        backend: The backend to execute through.
        attempt_context: Context from the conductor (attempt number, mode, etc.).
        inbox: The baton's event inbox to report results to.
        total_sheets: Total concrete sheets in the job (for template variables).
        total_movements: Total movements in the job (for template variables).
        rendered_prompt: Optional pre-rendered prompt from PromptRenderer.
            When provided, the musician uses this directly instead of
            calling _build_prompt(). This enables the full 9-layer
            prompt assembly pipeline including spec fragments, learned
            patterns, and failure history.
        preamble: Optional pre-built preamble. Passed to the backend
            request-locally at execution (SheetRequestState — W-F3), never
            via the mutable set_preamble() slot. Only used when
            rendered_prompt is also provided (the PromptRenderer separates
            them).
        cost_per_1k_input: Cost per 1000 input tokens (USD) from the
            instrument profile's ModelCapacity. None uses hardcoded fallback.
        cost_per_1k_output: Cost per 1000 output tokens (USD) from the
            instrument profile's ModelCapacity. None uses hardcoded fallback.
        instrument_override: When set, used as the instrument_name in the
            SheetAttemptResult instead of sheet.instrument_name. Required
            after instrument fallback — the Sheet entity keeps the original
            instrument but the baton's SheetExecutionState tracks the
            fallback instrument. Without this, attempt results credit
            the wrong instrument for success/failure tracking.

    Never raises — all exceptions are caught and reported via the inbox.
    """
    start_time = time.monotonic()
    # Resolve the effective instrument name — fallback may have changed it
    effective_instrument = instrument_override or sheet.instrument_name
    # #202: warn-only preflight notes, computed once the prompt is rendered.
    preflight_warnings: list[str] = []
    # GH #546: what the assembled prompt was made of (hashes and sizes only).
    prompt_receipt: PromptReceipt | None = None

    try:
        # This is the first executable line inside ``sheet_task``.  A receipt
        # written here proves the rendered bytes crossed the call boundary;
        # setup failures before this function is invoked produce no receipt.
        if context_delivery is not None:
            from marianne.daemon.baton.prompt import write_context_delivery_receipt

            write_context_delivery_receipt(
                workspace=sheet.workspace,
                job_id=job_id,
                sheet_num=sheet.num,
                attempt=attempt_context.attempt_number,
                instrument=effective_instrument,
                rendered=context_delivery,
                instrument_class=(
                    sheet.instrument_resolution.requested
                    if sheet.instrument_resolution is not None else None
                ),
                class_snapshot_sha256=(
                    sheet.instrument_resolution.snapshot_digest
                    if sheet.instrument_resolution is not None else None
                ),
            )

        # Step 1: Build prompt
        if rendered_prompt is not None:
            # F-104 via PromptRenderer — pre-rendered with all 9 layers.
            # The preamble is separated by the renderer but travels
            # REQUEST-LOCALLY (W-F3): a pooled backend shared across
            # sheets/jobs must never hold another sheet's prompt bytes in
            # a mutable slot, so it is passed to execute() below instead
            # of set_preamble().
            prompt = rendered_prompt
        else:
            # Fallback: inline rendering (covers basic cases)
            prompt = _build_prompt(
                sheet, attempt_context,
                total_sheets=total_sheets,
                total_movements=total_movements,
                memory_manifest=memory_manifest,
            )

        # GH #546: the receipt travels on every result from here on, success or
        # failure. The renderer built it with per-source detail; the inline
        # fallback has only the finished prompt, so its receipt lists no sources.
        prompt_receipt = (
            context_delivery.prompt_receipt
            if context_delivery is not None and context_delivery.prompt_receipt is not None
            else build_receipt(
                prompt=prompt,
                preamble=preamble or "",
                sources=[],
            )
        )

        # #202: warn-only token preflight on the rendered prompt (advisory —
        # never blocks). Computed before execution so it reflects what will run.
        preflight_warnings = _preflight_token_warnings(
            prompt, effective_instrument, sheet.instrument_config.get("model")
        )

        # Step 2-3: Execute through backend. The per-sheet request state
        # (W-F1/W-F2/W-F3) is dispatch-resolved and immutable: the pooled
        # HTTP singleton is shared by concurrent sheets across jobs, so
        # this attempt's response_format/preamble must reach the payload
        # build through the request, never through mutable backend
        # attributes another dispatch may have written or may write.
        request_state = SheetRequestState(
            job_id=job_id,
            sheet_num=sheet.num,
            response_format=attempt_context.response_format,
            model=attempt_context.model,
            max_tokens=attempt_context.max_tokens,
            temperature=attempt_context.temperature,
            http_timeout_seconds=attempt_context.http_timeout_seconds,
            first_output_timeout_seconds=attempt_context.first_output_timeout_seconds,
            effort=attempt_context.effort,
            tools=attempt_context.tools,
            http_timeout_resolved=True,
            expected_route=attempt_context.expected_route,
            route_model_override=attempt_context.route_model_override,
            route_provider_override=attempt_context.route_provider_override,
            preamble=preamble,
            prompt_extensions=(
                context_delivery.prompt_extensions
                if context_delivery is not None
                else tuple(sheet.prompt_extensions)
            ),
        )
        # #386: note which other-sheet artifacts exist now, so a write by
        # this attempt is attributable to it and not to a prior sheet.
        artifact_paths = _expand_artifact_paths(
            sheet, total_sheets=total_sheets, total_movements=total_movements,
        )
        artifacts_before = _snapshot_artifacts(artifact_paths)
        exec_result = await _execute(
            backend, prompt, sheet.timeout_seconds, request_state
        )
        quarantine = (
            _quarantine_dir(sheet) if sheet.foreign_artifact_policy == "quarantine" else None
        )
        preflight_warnings.extend(
            _foreign_artifact_warnings(artifact_paths, artifacts_before, quarantine=quarantine)
        )

        # Step 3a: Classify output via TechniqueRouter (Stage 2a).
        # Only runs when a router is provided AND execution succeeded —
        # classification of a failed run's output is not informative, and
        # the field stays None to signal "no classification performed".
        # Downstream stages (Stage 3 code-mode executor, Stage 5 A2A
        # routing) consume classified.kind to decide further action.
        classified = _classify_output(
            technique_router, exec_result, job_id=job_id, sheet_num=sheet.num,
        )
        output_kind_value = classified.kind.value if classified is not None else None
        tool_call_payloads: list[dict[str, Any]] = []
        a2a_request_payloads: list[dict[str, Any]] = []
        if classified is not None:
            tool_call_payloads = [
                {
                    "server": call.server,
                    "method": call.method,
                    "arguments": dict(call.arguments),
                }
                for call in classified.tool_calls
            ]
            a2a_request_payloads = [
                {
                    "target_agent": request.target_agent,
                    "task_description": request.task_description,
                    "context": dict(request.context),
                }
                for request in classified.a2a_requests
            ]

        # Step 3b: Code mode execution (Stage 3).
        # When the classified output contains code blocks AND a code
        # executor is wired into this sheet, run each block in the
        # sandbox. The sandbox output (stdout, stderr, exit code,
        # artifacts summary) is appended to exec_result.stdout so
        # validations can see both the agent's reasoning and the
        # real execution result. On failure, a diagnostic block is
        # appended — the baton's normal retry logic handles the
        # retry path via the standard validation/error flow.
        if (
            code_executor is not None
            and classified is not None
            and classified.kind == OutputKind.CODE_BLOCK
            and classified.code_blocks
            and exec_result.success
        ):
            sandbox_section = await _execute_code_blocks(
                classified.code_blocks,
                code_executor,
                job_id=job_id,
                sheet_num=sheet.num,
            )
            # Append sandbox output to stdout so validations and
            # capture_output see it. ExecutionResult is a mutable
            # dataclass — append in place.
            separator = "" if exec_result.stdout.endswith("\n") else "\n"
            exec_result.stdout = (
                f"{exec_result.stdout}{separator}\n{sandbox_section}"
            )

        # Step 3c: the reply as a file (sheet.stdout_to, GH #494). An http
        # instrument has no filesystem; the only way its answer can meet a
        # file validation or reach a later sheet whole is for the musician
        # to write it. Written before validations so they can read it.
        stdout_to_warning = _write_stdout_to(sheet, exec_result)
        if stdout_to_warning:
            preflight_warnings.append(stdout_to_warning)

        # Step 4: Run validations (only if execution succeeded)
        # F-118: pass total_sheets/total_movements for rich context
        val_passed, val_total, val_rate, val_details = await _validate(
            sheet, exec_result,
            total_sheets=total_sheets,
            total_movements=total_movements,
            flow_vars=attempt_context.flow_vars,
        )

        # #344 obs1: rescue a plain non-zero exit whose work passed every
        # validation. The acceptance criteria are met, so report success —
        # the baton's normal success path completes the sheet, no core
        # change. exit_code stays on the result as the recorded truth.
        if (
            _is_nonzero_exit_rescuable(
                exec_result, has_validations=bool(sheet.validations)
            )
            and val_total > 0
            and val_rate >= 100.0
        ):
            _logger.info(
                "musician.nonzero_exit_rescued",
                extra={
                    "job_id": job_id,
                    SHEET_NUM_KEY: sheet.num,
                    "exit_code": exec_result.exit_code,
                    "validations": val_total,
                },
            )
            exec_result.success = True

        # Step 5: Record output with credential redaction
        stdout_tail, stderr_tail = _capture_output(exec_result)
        structured_output, structured_omitted = _capture_structured_output(
            exec_result
        )

        # Step 6: Classify errors (redact credentials from error messages —
        # backend error_message can contain API keys from auth failures,
        # config errors, or URL parameters)
        classification = _classify_error(exec_result)
        error_class = classification.classification
        raw_error_msg = classification.message
        error_msg = redact_credentials(raw_error_msg) if raw_error_msg else raw_error_msg

        # Build and report result
        duration = exec_result.duration_seconds
        result = SheetAttemptResult(
            job_id=job_id,
            sheet_num=sheet.num,
            instrument_name=effective_instrument,
            attempt=attempt_context.attempt_number,
            event_generation=event_generation,
            dispatch_epoch=attempt_context.dispatch_epoch,
            execution_success=exec_result.success,
            exit_code=exec_result.exit_code,
            duration_seconds=duration,
            validations_passed=val_passed,
            validations_total=val_total,
            validation_pass_rate=val_rate,
            validation_details=val_details,
            error_classification=error_class,
            error_message=error_msg,
            exit_reason=exec_result.exit_reason,
            error_code=classification.error_code,
            rate_limited=exec_result.rate_limited,
            rate_limit_wait_seconds=exec_result.rate_limit_wait_seconds,
            cost_usd=_estimate_cost(
                exec_result,
                cost_per_1k_input=cost_per_1k_input,
                cost_per_1k_output=cost_per_1k_output,
                instrument_name=effective_instrument,
                cost_per_1k_cache_read=cost_per_1k_cache_read,
                cost_per_1k_cache_write=cost_per_1k_cache_write,
            ),
            cost_uncertain=_attempt_cost_uncertain(
                exec_result, cost_per_1k_input, cost_per_1k_output,
            ),
            input_tokens=exec_result.input_tokens or 0,
            output_tokens=exec_result.output_tokens or 0,
            cache_read_tokens=exec_result.cache_read_tokens or 0,
            cache_write_tokens=exec_result.cache_write_tokens or 0,
            model_used=exec_result.model,
            model_echo_status=exec_result.model_echo_status,
            model_observed=exec_result.model_observed,
            model_requested=exec_result.model_requested,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
            structured_output=structured_output,
            structured_output_omitted=structured_omitted,
            output_kind=output_kind_value,
            tool_calls=tool_call_payloads,
            a2a_requests=a2a_request_payloads,
            preflight_warnings=preflight_warnings,
            prompt_receipt=prompt_receipt,
        )

    except Exception as exc:
        # Step 6 (exception path): Never crash the baton
        duration = time.monotonic() - start_time
        raw_error_msg = f"{type(exc).__name__}: {exc}"
        # Redact credentials from exception messages before logging/storing.
        # Exception text can contain API keys (e.g., auth failures that echo
        # the key, config loading errors with key values in paths). Without
        # redaction, credentials propagate to logs, state DB, dashboard,
        # learning store, and diagnostic output — 6+ storage locations.
        error_msg = redact_credentials(raw_error_msg) or raw_error_msg
        _logger.error(
            "musician.sheet_task.exception",
            extra={
                "job_id": job_id,
                SHEET_NUM_KEY: sheet.num,
                "error": error_msg,
            },
            exc_info=True,
        )

        result = SheetAttemptResult(
            job_id=job_id,
            sheet_num=sheet.num,
            instrument_name=effective_instrument,
            attempt=attempt_context.attempt_number,
            event_generation=event_generation,
            dispatch_epoch=attempt_context.dispatch_epoch,
            execution_success=False,
            exit_code=None,
            duration_seconds=duration,
            error_classification="TRANSIENT",
            error_message=error_msg,
            exit_reason="error",
            rate_limited=False,
            preflight_warnings=preflight_warnings,
            prompt_receipt=prompt_receipt,
        )

    # Always report — the baton must know what happened
    await inbox.put(result)
    _logger.info(
        "musician.sheet_task.reported",
        extra={
            "job_id": job_id,
            SHEET_NUM_KEY: sheet.num,
            "success": result.execution_success,
            "pass_rate": result.validation_pass_rate,
            "duration": result.duration_seconds,
        },
    )


# =========================================================================
# Internal helpers
# =========================================================================


def _expand_artifact_paths(
    sheet: Sheet, *, total_sheets: int, total_movements: int,
) -> list[tuple[str, Path]]:
    """The sheet's declared foreign artifacts as (template, resolved path).

    Uses the validation engine's own expansion so the paths are exactly the
    ones the producing sheet's ``file_exists`` validation will check.
    Templates this sheet's context cannot expand (a loop index it does not
    carry) are skipped: the guard observes, it never blocks.
    """
    if not sheet.foreign_artifacts:
        return []
    from marianne.execution.validation.engine import ValidationEngine

    engine = ValidationEngine(
        workspace=sheet.workspace,
        sheet_context=sheet.template_variables(
            total_sheets=total_sheets, total_movements=total_movements,
        ),
    )
    out: list[tuple[str, Path]] = []
    for template in sheet.foreign_artifacts:
        try:
            out.append((template, engine.expand_path(template)))
        except (KeyError, ValueError, IndexError):
            continue
    return out


def _snapshot_artifacts(paths: list[tuple[str, Path]]) -> dict[str, float | None]:
    """mtime per resolved artifact path, None when absent."""
    snap: dict[str, float | None] = {}
    for _, path in paths:
        try:
            snap[str(path)] = path.stat().st_mtime
        except OSError:
            snap[str(path)] = None
    return snap


def _quarantine_dir(sheet: Sheet) -> Path:
    """Where this sheet's fabricated artifacts go: under the job's scratch root."""
    from marianne.core.config.workspace import scratch_root

    return scratch_root(sheet.workspace) / "quarantine" / f"sheet-{sheet.num}"


def _foreign_artifact_warnings(
    paths: list[tuple[str, Path]], before: dict[str, float | None],
    *, quarantine: Path | None = None,
) -> list[str]:
    """Warn when this attempt wrote a file another sheet owns (GH #386).

    A sheet that writes a downstream movement's declared artifact before
    that movement runs plants content later sheets will read as upstream
    input. The owner's own sheet still has to write the file
    (``file_modified`` guards that). With ``quarantine`` set
    (``workspace_lifecycle.foreign_artifacts: quarantine``) the file is
    moved there — under the job's scratch root, so it is cleaned with the
    job and never lands in a commit — before any downstream sheet can read
    it; a move that fails leaves the file and says so.
    """
    warnings: list[str] = []
    for template, path in paths:
        key = str(path)
        try:
            after: float | None = path.stat().st_mtime
        except OSError:
            after = None
        if after is None or after == before.get(key):
            continue
        verb = "created" if before.get(key) is None else "modified"
        where = ""
        if quarantine is not None:
            try:
                quarantine.mkdir(parents=True, exist_ok=True)
                target = quarantine / path.name
                shutil.move(str(path), str(target))
                where = f"; moved to {target}"
            except OSError as exc:
                where = f"; quarantine failed ({exc}), file left in place"
        warnings.append(
            f"artifact: this sheet {verb} {template}, which a later, "
            f"non-ancestor sheet is declared to produce (file_exists); "
            f"downstream sheets may read it as upstream input{where}"
        )
    return warnings


def _preflight_token_warnings(
    prompt: str,
    instrument: str | None,
    model: str | None,
) -> list[str]:
    """Warn-only token preflight on the rendered prompt (#202).

    Estimates the rendered prompt's tokens against the instrument/model
    effective context window and returns advisory warning strings when it is
    near/over the window. Best-effort: NEVER raises and NEVER blocks dispatch —
    ``estimate_tokens`` is a char-heuristic, so a wrong over-estimate must not
    false-reject a runnable sheet (and a genuinely oversized prompt fails loudly
    at the backend). A configurable hard-fail threshold is a deliberate
    follow-on (must be non-retryable to avoid the #201 healing-enrichment loop).
    """
    try:
        estimated = estimate_tokens(prompt)
        window = get_effective_window_size(model=model, instrument=instrument)
        if window > 0 and estimated > window * _PREFLIGHT_WARN_RATIO:
            pct = round(estimated / window * 100)
            target = instrument or "instrument"
            if model:
                target = f"{target}/{model}"
            return [
                f"preflight: rendered prompt is ~{estimated} tokens (~{pct}% of the "
                f"{window}-token effective window for {target}); heuristic estimate — "
                f"may exceed the limit at the backend"
            ]
    except Exception:  # noqa: BLE001 — advisory token estimation must not block dispatch
        _logger.debug("musician.token_preflight_failed", exc_info=True)
        # Preflight is advisory; a probe failure must never break dispatch.
        return []
    return []


def _build_prompt(
    sheet: Sheet,
    context: AttemptContext,
    *,
    total_sheets: int = 1,
    total_movements: int = 1,
    memory_manifest: str | None = None,
) -> str:
    """Build the full execution prompt from the sheet template.

    Performs the complete prompt assembly pipeline (F-104):

    1. **Preamble** — positional identity (sheet N of M, workspace, retry status)
    2. **Template rendering** — Jinja2 with sheet variables (identity, custom vars)
    3. **Prelude/cadenza injection** — resolved file content by category
    4. **Validation requirements** — formatted as success checklist
    5. **Completion suffix** — appended in completion mode

    Args:
        sheet: The sheet to render (carries template, variables, injections).
        context: Attempt context (attempt number, mode, completion suffix).
        total_sheets: Total concrete sheets in the job.
        total_movements: Total movements in the job.

    Returns:
        Fully rendered prompt string ready for backend execution.

    Raises:
        jinja2.UndefinedError: If the template references undefined variables.
    """
    # Step 1: Build preamble
    retry_count = max(0, context.attempt_number - 1)
    preamble = build_preamble(
        sheet_num=sheet.num,
        total_sheets=total_sheets,
        workspace=sheet.workspace,
        retry_count=retry_count,
        is_parallel=sheet.voice_count > 1,
        healing_context=context.healing_context,
    )

    # Step 2: Build template variables
    template_vars = sheet.template_variables(
        total_sheets=total_sheets,
        total_movements=total_movements,
    )
    template_vars.update(context.flow_vars)
    template_vars["loops"] = context.flow_vars

    # Step 3: Render the Jinja2 template
    rendered_template = _render_template(sheet, template_vars)

    # Step 4: Resolve prelude/cadenza injections
    injected_context, injected_skills, injected_tools = _resolve_injections(
        sheet, template_vars
    )

    # Step 5: Assemble the prompt in the correct order
    # Order: preamble → template → skills/tools → context → validations
    sections: list[str] = [preamble]

    if rendered_template:
        sections.append(rendered_template)

    # Skills/tools injections (early — before context)
    if memory_manifest:
        injected_skills = [*injected_skills, memory_manifest]
    skills_tools = _format_injection_section(injected_skills, injected_tools)
    if skills_tools:
        sections.append(skills_tools)

    # Context injections
    if injected_context:
        context_parts = "\n\n".join(injected_context)
        sections.append(f"## Injected Context\n\n{context_parts}")

    # Validation requirements (last — success criteria)
    if sheet.validations:
        val_section = _format_validation_requirements(sheet.validations, template_vars)
        if val_section:
            sections.append(val_section)

    # Step 6: Completion mode suffix
    if context.completion_prompt_suffix:
        sections.append(context.completion_prompt_suffix)

    return "\n\n".join(sections)


def _render_template(
    sheet: Sheet,
    template_vars: dict[str, Any],
) -> str:
    """Render the sheet's Jinja2 template with variables.

    Loads from template_file if set (takes precedence), otherwise uses
    the inline prompt_template. Returns empty string if neither is set.

    Args:
        sheet: The sheet carrying the template.
        template_vars: Variables for Jinja2 rendering.

    Returns:
        Rendered template string.
    """
    env = jinja2.Environment(
        undefined=jinja2.StrictUndefined,
        autoescape=False,
        keep_trailing_newline=True,
    )

    # Template file takes precedence over inline template
    if sheet.template_file and sheet.template_file.exists():
        template_content = sheet.template_file.read_text(encoding="utf-8")
        template = env.from_string(template_content)
        return template.render(**template_vars)

    if sheet.prompt_template:
        template = env.from_string(sheet.prompt_template)
        return template.render(**template_vars)

    return ""


# Binary file extensions for directory cadenza classification
_BINARY_EXTENSIONS: dict[str, str] = {
    ".pdf": "PDF document",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".gif": "image",
    ".webp": "image",
    ".docx": "Word document",
    ".xlsx": "spreadsheet",
    ".xls": "spreadsheet",
}


def _resolve_injections(
    sheet: Sheet,
    template_vars: dict[str, Any],
) -> tuple[list[str], list[str], list[str]]:
    """Resolve prelude and cadenza injection items.

    Reads file content for each injection item, expanding Jinja2 variables
    in file/directory paths. Supports both single-file injection and
    directory cadenzas (glob all files in a directory).

    Missing context files are skipped with a warning. Missing skill/tool
    files are logged as errors but do not crash the musician.

    Args:
        sheet: The sheet carrying prelude/cadenza items.
        template_vars: Variables for Jinja2 path expansion.

    Returns:
        Tuple of (context_contents, skill_contents, tool_contents).
    """
    items: list[InjectionItem] = list(sheet.prelude) + list(sheet.cadenza)

    injected_context: list[str] = []
    injected_skills: list[str] = []
    injected_tools: list[str] = []

    if not items:
        return injected_context, injected_skills, injected_tools

    path_env = jinja2.Environment(
        undefined=jinja2.StrictUndefined,
        autoescape=False,
    )

    for item in items:
        if item.directory is not None:
            _resolve_directory_cadenza(
                item, sheet, path_env, template_vars,
                injected_context, injected_skills, injected_tools,
            )
        else:
            _resolve_file_injection(
                item, sheet, path_env, template_vars,
                injected_context, injected_skills, injected_tools,
            )

    return injected_context, injected_skills, injected_tools


def _resolve_directory_cadenza(
    item: InjectionItem,
    sheet: Sheet,
    env: jinja2.Environment,
    template_vars: dict[str, Any],
    injected_context: list[str],
    injected_skills: list[str],
    injected_tools: list[str],
) -> None:
    """Resolve a directory cadenza — glob files, classify, inject."""
    assert item.directory is not None  # guaranteed by caller
    try:
        tmpl = env.from_string(item.directory)
        expanded_path = tmpl.render(**template_vars)
    except jinja2.TemplateError as e:
        if item.required:
            raise ValueError(
                f"required injection directory template is invalid: {item.directory}"
            ) from e
        _logger.warning(
            "musician.injection.path_expansion_error",
            extra={"directory": item.directory, "error": str(e)},
        )
        return
    if not expanded_path.strip():
        if item.required:
            raise ValueError("required injection directory resolved to an empty path")
        return

    from marianne.daemon.baton.prompt import resolve_injection_path

    dir_path = resolve_injection_path(expanded_path, sheet.workspace)

    if not dir_path.is_dir():
        if item.required:
            raise FileNotFoundError(
                f"required injection directory not found: {dir_path}"
            )
        if item.as_ == InjectionCategory.CONTEXT:
            _logger.info(
                "musician.injection.directory_not_found",
                extra={"directory": str(dir_path), "category": item.as_.value},
            )
        else:
            _logger.error(
                "musician.injection.required_directory_not_found",
                extra={"directory": str(dir_path), "category": item.as_.value},
            )
        return

    files = sorted(f for f in dir_path.glob("*") if f.is_file())
    if not files:
        if item.required:
            raise FileNotFoundError(
                f"required injection directory is empty: {dir_path}"
            )
        _logger.info(
            "musician.injection.directory_empty",
            extra={"directory": str(dir_path)},
        )
        return

    if _over_max_bytes(item, files, dir_path):
        return

    for file_path in files:
        _inject_single_file(
            item, file_path, injected_context, injected_skills, injected_tools,
            from_directory=True,
        )


def _resolve_file_injection(
    item: InjectionItem,
    sheet: Sheet,
    env: jinja2.Environment,
    template_vars: dict[str, Any],
    injected_context: list[str],
    injected_skills: list[str],
    injected_tools: list[str],
) -> None:
    """Resolve a single-file injection."""
    assert item.file is not None  # guaranteed by caller
    try:
        tmpl = env.from_string(item.file)
        expanded_path = tmpl.render(**template_vars)
    except jinja2.TemplateError as e:
        if item.required:
            raise ValueError(
                f"required injection file template is invalid: {item.file}"
            ) from e
        _logger.warning(
            "musician.injection.path_expansion_error",
            extra={"file": item.file, "error": str(e)},
        )
        return
    if not expanded_path.strip():
        if item.required:
            raise ValueError("required injection file resolved to an empty path")
        return

    from marianne.daemon.baton.prompt import resolve_injection_path

    path = resolve_injection_path(expanded_path, sheet.workspace)

    if not path.is_file():
        if item.required:
            raise FileNotFoundError(f"required injection file not found: {path}")
        if item.as_ == InjectionCategory.CONTEXT:
            _logger.warning(
                "musician.injection.file_not_found",
                extra={"file": str(path), "category": item.as_.value},
            )
        else:
            _logger.error(
                "musician.injection.required_file_not_found",
                extra={"file": str(path), "category": item.as_.value},
            )
        return

    if _over_max_bytes(item, [path], path):
        return

    _inject_single_file(
        item, path, injected_context, injected_skills, injected_tools,
    )


def _inject_single_file(
    item: InjectionItem,
    path: Path,
    injected_context: list[str],
    injected_skills: list[str],
    injected_tools: list[str],
    *,
    from_directory: bool = False,
) -> None:
    """Inject a single file, classifying as text or binary."""
    try:
        content = path.read_text(encoding="utf-8")
        if from_directory:
            header = f"--- Input: {path.name} ---\n\n"
            full_content = header + content
        else:
            full_content = content
    except UnicodeDecodeError:
        ext = path.suffix.lower()
        file_kind = _BINARY_EXTENSIONS.get(ext, "file")
        full_content = (
            f"--- Input: {path.name} (binary — {file_kind}, read with your tools) ---\n\n"
            f"This file cannot be displayed inline. Read it using your file reading tools.\n"
            f"Path: {path.resolve()}\n"
        )
    except OSError as e:
        _logger.warning(
            "musician.injection.file_read_error",
            extra={"file": str(path), "error": str(e)},
        )
        return

    if item.as_ == InjectionCategory.CONTEXT:
        injected_context.append(full_content)
    elif item.as_ == InjectionCategory.SKILL:
        injected_skills.append(full_content)
    elif item.as_ == InjectionCategory.TOOL:
        injected_tools.append(full_content)


def _format_injection_section(
    skills: list[str],
    tools: list[str],
) -> str:
    """Format skills and tools injections into a prompt section.

    Args:
        skills: Skill injection contents.
        tools: Tool injection contents.

    Returns:
        Formatted section string, or empty string if nothing to inject.
    """
    parts: list[str] = []
    if skills:
        parts.append("## Skills\n\n" + "\n\n".join(skills))
    if tools:
        parts.append("## Tools\n\n" + "\n\n".join(tools))
    return "\n\n".join(parts)


def _format_validation_requirements(
    rules: list[Any],
    template_vars: dict[str, Any],
) -> str:
    """Format validation rules as success requirements for the musician.

    Expands template variables in paths/patterns to show actual expected
    values, making the success criteria concrete and actionable.

    Args:
        rules: List of ValidationRule objects.
        template_vars: Template variables for path expansion.

    Returns:
        Formatted markdown section.
    """
    if not rules:
        return ""

    lines = ["---", "## Success Requirements (Validated Automatically)", ""]
    lines.append(
        "Your output will be validated against these requirements. "
        "All must pass for success:"
    )
    lines.append("")

    for i, rule in enumerate(rules, 1):
        description = getattr(rule, "description", None) or getattr(rule, "type", "check")

        # Expand template variables in path
        path = getattr(rule, "path", None) or ""
        if path:
            try:
                path = path.format(**{
                    k: v for k, v in template_vars.items()
                    if isinstance(v, (str, int, float))
                })
            except (KeyError, ValueError):
                pass  # Use unexpanded path

        rule_type = getattr(rule, "type", "unknown")
        if path:
            lines.append(f"  {i}. **{description}** (`{rule_type}`: `{path}`)")
        else:
            lines.append(f"  {i}. **{description}** (`{rule_type}`)")

    lines.append("")
    lines.append(
        "**Important**: These validations run automatically. "
        "Ensure your output matches exactly."
    )
    lines.append("")

    return "\n".join(lines)


def _classify_output(
    router: TechniqueRouter | None,
    exec_result: ExecutionResult,
    *,
    job_id: str,
    sheet_num: int,
) -> ClassifiedOutput | None:
    """Classify agent output via the technique router (Stage 2a/3).

    Returns the ``ClassifiedOutput`` object when classification runs
    successfully, or None when the router is absent or execution failed.
    Callers extract ``.kind.value`` for ``output_kind`` reporting and
    ``.code_blocks`` for Stage 3 code-mode execution.

    Classification is cheap (pure regex). Exceptions are swallowed and
    logged — classification must never crash the musician. A classifier
    bug should degrade to "no classification" rather than failing the
    sheet.

    Args:
        router: Per-job TechniqueRouter instance, or None if no techniques
            are declared for the job.
        exec_result: The backend execution result to classify.
        job_id: Job identifier, for logging context.
        sheet_num: Sheet number, for logging context.

    Returns:
        The ClassifiedOutput object, or None to indicate "not classified".
    """
    if router is None:
        return None
    if not exec_result.success:
        return None

    stdout = exec_result.stdout or ""
    try:
        classified = router.classify(stdout)
    except Exception as exc:  # noqa: BLE001 — structured logger reports musician.technique_router.classify_error
        _logger.warning(
            "musician.technique_router.classify_error",
            extra={
                "job_id": job_id,
                SHEET_NUM_KEY: sheet_num,
                "error": f"{type(exc).__name__}: {exc}",
            },
        )
        return None

    _logger.debug(
        "musician.technique_router.classified",
        extra={
            "job_id": job_id,
            SHEET_NUM_KEY: sheet_num,
            "kind": classified.kind.value,
            "code_block_count": len(classified.code_blocks),
        },
    )
    return classified


async def _execute_code_blocks(
    blocks: list[Any],
    executor: CodeModeExecutor,
    *,
    job_id: str,
    sheet_num: int,
) -> str:
    """Run classified code blocks through the sandboxed executor (Stage 3).

    Delegates to ``CodeModeExecutor.execute_all()`` and formats the
    results into a markdown section suitable for appending to the
    agent's stdout. Each block's stdout, stderr, and exit code are
    captured so downstream validations and the stdout_tail diagnostic
    see the real execution output.

    Failures are NOT fatal — spec section 10.3 says the sheet's retry
    loop sees the error context and tries again. Each failed block
    renders a ``render_code_mode_error()`` block. Success blocks render
    a compact status + stdout/stderr summary.

    Args:
        blocks: The ``CodeBlock`` objects extracted by the router.
        executor: The sandboxed code mode executor.
        job_id: Job identifier, for logging.
        sheet_num: Sheet number, for logging.

    Returns:
        Markdown-formatted sandbox output section. Safe to append
        directly to ``exec_result.stdout``.
    """
    try:
        results = await executor.execute_all(blocks)
    except Exception as exc:
        # A bug in the executor itself must not crash the musician —
        # fall through to a diagnostic block so the agent can retry.
        _logger.error(
            "musician.code_mode.executor_error",
            extra={
                "job_id": job_id,
                SHEET_NUM_KEY: sheet_num,
                "error": f"{type(exc).__name__}: {exc}",
            },
            exc_info=True,
        )
        return (
            "## Sandbox Output\n\n"
            f"**Status:** executor_error\n"
            f"**Error:** {type(exc).__name__}: {exc}\n"
        )

    _logger.info(
        "musician.code_mode.executed",
        extra={
            "job_id": job_id,
            SHEET_NUM_KEY: sheet_num,
            "block_count": len(results),
            "success_count": sum(
                1 for r in results if r.status == CodeExecutionStatus.SUCCESS
            ),
        },
    )
    return _format_sandbox_results(results)


def _format_sandbox_results(results: list[CodeExecutionResult]) -> str:
    """Format code mode results as a markdown stdout section.

    Success blocks render stdout. Failure blocks render the full error
    diagnostic so the agent has actionable context on retry.
    """
    sections: list[str] = ["## Sandbox Output"]
    for idx, result in enumerate(results, start=1):
        sections.append("")
        sections.append(f"### Block {idx}")
        sections.append("")
        if result.status == CodeExecutionStatus.SUCCESS:
            sections.append(f"**Status:** {result.status.value}")
            sections.append(f"**Exit code:** {result.exit_code}")
            if result.stdout:
                sections.append("")
                sections.append("**stdout:**")
                sections.append("```")
                sections.append(result.stdout.rstrip())
                sections.append("```")
            if result.stderr:
                sections.append("")
                sections.append("**stderr:**")
                sections.append("```")
                sections.append(result.stderr.rstrip())
                sections.append("```")
        else:
            sections.append(render_code_mode_error(result))
    return "\n".join(sections)


async def _execute(
    backend: Backend,
    prompt: str,
    timeout_seconds: float,
    request: SheetRequestState | None = None,
) -> ExecutionResult:
    """Execute the prompt through the backend.

    This is a thin wrapper that passes the timeout and the per-sheet
    request state and returns the result. The request travels explicitly
    (W-F1/W-F2/W-F3): pooled backends are shared across concurrent sheets
    and jobs, so per-sheet values must never ride mutable backend
    attributes between dispatch and payload build.
    All exception handling is done by the caller (sheet_task).
    """
    return await backend.execute(
        prompt, timeout_seconds=timeout_seconds, request=request
    )


def _is_nonzero_exit_rescuable(
    exec_result: ExecutionResult, *, has_validations: bool
) -> bool:
    """#344 obs1: should a failed execution still run its validations?

    True only for a PLAIN non-zero process exit — the agent finished and
    the process exited with a non-success code (``exit_reason ==
    "completed"``), with no signal, not rate-limited — AND the sheet
    declares validations to prove the work by. Timeouts, signal-kills,
    internal errors, and rate-limits are real interruptions and are
    NEVER rescuable (partial work must not be rubber-stamped). A success
    isn't rescuable because it already validates normally.
    """
    return (
        not exec_result.success
        and has_validations
        and exec_result.exit_reason == "completed"
        and exec_result.exit_signal is None
        and not exec_result.rate_limited
    )


async def _validate(
    sheet: Sheet,
    exec_result: ExecutionResult,
    *,
    total_sheets: int = 1,
    total_movements: int = 1,
    flow_vars: dict[str, int] | None = None,
) -> tuple[int, int, float, dict[str, Any] | None]:
    """Run validations on the execution output.

    Returns:
        (passed_count, total_count, pass_rate, details_dict)

    F-018 contract: when execution succeeds with no validations,
    pass_rate is 100.0. The default 0.0 would cause unnecessary retries.

    F-118 fix: passes rich sheet context to ValidationEngine, matching
    the runner's behavior. Validations using {workspace}, {movement},
    {job_name} etc. in paths now resolve correctly under the baton path.
    """
    # Run validations when execution succeeded OR when a plain non-zero
    # exit is rescuable (#344 obs1: work done + committed, process exited
    # non-zero — prove it by the declared acceptance criteria). All other
    # failures (timeout/signal/error/rate-limit) skip validation.
    if not exec_result.success and not _is_nonzero_exit_rescuable(
        exec_result, has_validations=bool(sheet.validations)
    ):
        return 0, 0, 0.0, None

    # No validation rules → 100% pass rate (F-018 contract). Only reached
    # on success here (a rescuable failure always has validations).
    if not sheet.validations:
        return 0, 0, 100.0, None

    # Build rich context matching the runner's ValidationEngine contract.
    # Uses Sheet.template_variables() which provides all built-in vars
    # (workspace, movement, voice, stage, instance, etc.) plus custom
    # score-level variables. This closes the F-118 gap where the baton
    # musician only passed {SHEET_NUM_KEY: N}.
    sheet_context = sheet.template_variables(
        total_sheets=total_sheets,
        total_movements=total_movements,
    )
    sheet_context.update(flow_vars or {})

    # Run validations through the validation engine
    try:
        from marianne.execution.validation.engine import ValidationEngine

        engine = ValidationEngine(
            workspace=sheet.workspace,
            sheet_context=sheet_context,
        )
        result = await engine.run_validations(sheet.validations)

        passed = result.passed_count
        total = len(result.results)
        rate = result.pass_percentage
        details = {
            "passed": passed,
            "failed": result.failed_count,
            "skipped": result.skipped_count,
            "pass_percentage": rate,
            "results": result.to_dict_list(),
        }
        return passed, total, rate, details

    except Exception as exc:  # noqa: BLE001 — structured logger reports musician.validation.error
        # Redact credentials from validation error messages before storing
        error_text = redact_credentials(str(exc)) or str(exc)
        _logger.warning(
            "musician.validation.error",
            extra={
                SHEET_NUM_KEY: sheet.num,
                "error": error_text,
            },
        )
        # Validation engine failure — report as 0% to trigger retry
        return 0, 0, 0.0, {"error": error_text}


def resolve_stdout_to(sheet: Sheet) -> Path | None:
    """The file ``sheet.stdout_to`` names, anchored in the workspace.

    ``{workspace}`` expands as in validations; a relative path is relative to
    the workspace; a path that escapes the workspace is refused (None) so a
    score cannot write the reply over an arbitrary file.
    """
    if not sheet.stdout_to:
        return None
    workspace = sheet.workspace.resolve()
    raw = sheet.stdout_to.replace("{workspace}", str(workspace))
    target = Path(raw)
    if not target.is_absolute():
        target = workspace / target
    target = target.resolve()
    if workspace != target and workspace not in target.parents:
        return None
    return target


def _write_stdout_to(sheet: Sheet, exec_result: ExecutionResult) -> str | None:
    """Write the full stdout to ``sheet.stdout_to``; return a warning on refusal.

    Only a successful execution is written: a failed attempt's partial reply
    must not satisfy a file validation. Credentials are redacted the same way
    as ``stdout_tail``.
    """
    if not sheet.stdout_to:
        return None
    target = resolve_stdout_to(sheet)
    if target is None:
        return (
            f"stdout_to {sheet.stdout_to!r} escapes the workspace; the reply was not written"
        )
    if not exec_result.success:
        return None
    text = redact_credentials(exec_result.stdout or "") or ""
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    except OSError as exc:
        return f"stdout_to {sheet.stdout_to!r} could not be written: {exc}"
    _logger.info(
        "musician.stdout_to_written",
        extra={SHEET_NUM_KEY: sheet.num, "path": str(target), "chars": len(text)},
    )
    return None


def _capture_output(exec_result: ExecutionResult) -> tuple[str, str]:
    """Capture and sanitize output for the result.

    Truncates to TRUNCATE_STDOUT_TAIL_CHARS and redacts credentials.
    """
    stdout = exec_result.stdout or ""
    stderr = exec_result.stderr or ""

    # Truncate
    if len(stdout) > TRUNCATE_STDOUT_TAIL_CHARS:
        stdout = stdout[-TRUNCATE_STDOUT_TAIL_CHARS:]
    if len(stderr) > TRUNCATE_STDOUT_TAIL_CHARS:
        stderr = stderr[-TRUNCATE_STDOUT_TAIL_CHARS:]

    # Credential redaction
    stdout = redact_credentials(stdout) or ""
    stderr = redact_credentials(stderr) or ""

    return stdout, stderr


def _redact_json_value(value: Any) -> Any:
    """Credential-redact every string (keys included) inside a JSON value."""
    if isinstance(value, str):
        return redact_credentials(value)
    if isinstance(value, dict):
        return {
            redact_credentials(k) if isinstance(k, str) else k: _redact_json_value(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_json_value(v) for v in value]
    return value


def _capture_structured_output(
    exec_result: ExecutionResult,
) -> tuple[dict[str, Any] | None, bool]:
    """Keep a response_format sheet's validated object for the sheet record (GH #489).

    Returns ``(object, omitted)``. Every string in the object is
    credential-redacted where it stands; redacting the serialised text instead
    would let a key pattern swallow the JSON punctuation after it. An object
    whose compact JSON exceeds STRUCTURED_OUTPUT_MAX_BYTES is not kept, since
    a cut object would not parse; ``omitted`` is then True so the record says so.
    """
    obj = exec_result.structured_output
    if not exec_result.success or not isinstance(obj, dict):
        return None, False
    redacted = _redact_json_value(obj)
    try:
        encoded = json.dumps(redacted, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return None, True
    if len(encoded.encode("utf-8")) > STRUCTURED_OUTPUT_MAX_BYTES:
        return None, True
    return redacted, False


class _ErrorClassification(NamedTuple):
    """Result of classifying a failed execution for the baton's decision tree.

    All three fields are None for a successful or rate-limited execution.
    ``classification`` is one of the three legacy buckets the baton's decision
    tree consumes; ``error_code`` is the structured E0xx-E9xx diagnostic code.
    """

    classification: str | None
    message: str | None
    error_code: str | None


# Module-level singleton — ErrorClassifier compiles ~11 regex pattern lists on
# construction, so build it once rather than per dispatch.
_classifier = ErrorClassifier()

# Map the mature ErrorClassifier taxonomy onto the baton's three legacy buckets
# (#195). The buckets are PRESERVED exactly so both consumers of the overloaded
# error_classification field stay bit-identical: the exact ``== "AUTH_FAILURE"``
# auth-fallback branch (core.py) and the substring exhaustion-reason labeler
# (whose dormant TIMEOUT/CRASH/STALE arms must not newly activate — none of the
# non-auth bucket strings contain those substrings). AUTH is the only category
# that may produce AUTH_FAILURE. The retriable/transient categories collapse to
# TRANSIENT and the rest to EXECUTION_ERROR; the distinction is purely
# diagnostic today (no consumer branches on TRANSIENT vs EXECUTION_ERROR) — the
# precise category travels in the structured error_code instead.
# Backend-typed causes meaning "the route itself could not be reached" (GH #418,
# capability-classes design §5.2). The ONE predicate behind INSTRUMENT_UNAVAILABLE.
# ``unavailable`` (GH #389) is the CLI backend's word for a harness that STARTED
# and refused in its own voice — the profile's ``errors.unavailable_patterns``
# matched ("No provider configured", "Provider not found") — which is the same
# route-level fact as a missing binary, learned a second later.
_ROUTE_UNAVAILABLE_TYPES: frozenset[str] = frozenset(
    {"executable_not_found", "spawn_failed", "connection", "unavailable"}
)

# Backend-typed causes meaning "this route rejected our credentials". The ONE
# predicate behind AUTH_FAILURE (Blueprint capability-classes Inspect F1, same
# rule as §5.2): the CLI backend sets ``auth`` when the PROFILE's own
# ``auth_error_patterns`` match, the HTTP backend sets ``authentication`` on a
# 401/403 status, the interactive backend sets ``auth`` on its login gates.
# The core classifier's generic, unanchored patterns ("401", "403",
# "permission denied", "authentication") are diagnosis text only: an agent
# whose tool prints "Permission denied (publickey)" or a traceback's
# "line 403" RAN and failed on its own, and must be retried on the same
# entry, never moved to the next provider as a credential failure.
_ROUTE_AUTH_TYPES: frozenset[str] = frozenset({"auth", "authentication"})

_CATEGORY_TO_BUCKET: dict[ErrorCategory, str] = {
    ErrorCategory.AUTH: "AUTH_FAILURE",
    ErrorCategory.RATE_LIMIT: "TRANSIENT",
    ErrorCategory.TRANSIENT: "TRANSIENT",
    ErrorCategory.NETWORK: "TRANSIENT",
    ErrorCategory.TIMEOUT: "TRANSIENT",
    ErrorCategory.SIGNAL: "TRANSIENT",
    ErrorCategory.VALIDATION: "EXECUTION_ERROR",
    ErrorCategory.FATAL: "EXECUTION_ERROR",
    ErrorCategory.CONFIGURATION: "EXECUTION_ERROR",
    ErrorCategory.PREFLIGHT: "EXECUTION_ERROR",
    ErrorCategory.ESCALATION: "EXECUTION_ERROR",
}


def _classify_error(exec_result: ExecutionResult) -> _ErrorClassification:
    """Classify execution errors for the baton's decision tree (#195).

    Delegates detection to the mature, tested ``ErrorClassifier`` (signal /
    timeout / pattern / exit-code sub-classifiers + E0xx-E9xx taxonomy) and maps
    its category onto one of the three legacy buckets the baton acts on, while
    surfacing the structured ``error_code``. The bucket strings are preserved
    exactly so the auth-fallback branch and the exhaustion-reason labeler are
    unchanged.

    Returns:
        ``_ErrorClassification(classification, message, error_code)`` — all None
        for successful or rate-limited executions.

    Classifications:
        AUTH_FAILURE — the backend typed a credential rejection for this route
            (drives immediate fallback); auth-looking text in an agent's own
            stderr is an EXECUTION_ERROR carrying E502 as diagnosis only
        INSTRUMENT_UNAVAILABLE — binary absent / endpoint unreachable / the
            harness's own startup refusal matched ``unavailable_patterns``
            (drives immediate fallback without consuming a retry, GH #418,
            GH #389)
        TRANSIENT — retriable: timeout, signal kill, network, generic-unknown
        EXECUTION_ERROR — validation / fatal / configuration / preflight / etc.
    """
    if exec_result.success:
        return _ErrorClassification(None, None, None)

    if exec_result.error_type == "attempt_route_drift":
        # Backend-origin route preflight refusal; retain the established
        # configuration bucket rather than misclassifying exit 1 as transient.
        return _ErrorClassification("EXECUTION_ERROR", exec_result.error_message, "E301")

    # GH #542: a 429 that the backend already recognised as a rate limit (the
    # provider's own limit wording matched) is weather with a stated end, not a
    # transient error. It must not spend retries; the baton waits on it. This
    # sits BEFORE the api_error branch, which would type it TRANSIENT E009.
    if exec_result.rate_limited and exec_result.error_type == "api_error":
        return _ErrorClassification(None, None, None)

    if exec_result.error_type == "api_error":
        # The API refused the request (GH #486). A 4xx other than 429 is the
        # request's fault — a schema the API will not take — and no retry on
        # this or any entry changes it: configuration, not weather.
        message = exec_result.error_message or ""
        if message.startswith("API error 429") or message.startswith("API error 5"):
            return _ErrorClassification("TRANSIENT", message, "E009")
        return _ErrorClassification("EXECUTION_ERROR", message, "E301")

    # Rate limits are NOT errors — handled upstream (the baton's rate-limit
    # timer / rate_limit_wait_seconds). Short-circuit BEFORE the classifier so
    # a rate-limit is never mapped into an error bucket or counted toward
    # exhaustion. Load-bearing: the classifier has a RATE_LIMIT category and
    # would otherwise classify rate-limit stderr as an error.
    if exec_result.rate_limited:
        return _ErrorClassification(None, None, None)

    # GH #418: an instrument that cannot be reached at all — its binary is not
    # on PATH, or its HTTP endpoint refuses the connection — is not a transient
    # failure of THIS attempt; retrying it is pure waste. Surface a distinct
    # bucket so the baton advances the fallback chain immediately instead of
    # spending the whole retry budget (3 dispatches per sheet, measured).
    # The predicate is TYPED at the source (Blueprint capability-classes design
    # §5.2): the CLI backend sets error_type on its spawn-failure branches and
    # the HTTP backend on ConnectError. The stderr-prefix test stays for one
    # release behind the typed check for results from older code paths; it is
    # gated on exit_reason == "error", which only the backend's spawn-failure
    # branches set, so an agent that PRINTS "Executable not found" is never
    # matched here.
    stderr_text = exec_result.stderr or ""
    if exec_result.error_type in _ROUTE_UNAVAILABLE_TYPES or (
        exec_result.exit_reason == "error"
        and stderr_text.startswith(("Executable not found", "Failed to start process"))
    ):
        return _ErrorClassification(
            "INSTRUMENT_UNAVAILABLE",
            exec_result.error_message or stderr_text,
            ErrorCode.BACKEND_NOT_FOUND.value,
        )

    classified = _classifier.classify(
        # This result-only consumer has no profile; it discards suggested waits.
        reset_timezone=None,
        # stdout is deliberately NOT passed: the baton matches error patterns
        # against stderr ONLY. An agent writing "401" or "authentication" into
        # stdout (e.g., building an auth module) is content, not an error — and
        # the classifier's pattern matcher would otherwise read it and emit AUTH,
        # wrongly burning the per-instrument auth fallback chain. Signal/timeout/
        # exit classification uses exit_signal/exit_reason/exit_code, not stdout.
        stdout="",
        stderr=exec_result.stderr or "",
        exit_code=exec_result.exit_code,
        exit_signal=exec_result.exit_signal,
        exit_reason=exec_result.exit_reason,
    )
    bucket = _CATEGORY_TO_BUCKET.get(classified.category, "EXECUTION_ERROR")
    if bucket == "AUTH_FAILURE" and exec_result.error_type not in _ROUTE_AUTH_TYPES:
        # Text-derived AUTH with no backend-typed cause: the agent printed the
        # words. Keep the E502 diagnosis in the code, but the bucket is an
        # ordinary execution error retried on the same entry.
        bucket = "EXECUTION_ERROR"
    if (
        classified.error_code is ErrorCode.BACKEND_NOT_FOUND
        and exec_result.exit_reason == "error"
    ):
        # ENOENT recognised by the classifier on a result that never reached a
        # running instrument (#418). A process that RAN and printed its own
        # "command not found" / ENOENT text (an agent's tool error, exit 1)
        # keeps its ordinary bucket and is retried on the same entry — the
        # Blueprint P9 misfire: 3/3 agent-text cases abandoned the primary.
        bucket = "INSTRUMENT_UNAVAILABLE"
    # Preserve the backend's raw error_message when present (the user-facing
    # text); fall back to the classifier's synthesized message otherwise.
    message = exec_result.error_message or classified.message
    return _ErrorClassification(bucket, message, classified.error_code.value)


def _pricing_missing(
    cost_per_1k_input: float | None,
    cost_per_1k_output: float | None,
) -> bool:
    """Whether profile pricing is incomplete, so cost cannot be computed.

    The single source of truth for "is this estimate cost-uncertain" (#346):
    both ``_estimate_cost`` (to take the $0 path) and the caller (to flag the
    attempt ``cost_uncertain``) call this, so the two can never drift. A
    declared ``$0`` price (local/free instruments) is NOT missing — only
    ``None`` is.
    """
    return cost_per_1k_input is None or cost_per_1k_output is None


def _attempt_cost_uncertain(
    exec_result: ExecutionResult,
    cost_per_1k_input: float | None,
    cost_per_1k_output: float | None,
) -> bool:
    """Cost is unknown when pricing is missing OR the backend could not
    measure usage (GH #533) — one flag, one channel, so status never shows
    an unmeasured attempt as a confident $0."""
    return _pricing_missing(cost_per_1k_input, cost_per_1k_output) or (
        getattr(exec_result, "usage_unmeasured", False) is True
    )


def _estimate_cost(
    exec_result: ExecutionResult,
    cost_per_1k_input: float | None = None,
    cost_per_1k_output: float | None = None,
    instrument_name: str | None = None,
    *,
    cost_per_1k_cache_read: float | None = None,
    cost_per_1k_cache_write: float | None = None,
) -> float:
    """Estimate cost from token counts and instrument pricing.

    When profile pricing is provided (from InstrumentProfile.ModelCapacity),
    uses that for accurate per-instrument cost tracking. When pricing is
    missing, reports ``$0`` and emits a warning naming the instrument —
    it does NOT fabricate Claude Sonnet rates (#346). Fabricating rates
    over-reported $0 runs for non-Anthropic / free-tier / local instruments
    and could falsely trip ``max_cost_per_job``; $0 + the caller's
    ``cost_uncertain`` flag is the honest signal. Doctrine RULE "cost
    tracking must use instrument profile pricing" is satisfied by sourcing
    every real number from the profile and never inventing one.

    Args:
        exec_result: The execution result with token counts.
        cost_per_1k_input: Cost per 1000 input tokens (USD) from instrument
            profile. None → cost-uncertain, reports $0.
        cost_per_1k_output: Cost per 1000 output tokens (USD) from instrument
            profile. None → cost-uncertain, reports $0.
        instrument_name: Name of the instrument whose pricing is being
            estimated. Used to name the instrument in the missing-pricing
            warning.
    """
    input_tokens = exec_result.input_tokens or 0
    output_tokens = exec_result.output_tokens or 0

    if _pricing_missing(cost_per_1k_input, cost_per_1k_output):
        # #346: no profile pricing → report $0 rather than inventing Sonnet
        # numbers. The caller flags the attempt cost_uncertain. Warn (naming
        # the instrument) so the missing-pricing gap is visible in logs.
        _logger.warning(
            "musician.cost_pricing_fallback",
            extra={
                "instrument": instrument_name or "unknown",
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "estimated_cost_usd": 0.0,
                "note": (
                    "Instrument profile pricing missing — reporting $0 and "
                    "flagging the sheet cost-uncertain (no rates fabricated). "
                    "Add ModelCapacity pricing to the instrument profile to "
                    "get real cost tracking."
                ),
            },
        )
        return 0.0

    # mypy: both are not-None inside this branch (guaranteed by _pricing_missing)
    assert cost_per_1k_input is not None and cost_per_1k_output is not None
    # Prompt-cache traffic is billed at its own rates (GH #522). A row without
    # cache prices charges cache tokens at the input rate, so an unpriced row
    # is never cheaper than it was before the counts existed.
    # Tolerate results that predate the cache fields (and test doubles): only
    # a real integer count is billed.
    _cr = getattr(exec_result, "cache_read_tokens", None)
    _cw = getattr(exec_result, "cache_write_tokens", None)
    cache_read = _cr if isinstance(_cr, int) else 0
    cache_write = _cw if isinstance(_cw, int) else 0
    read_rate = cost_per_1k_input if cost_per_1k_cache_read is None else cost_per_1k_cache_read
    write_rate = (
        cost_per_1k_input if cost_per_1k_cache_write is None else cost_per_1k_cache_write
    )
    # Profile pricing: cost_per_1k means USD per 1000 tokens
    return (
        (input_tokens * cost_per_1k_input / 1_000)
        + (output_tokens * cost_per_1k_output / 1_000)
        + (cache_read * read_rate / 1_000)
        + (cache_write * write_rate / 1_000)
    )
