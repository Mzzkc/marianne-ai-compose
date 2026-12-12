"""Config-driven CLI instrument backend.

PluginCliBackend is a generic Backend implementation driven by an
InstrumentProfile. Instead of writing Python for each CLI tool, you
write a ~30-line YAML profile and Marianne handles command construction,
output parsing, and error classification.

The music metaphor: a musician doesn't need to know how the instrument
was built — they need to know how to play it. The profile is the
instrument's spec sheet; this backend is the player.

Security: Uses asyncio.create_subprocess_exec (not shell). No shell
injection risk. Environment variables from the profile are validated
before passing to the subprocess.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import re
import shutil
import signal
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from jsonschema.exceptions import SchemaError
from jsonschema.validators import validator_for

from marianne.core.config.instruments import (
    CliCommand,
    InstrumentProfile,
    validate_openai_response_format,
)
from marianne.core.config.workspace import (
    MAILBOX_ENV_VAR,
    SCRATCH_ENV_VAR,
    mailbox_root,
    scratch_root,
)
from marianne.core.errors import ErrorClassifier
from marianne.core.logging import get_logger
from marianne.core.mailbox import SHEET_ENV_VAR
from marianne.execution.base import (
    Backend,
    ExecutionResult,
    ExitReason,
    SheetRequestState,
    _ResponseFormatUnset,
    is_first_output_timeout_unset,
)
from marianne.execution.instruments.workspace_mcp_config import (
    MCP_WORKSPACE_CONFIG_LOCKS as _MCP_WORKSPACE_CONFIG_LOCKS,
)
from marianne.execution.instruments.workspace_mcp_config import WorkspaceMcpConfigMixin
from marianne.utils.json_path import extract_json_path
from marianne.utils.process import (
    DescendantIdentity,
    reap_descendant_trees,
    snapshot_descendant_trees,
    snapshot_pipe_holders,
    spawn_identity,
    supervised_argv,
)
from marianne.utils.process import (
    safe_killpg as _safe_killpg,
)
from marianne.utils.time import utc_now

_logger = get_logger("backend.plugin_cli")


# Phase 1 grace window for SIGTERM -> SIGKILL in the subprocess kill path.
# Empirically long enough for pytest-xdist workers and claude-code/opencode
# to exit cleanly after SIGTERM; short enough not to stall cancel paths.
# See docs/specs/2026-04-16-process-lifecycle-design.md (Change 2).
_KILL_GRACE_SECONDS = 2.0

async def _drain_stream(
    stream: asyncio.StreamReader | None,
    chunks: list[bytes],
    on_chunk: Callable[[bytes], None] | None = None,
) -> None:
    """Read one subprocess pipe to EOF in bounded chunks (#352 inc-2).

    ``read(65536)`` rather than ``readline()``: agent output lines can
    exceed any StreamReader limit (LimitOverrunError), and fixed-size
    chunking is binary-safe. Callers decode AFTER joining the chunks so
    multibyte sequences split across chunk boundaries decode cleanly.

    Appends into ``chunks`` in place (rather than returning) so partial
    output is observable even when the surrounding gather is cancelled
    by timeout.
    """
    if stream is None:
        return
    while True:
        chunk = await stream.read(65536)
        if not isinstance(chunk, bytes):
            # Refuse non-bytes IMMEDIATELY. A mocked pipe whose read()
            # returns a truthy non-bytes value (e.g. AsyncMock's default
            # MagicMock) would otherwise loop forever WITHOUT yielding to
            # the event loop — wait_for's timeout can never fire and the
            # appends exhaust system memory (observed as a WSL2 VM crash).
            # A loud TypeError turns that failure mode into an instant
            # test failure.
            raise TypeError(
                f"subprocess pipe read() returned {type(chunk).__name__}, "
                "expected bytes — is the process mocked without proper "
                "pipe readers?"
            )
        if not chunk:
            return
        chunks.append(chunk)
        if on_chunk is not None:
            on_chunk(chunk)


class _FirstOutputStall(Exception):
    """The CLI produced no bytes within ``first_output_timeout_seconds``."""


async def _wait_for_parent_exit(
    proc: asyncio.subprocess.Process,
    descendants: dict[int, DescendantIdentity],
    parent_create_time: float | None,
    parent_start_ticks: int | None = None,
) -> int:
    """Observe the direct child without waiting for inherited pipes to close.

    asyncio's ``Process.wait()`` can itself wait for pipe transports after the
    child exits, so it cannot be the parent-exit signal for #406.
    """
    started = time.monotonic()
    while proc.returncode is None:
        if proc.pid is not None and parent_create_time is not None:
            descendants.update((child.pid, child)
                               for child in snapshot_descendant_trees(
                                   proc.pid, parent_create_time,
                                   parent_start_ticks=parent_start_ticks))
        # Poll rapidly during the short spawn/exit window, then avoid a
        # constant psutil scan throughout hours-long CLI executions.
        interval = 0.001 if time.monotonic() - started < 0.2 else 0.05
        await asyncio.sleep(interval)
    if proc.pid is not None and parent_create_time is not None:
        descendants.update((child.pid, child)
                           for child in snapshot_descendant_trees(
                               proc.pid, parent_create_time,
                               parent_start_ticks=parent_start_ticks))
    return proc.returncode


async def kill_process_group_if_alive(
    proc: asyncio.subprocess.Process | None,
    pgid: int | None,
    *,
    reap_exited_group: bool = False,
) -> None:
    """Terminate a spawned subprocess: SIGTERM -> grace -> SIGKILL.

    Runs idempotently on every exit path (clean completion, timeout,
    CancelledError, arbitrary exceptions). Does nothing if the process
    has already exited unless a held-pipe descendant was observed. Falls back
    to ``proc.kill()`` when no group was captured.

    Part of Process Lifecycle Phase 1 — ensures subprocesses die on
    cancellation rather than surviving as orphans.
    """
    if proc is None:
        return
    if proc.returncode is not None and not reap_exited_group:
        return

    if pgid is None:
        if proc.returncode is not None:
            return
        # No group was captured (profile without start_new_session, off the
        # baton path). The direct child may be the instrument supervisor:
        # TERM first so it can forward the signal and end what it adopted;
        # a KILL first would orphan the instrument and every helper it owns.
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=_KILL_GRACE_SECONDS)
            return
        except TimeoutError:
            pass
        except ProcessLookupError:
            return
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except ProcessLookupError:
            pass
        return

    # SIGTERM the group first — give pytest workers and MCP servers a chance
    # to flush logs, release locks, and close file descriptors cleanly.
    try:
        _safe_killpg(pgid, signal.SIGTERM, context="cli_backend.kill_grace")
    except (ProcessLookupError, PermissionError):
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=_KILL_GRACE_SECONDS)
    except TimeoutError:
        pass
    except ProcessLookupError:
        pass

    # The parent can exit while a descendant still owns its process group.
    # Give the whole group the same TERM grace before escalating.
    deadline = time.monotonic() + _KILL_GRACE_SECONDS
    while time.monotonic() < deadline:
        try:
            _safe_killpg(pgid, 0, context="cli_backend.group_probe")
        except ProcessLookupError:
            return
        await asyncio.sleep(0.05)
    try:
        _safe_killpg(pgid, signal.SIGKILL, context="cli_backend.kill_force")
    except (ProcessLookupError, PermissionError):
        pass
    if proc.returncode is None:
        try:
            await asyncio.wait_for(proc.wait(), timeout=_KILL_GRACE_SECONDS)
        except TimeoutError:
            # The group guard may have refused; kill only the direct child.
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
        except (ProcessLookupError, PermissionError):
            pass


# Backward-compatible private name for callers/tests written before this
# lifecycle primitive was shared with daemon-owned hook subprocesses.
_kill_process_group_if_alive = kill_process_group_if_alive

# System env vars that are always passed through to instrument subprocesses,
# regardless of required_env filtering. These are needed for basic process
# operation — without PATH the binary can't be found, without HOME many
# tools fail, without TERM terminal rendering breaks.
SYSTEM_ENV_VARS: frozenset[str] = frozenset({
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TERM",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TMP",
    "TEMP",
    "XDG_RUNTIME_DIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
})



def build_instrument_env(
    command: CliCommand, instrument: str | None = None
) -> dict[str, str] | None:
    """Build a CLI child's environment; full inheritance requires explicit opt-out.

    An explicit allowlist (including []) wins over ``inherit_env``. Profile env
    entries are deliberate grants, expanded from the parent and merged last.
    None means full inheritance, only for the explicit opt-out without overrides.
    ``instrument`` names the launching profile for log attribution; it is
    never used for policy and no environment values are ever logged.
    """
    if command.inherit_env and command.required_env is None:
        if not command.env:
            return None
        env = dict(os.environ)
    else:
        allowed = SYSTEM_ENV_VARS | frozenset(command.required_env or ())
        env = {key: value for key, value in os.environ.items() if key in allowed}
        _logger.debug(
            "plugin_cli_env_filtered",
            instrument=instrument,
            required_vars=len(command.required_env or ()),
            total_env_vars=len(env),
            filtered_out=len(os.environ) - len(env),
        )
    for key, value in command.env.items():
        env[key] = os.path.expandvars(value)
    return env



_WAIT_CLASSIFIER = ErrorClassifier()


def _cli_api_error(data: Any) -> tuple[int | None, str] | None:
    """The CLI's own report that the API refused the request (GH #486).

    Claude Code's terminal result carries ``is_error: true``, an
    ``api_error_status`` (400 for a tool input_schema the API rejects — a
    top-level oneOf, a missing top-level type) and the message in ``result``.
    Returns ``(status, message)`` or None when the terminal object does not
    say the API refused.
    """
    if not isinstance(data, dict) or not data.get("is_error"):
        return None
    status = data.get("api_error_status")
    message = data.get("result") or data.get("error") or "CLI reported is_error"
    return (int(status) if isinstance(status, int) else None, str(message))


def _observed_model(data: Any, path: str | None) -> str | None:
    """The model id that did the most work, from a ``{model: usage}`` object."""
    if not path:
        return None
    usage = extract_json_path(data, path)
    if not isinstance(usage, dict):
        return None
    best: str | None = None
    best_out = -1.0
    for name, row in usage.items():
        if not isinstance(name, str) or not name:
            continue
        out = row.get("outputTokens") if isinstance(row, dict) else None
        weight = float(out) if isinstance(out, (int, float)) and not isinstance(out, bool) else 0.0
        if weight > best_out:
            best, best_out = name, weight
    return best


def _terminal_json_object(data: Any) -> Any:
    """The CLI's terminal result object from ``--output-format json`` output.

    Most CLIs print one JSON object. Claude Code prints an ARRAY of stream
    events instead when the user's settings carry ``verbose: true`` (one venue,
    2026-10-21): system, assistant and user events, then one
    ``{"type": "result", ...}`` object carrying ``result``, ``usage`` and
    ``structured_output``. Every dot-path in a json profile is written
    against that terminal object, so an array is reduced to its last
    ``type: result`` dict (or, failing that, its last dict). Anything that
    is not a list is returned unchanged.
    """
    if not isinstance(data, list):
        return data
    dicts = [item for item in data if isinstance(item, dict)]
    for item in reversed(dicts):
        if item.get("type") == "result":
            return item
    return dicts[-1] if dicts else data

_SCHEMA_META_KEYS = ("$schema", "$id")


def _cli_schema(schema: Any) -> Any:
    """The schema as a CLI's own validator accepts it (GH #479).

    ``$schema`` and ``$id`` are meta-keys about the document, not its shape;
    Claude Code's ``--json-schema`` validator tries to resolve the draft URL
    and exits 1 ("no schema with key or ref ...") on a schema any JSON-Schema
    tool would accept. Drop them at the top level only — a nested ``$id``
    inside a definition is the author's business.
    """
    if not isinstance(schema, dict):
        return schema
    return {k: v for k, v in schema.items() if k not in _SCHEMA_META_KEYS}


def _structured_error_text(stdout: str) -> str:
    """The error text a structured CLI stream carries, or "".

    Reads the JSON object (or the LAST JSONL record) on stdout and returns
    the values of any ``error``/``message``/``codex_error_info`` keys found
    at its top level or one level down, joined. Agent output in earlier
    records and in ``agent_message`` items is never included.

    Claude Code's ``--output-format json`` prints an ARRAY of stream events
    and reports an API refusal in its terminal ``type: result`` object as
    ``is_error: true`` plus the message under ``result`` (GH #507: a weekly
    limit, "You've hit your weekly limit · resets Nov 9, 3am (UTC)", exit 1,
    stderr empty). The array reduces to that terminal object, and on an
    ``is_error`` object the ``result`` text is error text, not agent prose.
    """
    stripped = stdout.strip()
    if not stripped:
        return ""
    last = stripped.rsplit("\n", 1)[-1].strip()
    candidates: list[Any] = []
    for raw in (last, stripped):
        try:
            candidates.append(_terminal_json_object(json.loads(raw)))
            break
        except json.JSONDecodeError:
            continue
    if not candidates or not isinstance(candidates[0], dict):
        return ""
    found: list[str] = []
    if candidates[0].get("is_error") and isinstance(candidates[0].get("result"), str):
        found.append(candidates[0]["result"])

    def walk(obj: dict[str, Any], depth: int) -> None:
        for key, value in obj.items():
            if key in ("error", "message", "codex_error_info", "error_info"):
                if isinstance(value, str):
                    found.append(value)
                elif isinstance(value, dict) and depth < 2:
                    walk(value, depth + 1)
            elif isinstance(value, dict) and depth < 2:
                walk(value, depth + 1)

    walk(candidates[0], 0)
    return "\n".join(found)


def _extract_token_count(
    data: object, path: str | None, aggregate: bool,
) -> int | None:
    """Read one token counter at ``path``; wildcard sums when ``aggregate``."""
    if not path:
        return None
    if aggregate:
        from marianne.utils.json_path import extract_json_path_all

        total = sum(
            int(t) for t in extract_json_path_all(data, path) if isinstance(t, (int, float))
        )
        return total if total > 0 else None
    tok = extract_json_path(data, path)
    return int(tok) if isinstance(tok, (int, float)) else None


class PluginCliBackend(WorkspaceMcpConfigMixin, Backend):
    """Generic CLI backend driven by an InstrumentProfile.

    Builds CLI commands, runs them via asyncio subprocess, and parses
    output according to the profile's output and error configuration.

    This is the core of the instrument plugin system — any CLI tool
    with a YAML profile can be used as a mzt instrument.
    """

    def __init__(
        self,
        profile: InstrumentProfile,
        working_directory: Path | None = None,
    ) -> None:
        """Initialize from an InstrumentProfile.

        Args:
            profile: The instrument profile describing how to invoke
                and parse this CLI tool.
            working_directory: Optional working directory for subprocess.

        Raises:
            ValueError: If the profile is not a CLI instrument.
        """
        if profile.kind != "cli" or profile.cli is None:
            raise ValueError(
                f"PluginCliBackend requires kind=cli with a cli profile, "
                f"got kind={profile.kind}"
            )

        self._profile = profile
        self._cli = profile.cli
        self._working_directory: Path | None = working_directory
        self._preamble: str | None = None
        self._prompt_extensions: list[str] = []
        self._model: str | None = profile.default_model

        # #352 inc-3: per-dispatch live output sink. Set by the baton
        # adapter (hub writer) before execute(), cleared at release.
        # Receives (stream_name, chunk) per drained chunk. Exceptions
        # are swallowed — observability must never break execution.
        self._on_output: Callable[[str, bytes], None] | None = None

        # PID tracking callbacks for orphan detection.
        # Set by the daemon's ProcessGroupManager (via BackendPool) when
        # running under the conductor. Standalone CLI mode leaves these
        # as None — no orphan tracking needed.
        self._on_process_spawned: Callable[[int], None] | None = None
        self._on_process_exited: Callable[[int], None] | None = None

        # Process Lifecycle Phase 1 — group-aware callback.
        # Set by the baton adapter with (pid, pgid) at spawn time. Its
        # presence is the signal that we are on the baton path and must
        # force start_new_session=True regardless of profile setting, so
        # that deregister/cancel can kill the whole process tree.
        # See docs/specs/2026-04-16-process-lifecycle-design.md (Change 1, 3).
        self._on_process_group_spawned: Callable[[int, int], None] | None = None

        # Override tracking is shared by profile-driven executions.
        # _saved_model stores the pre-override value so clear_overrides()
        # can restore it. _has_overrides guards against double-clear.
        self._saved_model: str | None = None
        self._has_overrides: bool = False

        # MCP config path — set by callers when an MCP config is available.
        # The profile may consume it through a command flag or a temporary
        # workspace-local config file.
        self._mcp_config_path: Path | None = None

        # Opt-in structured-output schema (CLI seat). CLI profiles have no
        # profile-level default, so this slot is the direct-use setter's
        # value only; the dispatch path threads the per-sheet value
        # request-locally through SheetRequestState.
        self._response_format: dict[str, Any] | None = None

        _logger.debug(
            "plugin_cli_backend_initialized",
            instrument=profile.name,
            executable=self._cli.command.executable,
            model=self._model,
        )

    @property
    def name(self) -> str:
        """Human-readable backend name."""
        return self._profile.display_name

    def apply_overrides(self, overrides: dict[str, object]) -> None:
        """Apply per-sheet parameter overrides for the next execution.

        Supports:
        - ``model``: Override the default_model from the instrument profile.

        Must be paired with clear_overrides() after execution. Callers
        MUST hold override_lock for the entire apply → execute → clear
        window when parallel execution is possible.
        """
        if not overrides:
            return
        self._saved_model = self._model
        self._has_overrides = True
        if "model" in overrides:
            self._model = str(overrides["model"])

    def clear_overrides(self) -> None:
        """Restore original backend parameters after per-sheet execution."""
        if self._has_overrides:
            self._model = self._saved_model
            self._saved_model = None
            self._has_overrides = False
        # W-F3: per-sheet prompt bytes never survive release into a
        # free-list-reused backend — the next sheet carries its own values
        # request-locally or via the setters, never a previous sheet's.
        self._preamble = None
        self._prompt_extensions = []
        self._response_format = None

    def set_preamble(self, preamble: str | None) -> None:
        """Set preamble to prepend to the next prompt.

        Direct-use contract: the dispatch path carries the per-attempt
        preamble request-locally (``SheetRequestState``) — see
        ``Backend.set_preamble``. ``clear_overrides()`` resets it at release.
        """
        self._preamble = preamble

    def set_prompt_extensions(self, extensions: list[str]) -> None:
        """Set prompt extensions to append to the next prompt.

        Direct-use contract — see ``Backend.set_prompt_extensions``.
        ``clear_overrides()`` resets them at release.
        """
        self._prompt_extensions = list(extensions)

    def set_response_format(
        self, response_format: dict[str, Any] | None
    ) -> None:
        """Set an opt-in structured-output schema for the next execution.

        Direct-use contract: the dispatch path carries the per-sheet
        response_format request-locally (``SheetRequestState``) — see
        ``Backend.set_response_format``. ``clear_overrides()`` resets it
        at release. The value must satisfy the shared wire-contract
        validator (``validate_openai_response_format``); at execution a
        ``json_schema`` request additionally requires the profile's
        ``cli.command.json_schema_flag`` (refused loudly otherwise).
        """
        self._response_format = (
            validate_openai_response_format(response_format)
            if response_format is not None
            else None
        )

    def set_output_callback(
        self, callback: Callable[[str, bytes], None] | None
    ) -> None:
        """Set (or clear with None) the live output sink (#352 inc-3).

        The callback receives ``(stream_name, chunk)`` for every chunk
        drained from the subprocess pipes. It runs synchronously on the
        event loop between pipe reads — keep it cheap and non-blocking.
        """
        self._on_output = callback

    def set_mcp_config(self, config_path: Path | None) -> None:
        """Set path to an MCP config file.

        When set, ``_build_command()`` uses the instrument's ``mcp_config_flag``
        to point the CLI instrument at this config file instead of injecting
        ``mcp_disable_args``. For instruments that discover MCP config through
        a workspace file, ``execute()`` temporarily materializes this file at
        ``mcp_config_workspace_path``.

        Args:
            config_path: Path to the MCP config JSON file, or None to clear.
        """
        self._mcp_config_path = config_path

    def _build_prompt(
        self,
        prompt: str,
        preamble: str | None = None,
        prompt_extensions: tuple[str, ...] | None = None,
    ) -> str:
        """Assemble the full prompt with preamble and extensions.

        Args:
            prompt: The core prompt text.
            preamble: Request-local preamble (W-F3). When both this and
                ``prompt_extensions`` are None (direct/test callers), the
                mutable per-sheet slots are used — the dispatch path always
                passes the values resolved from ``SheetRequestState`` so a
                pooled backend's slots can never leak into this request.
            prompt_extensions: Request-local extensions (same contract).

        Returns:
            Complete prompt with preamble prepended and extensions appended.
        """
        if preamble is None and prompt_extensions is None:
            preamble = self._preamble
            prompt_extensions = tuple(self._prompt_extensions)
        parts: list[str] = []
        if preamble:
            parts.append(preamble)
        parts.append(prompt)
        if prompt_extensions:
            parts.extend(prompt_extensions)
        return "\n\n".join(parts)

    def _encode_stdin_prompt(self, full_prompt: str) -> bytes:
        """Bytes written to the musician's stdin for ``full_prompt``.

        Raw UTF-8 unless the profile declares ``stdin_json_template``: then
        one JSON line with every ``"{prompt}"`` string value replaced by the
        prompt (Antigravity's ``--input-format stream-json`` is the first
        consumer; it has no raw-text stdin path and argv is capped by the
        kernel's per-argument limit, so a 140 KB prelude cannot be passed
        any other way).
        """
        template = self._cli.command.stdin_json_template
        if template is None:
            return full_prompt.encode("utf-8")

        def fill(node: Any) -> Any:
            if isinstance(node, str):
                return full_prompt if node == "{prompt}" else node
            if isinstance(node, dict):
                return {k: fill(v) for k, v in node.items()}
            if isinstance(node, list):
                return [fill(v) for v in node]
            return node

        return (json.dumps(fill(template), ensure_ascii=False) + "\n").encode("utf-8")

    def _require_schema_capable_profile(
        self, response_format: dict[str, Any]
    ) -> str:
        """Refuse LOUDLY when this profile cannot enforce a schema.

        Called before any subprocess spawn. A configured response_format
        that the seat cannot enforce must fail the sheet — never a
        logged warning followed by an unschematized run (the
        log-and-ignore behavior was retired 2026-09-29).

        Args:
            response_format: Request-local structured-output schema.

        Returns:
            The profile's validated ``json_schema_flag`` (never ``None``
            on return).

        Raises:
            ValueError: When the request type is not ``json_schema``, the
                profile declares no ``json_schema_flag``, or the profile's
                output format is not JSON (the result rides the terminal
                JSON's top-level ``structured_output``).
        """
        rf_type = response_format.get("type")
        if rf_type != "json_schema":
            raise ValueError(
                f"instrument '{self._profile.name}': CLI schema "
                "enforcement supports response_format.type 'json_schema' "
                f"only, got {rf_type!r} — a CLI flag cannot enforce a "
                "bare json_object; refusing to dispatch unschematized"
            )
        json_schema_flag = self._cli.command.json_schema_flag
        if not json_schema_flag:
            raise ValueError(
                f"instrument '{self._profile.name}' cannot enforce a JSON "
                "schema: the profile declares no "
                "cli.command.json_schema_flag. Refusing to run the sheet "
                "unschematized — declare the flag in the instrument "
                "profile or remove response_format from the sheet"
            )
        if self._cli.output.format != "json":
            raise ValueError(
                f"instrument '{self._profile.name}': schema mode requires "
                "output format 'json' (the result is the terminal JSON's "
                "top-level 'structured_output'); profile declares "
                f"{self._cli.output.format!r}"
            )
        return json_schema_flag

    def effort_refusal(self, level: str, *, schema_mode: bool) -> str | None:
        """Why this instrument cannot run a sheet at ``level`` (None = it can).

        Judged for the model this backend will run (a model row may carry its
        own effort_levels). Dispatch asks before spawning; ``_build_command``
        asks again so a direct caller cannot bypass the profile's mapping.
        """
        return self._profile.effort_refusal(
            level, model=self._model, schema_mode=schema_mode,
        )

    def tools_refusal(self, tools: list[str]) -> str | None:
        """Why this instrument cannot run a sheet with ``tools`` (None = it can)."""
        return self._profile.tools_refusal(tools)

    def _build_command(
        self,
        prompt: str,
        *,
        timeout_seconds: float | None,
        force_stdin: bool = False,
        preamble: str | None = None,
        prompt_extensions: tuple[str, ...] | None = None,
        response_format: dict[str, Any] | None = None,
        effort: str | None = None,
        tools: tuple[str, ...] | None = None,
    ) -> list[str]:
        """Build the CLI command from the profile configuration.

        Follows the construction order specified in the design:
        [executable] [subcommand?] [auto_approve_flag?] [output_format_flag? value?]
        [model_flag? model?] [timeout_flag? timeout?] [prompt_flag?] <prompt>
        [json_schema_flag? schema?] [...extra_flags | ...schema_extra_flags]
        (a sheet-level ``effort`` replaces the effort value inside those flags)

        Args:
            prompt: The prompt text (already assembled with preamble/extensions).
            timeout_seconds: Per-execution timeout, or None.
            force_stdin: GH#188 — when True, omit prompt from args even if the
                profile uses positional delivery. Caller handles stdin.
            preamble: Request-local preamble threaded from ``execute`` (W-F3).
            prompt_extensions: Request-local extensions (same contract).
            response_format: Request-local structured-output schema
                (``json_schema`` type). When given, validated against the
                profile's capability first and appended as
                ``json_schema_flag`` + one compact-JSON argument.
            effort: Request-local reasoning-effort level in Marianne's
                vocabulary (``instrument_config.effort``). None keeps the
                profile's fixed flags byte for byte. A level is mapped to the
                harness word (profile ``effort.levels`` or the model row's
                ``effort_levels``) and delivered per ``effort.delivery``,
                replacing a default in the fixed flags; one the profile does
                not map (for this sheet's mode and model) raises before any
                spawn.

            tools: Request-local toolset (``instrument_config.tools``, GH #534).
                None keeps the fixed flags byte for byte; a list (possibly
                empty) is delivered through the profile's ``tools:`` flag,
                replacing a default there, and one the profile cannot apply
                raises before any spawn.

        Returns:
            List of command arguments for subprocess.

        Raises:
            ValueError: When ``effort`` is set and the profile declares no
                mapping or does not map the level for this model (schema
                sheets accept only ``effort.schema_levels``).
        """
        cmd = self._cli.command
        args: list[str] = [cmd.executable]

        effort_native: str | None = None
        if effort is not None:
            refusal = self.effort_refusal(
                effort, schema_mode=response_format is not None,
            )
            if refusal is not None:
                raise ValueError(
                    f"instrument '{self._profile.name}' {refusal}. Refusing "
                    "to run the sheet at an effort it did not ask for"
                )
            effort_native = self._profile.native_effort(effort, model=self._model)

        if tools is not None:
            tools_refusal = self.tools_refusal(list(tools))
            if tools_refusal is not None:
                raise ValueError(
                    f"instrument '{self._profile.name}' {tools_refusal}. Refusing "
                    "to run the sheet with a toolset it did not ask for"
                )

        validated_schema_flag: str | None = None
        if response_format is not None:
            validated_schema_flag = (
                self._require_schema_capable_profile(response_format)
            )

        # Subcommand
        if cmd.subcommand:
            args.append(cmd.subcommand)

        # Auto-approve
        if cmd.auto_approve_flag:
            args.append(cmd.auto_approve_flag)

        # Output format
        if cmd.output_format_flag:
            args.append(cmd.output_format_flag)
            if cmd.output_format_value is not None:
                args.append(cmd.output_format_value)

        # Model selection
        if cmd.model_flag and self._model:
            args.append(cmd.model_flag)
            args.append(self._model)

        # Timeout
        if cmd.timeout_flag and timeout_seconds is not None:
            args.append(cmd.timeout_flag)
            args.append(str(int(timeout_seconds)))

        # Working directory flag (distinct from subprocess cwd)
        if cmd.working_dir_flag and self._working_directory:
            args.append(cmd.working_dir_flag)
            args.append(str(self._working_directory))

        # Prompt delivery — stdin mode or CLI arg.
        # GH#188: force_stdin overrides positional delivery for large prompts.
        effective_stdin = cmd.prompt_via_stdin or force_stdin
        if effective_stdin:
            # Prompt will be written to subprocess stdin in execute().
            # If a sentinel is configured, include the flag + sentinel in args
            # (e.g. '-p -' for Claude Code's stdin mode).
            if cmd.stdin_sentinel is not None and cmd.prompt_flag:
                args.append(cmd.prompt_flag)
                args.append(cmd.stdin_sentinel)
            # Otherwise, omit the prompt from args entirely — the CLI
            # reads from stdin by default.
        else:
            full_prompt = self._build_prompt(prompt, preamble, prompt_extensions)
            if cmd.prompt_flag:
                args.append(cmd.prompt_flag)
                args.append(full_prompt)
            else:
                args.append(full_prompt)

        # MCP configuration: connect through a provided config or disable.
        # Direct config is either a command flag or a workspace-discovered file.
        # Otherwise fall back to disabling MCP (F-271).
        if self._mcp_config_path:
            if cmd.mcp_config_flag:
                args.extend(cmd.mcp_config_prefix_args)
                args.append(cmd.mcp_config_flag)
                args.append(str(self._mcp_config_path))
            elif cmd.mcp_config_workspace_path:
                # ``execute()`` materializes the config into the workspace.
                pass
            elif cmd.mcp_disable_args:
                args.extend(cmd.mcp_disable_args)
        elif cmd.mcp_disable_args:
            args.extend(cmd.mcp_disable_args)

        # Keep the operator's user-level harness hooks out of the musician (GH #536).
        args.extend(cmd.disable_hooks_args)

        # Opt-in structured output (probe evidence, 2026-09-29): the CLI
        # enforces the schema itself — the flag takes the compact schema
        # JSON as ONE argument (e.g. Claude Code's --json-schema).
        if response_format is not None:
            if validated_schema_flag is None:
                # Unreachable: _require_schema_capable_profile ran above
                # under the same gate and always returns a non-empty flag.
                raise ValueError(
                    "schema request lost its validated json_schema_flag"
                )
            schema_obj = response_format["json_schema"]["schema"]
            args.append(validated_schema_flag)
            args.append(json.dumps(_cli_schema(schema_obj), separators=(",", ":")))

        # Extra flags (always last). A schema sheet takes the profile's
        # schema_extra_flags when it declares them, because a flag that is
        # right for free-form work can hang structured output (claude-code
        # `--effort max` + `--json-schema`: zero bytes until killed).
        fixed_flags = (
            cmd.schema_extra_flags
            if response_format is not None and cmd.schema_extra_flags is not None
            else cmd.extra_flags
        )
        # A sheet-level effort (GH #535) replaces the default effort value in
        # whichever flag set applies; it never adds a second effort flag.
        mapping = self._profile.effort
        applied = (
            mapping.apply(fixed_flags, effort_native)
            if mapping is not None and effort_native is not None else fixed_flags
        )
        tools_mapping = self._profile.tools
        if tools is not None and tools_mapping is not None:
            applied = tools_mapping.apply(list(applied), list(tools))
        args.extend(applied)

        return args

    def _build_env(self) -> dict[str, str] | None:
        """Build the same fail-closed environment used by interactive launches."""
        return build_instrument_env(self._cli.command, self._profile.name)

    def _scratch_env(
        self, env: dict[str, str] | None, *, sheet_num: int | None = None,
    ) -> dict[str, str] | None:
        """Export job-owned scratch/mailbox paths and request-local sheet identity.

        MARIANNE_MAILBOX and MARIANNE_SHEET must never bleed from an outer job.
        """
        owned_vars = (SCRATCH_ENV_VAR, MAILBOX_ENV_VAR, SHEET_ENV_VAR)
        if self._working_directory is None and env is None:
            if not any(key in os.environ for key in owned_vars):
                return None
        merged = dict(os.environ) if env is None else dict(env)
        for key in owned_vars:
            merged.pop(key, None)
        if self._working_directory is None:
            return merged
        root = scratch_root(self._working_directory)
        mailbox = mailbox_root(self._working_directory)
        try:
            root.mkdir(parents=True, exist_ok=True)
            mailbox.mkdir(parents=True, exist_ok=True)
            if sheet_num is not None:
                (mailbox / str(sheet_num)).mkdir(exist_ok=True)
        except OSError:
            return merged
        merged[SCRATCH_ENV_VAR] = str(root)
        merged[MAILBOX_ENV_VAR] = str(mailbox)
        if sheet_num is not None:
            merged[SHEET_ENV_VAR] = str(sheet_num)
        return merged

    def _schema_conformance_refusal(
        self,
        structured: dict[str, Any],
        response_format: dict[str, Any],
    ) -> str | None:
        """Return a content-free refusal when ``structured`` violates the
        request's JSON Schema; ``None`` when it conforms.

        Full-schema validation via the ``jsonschema`` library — the
        validator class is selected from the schema's ``$schema``
        dialect (``validator_for``), the schema itself is
        metaschema-checked, and every declared keyword applies. Formats
        remain annotations-only (no format checker is installed; the
        declared dependency set carries no format-validation extras).
        The returned text names only schema-side facts (keyword, schema
        path, expected value) — candidate output is never surfaced or
        logged on refusal.
        """
        schema = response_format.get("json_schema", {}).get("schema")
        if not isinstance(schema, dict):
            return (
                "schema mode: request carries no JSON Schema object — "
                "cannot prove conformance"
            )
        validator_cls = validator_for(schema)
        try:
            validator_cls.check_schema(schema)
        except SchemaError:
            return (
                "schema mode: requested schema is not valid JSON Schema "
                "(metaschema check failed) — cannot prove conformance"
            )
        validator = validator_cls(schema)
        errors = sorted(
            validator.iter_errors(structured),
            key=lambda e: str(e.schema_path),
        )
        if not errors:
            return None
        first = errors[0]
        expected = (
            f", expected {first.validator_value!r}"
            if first.validator_value is not None
            else ""
        )
        return (
            "schema mode: CLI terminal JSON 'structured_output' does "
            f"not conform to the requested schema — {len(errors)} "
            f"violation(s), first: {first.validator!r} at schema path "
            f"'{'/'.join(str(p) for p in first.schema_path)}'{expected}"
        )

    async def _wait_bounded_by_first_output(
        self,
        proc: asyncio.subprocess.Process,
        descendants: dict[int, DescendantIdentity],
        parent_create_time: float | None,
        parent_start_ticks: int | None,
        effective_timeout: float,
        first_output_bound: float | None,
        stdout_chunks: list[bytes],
        stderr_chunks: list[bytes],
    ) -> int:
        """Wait for the parent to exit, within the sheet timeout, and (GH #434)
        raise ``_FirstOutputStall`` if the request bounds first output and the
        bound passes with zero bytes on both pipes."""
        waiter = asyncio.ensure_future(
            _wait_for_parent_exit(
                proc, descendants, parent_create_time,
                parent_start_ticks=parent_start_ticks,
            )
        )
        try:
            if first_output_bound is None or first_output_bound >= effective_timeout:
                return await asyncio.wait_for(waiter, timeout=effective_timeout)
            deadline = time.monotonic() + effective_timeout
            first_output_deadline = time.monotonic() + first_output_bound
            while True:
                if stdout_chunks or stderr_chunks:
                    # Output has started; the ordinary sheet timeout governs.
                    remaining = max(0.0, deadline - time.monotonic())
                    return await asyncio.wait_for(waiter, timeout=remaining)
                now = time.monotonic()
                if now >= first_output_deadline:
                    raise _FirstOutputStall
                step = min(0.25, first_output_deadline - now, deadline - now)
                done, _ = await asyncio.wait({waiter}, timeout=max(step, 0.0))
                if done:
                    return waiter.result()
                if time.monotonic() >= deadline:
                    raise TimeoutError
        finally:
            if not waiter.done():
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)

    def _parse_output(
        self,
        stdout: str,
        stderr: str,
        *,
        exit_code: int | None,
        response_format: dict[str, Any] | None = None,
    ) -> ExecutionResult:
        """Parse CLI output into an ExecutionResult.

        Three modes based on output config format:
        - text: stdout is the result
        - json: parse JSON, extract via dot-paths
        - jsonl: find completion event, extract from it

        Schema mode (``response_format`` given) supersedes the format
        branches: the sheet result is the terminal JSON's top-level
        ``structured_output`` object (serialized compactly); a missing or
        non-object ``structured_output`` fails the sheet with a
        content-free error — candidate output is never surfaced or logged
        on refusal.

        Args:
            stdout: Standard output from the process.
            stderr: Standard error from the process.
            exit_code: Process exit code (None if killed by signal).
            response_format: Request-local schema resolved by ``execute``.

        Returns:
            ExecutionResult with parsed fields.
        """
        errors = self._cli.errors
        output = self._cli.output

        # Determine success from exit code
        is_success = exit_code in errors.success_exit_codes

        # Check rate limiting and error classification
        rate_limited = self._check_rate_limit(stdout, stderr, is_success=is_success)
        rate_limit_wait_seconds = (
            self._rate_limit_wait_seconds(stdout, stderr) if rate_limited else None
        )
        error_type = self._classify_output_errors(
            stdout, stderr, is_success=is_success,
        )

        # Default result
        result_text = stdout
        error_message: str | None = None
        input_tokens: int | None = None
        output_tokens: int | None = None
        cache_read_tokens: int | None = None
        cache_write_tokens: int | None = None
        # GH #489: the schema-valid object, kept whole for the sheet record.
        validated_object: dict[str, Any] | None = None
        model_observed: str | None = None

        if response_format is not None:
            # Schema mode — never fall through to plain result parsing:
            # a schema-requested sheet must not silently return the
            # unschematized `result` text.
            result_text = ""
            data: Any = None
            if stdout.strip():
                try:
                    data = _terminal_json_object(json.loads(stdout))
                except json.JSONDecodeError:
                    data = None
            model_observed = _observed_model(data, output.model_usage_path)
            structured = (
                data.get("structured_output")
                if isinstance(data, dict) else None
            )
            if isinstance(structured, dict):
                conformance_refusal = self._schema_conformance_refusal(
                    structured, response_format
                )
                if conformance_refusal is None:
                    result_text = json.dumps(structured)
                    validated_object = structured
                elif is_success:
                    is_success = False
                    error_type = error_type or "schema_conformance"
                    error_message = conformance_refusal
            elif is_success:
                is_success = False
                error_type = error_type or "schema_output"
                error_message = (
                    "schema mode: CLI terminal JSON lacks an object "
                    "'structured_output' — refusing unschematized result"
                )
            api_refusal = _cli_api_error(data)
            if api_refusal is not None and not is_success:
                # The API refused the request itself (GH #486): keep the
                # CLI's message as the error AND as the stderr tail so the
                # failed attempt carries its witness; a 4xx other than 429
                # is the request's fault, not the weather's.
                status, message = api_refusal
                error_type = "api_error"
                error_message = f"API error {status or '?'}: {message}"
                if not stderr.strip():
                    stderr = error_message
            if not is_success and error_message is None:
                # Surface the CLI's own error path if configured; nothing
                # in this branch logs or returns candidate content.
                extracted_err = None
                if output.error_path and isinstance(data, dict):
                    extracted_err = extract_json_path(data, output.error_path)
                if extracted_err is None and not stdout.strip():
                    error_message = (
                        "schema mode: execution failed before structured "
                        "output"
                    )
                elif extracted_err is not None:
                    error_message = str(extracted_err)
        elif output.format == "json" and stdout.strip():
            try:
                data = _terminal_json_object(json.loads(stdout))

                # Some CLIs return exit zero for a terminal semantic refusal.
                # Opt in per profile; only a JSON boolean true is authoritative.
                if (
                    output.error_flag_path
                    and extract_json_path(data, output.error_flag_path) is True
                ):
                    is_success = False
                    error_type = error_type or "cli_error"
                    error_message = (
                        f"CLI reported an error ({output.error_flag_path})"
                    )

                # Extract result
                if output.result_path and is_success:
                    extracted = extract_json_path(data, output.result_path)
                    if extracted is not None:
                        result_text = str(extracted)

                # Extract error
                if output.error_path and not is_success:
                    extracted_err = extract_json_path(data, output.error_path)
                    if extracted_err is not None:
                        error_message = str(extracted_err)
                api_refusal = _cli_api_error(data)
                if api_refusal is not None and not is_success and error_message is None:
                    status, message = api_refusal
                    error_type = "api_error"
                    error_message = f"API error {status or '?'}: {message}"
                    if not stderr.strip():
                        stderr = error_message

                model_observed = _observed_model(data, output.model_usage_path)

                # Extract tokens
                if output.input_tokens_path:
                    if output.aggregate_tokens:
                        from marianne.utils.json_path import extract_json_path_all
                        toks = extract_json_path_all(data, output.input_tokens_path)
                        total = sum(int(t) for t in toks if isinstance(t, (int, float)))
                        if total > 0:
                            input_tokens = total
                    else:
                        tok = extract_json_path(data, output.input_tokens_path)
                        if isinstance(tok, (int, float)):
                            input_tokens = int(tok)
                if output.output_tokens_path:
                    if output.aggregate_tokens:
                        from marianne.utils.json_path import extract_json_path_all
                        toks = extract_json_path_all(data, output.output_tokens_path)
                        total = sum(int(t) for t in toks if isinstance(t, (int, float)))
                        if total > 0:
                            output_tokens = total
                    else:
                        tok = extract_json_path(data, output.output_tokens_path)
                        if isinstance(tok, (int, float)):
                            output_tokens = int(tok)
                cache_read_tokens = _extract_token_count(
                    data, output.cache_read_tokens_path, output.aggregate_tokens
                )
                cache_write_tokens = _extract_token_count(
                    data, output.cache_write_tokens_path, output.aggregate_tokens
                )

            except json.JSONDecodeError:
                _logger.warning(
                    "plugin_cli_json_parse_failed",
                    instrument=self._profile.name,
                    stdout_head=stdout[:200],
                )

        elif output.format == "jsonl" and stdout.strip():
            (
                result_text, error_message, input_tokens, output_tokens,
                cache_read_tokens, cache_write_tokens,
            ) = self._parse_jsonl(stdout, is_success)

        # ExecutionResult invariant: success=True requires exit_code 0 or None.
        # When the instrument's success_exit_codes includes non-zero codes,
        # normalize to 0 for the result (the actual code is logged above).
        normalized_exit_code = 0 if is_success and exit_code != 0 else exit_code

        # Signal-killed process: Unix returncode is -signal_number. Surface
        # the signal for diagnostics — SheetState.exit_signal, the sqlite
        # column, and the learning error hooks consume this field, and the
        # legacy backend was its only producer until the #347 strip.
        exit_signal: int | None = None
        exit_reason: ExitReason = "completed"
        if exit_code is not None and exit_code < 0:
            from marianne.core.errors.signals import get_signal_name

            exit_signal = -exit_code
            exit_reason = "killed"
            is_success = False
            if error_message is None:
                error_message = (
                    f"Process killed by {get_signal_name(exit_signal)}"
                )

        return ExecutionResult(
            success=is_success,
            stdout=result_text,
            stderr=stderr,
            duration_seconds=0.0,  # Caller sets actual duration
            exit_code=normalized_exit_code,
            exit_signal=exit_signal,
            exit_reason=exit_reason,
            rate_limited=rate_limited,
            rate_limit_wait_seconds=rate_limit_wait_seconds,
            error_type=error_type,
            error_message=error_message,
            model=self._model,
            model_observed=model_observed,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            structured_output=validated_object if is_success else None,
        )

    def _parse_jsonl(
        self,
        stdout: str,
        is_success: bool,
    ) -> tuple[str, str | None, int | None, int | None, int | None, int | None]:
        """Parse JSONL output, finding the completion event.

        Args:
            stdout: JSONL output (one JSON object per line).
            is_success: Whether the execution was successful.

        Returns:
            Tuple of (result_text, error_message, input_tokens, output_tokens,
            cache_read_tokens, cache_write_tokens).
        """
        output = self._cli.output
        result_text = stdout
        error_message: str | None = None
        input_tokens: int | None = None
        output_tokens: int | None = None
        cache_read_tokens: int | None = None
        cache_write_tokens: int | None = None

        events: list[dict[str, Any]] = []
        for line in stdout.strip().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue

        # Find completion event
        if output.completion_event_type:
            for event in events:
                event_type = event.get(output.event_type_key)
                if event_type != output.completion_event_type:
                    continue

                # Check additional filter if configured
                if output.completion_event_filter:
                    if not all(
                        event.get(k) == v
                        for k, v in output.completion_event_filter.items()
                    ):
                        continue

                # Found the completion event
                if output.result_path and is_success:
                    extracted = extract_json_path(event, output.result_path)
                    if extracted is not None:
                        result_text = str(extracted)
                if output.error_path and not is_success:
                    extracted_err = extract_json_path(event, output.error_path)
                    if extracted_err not in (None, ""):
                        error_message = str(extracted_err)
                break

        # Extract tokens from any event that has them
        for event in events:
            if output.input_tokens_path and input_tokens is None:
                tok = extract_json_path(event, output.input_tokens_path)
                if isinstance(tok, (int, float)):
                    input_tokens = int(tok)
            if output.output_tokens_path and output_tokens is None:
                tok = extract_json_path(event, output.output_tokens_path)
                if isinstance(tok, (int, float)):
                    output_tokens = int(tok)
            if output.cache_read_tokens_path and cache_read_tokens is None:
                tok = extract_json_path(event, output.cache_read_tokens_path)
                if isinstance(tok, (int, float)):
                    cache_read_tokens = int(tok)
            if output.cache_write_tokens_path and cache_write_tokens is None:
                tok = extract_json_path(event, output.cache_write_tokens_path)
                if isinstance(tok, (int, float)):
                    cache_write_tokens = int(tok)

        return (
            result_text, error_message, input_tokens, output_tokens,
            cache_read_tokens, cache_write_tokens,
        )

    def _rate_limit_scan_text(self, stdout: str, stderr: str) -> str:
        """The error-channel text that rate-limit detection reads.

        stderr, plus (for jsonl/json profiles) the terminal structured error
        record. Agent prose on stdout never joins (GH #189).
        """
        text = stderr
        # A structured-output CLI reports its quota refusal INSIDE the
        # structured stream, not on stderr: codex `--json` ends with one
        # JSONL record carrying codex_error_info "usage_limit_exceeded" and
        # exits 1 with nothing on stderr (6 Nov 2026: eight no-op passes in
        # six seconds, each retried as a plain failure, before anyone read
        # the record). For a jsonl/json profile the terminal error record is
        # part of the error channel, so its text joins the scan. Agent prose
        # in earlier records stays out (GH #189).
        output = self._cli.output
        if output is not None and output.format in ("jsonl", "json"):
            text = f"{stderr}\n{_structured_error_text(stdout)}"
        return text

    def _rate_limit_wait_seconds(self, stdout: str, stderr: str) -> float | None:
        """The wait the provider stated for a detected rate limit (GH #542).

        Parsed from the same text the detector read, so "resets 1:20pm (UTC)"
        reaches the baton instead of its 60 s default.
        """
        return _WAIT_CLASSIFIER.extract_rate_limit_wait(
            self._rate_limit_scan_text(stdout, stderr),
            reset_timezone=self._profile.reset_timezone_for(self._model),
        )

    def _check_rate_limit(
        self, stdout: str, stderr: str, *, is_success: bool = False,
    ) -> bool:
        """Check for rate limiting using profile patterns.

        GH#189: ALWAYS scan only stderr for rate limit patterns.
        Rate limit errors from CLI instruments appear on stderr or in
        structured error responses, not in the agent's work output on
        stdout. Previously, failed executions scanned stdout too, causing
        false positives when agents wrote about rate limiting (e.g.,
        building rate-limit infrastructure, documenting API behavior).
        False rate limit classification triggers the instrument fallback
        cascade, which combined with GH#188 causes job failure.

        Args:
            stdout: Standard output text (NOT scanned — contains agent work).
            stderr: Standard error text (scanned for rate limit patterns).
            is_success: Whether the execution exited with a success code.

        Returns:
            True if rate limiting was detected.
        """
        # B1 fix: if the instrument succeeded, it handled the rate limit
        # internally (e.g., gemini-cli retries 429s and logs them to stderr).
        # Marianne should not override a successful result with rate_limited.
        if is_success:
            return False

        text = self._rate_limit_scan_text(stdout, stderr)
        for pattern in self._cli.errors.rate_limit_patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                # Log what matched so we can diagnose false positives
                _logger.debug(
                    "plugin_cli_rate_limit_match",
                    instrument=self._profile.name,
                    pattern=pattern,
                    matched_text=match.group(),
                    match_start=match.start(),
                    context=text[max(0, match.start() - 80):match.end() + 80],
                    stdout_head=stdout[:500] if stdout else "",
                    stderr_head=stderr[:500] if stderr else "",
                )
                return True
        return False

    def _classify_output_errors(
        self,
        stdout: str,
        stderr: str,
        *,
        is_success: bool,
    ) -> str | None:
        """Classify error type using profile-defined patterns.

        Scans combined output for instrument-specific error patterns.
        Only runs on failure — successful executions return None.

        Pattern priority (first match wins):
        1. auth_error_patterns → "auth"
        2. unavailable_patterns → "unavailable" (GH #389: the harness
           refused to start — no provider configured, provider not found)
        3. crash_patterns → "crash"
        4. stale_patterns → "stale"
        5. timeout_patterns → "timeout"
        6. capacity_patterns → "capacity"

        Auth, unavailable and crash are checked first because they are
        non-retriable on this entry and should not be masked by retriable
        patterns. ``auth`` and ``unavailable`` both leave the entry; auth
        stays first so a credential rejection keeps its own diagnosis.

        Args:
            stdout: Standard output text.
            stderr: Standard error text.
            is_success: Whether the execution succeeded.

        Returns:
            Error type string, or None if no patterns match or execution succeeded.
        """
        if is_success:
            return None

        combined = f"{stdout}\n{stderr}"
        errors = self._cli.errors

        # Priority order: non-retriable first, then retriable
        pattern_groups: list[tuple[list[str], str]] = [
            (errors.auth_error_patterns, "auth"),
            (errors.unavailable_patterns, "unavailable"),
            (errors.crash_patterns, "crash"),
            (errors.stale_patterns, "stale"),
            (errors.timeout_patterns, "timeout"),
            (errors.capacity_patterns, "capacity"),
        ]

        for patterns, error_type in pattern_groups:
            for pattern in patterns:
                if re.search(pattern, combined, re.IGNORECASE):
                    return error_type

        return None

    async def execute(
        self,
        prompt: str,
        *,
        timeout_seconds: float | None = None,
        request: SheetRequestState | None = None,
    ) -> ExecutionResult:
        """Execute a prompt through the CLI instrument.

        Builds the command from profile config, runs it as a subprocess,
        and parses the output according to the profile's output config.

        Args:
            prompt: The prompt to execute.
            timeout_seconds: Per-execution timeout override.

        Returns:
            ExecutionResult with parsed output and metadata.
        """
        guarded_binding = request.expected_route if request is not None else None

        async def reviewed_route_refusal() -> ExecutionResult | None:
            if guarded_binding is None:
                return None
            # A CLI cannot supply the HTTP backend's server model echo. Bind
            # its observable, loaded command profile and requested model
            # before launching any subprocess; downstream must retain the
            # distinction between configured execution and server attestation.
            assert request is not None
            try:
                from marianne.instruments.loader import (
                    capture_resolved_instrument_route,
                    route_identity,
                )

                if (guarded_binding.arm != "remote"
                        or guarded_binding.kind != "cli"
                        or self._profile._source_path is None
                        or self._profile.cli is None
                        or not self._profile.cli.command.model_flag
                        or not guarded_binding.effective_provider):
                    raise ValueError("reviewed CLI route is incomplete")
                fresh = await asyncio.to_thread(
                    capture_resolved_instrument_route,
                    self._profile.name,
                    {"model": request.route_model_override,
                     "provider": request.route_provider_override},
                    now=utc_now(), arm="remote", loaded_profile=self._profile,
                )
                if (route_identity(fresh) != route_identity(guarded_binding)
                        or self._model != fresh.effective_model):
                    raise ValueError("reviewed CLI route differs from current command")
                age = (utc_now() - guarded_binding.resolved_at).total_seconds()
                if not 0 <= age <= 60:
                    raise ValueError("reviewed CLI route is outside the start window")
            except (OSError, ValueError) as exc:
                message = f"attempt_route_drift: {exc}"
                return ExecutionResult(
                    success=False, stdout="", stderr=message,
                    duration_seconds=0.0, exit_code=1,
                    error_type="attempt_route_drift", error_message=message,
                    model=self._model,
                )
            return None

        refusal = await reviewed_route_refusal()
        if refusal is not None:
            return refusal

        effective_timeout = timeout_seconds or self._profile.default_timeout_seconds
        first_output_bound = (
            self._cli.first_output_timeout_seconds
            if request is None or is_first_output_timeout_unset(
                request.first_output_timeout_seconds
            )
            else request.first_output_timeout_seconds
        )
        job_id = request.job_id if request is not None else None
        sheet_num = request.sheet_num if request is not None else None

        # Request-local per-sheet prompt state (W-F3): when a dispatch
        # resolved SheetRequestState, its preamble/extensions are the ONLY
        # ones this request may carry — the mutable slots (set by direct
        # setter users or a previous sheet before the release reset) must
        # not bleed into this prompt.
        if request is not None:
            req_preamble: str | None = request.preamble
            req_extensions: tuple[str, ...] | None = request.prompt_extensions
        else:
            req_preamble = None
            req_extensions = None

        # Opt-in structured output (CLI seat), same tri-state contract as
        # the OpenAI-compatible backend: the dispatch-resolved request
        # value wins unless UNSET; explicit None opts out of the
        # direct-setter default. The resolved value is request-local —
        # the shared pooled singleton's mutable slot is never read when a
        # request is in hand, so no concurrent sheet's schema can leak.
        response_format: dict[str, Any] | None
        if request is not None:
            requested = request.response_format
            if isinstance(requested, _ResponseFormatUnset):
                response_format = self._response_format
            else:
                response_format = requested
        else:
            response_format = self._response_format

        # GH#188: Force stdin delivery when the assembled prompt is large.
        # CLI tools crash when receiving 100KB+ prompts as positional
        # arguments. Marianne prompts routinely exceed this with
        # cadenza/prelude injection. 32KB is a conservative threshold.
        full_prompt_for_size = self._build_prompt(
            prompt, req_preamble, req_extensions
        )
        use_stdin = self._cli.command.prompt_via_stdin
        prompt_bytes = len(full_prompt_for_size.encode("utf-8"))
        if not use_stdin and prompt_bytes > 32_768:
            can_force_stdin = self._cli.command.stdin_sentinel is not None
            if can_force_stdin:
                _logger.info(
                    "plugin_cli_stdin_forced",
                    instrument=self._profile.name,
                    prompt_bytes=prompt_bytes,
                    reason="prompt exceeds 32KB safe limit for CLI arguments",
                )
                use_stdin = True
            else:
                _logger.warning(
                    "plugin_cli_stdin_not_supported_for_large_prompt",
                    instrument=self._profile.name,
                    prompt_bytes=prompt_bytes,
                    reason=(
                        "profile has no stdin sentinel; keeping prompt in "
                        "argv to avoid launching the CLI with no prompt"
                    ),
                )

        cmd = self._build_command(
            prompt, timeout_seconds=effective_timeout,
            force_stdin=use_stdin and not self._cli.command.prompt_via_stdin,
            preamble=req_preamble,
            prompt_extensions=req_extensions,
            response_format=response_format,
            effort=request.effort if request is not None else None,
            tools=request.tools if request is not None else None,
        )
        if guarded_binding is not None:
            model_flag = self._cli.command.model_flag
            assert model_flag is not None
            positions = [i for i, item in enumerate(cmd) if item == model_flag]
            if (len(positions) != 1 or positions[0] + 1 >= len(cmd)
                    or cmd[positions[0] + 1] != guarded_binding.effective_model):
                message = "attempt_route_drift: CLI command does not select reviewed model"
                return ExecutionResult(
                    success=False, stdout="", stderr=message,
                    duration_seconds=0.0, exit_code=1,
                    error_type="attempt_route_drift", error_message=message,
                    model=self._model,
                )
        env = self._scratch_env(self._build_env(), sheet_num=sheet_num)

        _logger.info(
            "plugin_cli_execute_start",
            instrument=self._profile.name,
            executable=cmd[0],
            prompt_length=len(prompt),
            timeout=effective_timeout,
            stdin_mode=use_stdin,
        )

        start_time = time.monotonic()
        stdout_data = ""
        stderr_data = ""
        exit_code: int | None = None
        exit_reason = "completed"
        spawn_error_type: str | None = None  # GH #418: typed route-unavailable cause
        returncode_at_timeout: int | None = None
        post_exit_grace_fired = False
        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        proc: asyncio.subprocess.Process | None = None
        pgid: int | None = None
        workspace_mcp_target = self._workspace_mcp_config_target()
        workspace_mcp_lock: asyncio.Lock | None = None
        workspace_mcp_lock_acquired = False
        workspace_mcp_restore: tuple[Path, bytes | None, bool, int | None] | None = None

        # Process Lifecycle Phase 1: presence of the group-aware callback is
        # our signal that we are on the baton path. When set, force
        # start_new_session=True regardless of profile so the whole
        # subprocess tree (including pytest workers) is in a killable group.
        _baton_path = self._on_process_group_spawned is not None
        _force_new_session = (
            True if _baton_path else self._cli.command.start_new_session
        )

        try:
            if workspace_mcp_target is not None:
                lock_key = workspace_mcp_target.resolve()
                workspace_mcp_lock = _MCP_WORKSPACE_CONFIG_LOCKS.setdefault(
                    lock_key,
                    asyncio.Lock(),
                )
                await workspace_mcp_lock.acquire()
                workspace_mcp_lock_acquired = True

            # Resolve executable to full path to avoid FileNotFoundError
            # in daemon contexts where asyncio's posix_spawn may fail to
            # resolve executables even though they exist on PATH.
            import shutil as _shutil
            _resolved = _shutil.which(cmd[0])
            if _resolved:
                cmd = [_resolved] + cmd[1:]
            # Every descendant of the instrument dies with the attempt: the
            # supervisor is a subreaper in the instrument's own group, so a
            # grandchild whose parent exits re-parents to it, not to init.
            # Only a RESOLVED executable is wrapped: an absent binary must
            # still surface as this spawn's FileNotFoundError (the typed
            # executable_not_found route, GH #418), not as the supervisor's
            # own exit 127.
            if self._cli.command.supervise and _resolved:
                cmd = supervised_argv(
                    cmd, io_priority=self._cli.command.io_priority,
                    max_open_files=self._cli.command.max_open_files,
                )

            # Ensure working directory exists before spawning —
            # asyncio.create_subprocess_exec raises FileNotFoundError
            # for both missing executables AND missing cwd, so we
            # must ensure cwd exists to disambiguate errors.
            if self._working_directory and not self._working_directory.exists():
                self._working_directory.mkdir(parents=True, exist_ok=True)

            if workspace_mcp_target is not None:
                workspace_mcp_restore = self._materialize_workspace_mcp_config(
                    workspace_mcp_target,
                )

            # Preparation includes an awaited workspace lock. Re-resolve the
            # exact reviewed profile and start window after that work, at the
            # actual spawn boundary rather than only at execute() entry.
            refusal = await reviewed_route_refusal()
            if refusal is not None:
                return refusal

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE if use_stdin else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self._working_directory) if self._working_directory else None,
                env=env,
                start_new_session=_force_new_session,
            )
            # GH #446: the kernel start tick is the identity; the float is
            # the non-Linux fallback (it drifts with every clock correction).
            parent_create_time, parent_start_ticks = spawn_identity(proc.pid)
            pipe_inodes: set[int] = set()
            for stream in (proc.stdout, proc.stderr):
                if not isinstance(stream, asyncio.StreamReader):
                    continue
                transport = getattr(stream, "_transport", None)
                pipe = transport.get_extra_info("pipe") if transport else None
                if pipe is not None:
                    try:
                        pipe_inodes.add(os.fstat(pipe.fileno()).st_ino)
                    except (OSError, ValueError):
                        pass

            # Capture pgid at spawn — never re-derive from proc.pid later.
            # See docs/specs/2026-04-16-process-lifecycle-design.md (Change 1).
            # Only when the child got its OWN group: without
            # start_new_session, getpgid returns OUR group, and kill-on-exit
            # would be guard-refused and hang forever awaiting a process
            # nobody killed (#376). pgid=None routes to proc.kill() instead.
            if _force_new_session and proc.pid is not None:
                try:
                    pgid = os.getpgid(proc.pid)
                except ProcessLookupError:
                    # The parent may have exited while children retain its group.
                    pgid = proc.pid

            # Daemon-own-group safety: never kill the daemon's own group.
            # If start_new_session failed or the kernel ignored it, abort
            # the spawn rather than risk killing ourselves in the finally.
            if _baton_path and pgid is not None:
                try:
                    daemon_pgid = os.getpgid(0)
                except ProcessLookupError:
                    daemon_pgid = None
                if daemon_pgid is not None and pgid == daemon_pgid:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    try:
                        await proc.wait()
                    except ProcessLookupError:
                        pass
                    raise RuntimeError(
                        f"Spawned process shares daemon pgid ({pgid}); "
                        "refusing to continue"
                    )

            # Track PID for orphan detection by the daemon's pgroup manager
            if self._on_process_spawned and proc.pid is not None:
                self._on_process_spawned(proc.pid)

            # Fire the group-aware callback (baton adapter records pid+pgid
            # in _active_pids so deregister/cancel can killpg the tree).
            if (
                self._on_process_group_spawned is not None
                and proc.pid is not None
                and pgid is not None
            ):
                self._on_process_group_spawned(proc.pid, pgid)

            # When using stdin mode, write the assembled prompt to the
            # subprocess stdin and close it to signal EOF. This must
            # happen before draining the output pipes — if the subprocess
            # waits for stdin EOF before producing output, reading stdout
            # first would deadlock.
            if use_stdin and proc.stdin is not None:
                full_prompt = self._build_prompt(
                    prompt, req_preamble, req_extensions
                )
                proc.stdin.write(self._encode_stdin_prompt(full_prompt))
                await proc.stdin.drain()
                proc.stdin.close()

            # Drain both pipes concurrently. Observe the direct parent's
            # returncode independently of pipe EOF, then bound remaining
            # reads by the profile's post-exit grace. Decode after capture.
            descendants: dict[int, DescendantIdentity] = {}

            def _capture_descendants() -> None:
                if proc.pid is not None and parent_create_time is not None:
                    descendants.update((child.pid, child)
                                       for child in snapshot_descendant_trees(
                                           proc.pid, parent_create_time,
                                           parent_start_ticks=parent_start_ticks))

            def _safe_emit(stream_name: str) -> Callable[[bytes], None]:
                callback = self._on_output

                def emit(chunk: bytes) -> None:
                    # A short-lived CLI can print its child PID and exit
                    # before the parent-exit poll gets another turn.
                    _capture_descendants()
                    if callback is None:
                        return
                    try:
                        callback(stream_name, chunk)
                    except Exception:  # noqa: BLE001 — structured logger reports plugin_cli_output_callback_failed
                        _logger.debug(
                            "plugin_cli_output_callback_failed",
                            instrument=self._profile.name,
                            stream=stream_name,
                        )

                return emit

            drains = [
                asyncio.create_task(_drain_stream(
                    proc.stdout, stdout_chunks, on_chunk=_safe_emit("stdout"),
                )),
                asyncio.create_task(_drain_stream(
                    proc.stderr, stderr_chunks, on_chunk=_safe_emit("stderr"),
                )),
            ]
            first_output_stall = False
            try:
                try:
                    exit_code = await self._wait_bounded_by_first_output(
                        proc, descendants, parent_create_time, parent_start_ticks,
                        effective_timeout, first_output_bound, stdout_chunks, stderr_chunks,
                    )
                    if parent_create_time is not None:
                        descendants.update((child.pid, child) for child in
                                           snapshot_pipe_holders(
                                               frozenset(pipe_inodes),
                                               parent_create_time,
                                           ))
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(*drains),
                            timeout=self._cli.post_exit_drain_grace_seconds,
                        )
                    except TimeoutError:
                        post_exit_grace_fired = True
                        returncode_at_timeout = exit_code
                except _FirstOutputStall:
                    # GH #434: zero bytes for first_output_timeout_seconds is a
                    # dead session at start, not thinking. End it NOW as a
                    # timeout carrying the stale marker so the classifier
                    # files it as EXECUTION_STALE (120 s retry, then fallback)
                    # instead of the whole sheet timeout reading as success
                    # for whoever played next.
                    first_output_stall = True
                    returncode_at_timeout = proc.returncode
                    _logger.warning(
                        "plugin_cli_first_output_stall",
                        instrument=self._profile.name,
                        first_output_timeout=first_output_bound,
                        timeout=effective_timeout,
                        job_id=job_id,
                        sheet_num=sheet_num,
                        returncode_at_timeout=returncode_at_timeout,
                    )
                    exit_reason = "timeout"
                except TimeoutError:
                    returncode_at_timeout = proc.returncode
                    _logger.warning(
                        "plugin_cli_timeout",
                        instrument=self._profile.name,
                        timeout=effective_timeout,
                        job_id=job_id,
                        sheet_num=sheet_num,
                        returncode_at_timeout=returncode_at_timeout,
                        stdout_bytes=sum(map(len, stdout_chunks)),
                        stderr_bytes=sum(map(len, stderr_chunks)),
                        post_exit_grace_fired=post_exit_grace_fired,
                    )
                    exit_reason = "timeout"
            finally:
                for drain in drains:
                    if not drain.done():
                        drain.cancel()
                await asyncio.gather(*drains, return_exceptions=True)
                # Kill-on-exit: clean exits are a noop unless the grace
                # expired with a surviving pipe owner. Timeouts and
                # cancellation retain SIGTERM -> grace -> SIGKILL.
                await _kill_process_group_if_alive(
                    proc, pgid, reap_exited_group=post_exit_grace_fired,
                )
                reaped = reap_descendant_trees(tuple(descendants.values()))
                _logger.info(
                    "plugin_cli_descendants_reaped",
                    instrument=self._profile.name,
                    job_id=job_id,
                    sheet_num=sheet_num,
                    signalled=reaped.signalled,
                    already_gone=reaped.already_gone,
                    skipped_identity_mismatch=reaped.skipped_identity_mismatch,
                    skipped_unsafe_group=reaped.skipped_unsafe_group,
                )
                # Decode AFTER the try so partial output survives timeout
                # and cancellation — the drain appends chunks in place
                # precisely so the cancelled gather can't discard them,
                # and a timing-out sheet's last words are the diagnostic
                # payload. exit_code stays clean-completion-only: after
                # the kill above, proc.returncode is OUR signal, not the
                # agent's exit.
                stdout_data = b"".join(stdout_chunks).decode(
                    "utf-8", errors="replace"
                )
                stderr_data = b"".join(stderr_chunks).decode(
                    "utf-8", errors="replace"
                )
                if first_output_stall:
                    # The classifier keys EXECUTION_STALE on this marker
                    # (core/errors/classifier.py, F-097); it is the only
                    # text a zero-byte session has.
                    stderr_data += (
                        f"\nStale execution: no output within "
                        f"{first_output_bound:g}s of start "
                        "(first_output_timeout_seconds, GH #434)\n"
                    )

        except FileNotFoundError:
            # After ensuring cwd exists above, this is genuinely about
            # a missing executable, not a missing working directory.
            stderr_data = f"Executable not found: {cmd[0]}"
            exit_reason = "error"
            spawn_error_type = "executable_not_found"
            _logger.error(
                "plugin_cli_executable_not_found",
                instrument=self._profile.name,
                executable=cmd[0],
            )
        except OSError as e:
            stderr_data = f"Failed to start process: {e}"
            if getattr(e, "errno", None) == errno.E2BIG:
                # The route is installed and fine; the PROMPT does not fit
                # argv (kernel per-argument cap). Say so, or status reads
                # as if the binary were missing (GH #450 gap 3).
                stderr_data = (
                    f"Failed to start process: {e} — the prompt exceeds the "
                    "kernel argv limit for a profile that passes it in argv "
                    "(prompt_via_stdin: false); use stdin delivery"
                )
            exit_reason = "error"
            spawn_error_type = "spawn_failed"
            _logger.error(
                "plugin_cli_execution_error",
                instrument=self._profile.name,
                error=str(e),
            )
        finally:
            if workspace_mcp_restore is not None:
                self._restore_workspace_mcp_config(workspace_mcp_restore)
            if workspace_mcp_lock is not None and workspace_mcp_lock_acquired:
                workspace_mcp_lock.release()

        # Untrack PID — process and children are cleaned up
        if self._on_process_exited and proc is not None and proc.pid is not None:
            self._on_process_exited(proc.pid)

        duration = time.monotonic() - start_time

        # Parse the output
        result = self._parse_output(
            stdout_data, stderr_data, exit_code=exit_code,
            response_format=response_format,
        )
        if guarded_binding is not None:
            result.model_requested = guarded_binding.effective_model

        # Override fields that _parse_output doesn't set
        result.duration_seconds = duration
        if exit_reason == "timeout":
            result.success = False
            result.exit_reason = "timeout"
        elif exit_reason == "error":
            result.success = False
            result.exit_reason = "error"
            if spawn_error_type is not None:
                # The route itself could not be reached (binary absent /
                # spawn refused). Typed so the baton's INSTRUMENT_UNAVAILABLE
                # bucket keys on this, never on stderr text (GH #418).
                result.error_type = spawn_error_type

        _logger.info(
            "plugin_cli_execute_complete",
            instrument=self._profile.name,
            job_id=job_id,
            sheet_num=sheet_num,
            returncode_at_timeout=returncode_at_timeout,
            stdout_bytes=sum(map(len, stdout_chunks)),
            stderr_bytes=sum(map(len, stderr_chunks)),
            post_exit_grace_fired=post_exit_grace_fired,
            success=result.success,
            duration=f"{duration:.2f}s",
            exit_code=exit_code,
            rate_limited=result.rate_limited,
        )

        if result.rate_limited:
            _logger.info(
                "plugin_cli_rate_limit_detected",
                instrument=self._profile.name,
                exit_code=exit_code,
                stdout_head=stdout_data[:1000] if stdout_data else "",
                stderr_head=stderr_data[:1000] if stderr_data else "",
                error_type=result.error_type,
                error_message=result.error_message,
            )

        return result

    async def health_check(self) -> bool:
        """Check if the CLI instrument is available.

        Verifies the executable exists on PATH. Does not run a test
        prompt — that would consume API quota.

        Returns:
            True if the executable is found on PATH.
        """
        executable = self._cli.command.executable
        found = shutil.which(executable) is not None

        if not found:
            _logger.warning(
                "plugin_cli_health_check_failed",
                instrument=self._profile.name,
                executable=executable,
                reason="not_on_path",
            )

        return found
