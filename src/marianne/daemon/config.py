"""Configuration models for the Marianne conductor (daemon).

Defines Pydantic v2 models for daemon-specific settings: socket configuration,
resource limits, concurrency controls, and state backend selection.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from marianne.core.config.execution import PreflightConfig
from marianne.core.constants import DAEMON_STATE_DB_PATH
from marianne.core.logging import resolve_daemon_log_path, resolve_daemon_log_root
from marianne.daemon.keyring_config import KeyringConfig
from marianne.daemon.profiler.models import ProfilerConfig
from marianne.memory.backends.cam import CamBackendConfig
from marianne.memory.errors import MemoryBackendError


class McpServerEntry(BaseModel):
    """A single MCP server in the shared pool.

    For ``transport: stdio``, the conductor starts the command and exposes it
    through a multiplexed Unix socket bridge at ``socket``. For other transport
    values, the manager only owns process lifecycle.
    """

    model_config = ConfigDict(extra="forbid")

    command: str = Field(
        description="Command to start the MCP server process",
    )
    transport: str = Field(
        default="stdio",
        description="Transport protocol: stdio (proxied to socket), sse, http",
    )
    socket: str = Field(
        description="Unix socket path for proxying this server to agents",
    )
    restart_policy: Literal["on-failure", "always", "never"] = Field(
        default="on-failure",
        description="When to restart: 'on-failure', 'always', 'never'",
    )
    framing: str = Field(
        default="newline",
        description="Upstream stdio JSON-RPC framing: newline or content-length",
    )


class McpPoolConfig(BaseModel):
    """Shared MCP server pool managed by the conductor.

    One process per MCP server type, shared across agents. Stdio servers are
    proxied behind multiplexed Unix sockets with JSON-RPC request-id rewriting.

    Example YAML::

        mcp_pool:
          servers:
            github:
              command: "github-mcp-server"
              socket: "/tmp/mzt/mcp/github.sock"
            filesystem:
              command: "fs-mcp-server"
              socket: "/tmp/mzt/mcp/filesystem.sock"
    """

    model_config = ConfigDict(extra="forbid")

    servers: dict[str, McpServerEntry] = Field(
        default_factory=dict,
        description="Named MCP server entries in the shared pool",
    )


class ResourceLimitConfig(BaseModel):
    """Resource constraints for the daemon process.

    Prevents runaway resource consumption by capping memory, processes,
    and API call rates at the daemon level.
    """

    model_config = ConfigDict(extra="forbid")

    max_memory_mb: int = Field(
        default=8192,
        ge=512,
        description="Maximum RSS memory in MB before daemon triggers backpressure",
    )
    max_processes: int = Field(
        default=50,
        ge=5,
        description="Maximum child processes (backends + validation commands)",
    )
    max_api_calls_per_minute: int = Field(
        default=60,
        ge=1,
        description="Global rate limit for API calls across all jobs. "
        "NOT YET ENFORCED — rate limiting currently works through "
        "externally-reported events via RateLimitCoordinator. "
        "Setting a non-default value will log a warning at startup.",
    )

    @model_validator(mode="after")
    def _reject_unimplemented_overrides(self) -> ResourceLimitConfig:
        """Reject reserved fields set to non-default values."""
        if self.max_api_calls_per_minute != 60:
            raise ValueError(
                f"ResourceLimitConfig.max_api_calls_per_minute={self.max_api_calls_per_minute} "
                "is not yet enforced. Rate limiting currently works through externally-reported "
                "events via RateLimitCoordinator. Remove this override or use the default (60)."
            )
        return self


def mzt_runtime_dir() -> Path:
    """Directory for mzt runtime artifacts: socket, PID file, clone files.

    #227: ``~/.config/mzt`` — durable across reboots (unlike /tmp) and
    consistent with standard tooling conventions. Single source of truth;
    everything that places a runtime artifact derives from this.
    """
    return Path.home() / ".config" / "mzt"


# #227 transitional legacy paths: a conductor started before the move still
# serves on these. Client-side resolvers (detect._resolve_socket_path,
# process._resolve_live_pid_file) probe them ONLY when the new default is
# absent, so a live pre-move conductor stays reachable and `mzt start`
# cannot spawn a second conductor beside it. The probe self-eliminates once
# the conductor restarts on the new paths; remove these after that.
LEGACY_SOCKET_PATH = Path("/tmp/marianne.sock")
LEGACY_PID_PATH = Path("/tmp/marianne.pid")


class SocketConfig(BaseModel):
    """Unix domain socket configuration for daemon IPC.

    Uses Unix sockets (not TCP) for security — no network exposure.
    The socket file is created on daemon start and removed on clean shutdown.
    """

    model_config = ConfigDict(extra="forbid")

    path: Path = Field(
        default_factory=lambda: mzt_runtime_dir() / "mzt.sock",
        description="Unix domain socket path for client-daemon communication",
    )
    permissions: int = Field(
        default=0o660,
        ge=0,
        le=0o777,
        description="File permissions for the socket (octal). "
        "0o660 = owner+group read/write, no world access.",
    )
    backlog: int = Field(
        default=128,
        ge=1,
        description="Maximum pending connections in the socket listen queue; the kernel "
        "caps it at net.core.somaxconn. The queue only drains on the conductor's event "
        "loop, so while the loop is blocked on disk every CLI read parks a connection "
        "here. A queue that fills makes each read report the conductor busy (GH #455); "
        "keep it well above the number of concurrent readers.",
    )
    max_connections: int = Field(
        default=500, ge=1,
        description="Maximum admitted IPC connections; excess clients receive an overload error",
    )
    max_concurrent_requests: int = Field(
        default=50, ge=1,
        description="Maximum concurrent short IPC requests, excluding long-lived streams",
    )
    max_streams: int = Field(
        default=50, ge=1,
        description="Maximum concurrent IPC stream subscriptions",
    )
    request_timeout: float = Field(
        default=300.0, gt=0,
        description="Seconds allowed for a short IPC handler, excluding long-lived streams",
    )
    write_timeout: float = Field(
        default=10.0, gt=0,
        description="Seconds allowed for IPC response backpressure before closing the connection",
    )
    enforce_peer_uid: bool = Field(
        default=True,
        description=(
            "Reject IPC connections from peers whose UID differs from the "
            "conductor's effective UID. Defense-in-depth over socket file "
            "permissions (0o660 admits the owning group); disable only "
            "when a cross-UID client is explicitly required."
        ),
    )


class OrchestraConfig(BaseModel):
    """The orchestra view: a public-safe, replayable timeline of the fleet (GH #468)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        default=True,
        description="Project conductor events into the orchestra timeline and serve "
        "them over IPC (daemon.orchestra.snapshot / daemon.orchestra.stream).",
    )
    persist: bool = Field(
        default=True,
        description="Append each projected event to <directory>/<YYYY-MM-DD>.jsonl so a "
        "day can be replayed. Off keeps the live view only.",
    )
    directory: Path = Field(
        default=Path("~/.marianne/orchestra"),
        description="Directory for the daily orchestra JSONL files.",
    )
    ring_size: int = Field(
        default=2000,
        ge=100,
        description="Projected events kept in memory for late-joining viewers.",
    )
    keep_ended_seconds: float = Field(
        default=1800.0,
        ge=0.0,
        description="How long an ended score stays in the fleet snapshot after it ends.",
    )


class ObserverConfig(BaseModel):
    """Configuration for the job observer and event bus."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        default=True,
        description="Enable event bus and observer infrastructure.",
    )
    watch_interval_seconds: float = Field(
        default=2.0,
        ge=0.5,
        description="Interval between observer filesystem checks.",
    )
    snapshot_ttl_hours: int = Field(
        default=168,
        ge=1,
        description="Hours to keep completion snapshots (default 1 week).",
    )
    max_queue_size: int = Field(
        default=1000,
        ge=100,
        description="Maximum events per subscriber before drop-oldest.",
    )
    persist_events: bool = Field(
        default=True,
        description="Persist observer events to per-job JSONL timeline files.",
    )
    exclude_patterns: list[str] = Field(
        default=[".git/", "__pycache__/", "node_modules/", ".venv/", "*.pyc"],
        description=(
            "Glob patterns for filesystem paths to exclude from observation. The "
            "recorder's own .marianne-observer.jsonl and the .marianne/ and "
            ".marianne-scratch/ bookkeeping directories are always excluded."
        ),
    )
    coalesce_window_seconds: float = Field(
        default=2.0,
        ge=0.0,
        description="Window in seconds to coalesce rapid filesystem events.",
    )
    max_timeline_bytes: int = Field(
        default=10_485_760,
        ge=4096,
        description="Maximum size in bytes for per-job JSONL timeline files.",
    )


class DaemonLoggingConfig(BaseModel):
    """Conductor-owned logging root and rotation policy.

    The conductor writes its durable event log under ``root``. Legacy
    ``DaemonConfig.log_file`` is accepted as compatibility input, but is
    normalized into this model so the path contract has one authority.
    """

    model_config = ConfigDict(extra="forbid")

    root: Path = Field(
        default_factory=resolve_daemon_log_root,
        description="Directory where the conductor stores Marianne logs. "
        "Tilde is expanded at validation time.",
    )
    event_log_name: str = Field(
        default="conductor.log",
        min_length=1,
        description="File name for the primary conductor event log under root.",
    )
    max_file_size_mb: int = Field(
        default=50,
        gt=0,
        le=1000,
        description="Maximum event log size in MB before rotation.",
    )
    backup_count: int = Field(
        default=5,
        ge=0,
        le=100,
        description="Number of rotated conductor event logs to keep.",
    )
    compress: bool = Field(
        default=True,
        description="Compress rotated conductor event logs with gzip.",
    )
    retention_days: int = Field(
        default=14,
        ge=1,
        le=3650,
        description="Retention window for managed log cleanup. "
        "A later cleanup pass consumes this policy.",
    )

    @field_validator("root", mode="before")
    @classmethod
    def _expand_root(cls, value: Path | str) -> Path:
        return resolve_daemon_log_root(value)

    @field_validator("event_log_name")
    @classmethod
    def _single_file_name(cls, value: str) -> str:
        if Path(value).name != value:
            raise ValueError("event_log_name must be a single file name")
        return value

    @property
    def event_log_path(self) -> Path:
        """Resolved primary conductor event log path."""
        return resolve_daemon_log_path(self.root, self.event_log_name)


# Instrument name used for semantic analysis when the user does not set
# ``learning.backend`` explicitly. Resolved via the instrument registry's
# profile loader.
_DEFAULT_SEMANTIC_INSTRUMENT: str = "claude-code"


class SemanticLearningConfig(BaseModel):
    """Configuration for conductor-level semantic learning via LLM.

    Controls how the conductor analyzes sheet completions using an LLM
    to produce semantic insights stored in the learning database.

    Analysis runs through the instrument plugin system — any registered
    instrument profile can power semantic analysis.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        default=True,
        description="Enable semantic learning. When True, the conductor "
        "analyzes sheet completions via LLM to produce learning insights.",
    )
    instrument: str = Field(
        default=_DEFAULT_SEMANTIC_INSTRUMENT,
        min_length=1,
        description="Instrument profile name for semantic-analysis LLM calls "
        "(any registered instrument: claude-code, opencode, ollama, ...).",
    )
    model: str | None = Field(
        default=None,
        description="Model override for semantic analysis. None uses the "
        "instrument profile's default model.",
    )
    timeout_seconds: float = Field(
        default=120.0,
        gt=0,
        description="Per-analysis LLM call timeout (also bounds the "
        "shutdown drain wait).",
    )
    analyze_on: list[Literal["success", "failure"]] = Field(
        default=["success", "failure"],
        description="Which sheet outcomes to analyze. "
        "Options: 'success', 'failure', or both.",
    )
    max_concurrent_analyses: int = Field(
        default=3,
        ge=1,
        le=20,
        description="Maximum concurrent LLM analysis tasks. "
        "Controls API cost and system load.",
    )
    entropy_threshold: float = Field(
        default=0.1,
        ge=0.0,
        le=1.0,
        description="Entropy threshold for triggering diversity injection. "
        "When pattern diversity index drops below this value, the learning "
        "system automatically boosts exploration budget to escape local optima. "
        "Default 0.1 (10% of max entropy) catches severe pattern collapse.",
    )
    exploration_budget: float = Field(
        default=0.15,
        ge=0.05,
        le=0.50,
        description="Exploration budget boost amount when entropy response triggers. "
        "This percentage of pattern applications will use random selection "
        "instead of highest-effectiveness to inject diversity. "
        "Default 0.15 (15%) balances exploration vs exploitation.",
    )
    entropy_check_interval_seconds: float = Field(
        default=3600.0,
        ge=60.0,
        description="Interval between entropy checks in seconds. "
        "Entropy is also checked after every 10 completed jobs. "
        "Default 3600s (1 hour) prevents excessive checking overhead.",
    )

    @field_validator("analyze_on")
    @classmethod
    def _validate_analyze_on(
        cls, v: list[Literal["success", "failure"]],
    ) -> list[Literal["success", "failure"]]:
        """Ensure analyze_on is non-empty and has no duplicates."""
        if not v:
            raise ValueError("analyze_on must contain at least one value")
        if len(v) != len(set(v)):
            raise ValueError("analyze_on must not contain duplicates")
        return v


class HotReloadConfig(BaseModel):
    """Opt-in file watcher for conductor config + instrument profiles (#408).

    When enabled, the conductor polls the config file and the instrument
    profile source directories for content changes and applies them through
    the same reload path as SIGHUP / ``mzt conductor reload`` — no restart.
    Reloads themselves are always available (SIGHUP, IPC) regardless of
    this setting; the watcher only automates the trigger.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        default=True,
        description="Watch the config file and instrument profile directories "
        "for changes and hot-apply them without a conductor restart.",
    )
    debounce_seconds: float = Field(
        default=2.0,
        ge=0.1,
        description="Settle window after a detected change before the reload "
        "fires. Coalesces editor atomic-rename saves and multi-file writes.",
    )


#: A named memory endpoint: lowercase, digits and hyphens (same grammar as an attachment name).
MEMORY_ENDPOINT_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
DEFAULT_MEMORY_ENDPOINT = "default"


class CamEndpointConfig(BaseModel):
    """One CAM server the operator lets scores reach, by name.

    Scores never carry an address or a credential: a ``system: cam`` attachment names one of
    these endpoints (``settings: {endpoint: <name>}``, default ``default``) and nothing else
    about the connection. The address and the key source live only here, in the operator's
    conductor configuration. ``api_key_env`` and ``api_key_file`` hold a NAME or a PATH, never
    the key.
    """

    model_config = ConfigDict(extra="forbid")

    base_url: str = Field(
        description="CAM's HTTP address. `http://127.0.0.1:<port>` or `http://localhost:<port>`; "
        "any other host needs `allow_remote: true` and `https://`.",
    )
    api_key_env: str | None = Field(
        default=None,
        description="NAME of an environment variable in the conductor's environment that holds "
        "the CAM API key. Exactly one of `api_key_env` and `api_key_file`.",
    )
    api_key_file: Path | None = Field(
        default=None,
        description="Path of a file readable by the conductor that holds the CAM API key. "
        "Exactly one of `api_key_env` and `api_key_file`.",
    )
    allow_remote: bool = Field(
        default=False,
        description="Permit a non-loopback host (https only).",
    )
    timeout_seconds: float = Field(
        default=10.0, gt=0, le=3600,
        description="Per-request ceiling; each request also stops at the call deadline.",
    )

    @model_validator(mode="after")
    def _build_client_config(self) -> CamEndpointConfig:
        # Reuse the backend's own checks (loopback rule, https, one key source, no URL
        # credentials). Does no I/O and reads neither the variable nor the file.
        try:
            CamBackendConfig(**self.as_settings())
        except MemoryBackendError as exc:
            raise ValueError(f"{exc.detail} ({exc.remedy})" if exc.remedy else exc.detail) from None
        return self

    def as_settings(self) -> dict[str, Any]:
        """The mapping ``cam_backend_factory`` takes (names and paths only)."""
        out: dict[str, Any] = {
            "base_url": self.base_url,
            "allow_remote": self.allow_remote,
            "timeout_seconds": self.timeout_seconds,
        }
        if self.api_key_env:
            out["api_key_env"] = self.api_key_env
        if self.api_key_file:
            out["api_key_file"] = str(self.api_key_file.expanduser())
        return out


class MemoryBackendsConfig(BaseModel):
    """Operator-side memory backend endpoints, keyed by the name a score uses."""

    model_config = ConfigDict(extra="forbid")

    cam: dict[str, CamEndpointConfig] = Field(
        default_factory=dict,
        description="Named CAM endpoints. A score's `system: cam` attachment picks one with "
        "`settings: {endpoint: <name>}` (default name `default`); it cannot supply an address "
        "or a credential itself.",
    )

    @field_validator("cam")
    @classmethod
    def _endpoint_names(cls, v: dict[str, CamEndpointConfig]) -> dict[str, CamEndpointConfig]:
        for name in v:
            if not MEMORY_ENDPOINT_NAME.match(name):
                raise ValueError(
                    f"memory_backends.cam endpoint name {name!r} must match "
                    f"{MEMORY_ENDPOINT_NAME.pattern}"
                )
        return v


class DaemonConfig(BaseModel):
    """Top-level configuration for the Marianne conductor.

    Controls socket binding, PID file location, concurrency limits,
    resource constraints, and state backend selection. Follows the
    same Field() conventions as marianne.core.config.
    """

    model_config = ConfigDict(extra="forbid")

    socket: SocketConfig = Field(
        default_factory=SocketConfig,
        description="Unix domain socket configuration for IPC",
    )
    pid_file: Path = Field(
        default_factory=lambda: mzt_runtime_dir() / "mzt.pid",
        description="PID file for daemon process management. "
        "Used to detect already-running daemons and for signal delivery.",
    )
    max_concurrent_jobs: int = Field(
        default=15,
        ge=1,
        le=50,
        description="Maximum jobs executing simultaneously. "
        "Each job runs as an asyncio.Task in the daemon event loop.",
    )
    max_concurrent_sheets: int = Field(
        default=25,
        ge=1,
        le=100,
        description="Global ceiling on concurrent sheet executions across all jobs. "
        "Bounds the total number of instrument processes the conductor runs "
        "simultaneously, regardless of per-model or per-instrument limits. "
        "Per-model limits (from instrument profiles) control distribution "
        "within this ceiling.",
    )
    resource_limits: ResourceLimitConfig = Field(
        default_factory=ResourceLimitConfig,
        description="Resource constraints for the daemon process",
    )
    state_backend_type: Literal["sqlite"] = Field(
        default="sqlite",
        description="Reserved — will enable persistent daemon state in a future "
        "release. Currently frozen to 'sqlite'; changing has no effect. "
        "Setting a non-default value will log a warning at startup.",
    )
    state_db_path: Path = Field(
        default=DAEMON_STATE_DB_PATH,
        description="SQLite path for durable daemon state, including job registry, "
        "recurring schedules, and checkpoints. Tilde is expanded at runtime.",
    )
    snapshot_dir: Path | None = Field(
        default=None,
        description="Directory for completion snapshots (one sub-directory per job). "
        "Defaults to a `snapshots/` directory beside `state_db_path`, so a test "
        "or clone that isolates its state database isolates its snapshots too "
        "(GH #432). Tilde is expanded at runtime.",
    )

    @property
    def resolved_snapshot_dir(self) -> Path:
        """Where completion snapshots live: `snapshot_dir` or beside the state DB."""
        if self.snapshot_dir is not None:
            return Path(self.snapshot_dir).expanduser()
        return Path(self.state_db_path).expanduser().parent / "snapshots"
    log_level: Literal["debug", "info", "warning", "error"] = Field(
        default="info",
        description="Minimum log level for daemon structlog output.",
    )
    logging: DaemonLoggingConfig = Field(
        default_factory=DaemonLoggingConfig,
        description="Conductor-owned logging root, event log, and rotation policy.",
    )
    log_file: Path | None = Field(
        default=None,
        description="Compatibility alias for logging.root + logging.event_log_name. "
        "If supplied, it is normalized into logging and then derived from it.",
    )
    job_timeout_seconds: float = Field(
        default=86400.0,
        ge=60.0,
        description="Maximum accumulated RUNNING time for a single job. "
        "Time spent PAUSED, holding a FERMATA for a composer, across conductor "
        "downtime (GH #504), or (one-shot jobs) with nothing to do until a rate "
        "limit ends (GH #641) is not charged; a job whose RUNNING time exceeds the "
        "limit is cancelled with FAILED status and the reason 'timed_out'. "
        "Default is 24 hours (86400s). Set higher for known long-running jobs.",
    )
    shutdown_timeout_seconds: float = Field(
        default=300.0,
        ge=10.0,
        description=(
            "Max seconds to wait for RUNNING jobs during graceful shutdown. A job "
            "paused at a sheet boundary does not hold it: its in-flight sheet is "
            "ended at once and re-runs on resume (GH #476)."
        ),
    )
    monitor_interval_seconds: float = Field(
        default=15.0,
        ge=5.0,
        description="Interval between resource monitor checks",
    )
    max_job_history: int = Field(
        default=1000,
        ge=10,
        description="Maximum completed/failed/cancelled jobs to keep in memory. "
        "Oldest terminal jobs are evicted when the limit is reached.",
    )
    default_thinking_method: str | None = Field(
        default=None,
        description="Default thinking methodology directive injected into prompts "
        "for all jobs managed by this conductor. Individual jobs can override "
        "this via their own prompt.thinking_method setting. "
        "Example: 'Use structured reasoning with explicit step numbering.'",
    )
    observer: ObserverConfig = Field(
        default_factory=ObserverConfig,
        description="Observer and event bus configuration.",
    )
    orchestra: OrchestraConfig = Field(
        default_factory=OrchestraConfig,
        description="Orchestra view: public-safe fleet timeline, live and replayable.",
    )
    learning: SemanticLearningConfig = Field(
        default_factory=SemanticLearningConfig,
        description="Semantic learning configuration for LLM-based analysis "
        "of sheet completions.",
    )
    profiler: ProfilerConfig = Field(
        default_factory=ProfilerConfig,
        description="System profiler configuration for resource monitoring, "
        "anomaly detection, and correlation analysis.",
    )
    preflight: PreflightConfig = Field(
        default_factory=PreflightConfig,
        description="Pre-flight prompt analysis thresholds. "
        "Controls when prompts are warned or rejected based on estimated token count. "
        "Set higher for large-context instruments (1M+ context windows).",
    )
    config_file: Path | None = Field(
        default=None,
        description="Path to the YAML config file this config was loaded from. "
        "Set automatically by _load_config(); used by SIGHUP reload to "
        "know which file to re-read.",
    )

    mcp_pool: McpPoolConfig = Field(
        default_factory=McpPoolConfig,
        description="Shared MCP server pool configuration. "
        "The conductor manages a pool of MCP server processes as shared "
        "infrastructure. Agents declare access per technique config; "
        "the conductor only forwards sockets for declared techniques.",
    )
    keyring: KeyringConfig = Field(
        default_factory=KeyringConfig,
        description="API key keyring with rotation. "
        "Per-instrument key management with least-recently-rate-limited "
        "or round-robin rotation policies. Keys are paths to files in "
        "$SECRETS_DIR/, never stored in config.",
    )
    memory_backends: MemoryBackendsConfig = Field(
        default_factory=MemoryBackendsConfig,
        description="Operator-side memory backend endpoints (CAM servers by name). Scores "
        "name an endpoint; the address and key source are only ever set here. Read at "
        "conductor start and on every config reload (#573): a reload replaces the whole "
        "endpoint table.",
    )
    hot_reload: HotReloadConfig = Field(
        default_factory=HotReloadConfig,
        description="Opt-in watcher that hot-applies config and instrument "
        "profile changes without a conductor restart (#408).",
    )

    @model_validator(mode="after")
    def _normalize_logging_alias(self) -> DaemonConfig:
        """Normalize legacy log_file into the daemon-owned logging model."""
        if self.log_file is not None:
            legacy_path = Path(self.log_file).expanduser()
            self.logging = self.logging.model_copy(
                update={
                    "root": legacy_path.parent,
                    "event_log_name": legacy_path.name,
                }
            )
        self.log_file = self.logging.event_log_path
        return self
