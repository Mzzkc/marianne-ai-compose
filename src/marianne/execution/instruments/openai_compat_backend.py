"""Generic OpenAI-compatible HTTP execution for profile-driven instruments.

The backend speaks the standard OpenAI chat/completions protocol and works
against any compatible HTTP service, including hosted and local servers.

Usage is internal only — it is constructed by
``marianne.daemon.baton.backend_pool._build_openai_family_backend``
when dispatching an ``HttpProfile`` whose ``schema_family`` is ``openai``.

Key design decisions:
- Extends Backend ABC with HttpxClientMixin for lazy httpx client lifecycle.
- Model is specified per-request, allowing per-sheet instrument overrides.
- Rate limit detection from HTTP 429 status and Retry-After header.
- Token usage extracted from the standard OpenAI usage response field.
- Free-tier model support (no cost for many models).

Security: API keys are NEVER logged. The key is read from environment
and passed only in the Authorization header. The logging infrastructure
uses SENSITIVE_PATTERNS to automatically redact fields containing
'api_key', 'token', 'secret', etc.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any, Final, Literal

import httpx

from marianne.core.config.instruments import InstrumentProfile, validate_openai_response_format
from marianne.core.errors import ErrorClassifier
from marianne.core.logging import get_logger
from marianne.execution.base import (
    RESPONSE_FORMAT_UNSET,
    Backend,
    ExecutionResult,
    HttpxClientMixin,
    SheetRequestState,
)
from marianne.instruments.loader import capture_resolved_instrument_route, route_identity
from marianne.utils.time import utc_now

_logger = get_logger("execution.openai_compat")

ROUTE_DISPATCH_MAX_LEAD_SECONDS: Final[float] = 60.0

class OpenAICompatibleBackend(HttpxClientMixin, Backend):
    """Run prompts through a profile-selected OpenAI-compatible API.

    Connection details come from an instrument profile. The executor carries
    no provider-specific endpoint, model, authentication, or headers.

    Example usage::

        backend = OpenAICompatibleBackend(
            model="minimax/minimax-m1-80k",
            base_url="https://openrouter.ai/api/v1",
            api_key_env="OPENROUTER_API_KEY",
        )
        result = await backend.execute("Explain quicksort")
    """

    def __init__(
        self,
        model: str,
        base_url: str,
        *,
        api_key_env: str | None = None,
        max_tokens: int = 16384,
        temperature: float = 0.7,
        timeout_seconds: float = 300.0,
        endpoint: str = "/chat/completions",
        response_format: dict[str, Any] | None = None,
        loaded_profile: InstrumentProfile | None = None,
    ) -> None:
        """Initialize a profile-selected OpenAI-compatible transport.

        Args:
            model: Model ID understood by the selected endpoint.
            base_url: API base URL (without endpoint path).
            api_key_env: Optional environment variable containing an API key.
            max_tokens: Maximum tokens for response.
            temperature: Sampling temperature (0.0-2.0).
            timeout_seconds: Maximum time for API request.
            endpoint: Profile-selected OpenAI chat-completions endpoint.
            response_format: Opt-in structured-output object from the
                instrument profile (None = omit the key; the legacy
                payload). Validated here; per-sheet overrides come through
                set_response_format().
        """
        if not model:
            raise ValueError("model must be a non-empty string")
        if max_tokens < 1:
            raise ValueError(f"max_tokens must be >= 1, got {max_tokens}")
        if timeout_seconds <= 0:
            raise ValueError(f"timeout_seconds must be > 0, got {timeout_seconds}")

        self.model = model
        self.api_key_env = api_key_env
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.timeout_seconds = timeout_seconds
        self.endpoint = endpoint
        self._loaded_profile = loaded_profile.model_copy(deep=True) if loaded_profile else None
        self._default_response_format: dict[str, Any] | None = (
            validate_openai_response_format(response_format)
            if response_format is not None
            else None
        )
        self._response_format: dict[str, Any] | None = self._default_response_format
        self._working_directory: Path | None = None

        # Read API key from environment (may be None — checked at execute time)
        self._api_key: str | None = os.environ.get(api_key_env) if api_key_env else None

        # Error classifier for rate limit wait extraction
        self._error_classifier = ErrorClassifier()

        # Per-sheet overrides — saved originals for clear_overrides()
        self._saved_model: str | None = None
        self._saved_temperature: float | None = None
        self._saved_max_tokens: int | None = None
        self._has_overrides: bool = False

        # Real-time output logging (set per-sheet by the musician)
        self._stdout_log_path: Path | None = None
        self._stderr_log_path: Path | None = None

        # Preamble and extensions for prompt injection
        self._preamble: str | None = None
        self._prompt_extensions: list[str] = []

        # The generic transport adds only protocol-required headers. Profiles
        # choose authentication; provider-specific metadata belongs outside it.
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        # HTTP client lifecycle via shared mixin
        self._init_httpx_mixin(
            base_url.rstrip("/"),
            timeout_seconds,
            connect_timeout=10.0,
            headers=headers,
        )

    @property
    def name(self) -> str:
        """Human-readable backend name including model."""
        return f"openai-compatible:{self.model}"

    def effort_refusal(
        self, level: str, *, schema_mode: bool, model: str | None = None,
    ) -> str | None:
        """Why this instrument cannot run a sheet at ``level`` (None = it can).

        Judged against the loaded profile's ``effort:`` block (delivery
        ``body_field``) for ``model``, or this backend's model when None.
        A backend built without a profile carries no mapping.
        """
        if self._loaded_profile is None:
            return (
                "declares no reasoning-effort mapping (the profile's effort: "
                f"block), so instrument_config.effort {level!r} cannot be "
                "applied; accepted levels: none"
            )
        return self._loaded_profile.effort_refusal(
            level, model=model or self.model, schema_mode=schema_mode,
        )

    def set_api_key(self, api_key: str | None) -> None:
        """Set a key supplied by the runtime keyring, if one is available."""
        self._api_key = api_key
        if api_key:
            self._httpx_headers["Authorization"] = f"Bearer {api_key}"
        else:
            self._httpx_headers.pop("Authorization", None)

    def apply_overrides(self, overrides: dict[str, object]) -> None:
        """Apply per-sheet overrides for the next execution."""
        if not overrides:
            return
        self._saved_model = self.model
        self._saved_temperature = self.temperature
        self._saved_max_tokens = self.max_tokens
        self._has_overrides = True
        if "model" in overrides:
            self.model = str(overrides["model"])
        if "temperature" in overrides:
            self.temperature = float(overrides["temperature"])  # type: ignore[arg-type]
        if "max_tokens" in overrides:
            self.max_tokens = int(overrides["max_tokens"])  # type: ignore[call-overload]

    def clear_overrides(self) -> None:
        """Restore original backend parameters after per-sheet execution."""
        # Per-sheet response_format never survives release into the shared
        # HTTP singleton (same carryover class as F-150's model override):
        # always restore the profile default, even when no other override
        # was applied.
        self._response_format = self._default_response_format
        # W-F3: preamble/prompt_extensions are per-sheet prompt bytes — a
        # prior sheet's healing-preamble evidence must never survive
        # release into the next sheet's outbound prompt on this shared
        # singleton (sequential smear, reachable with zero concurrency).
        self._preamble = None
        self._prompt_extensions = []
        if not self._has_overrides:
            return
        self.model = self._saved_model  # type: ignore[assignment]
        self.temperature = self._saved_temperature  # type: ignore[assignment]
        self.max_tokens = self._saved_max_tokens  # type: ignore[assignment]
        self._saved_model = None
        self._saved_temperature = None
        self._saved_max_tokens = None
        self._has_overrides = False

    def set_preamble(self, preamble: str | None) -> None:
        """Set the dynamic preamble for the next execution.

        Direct-use contract only: the pooled dispatch path carries the
        per-attempt preamble request-locally (``SheetRequestState``) — see
        ``Backend.set_preamble``. On this shared HTTP singleton a mutable
        preamble is the W-F3 sequential-smear seam; ``clear_overrides()``
        resets it.
        """
        self._preamble = preamble

    def set_response_format(
        self, response_format: dict[str, Any] | None
    ) -> None:
        """Set an opt-in structured-output response_format for this sheet.

        Direct-use contract only (exclusively-owned backends, tests, and
        the adapter's capability probe): the pooled dispatch path resolves
        the sheet's value once and carries it request-locally on
        ``SheetRequestState`` — never through this mutable slot, which is
        the W-F1/W-F2 transfer seam on the shared HTTP singleton. The
        value is validated by the shared wire-contract validator — invalid
        shapes raise ValueError. ``clear_overrides()`` restores the
        profile default at release.
        """
        self._response_format = (
            validate_openai_response_format(response_format)
            if response_format is not None
            else None
        )

    def set_prompt_extensions(self, extensions: list[str]) -> None:
        """Set prompt extensions for the next execution."""
        self._prompt_extensions = [e for e in extensions if e.strip()]

    def set_output_log_path(self, path: Path | None) -> None:
        """Set base path for real-time output logging.

        Args:
            path: Base path for log files (without extension), or None to disable.
        """
        if path is None:
            self._stdout_log_path = None
            self._stderr_log_path = None
        else:
            self._stdout_log_path = path.with_suffix(".stdout.log")
            self._stderr_log_path = path.with_suffix(".stderr.log")

    def _write_log_file(self, log_path: Path | None, content: str) -> None:
        """Write content to a log file if path is set.

        Failures are logged as warnings rather than silently swallowed.

        Args:
            log_path: Path to write to, or None to skip.
            content: Text content to write.
        """
        if log_path is None:
            return
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(content, encoding="utf-8")
        except OSError as e:
            _logger.warning("log_write_failed", path=str(log_path), error=str(e))

    def _build_prompt(self, prompt: str) -> str:
        """Assemble the full prompt with preamble and extensions.

        Legacy direct-call assembly over the mutable per-sheet slots; the
        dispatch path resolves the same values request-locally and calls
        ``_assemble_prompt`` directly (W-F1/W-F2/W-F3).

        Args:
            prompt: The base prompt text.

        Returns:
            Assembled prompt string.
        """
        return self._assemble_prompt(
            prompt, self._preamble, tuple(self._prompt_extensions)
        )

    def _cap_max_tokens(self, requested: int, model: str) -> int:
        """Bound ``max_tokens`` by what the profile says the model can emit.

        The transport default (16,384) is a guess about hosted frontier
        models. A local server with an 8k context refuses a request whose
        ``max_tokens`` exceeds it with HTTP 400 before generating anything
        (PolyStrata, llama-server, and Ollama with ``num_ctx`` all do), so a
        first score on a small local model failed every sheet. When the bound
        model's ``ModelCapacity`` declares ``max_output_tokens`` or a
        ``context_window`` smaller than the request, the smaller figure is
        sent instead; a profile that declares nothing keeps the request as is.
        """
        if self._loaded_profile is None:
            return requested
        capacity = next((m for m in self._loaded_profile.models if m.name == model), None)
        if capacity is None:
            return requested
        ceiling: int = min(
            capacity.max_output_tokens or capacity.context_window, capacity.context_window
        )
        if requested <= ceiling:
            return requested
        _logger.debug(
            "openai_compatible_max_tokens_capped",
            model=model,
            requested=requested,
            capped_to=ceiling,
            reason="max_output_tokens" if capacity.max_output_tokens else "context_window",
        )
        return ceiling

    @staticmethod
    def _assemble_prompt(
        prompt: str,
        preamble: str | None,
        prompt_extensions: tuple[str, ...],
    ) -> str:
        """Assemble prompt bytes for one outbound request.

        Order is byte-frozen: preamble, prompt, then extensions joined as
        one trailing block (legacy payload contract).
        """
        if not preamble and not prompt_extensions:
            return prompt
        parts: list[str] = []
        if preamble:
            parts.append(preamble)
        parts.append(prompt)
        if prompt_extensions:
            parts.append("\n".join(prompt_extensions))
        return "\n".join(parts)

    async def execute(
        self,
        prompt: str,
        *,
        timeout_seconds: float | None = None,
        request: SheetRequestState | None = None,
    ) -> ExecutionResult:
        """Execute a prompt via the selected OpenAI-compatible API.

        Sends a chat completion request and returns the generic response.

        Args:
            prompt: The prompt to send.
            timeout_seconds: Per-call HTTP timeout override for direct calls.
                A resolved sheet request uses its own HTTP timeout, falling
                back to the profile default when unset. Connect timeout is
                capped at ten seconds within that per-request timeout.
            request: Per-sheet state resolved once at dispatch. When
                provided, EVERY payload field it carries is request-local
                (W-F1/W-F2/W-F3): ``response_format`` applies its tri-state
                against the profile default, never the mutable slot another
                dispatch may have written; preamble/extensions come from the
                request alone. ``None`` preserves the legacy direct-call
                behavior of the mutable setters.

        Returns:
            ExecutionResult with API response and metadata.
        """
        if request is not None and request.http_timeout_resolved:
            request_timeout = (
                request.http_timeout_seconds
                if request.http_timeout_seconds is not None
                else self.timeout_seconds
            )
        else:
            request_timeout = (
                timeout_seconds if timeout_seconds is not None
                else self.timeout_seconds
            )
        http_timeout = httpx.Timeout(
            request_timeout, connect=min(10.0, request_timeout)
        )

        start_time = time.monotonic()
        started_at = utc_now()
        requested_model = (
            request.model if request is not None and request.model else self.model
        )
        requested_max_tokens = self._cap_max_tokens(
            request.max_tokens if request is not None and request.max_tokens is not None
            else self.max_tokens,
            requested_model,
        )
        requested_temperature = (
            request.temperature if request is not None and request.temperature is not None
            else self.temperature
        )

        _logger.debug(
            "openai_compatible_execute_start",
            model=requested_model,
            prompt_length=len(prompt),
            max_tokens=requested_max_tokens,
        )

        # Check API key before making request
        if self.api_key_env and not self._api_key:
            duration = time.monotonic() - start_time
            msg = (
                f"API key not found in environment variable: {self.api_key_env}. "
                f"Set {self.api_key_env} or configure the instrument keyring."
            )
            _logger.error(
                "configuration_error",
                api_key_env=self.api_key_env,
            )
            self._write_log_file(self._stderr_log_path, msg)
            return ExecutionResult(
                success=False,
                exit_code=1,
                stdout="",
                stderr=msg,
                duration_seconds=duration,
                started_at=started_at,
                error_type="configuration",
                error_message=msg,
                model=requested_model,
            )

        # Request-local per-sheet state (W-F1/W-F2/W-F3): the pooled HTTP
        # singleton is shared by concurrent sheets across jobs, so the
        # values that build THIS payload come from the dispatch-resolved
        # request — never from mutable attributes another dispatch may
        # have written between this sheet's dispatch and its payload build.
        if request is not None:
            response_format = (
                self._default_response_format
                if request.response_format is RESPONSE_FORMAT_UNSET
                else request.response_format
            )
            preamble = request.preamble
            prompt_extensions = request.prompt_extensions
        else:
            # Legacy direct-call path: exclusively-owned backends and
            # direct callers that configure the setters keep their
            # documented behavior.
            response_format = self._response_format
            preamble = self._preamble
            prompt_extensions = tuple(self._prompt_extensions)

        assembled_prompt = self._assemble_prompt(
            prompt, preamble, prompt_extensions
        )

        payload: dict[str, Any] = {
            "model": requested_model,
            "messages": [{"role": "user", "content": assembled_prompt}],
            "max_tokens": requested_max_tokens,
            "temperature": requested_temperature,
        }
        # Opt-in structured output: forwarded exactly as validated — the
        # provider, not this transport, owns the object's semantics. Absent
        # configuration keeps the legacy four-key payload byte-identical.
        if response_format is not None:
            payload["response_format"] = response_format
        # Reasoning effort (GH #535): request-local like every other payload
        # field here; the profile's effort: block names the body path and the
        # native word. Unset keeps the legacy payload byte-identical.
        effort = request.effort if request is not None else None
        if effort is not None:
            refusal = self.effort_refusal(
                effort, schema_mode=response_format is not None, model=requested_model,
            )
            mapping = (
                self._loaded_profile.effort if self._loaded_profile is not None else None
            )
            if refusal is not None or mapping is None or self._loaded_profile is None:
                raise ValueError(
                    f"instrument '{self.name}' {refusal}. Refusing to send the "
                    "request at an effort it did not ask for"
                )
            payload = mapping.apply_to_body(
                payload,
                self._loaded_profile.native_effort(effort, model=requested_model),
            )

        guarded_client: httpx.AsyncClient | None = None
        expected = request.expected_route if request is not None else None
        try:
            if expected is not None:
                try:
                    if expected.arm not in {"local", "remote"} or self._loaded_profile is None:
                        raise ValueError(
                            "guarded dispatch requires an observable HTTP profile"
                        )
                    if expected.arm == "remote" and (
                        expected.transport_scheme != "https"
                        or not expected.effective_provider
                        or expected.profile_origin is None
                    ):
                        raise ValueError(
                            "remote guarded dispatch requires a reviewed HTTPS provider profile"
                        )
                    if self._loaded_profile.http is None or (
                        self._httpx_base_url != self._loaded_profile.http.base_url.rstrip("/")
                        or self.endpoint != self._loaded_profile.http.endpoint
                    ):
                        raise ValueError("executor transport differs from its loaded profile")
                    assert request is not None
                    fresh = await asyncio.to_thread(
                        capture_resolved_instrument_route,
                        self._loaded_profile.name,
                        {"model": request.route_model_override,
                         "provider": request.route_provider_override},
                        now=utc_now(), arm=expected.arm,
                        loaded_profile=self._loaded_profile,
                    )
                    if route_identity(fresh) != route_identity(expected):
                        raise ValueError("reviewed route differs from current resolved route")
                    if requested_model != fresh.effective_model:
                        raise ValueError("outbound model differs from resolved route")
                    guarded_client = httpx.AsyncClient(
                        base_url=self._httpx_base_url,
                        timeout=self._httpx_timeout,
                        headers=self._httpx_headers if self._httpx_headers else None,
                        trust_env=False,
                        follow_redirects=False,
                        transport=httpx.AsyncHTTPTransport(retries=0),
                    )
                    client = guarded_client
                    started_at = utc_now()
                    if not 0 <= (started_at - fresh.resolved_at).total_seconds() <= (
                        ROUTE_DISPATCH_MAX_LEAD_SECONDS
                    ):
                        raise ValueError(
                            "daemon route capture is out of the 60-second start window"
                        )
                except (OSError, ValueError) as exc:
                    return self._route_refusal(str(exc), start_time, started_at, requested_model)
            else:
                client = await self._get_client()

            response = await client.post(
                self.endpoint,
                json=payload,
                timeout=http_timeout,
            )

            duration = time.monotonic() - start_time
            if expected is not None:
                if utc_now() < started_at:
                    return self._route_refusal(
                        "completion clock precedes request start",
                        start_time, started_at, requested_model,
                    )
                if 300 <= response.status_code < 400:
                    return self._route_refusal(
                        "guarded HTTP redirect refused", start_time, started_at, requested_model,
                    )

            # Handle rate limiting via HTTP status
            if response.status_code == 429:
                return self._handle_rate_limit(response, duration, started_at, requested_model)

            # Handle other HTTP errors
            if response.status_code >= 400:
                return self._handle_http_error(response, duration, started_at, requested_model)

            # Parse successful response
            data = response.json()
            return self._parse_success_response(
                data, duration, started_at, requested_model,
                json_mode=response_format is not None,
            )

        except httpx.ConnectError as e:
            duration = time.monotonic() - start_time
            _logger.error("openai_compatible_connection_error", error=str(e))
            self._write_log_file(self._stderr_log_path, str(e))
            return ExecutionResult(
                success=False,
                exit_code=503,
                stdout="",
                stderr=f"Connection error: {e}",
                duration_seconds=duration,
                started_at=started_at,
                error_type="connection",
                error_message=str(e),
                model=requested_model,
            )

        except httpx.TimeoutException as e:
            duration = time.monotonic() - start_time
            _logger.error(
                "openai_compatible_timeout",
                timeout_seconds=request_timeout,
                error=str(e),
            )
            self._write_log_file(self._stderr_log_path, str(e))
            return ExecutionResult(
                success=False,
                exit_code=408,
                stdout="",
                stderr=f"Timeout after {request_timeout}s: {e}",
                duration_seconds=duration,
                started_at=started_at,
                exit_reason="timeout",
                error_type="timeout",
                error_message=f"API timeout after {request_timeout}s: {e}",
                model=requested_model,
            )

        except Exception as e:
            duration = time.monotonic() - start_time
            _logger.exception(
                "openai_compatible_execute_error",
                model=requested_model,
                error=str(e),
            )
            self._write_log_file(self._stderr_log_path, str(e))
            raise
        finally:
            if guarded_client is not None:
                await guarded_client.aclose()

    @staticmethod
    def _route_refusal(
        reason: str, start_time: float, started_at: Any, model: str,
    ) -> ExecutionResult:
        """A failed preflight, never a transport or server-model observation."""
        message = f"attempt_route_drift: {reason}"
        return ExecutionResult(
            success=False, exit_code=1, stdout="", stderr=message,
            duration_seconds=time.monotonic() - start_time, started_at=started_at,
            error_type="attempt_route_drift", error_message=message, model=model,
        )

    def _handle_rate_limit(
        self,
        response: httpx.Response,
        duration: float,
        started_at: Any,
        requested_model: str,
    ) -> ExecutionResult:
        """Handle HTTP 429 rate limit response.

        Extracts wait time from Retry-After header or response body.

        Args:
            response: The HTTP 429 response.
            duration: Elapsed time in seconds.
            started_at: Execution start timestamp.

        Returns:
            ExecutionResult with rate limit details.
        """
        body_text = response.text

        # Try Retry-After header first (standard HTTP)
        retry_after = response.headers.get("Retry-After")
        wait_seconds: float | None = None
        if retry_after:
            try:
                wait_seconds = float(retry_after)
            except ValueError:
                pass

        # Fall back to body text parsing
        if wait_seconds is None:
            wait_seconds = self._error_classifier.extract_rate_limit_wait(
                body_text,
                # Direct API users may have no loaded profile: its clock is unknown.
                # The clock is the attempt's model's, not the pooled default's.
                reset_timezone=(
                    self._loaded_profile.reset_timezone_for(requested_model)
                    if self._loaded_profile
                    else None
                ),
            )

        _logger.warning(
            "openai_compatible_rate_limited",
            model=requested_model,
            retry_after_header=retry_after,
            parsed_wait_seconds=wait_seconds,
            response_length=len(body_text),
        )
        self._write_log_file(self._stderr_log_path, body_text)

        return ExecutionResult(
            success=False,
            exit_code=429,
            stdout="",
            stderr=body_text,
            duration_seconds=duration,
            started_at=started_at,
            rate_limited=True,
            rate_limit_wait_seconds=wait_seconds,
            error_type="rate_limit",
            error_message=f"Rate limited: {body_text[:200]}",
            model=requested_model,
        )

    def _handle_http_error(
        self,
        response: httpx.Response,
        duration: float,
        started_at: Any,
        requested_model: str,
    ) -> ExecutionResult:
        """Handle non-429 HTTP error responses.

        Maps common HTTP status codes to error types for the error
        classification system.

        Args:
            response: The error response.
            duration: Elapsed time in seconds.
            started_at: Execution start timestamp.

        Returns:
            ExecutionResult with classified error details.
        """
        status = response.status_code
        body_text = response.text

        # Map status codes to error types
        if status == 401:
            error_type = "authentication"
            _logger.error(
                "openai_compatible_auth_error",
                api_key_env=self.api_key_env,
                status_code=status,
            )
        elif status == 400:
            error_type = "bad_request"
            _logger.error(
                "openai_compatible_bad_request",
                model=requested_model,
                status_code=status,
                response_length=len(body_text),
            )
        elif status == 402:
            error_type = "insufficient_credits"
            _logger.error(
                "openai_compatible_insufficient_credits",
                model=requested_model,
                status_code=status,
            )
        elif status == 503:
            error_type = "service_unavailable"
            _logger.error(
                "openai_compatible_service_unavailable",
                model=requested_model,
                status_code=status,
            )
        else:
            error_type = "api_error"
            _logger.error(
                "openai_compatible_http_error",
                model=requested_model,
                status_code=status,
                response_length=len(body_text),
            )

        self._write_log_file(self._stderr_log_path, body_text)

        return ExecutionResult(
            success=False,
            exit_code=status,
            stdout="",
            stderr=body_text,
            duration_seconds=duration,
            started_at=started_at,
            error_type=error_type,
            error_message=f"HTTP {status}: {body_text[:200]}",
            model=requested_model,
        )

    def _parse_success_response(
        self,
        data: dict[str, Any],
        duration: float,
        started_at: Any,
        requested_model: str,
        json_mode: bool = False,
    ) -> ExecutionResult:
        """Parse a successful OpenAI-compatible API response.

        Extracts content text and token usage from the OpenAI-compatible
        response format.

        Args:
            data: Parsed JSON response.
            duration: Elapsed time in seconds.
            started_at: Execution start timestamp.
            json_mode: The request carried a ``response_format``; a content
                string that parses as a JSON object is kept whole as
                ``structured_output`` (GH #489).

        Returns:
            ExecutionResult with response content and token usage.
        """
        # Extract content from choices array (OpenAI format)
        choices = data.get("choices", [])
        content = ""
        if choices:
            message = choices[0].get("message", {})
            content = message.get("content", "") or ""

        # Extract token usage (OpenAI format)
        usage = data.get("usage", {})
        input_tokens: int | None = usage.get("prompt_tokens") if usage else None
        output_tokens: int | None = usage.get("completion_tokens") if usage else None
        tokens_used: int | None = None
        if input_tokens is not None and output_tokens is not None:
            tokens_used = input_tokens + output_tokens

        # The model actually used may differ from what was requested
        actual_model = data.get("model", requested_model)

        # Keep legacy fallback metadata intact, but never confuse it with
        # evidence that the HTTP response actually contained a model echo.
        model_observed = None
        model_echo_status: Literal["observed", "absent", "malformed", "empty"]
        if "model" not in data:
            model_echo_status = "absent"
        elif not isinstance(data["model"], str):
            model_echo_status = "malformed"
        elif not data["model"].strip():
            model_echo_status = "empty"
        else:
            model_echo_status = "observed"
            model_observed = data["model"]

        _logger.info(
            "openai_compatible_execute_complete",
            model=actual_model,
            duration_seconds=duration,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=tokens_used,
            response_length=len(content),
        )

        self._write_log_file(self._stdout_log_path, content)

        structured: dict[str, Any] | None = None
        if json_mode and content.strip():
            try:
                parsed = json.loads(content)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                structured = parsed

        return ExecutionResult(
            success=True,
            exit_code=0,
            stdout=content,
            stderr="",
            duration_seconds=duration,
            started_at=started_at,
            model=actual_model,
            tokens_used=tokens_used,
            model_echo_status=model_echo_status,
            model_observed=model_observed,
            model_requested=requested_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            structured_output=structured,
        )

    async def health_check(self) -> bool:
        """Check if the selected API is reachable and authenticated.

        Uses the /models endpoint (lightweight, no token consumption)
        to verify connectivity and authentication.

        Returns:
            True if healthy, False otherwise.
        """
        if self.api_key_env and not self._api_key:
            _logger.warning(
                "health_check_failed",
                error_type="MissingAPIKey",
                error=f"No API key configured — set {self.api_key_env}",
            )
            return False

        try:
            client = await self._get_client()
            response = await client.get("/models", timeout=10.0)
            if response.status_code == 200:
                return True
            _logger.warning(
                "openai_compatible_health_check_failed",
                status_code=response.status_code,
            )
            return False
        except (httpx.HTTPError, OSError, ValueError) as e:
            _logger.warning(
                "openai_compatible_health_check_error",
                error=str(e),
                error_type=type(e).__name__,
            )
            return False

    async def availability_check(self) -> bool:
        """Check if the backend can be initialized without consuming API quota.

        Verifies that the API key is present and the httpx client can be
        created. Does NOT make any HTTP requests.
        Client initialization exceptions log
        ``openai_compatible_initialization_failed`` at WARNING and return False.
        A missing required API key returns False before attempting initialization.
        """
        if self.api_key_env and not self._api_key:
            return False
        try:
            await self._get_client()
            return True
        except Exception:  # noqa: BLE001 — initialization failure marks the backend unavailable
            _logger.warning("openai_compatible_initialization_failed", exc_info=True)
            return False

    async def close(self) -> None:
        """Close HTTP client and release resources."""
        await self._close_httpx_client()
