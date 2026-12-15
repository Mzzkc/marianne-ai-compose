"""Pytest must refuse the production tmux socket before any subprocess (#629)."""

from unittest.mock import Mock

import pytest

from marianne.execution.instruments.interactive.tmux import (
    TmuxControl,
    kill_sessions_with_prefix_sync,
)


@pytest.mark.parametrize("mode", ["explicit", "missing", "environment", "sync"])
def test_real_tmux_default_socket_is_refused(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    # Even a failing baseline cannot issue a command to the production socket.
    run = Mock(return_value=Mock(returncode=1))
    monkeypatch.setattr("subprocess.run", run)
    monkeypatch.delenv("MARIANNE_TMUX_SOCKET", raising=False)
    if mode == "environment":
        monkeypatch.setenv("MARIANNE_TMUX_SOCKET", "marianne")
    with pytest.raises(pytest.fail.Exception, match="MARIANNE_TMUX_SOCKET"):
        if mode == "sync":
            kill_sessions_with_prefix_sync("mzt-")
        else:
            TmuxControl("marianne" if mode == "explicit" else None)
    run.assert_not_called()
