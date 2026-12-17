"""Execution and retry configuration models.

Defines models for retry behavior, rate limiting, circuit breaker,
cost limits, and parallel execution.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class RetryConfig(BaseModel):
    """Configuration for retry behavior including partial completion recovery."""

    model_config = ConfigDict(extra="forbid")

    max_retries: int = Field(default=3, ge=0, description="Maximum retry attempts per sheet")
    base_delay_seconds: float = Field(
        default=10.0, gt=0, description="Initial delay between retries"
    )
    max_delay_seconds: float = Field(default=3600.0, gt=0, description="Maximum delay (1 hour)")
    exponential_base: float = Field(default=2.0, gt=1, description="Exponential backoff multiplier")
    jitter: bool = Field(default=True, description="Add randomness to delays")
    startup_failure_floor_seconds: float = Field(
        default=120.0,
        ge=0,
        description="Minimum backoff after a STARTUP failure: an attempt that exits "
        "non-zero within startup_failure_window_seconds did no work (the harness "
        "could not boot: locked local store, session not found, provider "
        "refused at launch). Retrying such a failure on the ordinary backoff "
        "burns the whole budget inside one transient outage (one venue, "
        "2026-10-21: three attempts in 75 s against a locked opencode.db). The "
        "floor applies to the computed backoff, so an exponential backoff "
        "that is already longer is unchanged. 0 disables the floor.",
    )
    startup_failure_window_seconds: float = Field(
        default=60.0,
        gt=0,
        description="An execution failure whose attempt lasted no longer than this "
        "is a startup failure for startup_failure_floor_seconds. Timeouts, "
        "signals and rate limits are never startup failures.",
    )

    # Partial completion recovery settings
    max_completion_attempts: int = Field(
        default=5,
        ge=0,
        description="Maximum completion prompt attempts before falling back to full retry",
    )
    completion_delay_seconds: float = Field(
        default=5.0,
        ge=0,
        description="Reserved: no runtime reader yet (V327 warns when set). "
        "Delay between completion attempts (seconds)",
    )
    completion_threshold_percent: float = Field(
        default=50.0,
        gt=0,
        le=100,
        description="Validation pass percentage that an execution success must exceed "
        "to enter completion mode; lower results consume normal retries (default: >50%).",
    )

    @model_validator(mode="after")
    def _validate_delay_range(self) -> RetryConfig:
        if self.base_delay_seconds > self.max_delay_seconds:
            raise ValueError(
                f"base_delay_seconds ({self.base_delay_seconds}) must not exceed "
                f"max_delay_seconds ({self.max_delay_seconds})"
            )
        return self


class RateLimitConfig(BaseModel):
    """Configuration for rate limit detection and handling."""

    model_config = ConfigDict(extra="forbid")

    detection_patterns: list[str] = Field(
        default=[
            r"rate.?limit",
            r"usage.?limit",
            r"quota",
            r"too many requests",
            r"429",
            r"capacity",
            r"try again later",
        ],
        description="Reserved: no score runtime reader yet (V327 warns when set). "
        "Regex patterns intended to detect rate limiting in output",
    )

    @field_validator("detection_patterns")
    @classmethod
    def _validate_regex_patterns(cls, v: list[str]) -> list[str]:
        for i, pattern in enumerate(v):
            try:
                re.compile(pattern)
            except re.error as e:
                raise ValueError(
                    f"detection_patterns[{i}] is not valid regex: {pattern!r} — {e}"
                ) from e
        return v

    wait_minutes: int = Field(
        default=60,
        ge=1,
        description="Reserved: no runtime reader yet (V327 warns when set). "
        "Minutes to wait when rate limited",
    )
    max_waits: int = Field(
        default=24,
        ge=1,
        description="Reserved: no runtime reader yet (V327 warns when set). "
        "Maximum wait cycles (24 = 24 hours)",
    )
    max_quota_waits: int = Field(
        default=48,
        ge=1,
        description="Reserved: no runtime reader yet (V327 warns when set). "
        "Maximum quota exhaustion wait cycles before failing "
        "(48 = 48 hours at 60min/wait)",
    )


class CircuitBreakerConfig(BaseModel):
    """Configuration for the circuit breaker pattern.

    The circuit breaker prevents cascading failures by temporarily blocking
    requests after repeated failures. This gives the backend time to recover
    before retrying.

    State transitions:
    - CLOSED (normal): Requests flow through, failures are tracked
    - OPEN (blocking): Requests are blocked after failure_threshold exceeded
    - HALF_OPEN (testing): Single request allowed to test recovery

    Evolution #8: Cross-Workspace Circuit Breaker adds coordination between
    parallel Marianne jobs via the global learning store. When one job hits a
    rate limit, other jobs will honor that limit and wait.

    Example:
        circuit_breaker:
          enabled: true
          failure_threshold: 5
          recovery_timeout_seconds: 300
          cross_workspace_coordination: true
          honor_other_jobs_rate_limits: true
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        default=True,
        description="Reserved: no score runtime reader yet (V327 warns when set). "
        "Intended to enable the circuit breaker pattern",
    )
    failure_threshold: int = Field(
        default=5,
        ge=1,
        le=100,
        description="Reserved: no score runtime reader yet (V327 warns when set). "
        "Intended number of consecutive failures before opening the circuit",
    )
    recovery_timeout_seconds: float = Field(
        default=300.0,
        gt=0,
        le=3600,
        description="Reserved: no runtime reader yet (V327 warns when set). "
        "Seconds to wait in OPEN state before testing recovery (max 1 hour)",
    )
    # Evolution #8: Cross-Workspace Circuit Breaker options.
    #
    # #206 (verified 2026-06-10): cross-job rate-limit backoff is STRUCTURAL
    # in the daemon — all jobs share one baton, whose per-instrument rate
    # state is baton-wide, so a limit hit by any job already blocks dispatch
    # to that instrument for every job until expiry. These flags therefore
    # describe behaviour that is always on in-process and cannot be opted
    # out of per-job; they are retained for score compatibility and reserved
    # for a future cross-PROCESS (multi-conductor) coordination layer.
    cross_workspace_coordination: bool = Field(
        default=True,
        description=(
            "Reserved. In-process cross-job rate-limit coordination is "
            "structural (all jobs share one baton) and always on; this flag "
            "is kept for score compatibility and reserved for future "
            "cross-process (multi-conductor) coordination."
        ),
    )
    honor_other_jobs_rate_limits: bool = Field(
        default=True,
        description=(
            "Reserved. Rate limits detected by any job already pause "
            "dispatch to the limited instrument and model for ALL jobs in the "
            "conductor (structural, matches this default). Setting False "
            "has no effect in-process; kept for score compatibility."
        ),
    )

    @model_validator(mode="after")
    def _validate_cross_field(self) -> CircuitBreakerConfig:
        if self.honor_other_jobs_rate_limits and not self.cross_workspace_coordination:
            self.honor_other_jobs_rate_limits = False
        return self


class CostLimitConfig(BaseModel):
    """Configuration for cost tracking and limits.

    Prevents runaway costs by tracking token usage and optionally enforcing
    cost limits per sheet or per job. Cost is estimated from token counts
    using configurable rates.

    When cost limits are exceeded:
    - The current sheet is marked as failed with reason "cost_limit"
    - For per-job limits, the job is paused to prevent further execution
    - All cost data is recorded in checkpoint state for analysis

    Example:
        cost_limits:
          enabled: true
          max_cost_per_sheet: 5.00
          max_cost_per_job: 100.00
          cost_per_1k_input_tokens: 0.003
          cost_per_1k_output_tokens: 0.015

    Note: Default rates are for Claude Sonnet. For Opus, use:
        cost_per_1k_input_tokens: 0.015
        cost_per_1k_output_tokens: 0.075
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        default=False,
        description="Enable cost tracking and limit enforcement",
    )
    max_cost_per_sheet: float | None = Field(
        default=None,
        gt=0,
        description="Maximum allowed cost per sheet in USD; the baton fails a "
        "sheet that exceeds this limit. None means no per-sheet limit.",
    )
    max_cost_per_job: float | None = Field(
        default=None,
        gt=0,
        description="Maximum allowed cost for entire job in USD. None = no limit.",
    )
    cost_per_1k_input_tokens: float = Field(
        default=0.003,
        gt=0,
        description="Reserved: no runtime reader yet (V327 warns when set). "
        "Cost per 1000 input tokens in USD (Claude Sonnet default: $0.003)",
    )
    cost_per_1k_output_tokens: float = Field(
        default=0.015,
        gt=0,
        description="Reserved: no runtime reader yet (V327 warns when set). "
        "Cost per 1000 output tokens in USD (Claude Sonnet default: $0.015)",
    )
    warn_at_percent: float = Field(
        default=80.0,
        gt=0,
        le=100,
        description="Reserved: no runtime reader yet (V327 warns when set). "
        "Emit warning when this percentage of limit is reached",
    )

    @model_validator(mode="before")
    @classmethod
    def _auto_enable_when_limits_set(cls, data: object) -> object:
        """Auto-enable cost tracking when any limit is set.

        If a user sets max_cost_per_job or max_cost_per_sheet but forgets
        enabled: true, silently enable it. Respects explicit enabled: false.
        """
        if not isinstance(data, dict):
            return data
        has_limits = (
            data.get("max_cost_per_job") is not None
            or data.get("max_cost_per_sheet") is not None
        )
        explicitly_set_enabled = "enabled" in data
        if has_limits and not explicitly_set_enabled:
            data["enabled"] = True
        return data

    @model_validator(mode="after")
    def _require_limit_when_enabled(self) -> CostLimitConfig:
        """Require at least one cost limit when cost tracking is enabled."""
        if self.enabled and self.max_cost_per_sheet is None and self.max_cost_per_job is None:
            raise ValueError(
                "CostLimitConfig has enabled=True but no limits set. "
                "Set max_cost_per_sheet and/or max_cost_per_job, or disable cost limits."
            )
        return self


class StaleDetectionConfig(BaseModel):
    """Configuration for detecting stale (hung) sheet executions.

    When enabled, monitors execution activity and fails sheets that produce
    no output for longer than ``idle_timeout_seconds``. This catches hung
    processes that the per-sheet timeout alone may not detect quickly enough
    (e.g., a 30-minute timeout sheet that hangs after 2 minutes of output).

    Example:
        stale_detection:
          enabled: true
          idle_timeout_seconds: 300
          check_interval_seconds: 30

    Note: The idle timeout should be generous enough to accommodate legitimate
    pauses (e.g., waiting for API responses). A minimum of 120 seconds is
    recommended for LLM-based workloads.

    Activity is currently measured from **workspace file writes** (the newest
    mtime under the sheet's workspace). This has two known v1 limitations,
    both tracked by GH#352 (per-sheet output streaming):

    * **Job-level granularity.** A sheet's workspace is the job workspace, so
      during parallel fan-out an active sibling sheet's writes reset the idle
      clock for a stuck sibling. Idle detection is therefore most effective for
      sequential execution; under fan-out a stuck sheet still falls back to the
      ``sheet_timeout`` safety net.
    * **File-activity only.** An instrument that does long, legitimate work
      without writing files (e.g., a single API call that flushes all output at
      the end) looks idle. Set ``idle_timeout_seconds`` above such an
      instrument's expected silent duration, or leave detection disabled for
      those sheets.

    A musician that writes OUTSIDE the score workspace (a build in the
    project's git worktree, a clone under ``$MARIANNE_SCRATCH``) is also
    invisible to the workspace walk. Name those directories in
    ``watch_paths`` and their writes count as activity (GH #516).
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        default=False,
        description="Enable stale execution detection. "
        "When true, sheets with no output activity beyond idle_timeout_seconds are failed. "
        "V329 warns this release if settings are set without this switch.",
    )
    idle_timeout_seconds: float = Field(
        default=300.0,
        gt=0,
        description="Maximum seconds of inactivity before marking a sheet as stale. "
        "Default 300s (5 minutes). Recommended minimum 120s for LLM workloads.",
    )
    check_interval_seconds: float = Field(
        default=30.0,
        gt=0,
        description="How often (seconds) to check for idle executions. "
        "Lower values detect stale sheets faster but add minor overhead.",
    )
    max_idle_checks_before_kill: int = Field(
        default=3,
        ge=1,
        description="Consecutive idle-AND-still-alive checks required before an "
        "idle sheet is killed (#344). The detector probes the subprocess; while "
        "it is alive the kill is deferred, because a silently-finalizing or "
        "network-blocked agent looks idle but is NOT stuck. Only a dead/zombie "
        "subprocess is killed immediately. This bounded backstop kills a "
        "genuinely-hung-but-alive process after N idle checks; the subprocess "
        "execution timeout is the ultimate safety net. 1 = kill on first idle "
        "check (legacy behaviour, may false-kill working agents).",
    )

    watch_paths: list[str] = Field(
        default_factory=list,
        description="Directories OUTSIDE the score workspace whose file writes "
        "count as activity for idle detection (GH #516). Idle is measured from "
        "the newest write under the sheet's workspace; a musician that builds in "
        "the project's git worktree or a scratch clone writes nowhere the detector "
        "looks and is killed as idle while working. List those roots here (`~` and "
        "`{{ workspace }}`/`{{ project_root }}` templates allowed; an absent "
        "directory is ignored). Conductor-owned subtrees are skipped as in the "
        "workspace. The subprocess liveness probe and the 3-strike backstop apply "
        "unchanged.",
    )

    @model_validator(mode="after")
    def _validate_interval_vs_timeout(self) -> StaleDetectionConfig:
        if self.check_interval_seconds >= self.idle_timeout_seconds:
            raise ValueError(
                f"check_interval_seconds ({self.check_interval_seconds}) must be less than "
                f"idle_timeout_seconds ({self.idle_timeout_seconds})"
            )
        return self


class PreflightConfig(BaseModel):
    """Configuration for pre-flight prompt analysis before sheet execution.

    Controls token count thresholds for warning and error during preflight
    checks. Different instruments have different context windows — a 150K
    threshold that's correct for a 200K-context model is wrong for a
    1M-context model. Set thresholds appropriate for the instruments in use.

    This config lives at the daemon level because the conductor manages
    all execution and knows which instruments are available. Individual
    scores inherit the daemon's thresholds unless overridden.

    Example (daemon config for large-context instruments):
        preflight:
          token_warning_threshold: 200000
          token_error_threshold: 800000

    Example (disable the error threshold entirely):
        preflight:
          token_error_threshold: 0
    """

    model_config = ConfigDict(extra="forbid")

    token_warning_threshold: int = Field(
        default=50_000,
        ge=0,
        description="Prompt token count above which to warn during preflight. "
        "Default: 50,000. Set higher for large-context instruments. "
        "Set to 0 to disable warnings.",
    )
    token_error_threshold: int = Field(
        default=150_000,
        ge=0,
        description="Prompt token count above which to error during preflight. "
        "Default: 150,000. Set higher for large-context instruments "
        "(e.g., 800000 for 1M-context models). Set to 0 to disable the check.",
    )

    @model_validator(mode="after")
    def _validate_threshold_ordering(self) -> PreflightConfig:
        """Ensure warning threshold is less than error threshold when both are set."""
        if (
            self.token_warning_threshold > 0
            and self.token_error_threshold > 0
            and self.token_warning_threshold >= self.token_error_threshold
        ):
            raise ValueError(
                f"token_warning_threshold ({self.token_warning_threshold}) must be less than "
                f"token_error_threshold ({self.token_error_threshold})"
            )
        return self


class ParallelConfig(BaseModel):
    """Configuration for parallel sheet execution (v17 evolution).

    Enables running multiple sheets concurrently when the dependency DAG
    permits. Requires sheet dependencies to be configured for meaningful
    parallel execution.

    Example YAML:
        parallel:
          enabled: true
          max_concurrent: 3
          fail_fast: true

        sheet:
          dependencies:
            2: [1]
            3: [1]
            4: [2, 3]

    With this config, sheets 2 and 3 can run in parallel after sheet 1
    completes, then sheet 4 runs after both 2 and 3 complete.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        default=False,
        description="Enable parallel sheet execution. "
        "When true, sheets with satisfied dependencies run concurrently. "
        "V329 warns this release if settings are set without this switch.",
    )
    max_concurrent: int = Field(
        default=3,
        ge=1,
        le=20,
        description="Maximum sheets to execute concurrently. "
        "Higher values use more API quota but complete faster.",
    )
    fail_fast: bool = Field(
        default=True,
        description="Stop starting new sheets when one fails. "
        "If False, continues executing remaining parallel sheets.",
    )
    budget_partition: bool = Field(
        default=True,
        description="Reserved: no runtime reader yet (V327 warns when set). "
        "Partition cost budget across parallel branches. "
        "When True, each parallel sheet gets (remaining_budget / max_concurrent). "
        "When False, each sheet has access to full remaining budget. "
        "NOTE: Not yet implemented — this field is accepted but not enforced. "
        "Cost checks currently use global total regardless of this setting.",
    )
    stagger_delay_ms: int = Field(
        default=0,
        ge=0,
        le=5000,
        description="Delay in milliseconds between launching parallel sheets. "
        "Reduces rate limit surge when many sheets hit the same API. "
        "0 means no stagger (all sheets launch simultaneously). "
        "Recommended: 100-200ms for rate-limit-sensitive instruments.",
    )

    @model_validator(mode="after")
    def _reject_unimplemented_overrides(self) -> ParallelConfig:
        if not self.budget_partition:
            raise ValueError(
                "ParallelConfig.budget_partition=False is not yet implemented. "
                "Cost checks currently use global total regardless of this setting. "
                "Remove 'budget_partition: false' from your config or keep the default (true)."
            )
        return self


class CodeExecutionConfig(BaseModel):
    """Opt-in execution of agent-generated code blocks (#209, Stage 3).

    When ``enabled``, the technique router classifies each sheet's output
    and the baton runs any code blocks through ``CodeModeExecutor`` in a
    bwrap sandbox. **Default off**: agent-generated code never executes
    unless a score explicitly opts in.

    Security: when bwrap is unavailable the executor falls back to
    UNSANDBOXED execution (composer decision 2026-06-12: warn, don't
    require). ``mzt validate`` warns loudly in that case; set
    ``require_sandbox: true`` to make a missing sandbox a hard error.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        default=False,
        description="Execute agent-generated code blocks in a sandbox. "
        "Default off — opt in per score. Runs shell/python/node, so "
        "review the security posture before enabling. V329 warns this "
        "release if settings are set without this switch.",
    )
    require_sandbox: bool = Field(
        default=False,
        description="Refuse to run code mode when bwrap is unavailable "
        "(fail-closed). Default False: run unsandboxed with a loud "
        "validation warning.",
    )
    timeout_seconds: float = Field(
        default=30.0,
        gt=0.0,
        description="Maximum wall-clock time for a single code block.",
    )


class ValidationRule(BaseModel):
    """A single validation rule for checking sheet outputs.

    Supports staged execution via the `stage` field. Validations are run
    in stage order (1, 2, 3...). If any validation in a stage fails,
    higher stages are skipped (fail-fast behavior).

    Typical stage layout:
    - Stage 1: Syntax & compilation (cargo check, cargo fmt --check)
    - Stage 2: Testing (cargo test, pytest)
    - Stage 3: Code quality (clippy -D warnings, ruff check)
    - Stage 4: Security (cargo audit, npm audit)
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal[
        "file_exists",
        "file_modified",
        "content_contains",
        "content_regex",
        "command_succeeds",
        "path_in_scope",
        "field_match",
        "file_sha256",
        "csv_unique_key",
    ] = Field(
        description="Kind of check to run on sheet output: file_exists, "
        "file_modified, content_contains, content_regex, command_succeeds, "
        "path_in_scope, field_match, file_sha256, or csv_unique_key."
    )
    path: str | None = Field(
        default=None, description="File path (supports {sheet_num}, {workspace})"
    )
    pattern: str | None = Field(default=None, description="Pattern for content matching")
    description: str | None = Field(default=None, description="Human-readable description")
    command: str | None = Field(
        default=None,
        description="Shell command to run (for command_succeeds type)",
    )
    working_directory: str | None = Field(
        default=None,
        description="Working directory for command (defaults to workspace)",
    )
    path_scope: str | None = Field(
        default=None,
        description=(
            "Allowed root for path_in_scope validations. Supports "
            "{workspace} and other validation context placeholders; "
            "defaults to {workspace}."
        ),
    )
    field_path: str | None = Field(
        default=None,
        description=(
            "Dot/bracket path for field_match validations, for example "
            "'summary.drawdown' or 'positions[0].symbol'."
        ),
    )
    expected_value: Any | None = Field(
        default=None,
        description=(
            "Literal expected value for field_match validations. If omitted, "
            "source_path/source_field_path must identify the comparison value."
        ),
    )
    source_path: str | None = Field(
        default=None,
        description="Reference file path for field_match source comparisons.",
    )
    source_field_path: str | None = Field(
        default=None,
        description=(
            "Reference field path for field_match source comparisons. "
            "Defaults to field_path when source_path is set."
        ),
    )
    sha256: str | None = Field(
        default=None,
        description="Expected lowercase or uppercase SHA-256 hex digest for file_sha256.",
    )
    key_field: str | None = Field(
        default=None,
        description="CSV column that must be unique for csv_unique_key validations.",
    )
    stage: int = Field(
        default=1,
        ge=1,
        le=10,
        description="Validation stage (1-10). Lower stages run first; fail-fast on failure.",
    )
    condition: str | None = Field(
        default=None,
        description="Condition expression for when this validation applies. "
        "Supports: 'sheet_num >= N', 'sheet_num == N', 'sheet_num <= N'. "
        "If None, validation always applies.",
    )
    retry_count: int = Field(
        default=3,
        ge=0,
        le=10,
        description="Number of retry attempts for file-based validations. "
        "Helps with filesystem race conditions when sheet creates files that "
        "are immediately validated. Set to 0 to disable retries.",
    )
    timeout_seconds: float | None = Field(
        default=None,
        gt=0,
        description="Timeout for command_succeeds validations (seconds). "
        "Overrides the global VALIDATION_COMMAND_TIMEOUT_SECONDS default (3600s / 1 hour). "
        "Use for validations that need a shorter or longer ceiling.",
    )
    retry_delay_ms: int = Field(
        default=200,
        ge=0,
        le=5000,
        description="Delay between retry attempts in milliseconds. "
        "Default 200ms provides filesystem sync time without excessive waiting.",
    )
    sheet: int | None = Field(
        default=None,
        ge=1,
        description="Target sheet number for this validation. When set, the "
        "validation only runs for the specified sheet. Shorthand for "
        "condition: 'sheet_num == N'. If both sheet and condition are set, "
        "condition takes precedence (sheet is only applied when condition is absent).",
    )

    @model_validator(mode="after")
    def _sheet_to_condition(self) -> ValidationRule:
        """Convert sheet: N shorthand to condition expression."""
        if self.sheet is not None and self.condition is None:
            self.condition = f"sheet_num == {self.sheet}"
        return self

    @property
    def has_expected_value_literal(self) -> bool:
        """Return true when expected_value was supplied, including explicit null."""
        return "expected_value" in self.model_fields_set

    @model_validator(mode="after")
    def _check_type_specific_fields(self) -> ValidationRule:
        """Validate that type-specific required fields are present."""
        if self.type in (
            "file_exists",
            "file_modified",
            "content_contains",
            "content_regex",
            "path_in_scope",
            "field_match",
            "file_sha256",
            "csv_unique_key",
        ):
            if self.path is None:
                raise ValueError(
                    f"Validation type '{self.type}' requires 'path' field"
                )
        if self.type in ("content_contains", "content_regex"):
            if self.pattern is None:
                raise ValueError(
                    f"Validation type '{self.type}' requires 'pattern' field"
                )
        if self.type == "command_succeeds":
            if self.command is None:
                raise ValueError(
                    "Validation type 'command_succeeds' requires 'command' field"
                )
        if self.type == "field_match":
            if self.field_path is None:
                raise ValueError(
                    "Validation type 'field_match' requires 'field_path' field"
                )
            has_literal = self.has_expected_value_literal
            has_source = self.source_path is not None
            if not has_literal and not has_source:
                raise ValueError(
                    "Validation type 'field_match' requires either "
                    "'expected_value' or 'source_path'"
                )
        if self.type == "file_sha256":
            if self.sha256 is None:
                raise ValueError(
                    "Validation type 'file_sha256' requires 'sha256' field"
                )
            if not re.fullmatch(r"[0-9a-fA-F]{64}", self.sha256):
                raise ValueError(
                    "Validation type 'file_sha256' requires a 64-character "
                    "SHA-256 hex digest"
                )
        if self.type == "csv_unique_key":
            if self.key_field is None:
                raise ValueError(
                    "Validation type 'csv_unique_key' requires 'key_field' field"
                )
        if self.type == "content_regex" and self.pattern is not None:
            try:
                re.compile(self.pattern)
            except re.error as exc:
                raise ValueError(
                    f"Invalid regex pattern for content_regex validation: {exc}"
                ) from exc
        return self


class SkipWhenCommand(BaseModel):
    """A conditional skip rule for sheet execution (command or unchanged predicate).

    When a command exits 0, the sheet is SKIPPED.
    When the command exits non-zero, the sheet RUNS.
    When unchanged is True, the sheet is SKIPPED if its inputs and declared
    products are unchanged since it last passed.
    On timeout, error, or any evaluation doubt, the sheet RUNS (fail-open for safety).

    A rule specifies exactly one of ``command`` or ``unchanged``.
    The ``command`` field supports ``{workspace}`` template expansion,
    following the same pattern as validation commands.
    """

    model_config = ConfigDict(extra="forbid")

    command: str | None = Field(
        default=None,
        description="Shell command to evaluate. Exit 0 = skip the sheet. "
        "Supports {workspace} template expansion.",
    )
    description: str | None = Field(
        default=None,
        description="Human-readable reason for the skip condition",
    )
    timeout_seconds: float = Field(
        default=10.0,
        gt=0,
        le=60,
        description="Maximum seconds to wait for command (fail-open on timeout)",
    )
    unchanged: bool = Field(
        default=False,
        description=(
            "Skip the sheet when it is unchanged since it last passed (GH #570): "
            "the prompt and dispatch Marianne would give it are the ones its "
            "last pass received, its declared products are still there byte for "
            "byte, and nothing it depends on ran this time. Evaluated on fresh "
            "runs only; any doubt runs the sheet. A rule carries exactly one of "
            "command or unchanged."
        ),
    )

    @model_validator(mode="after")
    def validate_predicates(self) -> SkipWhenCommand:
        has_command = self.command is not None
        has_unchanged = bool(self.unchanged)

        if has_command and has_unchanged:
            raise ValueError(
                "Cannot specify both 'command' and 'unchanged' predicates in skip_when rule"
            )
        if not has_command and not has_unchanged:
            raise ValueError(
                "Must specify either 'command' or 'unchanged' predicate in skip_when rule"
            )
        if (
            has_unchanged
            and "timeout_seconds" in self.model_fields_set
            and self.timeout_seconds != 10.0
        ):
            raise ValueError(
                "timeout_seconds belongs to a command rule, cannot be used with unchanged"
            )
        return self
