"""Fixture setup must be proved before a failed write can look like lost retention."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic_ai.workspaces import Workspace

from benchmarks.managed_environments import persistence_acceptance as acceptance


@pytest.mark.parametrize("missing", ["home", "config"])
async def test_missing_initial_home_or_config_refuses_before_observing_idle_or_removing_container(
    monkeypatch, missing
):
    workspace = Mock(spec=Workspace)

    async def read(command):
        path = command[-1]
        failed = (missing == "home" and path == 'cat "$HOME/saved-acceptance.txt"') or (
            missing == "config" and path == 'cat "$HOME/.config/persistence-acceptance/setting"'
        )
        return SimpleNamespace(exit_code=1 if failed else 0, stdout="" if failed else "marker")

    workspace.run = AsyncMock(side_effect=read)
    desktop = Mock()
    desktop.apps = AsyncMock(return_value=[SimpleNamespace(id="xfce4-terminal")])
    desktop.perform = AsyncMock()
    monkeypatch.setattr(acceptance, "Workspace", lambda backend: workspace)
    capability = Mock()
    monkeypatch.setattr(acceptance, "SandboxdWorkspace", lambda **kwargs: capability)
    monkeypatch.setattr(acceptance, "open_sandbox_desktop", AsyncMock(return_value=desktop))
    monkeypatch.setattr(acceptance, "terminal_ready", AsyncMock())
    monkeypatch.setattr(acceptance.secrets, "token_hex", lambda length: "marker")
    monkeypatch.setattr(acceptance.asyncio, "sleep", AsyncMock())
    observe_idle = Mock(side_effect=AssertionError("idle was observed before setup was proved"))
    monkeypatch.setattr(acceptance.docker, "from_env", observe_idle)
    runner = acceptance.Acceptance.__new__(acceptance.Acceptance)
    runner.create = AsyncMock(
        return_value=SimpleNamespace(session=SimpleNamespace(session_id="qa"), token="scoped")
    )
    runner.base, runner.token, runner.prefix = "http://fixture", "service", "qa"
    runner.report = {}
    runner.remove_own_container = Mock()
    http = Mock()
    http.post = AsyncMock(return_value=Mock())

    with pytest.raises(AssertionError, match="before idle"):
        await runner._desktop_home(http)

    observe_idle.assert_not_called()
    runner.remove_own_container.assert_not_called()
    assert "desktop_initial_files_confirmed" not in runner.report
    # A successful workspace write cannot mask a missing HOME/config write.
    assert any(
        call.args[0][-1] == "cat /workspace/saved-acceptance.txt"
        for call in workspace.run.call_args_list
    )


async def test_file_readback_requires_successful_exit_and_exact_contents(monkeypatch):
    workspace = Mock(spec=Workspace)
    workspace.run = AsyncMock(return_value=SimpleNamespace(exit_code=1, stdout="marker"))
    monkeypatch.setattr(acceptance.asyncio, "sleep", AsyncMock())
    with pytest.raises(AssertionError, match="after resume"):
        await acceptance.require_desktop_files(workspace, "marker", phase="after resume")
    workspace.run.return_value = SimpleNamespace(exit_code=0, stdout="different")
    with pytest.raises(AssertionError, match="before idle"):
        await acceptance.require_desktop_files(workspace, "marker", phase="before idle")
    workspace.run.return_value = SimpleNamespace(exit_code=0, stdout="marker")
    await acceptance.require_desktop_files(workspace, "marker", phase="before idle")


async def test_terminal_readiness_refusal_does_not_type_into_an_unready_window():
    workspace = Mock(spec=Workspace)
    workspace.run = AsyncMock(return_value=SimpleNamespace(exit_code=1))
    with pytest.raises(AssertionError, match="terminal did not become ready"):
        await acceptance.terminal_ready(workspace)
    workspace.run.assert_awaited_once()
    assert workspace.run.await_args.kwargs["timeout"] == 15
    assert workspace.run.await_args.kwargs["env"] == {"DISPLAY": acceptance.DISPLAY}
