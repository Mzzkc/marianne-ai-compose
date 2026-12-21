"""Pytest fixtures for Marianne tests."""

import logging
import os
import sys
import tempfile
from collections.abc import Generator
from pathlib import Path
from unittest.mock import patch

import pytest
import structlog

from marianne.core.checkpoint import CheckpointState
from marianne.state.base import StateBackend

# The compiler under test is the one this repository PINS (the `compiler`
# submodule), never whichever copy the environment has installed. A developer
# venv with an editable install from another checkout otherwise runs the
# compile tests, and the drift gate that compares the shipped agent package
# with the generator (GH #633), against the wrong generator. It must be first
# on the path before any test module imports it, so it is set here. With the
# submodule not checked out the directory is empty and nothing is added.
_PINNED_COMPILER_SRC = Path(__file__).resolve().parents[1] / "compiler" / "src"
if (_PINNED_COMPILER_SRC / "marianne_compiler").is_dir():
    sys.path.insert(0, str(_PINNED_COMPILER_SRC))

# Interactive-mode isolation: any test that reaches a real TmuxControl with
# the DEFAULT socket (e.g. daemon-manager startup tests, whose orphan sweep
# kills mzt-* sessions) must never touch the production 'marianne' tmux
# socket — a live conductor's interactive sheets would be killed mid-flight.
# Per-process socket so xdist workers stay isolated from each other too.
os.environ.setdefault("MARIANNE_TMUX_SOCKET", f"mzt-test-{os.getpid()}")

# Auto-managed workspace isolation (#58): a loaded score that omits `workspace:`
# now auto-derives one under the workspace root (default ~/workspaces). Redirect
# that root into a per-process temp dir so the test suite never writes into the
# real ~/workspaces. setdefault honors an operator-set override.
_OWNED_WORKSPACE_ROOT = os.path.join(
    tempfile.gettempdir(), f"mzt-test-workspaces-{os.getpid()}"
)
_WE_SET_WORKSPACE_ROOT = "MARIANNE_WORKSPACE_ROOT" not in os.environ
os.environ.setdefault("MARIANNE_WORKSPACE_ROOT", _OWNED_WORKSPACE_ROOT)


def pytest_sessionfinish(
    session: pytest.Session, exitstatus: int
) -> None:
    """Remove the per-process workspace-root temp dir the suite created.

    Only cleans the dir WE set (never an operator override), and only the
    empty managed root — auto-derivation creates the root, individual tests
    own (and clean) any leaf workspaces via tmp_path. Keeps the suite from
    leaving stale /tmp artifacts across runs.
    """
    import shutil

    if _WE_SET_WORKSPACE_ROOT:
        shutil.rmtree(_OWNED_WORKSPACE_ROOT, ignore_errors=True)


@pytest.fixture(autouse=True)
def _no_venue_class_layer(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """The venue class layer is ``<cwd>/.marianne/classes.yaml``. A developer
    checkout may carry one (some venues seat GLM there); tests that reason about
    the packaged default must not see it. Tests that want a venue layer
    patch ``class_source_paths`` themselves.
    """
    from marianne.instruments import classes

    original = classes.class_source_paths
    absent = tmp_path_factory.mktemp("no-venue") / "classes.yaml"

    def isolated(*, user_path: Path | None = None, venue_path: Path | None = None):  # type: ignore[no-untyped-def]
        return original(
            user_path=user_path, venue_path=venue_path if venue_path is not None else absent,
        )

    monkeypatch.setattr(classes, "class_source_paths", isolated)


@pytest.fixture(autouse=True)
def _no_host_registry_in_doctor(monkeypatch: pytest.MonkeyPatch) -> None:
    """`mzt doctor`'s instrument-hygiene scan parses every score the host's
    conductor was ever given (GH #443). A test that invokes doctor must never
    read the developer's registry: its verdict would depend on the host and
    its walk timed out under load. Hygiene tests pass ``db_path`` themselves.
    """
    import importlib

    doctor_module = importlib.import_module("marianne.cli.commands.doctor")
    monkeypatch.setattr(
        doctor_module, "active_registry_db_path",
        lambda: Path("/nonexistent/mzt-test-registry.db"),
    )


@pytest.fixture(autouse=True)
def _no_host_rea_pool_in_doctor(monkeypatch: pytest.MonkeyPatch) -> None:
    """`mzt doctor` runs ``rea doctor --json`` for each REA entry in the
    operator's ``~/.marianne/conductor.yaml`` (GH #499). A test that invokes
    doctor must never spawn the developer's REA: the call took 33 s on a loaded
    host against a 30 s test timeout, so the suite's verdict depended on the
    machine. Only the default (operator) path is neutralised; tests that pass
    an explicit ``config_file`` or patch ``_rea_pool_entries`` are unaffected.
    """
    import importlib

    doctor_module = importlib.import_module("marianne.cli.commands.doctor")
    original = doctor_module._rea_pool_entries

    def isolated(config_file: Path | None = None) -> list[tuple[str, str]]:
        if config_file is None:
            return []
        return list(original(config_file))

    monkeypatch.setattr(doctor_module, "_rea_pool_entries", isolated)


@pytest.fixture(autouse=True)
def _no_host_claude_settings_in_doctor(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """`mzt doctor` lists the hooks in the operator's ``~/.claude/settings.json``
    (GH #536). A test must never read the developer's real settings: its verdict
    and output would depend on the host. Tests of the report pass a path.
    """
    import importlib

    doctor_module = importlib.import_module("marianne.cli.commands.doctor")
    absent = tmp_path_factory.mktemp("no-claude") / "settings.json"
    monkeypatch.setattr(doctor_module, "_claude_user_settings_path", lambda: absent)


@pytest.fixture(autouse=True)
def _no_host_conductor_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """The developer's live conductor (its PID file and socket) must not turn a
    test's simulated "not running" into "busy" (GH #455). Tests of the busy
    verdict override these two names themselves.

    Nor may a test read the developer's own registry: with no conductor the CLI
    answers from the registry file, so the default points at a file that does
    not exist. A test that wants a registry sets ``DAEMON_STATE_DB_PATH`` itself.
    """
    import marianne.cli.helpers as helpers

    monkeypatch.setattr(helpers, "live_conductor_pid", lambda: None)
    monkeypatch.setattr(helpers, "conductor_socket_present", lambda: False)
    monkeypatch.setattr(
        helpers,
        "DAEMON_STATE_DB_PATH",
        tmp_path_factory.mktemp("no-registry") / "daemon-state.db",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip playwright-marked tests when running under xdist.

    Playwright tests launch browsers and bind ports — they cannot run in
    parallel xdist workers.  The addopts ``-m 'not playwright'`` in
    pyproject.toml is the primary gate; this hook is a safety net.
    """
    if not config.pluginmanager.has_plugin("xdist"):
        return
    worker_count = config.getoption("numprocesses", default=None)
    if worker_count is None or worker_count == 0:
        return
    skip_marker = pytest.mark.skip(reason="Playwright tests cannot run under xdist")
    for item in items:
        if "playwright" in item.keywords:
            item.add_marker(skip_marker)


class MockStateBackend(StateBackend):
    """In-memory state backend for testing.

    Supports optional error simulation via should_fail_* flags
    for testing error handling paths.
    """

    def __init__(self) -> None:
        self.states: dict[str, CheckpointState] = {}
        self.should_fail_load = False
        self.should_fail_save = False
        self.should_fail_delete = False

    async def load(self, job_id: str) -> CheckpointState | None:
        if self.should_fail_load:
            raise RuntimeError("Database connection failed")
        return self.states.get(job_id)

    async def save(self, state: CheckpointState) -> None:
        if self.should_fail_save:
            raise RuntimeError("Database write failed")
        self.states[state.job_id] = state

    async def delete(self, job_id: str) -> bool:
        if self.should_fail_delete:
            raise RuntimeError("Database delete failed")
        if job_id in self.states:
            del self.states[job_id]
            return True
        return False

    async def list_jobs(self) -> list[CheckpointState]:
        return list(self.states.values())

    async def get_next_sheet(self, job_id: str) -> int | None:
        state = await self.load(job_id)
        return state.get_next_sheet() if state else None

    async def mark_sheet_status(
        self,
        job_id: str,
        sheet_num: int,
        status,
        error_message: str | None = None,
    ) -> None:
        state = await self.load(job_id)
        if state and sheet_num in state.sheets:
            state.sheets[sheet_num].status = status
            if error_message:
                state.sheets[sheet_num].error_message = error_message


@pytest.fixture
def mock_state_backend() -> MockStateBackend:
    """In-memory state backend for testing."""
    return MockStateBackend()


@pytest.fixture(autouse=True)
def reset_output_level() -> Generator[None, None, None]:
    """Reset CLI output level before and after each test.

    Prevents quiet/verbose mode from leaking between tests
    when typer callbacks set module-level state.
    """
    from marianne.cli.helpers import OutputLevel, set_output_level

    set_output_level(OutputLevel.NORMAL)
    yield
    set_output_level(OutputLevel.NORMAL)


@pytest.fixture(autouse=True)
def reset_logging_state() -> Generator[None, None, None]:
    """Reset logging state before and after each test.

    This ensures test isolation for logging configuration.
    """
    # Import helpers module directly for access to internal state
    from marianne.cli import helpers as cli_helpers

    # Store original state from the CliLoggingConfig dataclass
    cfg = cli_helpers._log_config
    original_configured = cfg.configured
    original_log_level = cfg.level
    original_log_file = cfg.file
    original_log_format = cfg.format

    # Reset state before test
    cfg.configured = False
    cfg.level = "INFO"
    cfg.file = None
    cfg.format = "console"

    # Reset structlog to default state
    structlog.reset_defaults()

    # Clear all handlers from root logger
    root_logger = logging.getLogger()
    original_handlers = root_logger.handlers[:]
    for handler in original_handlers:
        root_logger.removeHandler(handler)

    yield

    # Restore state after test
    cfg.configured = original_configured
    cfg.level = original_log_level
    cfg.file = original_log_file
    cfg.format = original_log_format

    # Restore original handlers
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)
    for handler in original_handlers:
        root_logger.addHandler(handler)


@pytest.fixture(autouse=True)
def reset_global_learning_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> Generator[None, None, None]:
    """Reset the global learning store singleton before each test.

    This prevents test isolation issues where one test's use of get_global_store()
    pollutes the singleton cache for subsequent tests. Each test should get a fresh
    singleton state.

    Fixes F-527: Test isolation gaps in test_global_learning.py where tests fail
    in full suite due to global singleton state pollution but pass in isolation.
    """
    # A fresh singleton still opens the host's persistent database unless its
    # default path is isolated too. Manager completion promotes patterns and
    # dispatch reads them: host data can block these integration tests, and
    # test outcomes must never be written into the developer's learning store.
    import marianne.daemon.learning_hub as hub_module
    import marianne.learning.store as store_module
    import marianne.learning.store.base as base_module

    isolated_db = tmp_path / "global-learning.db"
    # These are the only two modules that read DEFAULT_GLOBAL_STORE_PATH at
    # call time (learning/store/base.py and daemon/learning_hub.py); a third
    # such reader would need its own setattr here or it would silently keep
    # hitting the host database.
    monkeypatch.setattr(base_module, "DEFAULT_GLOBAL_STORE_PATH", isolated_db)
    monkeypatch.setattr(hub_module, "DEFAULT_GLOBAL_STORE_PATH", isolated_db)

    # Explicit db_path arguments remain untouched; multiple managers within
    # one test share this real database so restart/persistence coverage holds.
    # Reset to None before test
    store_module._global_store = None

    yield

    # Reset to None after test to ensure cleanup
    store_module._global_store = None


@pytest.fixture(autouse=True)
def reset_clone_name() -> Generator[None, None, None]:
    """Reset conductor clone name before and after each test.

    Prevents clone state from leaking between tests when tests call
    set_clone_name() and crash before cleanup. Without this, subsequent
    tests that call is_clone_active() inherit stale clone state, causing
    unexpected code path changes (e.g. DaemonConfig re-validation).
    """
    from marianne.daemon.clone import set_clone_name

    set_clone_name(None)
    yield
    set_clone_name(None)


@pytest.fixture(autouse=True)
def no_daemon_detection() -> Generator[None, None, None]:
    """Prevent dashboard tests from connecting to a real daemon.

    The dashboard's ``_create_daemon_client()`` constructs a DaemonClient
    pointed at the conductor's Unix socket. Patching it globally ensures
    tests don't accidentally connect to a running conductor.

    Note: CLI commands that use ``try_daemon_route()`` from
    ``marianne.daemon.detect`` are NOT affected by this fixture -- those
    tests mock ``try_daemon_route`` directly where needed.
    """
    with patch(
        "marianne.dashboard.app._create_daemon_client",
        return_value=None,
    ):
        yield


@pytest.fixture
def temp_workspace(tmp_path: Path) -> Path:
    """Create a temporary workspace directory."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace


@pytest.fixture
def sample_config_dict() -> dict:
    """Return a sample job configuration dictionary."""
    return {
        "name": "test-job",
        "description": "Test job for unit tests",
        "instrument": "claude-code",
        "sheet": {
            "size": 10,
            "total_items": 30,
        },
        "prompt": {
            "template": "Process sheet {{ sheet_num }} of {{ total_sheets }}.",
        },
        "retry": {
            "max_retries": 2,
        },
        "validations": [
            {
                "type": "file_exists",
                "path": "{workspace}/output-{sheet_num}.txt",
                "description": "Output file exists",
            },
        ],
    }


@pytest.fixture
def sample_yaml_config(tmp_path: Path, sample_config_dict: dict) -> Path:
    """Create a sample YAML config file."""
    import yaml

    config_path = tmp_path / "test-config.yaml"
    with open(config_path, "w") as f:
        yaml.dump(sample_config_dict, f)
    return config_path
