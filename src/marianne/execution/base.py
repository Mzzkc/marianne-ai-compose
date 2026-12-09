"""Shared execution contracts for profile-driven instruments."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Union

from typing_extensions import TypeIs

if TYPE_CHECKING:
    import httpx

from marianne.core.config.instruments import InstrumentRouteBinding
from marianne.core.errors import ErrorCategory, ErrorClassifier
from marianne.core.errors import ExitReason as ExitReason  # explicit re-export (GH #247)
from marianne.utils.time import utc_now


class _ResponseFormatUnset:
    """Sentinel type: no response_format was resolved for this request.

    Distinct from ``None`` (an explicit opt-out of a profile default) so the
    tri-state (absent / null / mapping) survives threading from dispatch to
    the payload build without reading mutable backend state (W-F1/W-F2).
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return "RESPONSE_FORMAT_UNSET"


RESPONSE_FORMAT_UNSET: _ResponseFormatUnset = _ResponseFormatUnset()

# Tri-state resolution carried on SheetRequestState / AttemptContext.
ResponseFormatResolution = Union[dict[str, Any], None, "_ResponseFormatUnset"]


class _FirstOutputTimeoutUnset:
    """No request override; use the CLI profile's first-output bound."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "FIRST_OUTPUT_TIMEOUT_UNSET"


FIRST_OUTPUT_TIMEOUT_UNSET: _FirstOutputTimeoutUnset = _FirstOutputTimeoutUnset()
FirstOutputTimeoutResolution = Union[float, None, "_FirstOutputTimeoutUnset"]


def is_first_output_timeout_unset(value: Any) -> TypeIs[_FirstOutputTimeoutUnset]:
    """True when ``value`` is the unset sentinel (inherit the profile bound)."""
    return isinstance(value, _FirstOutputTimeoutUnset)


@dataclass(frozen=True)
class SheetRequestState:
    """Per-sheet outbound-request state, resolved once at dispatch.

    The pooled HTTP backend is a daemon-global singleton shared by
    concurrent sheets across jobs; per-sheet values riding as mutable
    backend attributes can transfer between in-flight sheets (W-F1/W-F2)
    or smear sequentially across release (W-F3). Dispatch resolves this
    immutable state and ``execute()`` consumes it request-locally —
    nothing in the request build is read from (or written to) shared
    backend state.

    ``response_format`` is tri-state: ``RESPONSE_FORMAT_UNSET`` (the sheet
    did not configure one — the backend applies its profile default),
    ``None`` (explicit opt-out of a profile default), or a validated
    mapping (forwarded). Only the OpenAI-compatible HTTP contract consumes
    it; other backends ignore it (the adapter logs the capability warning
    at dispatch).
    """

    response_format: ResponseFormatResolution = RESPONSE_FORMAT_UNSET
    model: str | None = None
    max_tokens: int | None = None
    temperature: float | None = None
    http_timeout_seconds: float | None = None
    http_timeout_resolved: bool = False
    preamble: str | None = None
    prompt_extensions: tuple[str, ...] = ()
    expected_route: InstrumentRouteBinding | None = None
    route_model_override: str | None = None
    route_provider_override: str | None = None
    job_id: str | None = None
    sheet_num: int | None = None
    first_output_timeout_seconds: FirstOutputTimeoutResolution = FIRST_OUTPUT_TIMEOUT_UNSET
    """CLI first-output bound: unset uses the profile, None disables it,
    and a positive number overrides it, capped by the sheet timeout."""
    effort: str | None = None
    """Reasoning-effort level (instrument_config.effort, GH #535), already
    checked against the profile at dispatch. None keeps the profile's default
    effort flags. CLI and interactive backends replace their effort flag value
    with it; it never rides a pooled backend as mutable state."""
    tools: tuple[str, ...] | None = None
    """Harness tool names (instrument_config.tools, GH #534), already checked
    against the profile at dispatch. None keeps the harness's default toolset;
    () means no tools. CLI and interactive backends deliver it through the
    profile's tools: flag; it never rides a pooled backend as mutable state."""


@dataclass
class ExecutionResult:
    """Result of executing a prompt through a backend.

    Captures all relevant output and metadata for validation and debugging.

    Note: Fields are ordered with required fields first, then optional fields
    with defaults, as required by Python dataclasses.
    """

    # Required fields (no defaults) - must come first
    success: bool
    """Whether the execution completed without error (exit code 0)."""

    stdout: str
    """Standard output from the command."""

    stderr: str
    """Standard error from the command."""

    duration_seconds: float
    """Execution duration in seconds."""

    # Optional fields with defaults
    exit_code: int | None = None
    """Process exit code or HTTP status code. None if killed by signal."""

    exit_signal: int | None = None
    """Signal number if process was killed by a signal (e.g., 9=SIGKILL, 15=SIGTERM).

    On Unix, when a process is killed by a signal, returncode = -signal_number.
    This field extracts that signal for clearer diagnostics.
    """

    exit_reason: ExitReason = "completed"
    """Why the execution ended:
    - completed: Normal exit (exit_code set)
    - timeout: Process was killed due to timeout
    - killed: Process was killed by external signal
    - error: Internal error prevented execution
    """

    started_at: datetime = field(default_factory=utc_now)
    """When execution started."""

    # Error classification hints
    rate_limited: bool = False
    """Whether rate limiting was detected."""

    rate_limit_wait_seconds: float | None = None
    """Parsed wait duration from rate limit error, in seconds.

    When set, this is the actual duration extracted from the API's
    error message (e.g. 'retry after 300 seconds'). When None,
    callers should use their default wait time.
    """

    error_type: str | None = None
    """Classified error type if failed."""

    error_message: str | None = None
    """Human-readable error message."""

    # Metadata
    model: str | None = None
    """Model used for execution."""

    tokens_used: int | None = None
    """Total tokens consumed (API backend only).

    .. deprecated::
        Use ``input_tokens + output_tokens`` instead. This field will be
        removed in a future version.
        Equivalent: ``tokens_used == (input_tokens or 0) + (output_tokens or 0)``.
    """

    input_tokens: int | None = None
    """Input tokens consumed (prompt tokens). None if not available from backend."""

    output_tokens: int | None = None
    """Output tokens consumed (completion tokens). None if not available from backend."""

    cache_read_tokens: int | None = None
    """Input tokens the provider served from its prompt cache this attempt.

    Counted separately from ``input_tokens`` because they are billed at the
    cache rate and because they are what a token-efficiency measure moves.
    None when the backend or profile does not report them.
    """

    cache_write_tokens: int | None = None
    """Input tokens written into the provider's prompt cache this attempt."""

    usage_unmeasured: bool = False
    """True when this backend could not measure token usage (GH #533).

    The attempt's token fields are then absent, not zero; the musician flags
    the attempt ``cost_uncertain`` so status never shows it as free.
    """

    structured_output: dict[str, Any] | None = None
    """The validated JSON object of a ``response_format`` sheet (GH #489).

    Set only when the backend ran in schema/JSON mode and the object passed
    its conformance check. ``None`` for every other execution.
    """

    model_echo_status: Literal["observed", "absent", "malformed", "empty"] | None = None
    """HTTP model-field provenance; None means no transport evidence is available."""
    model_observed: str | None = None
    """Nonempty server response model, verbatim; never a request fallback."""
    model_requested: str | None = None
    """Exact model sent in the corresponding HTTP request."""

    def __post_init__(self) -> None:
        """Validate invariant: success=True requires exit_code 0 or None."""
        if self.success and self.exit_code is not None and self.exit_code != 0:
            raise ValueError(
                f"Inconsistent ExecutionResult: success=True but exit_code={self.exit_code}. "
                "success=True should only be set when exit_code is 0 or None."
            )

    @property
    def output(self) -> str:
        """Combined stdout and stderr."""
        return f"{self.stdout}\n{self.stderr}".strip()


class Backend(ABC):
    """Abstract execution contract for profile-driven instruments.

    Backends handle the actual execution of prompts through Claude,
    whether via CLI subprocess or direct API calls.
    """

    @abstractmethod
    async def execute(
        self,
        prompt: str,
        *,
        timeout_seconds: float | None = None,
        request: SheetRequestState | None = None,
    ) -> ExecutionResult:
        """Execute a prompt and return the result.

        Args:
            prompt: The prompt to send to Claude
            timeout_seconds: Per-call timeout override. If provided, overrides
                the backend's default timeout for this single execution.
            request: Per-sheet outbound-request state resolved once at
                dispatch (W-F1/W-F2/W-F3). Pooled backends are shared by
                concurrent sheets across jobs, so per-sheet values must
                travel here, never as mutable backend attributes read at
                payload build. ``None`` preserves the legacy direct-call
                behavior of the mutable setters. Backends that cannot honor
                a field ignore it — the adapter logs capability warnings at
                dispatch.

        Returns:
            ExecutionResult with output and metadata
        """
        ...

    @abstractmethod
    async def health_check(self) -> bool:
        """Check if the backend is available and working.

        Used to verify connectivity before starting a job,
        and to check if rate limits have lifted.

        Returns:
            True if backend is ready, False otherwise
        """
        ...

    async def availability_check(self) -> bool:
        """Lightweight check: is the backend reachable without consuming API quota?

        Unlike health_check(), this must NOT send prompts or consume tokens.
        Used after quota exhaustion waits where sending a prompt would fail.

        Default returns True (assume available). Backends override for
        real checks.
        """
        return True

    @property
    @abstractmethod
    def name(self) -> str:
        """Human-readable backend name."""
        ...

    @property
    def working_directory(self) -> Path | None:
        """Working directory for backend execution.

        Subprocess-based instruments use this as the cwd
        for child processes. API-based backends store it but don't use it directly.

        Returns None if no working directory is set, meaning the process CWD is used.

        Thread/Concurrency Safety:
            This property is NOT safe to mutate while executions are in-flight.
            The worktree isolation layer sets it *before* any sheet execution
            starts, and restores it in the finally block *after* all sheets
            complete. During parallel execution, all concurrent sheets share
            the same working directory (the worktree path), so the value is
            read-only while sheets are running. Never change this property
            from a concurrent task mid-execution.
        """
        return self._working_directory

    @working_directory.setter
    def working_directory(self, value: Path | None) -> None:
        """Set working directory for backend execution.

        Called by worktree isolation to override the working directory at runtime.
        Must only be called when no executions are in-flight (see property docstring).
        """
        self._working_directory = value

    async def close(self) -> None:  # noqa: B027
        """Close the backend and release resources.

        Override in subclasses that hold persistent connections or resources.
        Default implementation is a no-op for backends without cleanup needs.

        This method should be idempotent - calling it multiple times should be safe.
        """

    async def __aenter__(self) -> Backend:
        """Async context manager entry."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        """Async context manager exit — ensures close() is called."""
        await self.close()

    def _detect_rate_limit(
        self, stdout: str = "", stderr: str = "", exit_code: int | None = None,
    ) -> bool:
        """Check output for rate limit indicators.

        Uses the shared ErrorClassifier to ensure consistent detection
        across all backends.

        When exit_code == 0, only stderr is checked. Tools like Claude Code
        handle rate limits internally (retry within session) and exit 0, but
        leave rate limit text in stdout from their internal status messages.
        Scanning stdout on success causes false positives that block dispatch
        for all jobs sharing the instrument profile (F-497).

        Args:
            stdout: Standard output text.
            stderr: Standard error text.
            exit_code: Process exit code. None (signal kill) bypasses check.

        Returns:
            True if rate limiting was detected.
        """
        # Signal kill (exit_code=None) → not a rate limit
        if exit_code is None:
            return False

        # On success, only check stderr — stdout contains the result and
        # may include incidental rate limit text from internal retries.
        effective_stdout = "" if exit_code == 0 else stdout

        # No output to check → not a rate limit
        if not effective_stdout and not stderr:
            return False

        if not hasattr(self, "_error_classifier"):
            self._error_classifier = ErrorClassifier()

        # Pass output_format to avoid false E009 for text-mode exit code 1
        output_format = getattr(self, "output_format", None)
        classified = self._error_classifier.classify(
            # This result-only consumer has no profile; it discards suggested waits.
            reset_timezone=None,
            stdout=effective_stdout,
            stderr=stderr,
            exit_code=exit_code,
            output_format=output_format,
        )
        return classified.category == ErrorCategory.RATE_LIMIT

    @property
    def override_lock(self) -> asyncio.Lock:
        """Lock for serializing apply_overrides → execute → clear_overrides cycles.

        Parallel sheet execution must acquire this lock around the entire
        override lifecycle to prevent concurrent sheets from stomping on each
        other's saved originals.
        """
        if not hasattr(self, "_override_lock"):
            self._override_lock = asyncio.Lock()
        return self._override_lock

    def apply_overrides(self, overrides: dict[str, object]) -> None:  # noqa: B027
        """Apply per-sheet parameter overrides for the next execution.

        Called per-sheet by the musician when ``sheet_overrides`` is configured.
        Subclasses store the overrides and apply them in ``execute()``.
        ``clear_overrides()`` is called after execution to restore defaults.

        Callers MUST hold ``override_lock`` for the entire
        apply → execute → clear window when parallel execution is possible.

        Default implementation is a no-op for backends without override support.

        Args:
            overrides: Dict of parameter name → value. Only non-None values
                from ``SheetBackendOverride`` are included.
        """

    def clear_overrides(self) -> None:  # noqa: B027
        """Clear per-sheet parameter overrides, restoring defaults.

        Called after each sheet execution to ensure the next sheet uses
        global config. Default implementation is a no-op.
        """

    def set_preamble(self, _preamble: str | None) -> None:  # noqa: B027
        """Set the dynamic preamble for the next execution.

        Direct-use contract: the dispatch path carries the per-attempt
        preamble request-locally on ``SheetRequestState`` (W-F3 — a pooled
        backend shared across sheets must never hold another sheet's prompt
        bytes in a mutable slot). This setter remains for exclusively-owned
        backends and direct callers; ``clear_overrides()`` must reset it.

        Override in subclasses that support prompt injection.
        Default implementation is a no-op for backends without this capability.

        Args:
            _preamble: Preamble text to prepend, or None to clear.
        """

    def set_prompt_extensions(self, _extensions: list[str]) -> None:  # noqa: B027
        """Set prompt extensions for the next execution.

        Extensions are additional directive blocks injected after the
        preamble. Direct-use contract — the dispatch path carries them on
        ``SheetRequestState`` (see ``set_preamble``). ``clear_overrides()``
        must reset them.

        Override in subclasses that support prompt injection.
        Default implementation is a no-op for backends without this capability.

        Args:
            _extensions: List of extension text blocks.
        """


class HttpxClientMixin:
    """Shared lazy httpx.AsyncClient lifecycle for HTTP-based backends.

    Provides `_get_client()` for lazy initialization with connection pooling
    and `_close_httpx_client()` for cleanup. HTTP instrument adapters share
    this same pattern.
    """

    _client: httpx.AsyncClient | None
    _httpx_base_url: str
    _httpx_timeout: httpx.Timeout
    _httpx_headers: dict[str, str]

    def _init_httpx_mixin(
        self,
        base_url: str,
        timeout: float,
        *,
        connect_timeout: float = 10.0,
        headers: dict[str, str] | None = None,
    ) -> None:
        """Initialize mixin state. Call from subclass __init__."""
        import httpx as _httpx

        self._client = None
        self._client_lock: asyncio.Lock | None = None
        self._httpx_base_url = base_url
        self._httpx_timeout = _httpx.Timeout(timeout, connect=connect_timeout)
        self._httpx_headers = headers or {}

    async def _get_client(self) -> httpx.AsyncClient:
        """Get or create HTTP client with connection pooling.

        Uses an asyncio.Lock to prevent duplicate client creation when
        multiple coroutines call this concurrently.
        """
        import httpx as _httpx

        if self._client_lock is None:
            self._client_lock = asyncio.Lock()

        async with self._client_lock:
            if self._client is None or self._client.is_closed:
                self._client = _httpx.AsyncClient(
                    base_url=self._httpx_base_url,
                    timeout=self._httpx_timeout,
                    headers=self._httpx_headers if self._httpx_headers else None,
                )
            return self._client

    async def _close_httpx_client(self) -> None:
        """Close the HTTP client if open."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None
