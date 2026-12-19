"""`FlooWorkspace` against a fake `floo-sandbox` SDK.

Not a substitute for a live account: `tests/test_workspace_floo_conformance.py`
runs the conformance suite when `FLOO_API_KEY` is set.
"""

from __future__ import annotations

import sys
import types
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import anyio
import pytest
from pydantic_ai.exceptions import UserError
from pydantic_ai.workspaces import (
    WorkspaceOutputLimitError,
    WorkspaceRef,
    WorkspaceTimeoutError,
    WorkspaceUnavailableError,
)

from pydantic_ai_backends.workspaces import FlooWorkspace, FlooWorkspaceBackend
from pydantic_ai_backends.workspaces._floo import _FlooSandbox
from tests.support import ctx, document


class _NotFoundError(Exception):
    pass


class _AlreadyExistsError(Exception):
    pass


class _TerminatedError(Exception):
    pass


class _Call:
    """The SDK's two forms: only the awaited `.aio` one is used here."""

    def __init__(self, function: Any) -> None:
        self.aio = function


@dataclass
class _Reader:
    text: str
    error: Exception | None = None

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.text.encode()
        if self.error is not None:
            raise self.error

    @property
    def read(self) -> _Call:
        async def read() -> str:
            return self.text

        return _Call(read)


@dataclass
class _Stdin:
    eof: bool = False

    def write_eof(self) -> None:
        self.eof = True

    @property
    def drain(self) -> _Call:
        async def drain() -> None:
            return None

        return _Call(drain)


@dataclass
class _Process:
    stdout_text: str = ""
    stderr_text: str = ""
    exit_code: int = 0
    hang: bool = False
    wait_error: Exception | None = None
    stdout_error: Exception | None = None
    stdin: _Stdin = field(default_factory=_Stdin)

    @property
    def stdout(self) -> _Reader:
        return _Reader(self.stdout_text, self.stdout_error)

    @property
    def stderr(self) -> _Reader:
        return _Reader(self.stderr_text)

    @property
    def wait(self) -> _Call:
        async def wait() -> int:
            if self.wait_error is not None:
                raise self.wait_error
            if self.hang:
                await anyio.sleep(30)
            return self.exit_code

        return _Call(wait)


@dataclass
class _Sandbox:
    object_id: str
    name: str | None = None
    finished: int | None = None
    terminated: bool = False
    execs: list[tuple[tuple[str, ...], dict[str, Any]]] = field(default_factory=list)
    response: _Process = field(default_factory=lambda: _Process(stdout_text="hi\n"))
    error: Exception | None = None
    poll_error: Exception | None = None

    @property
    def exec(self) -> _Call:
        async def exec_(*argv: str, **kwargs: Any) -> _Process:
            self.execs.append((argv, kwargs))
            if self.error is not None:
                raise self.error
            if argv == ("pwd",):
                return _Process(stdout_text="/home/floo\n")
            if any("kill -TERM" in arg for arg in argv):
                return _Process()
            return self.response

        return _Call(exec_)

    @property
    def poll(self) -> _Call:
        async def poll() -> int | None:
            if self.poll_error is not None:
                raise self.poll_error
            return self.finished

        return _Call(poll)

    @property
    def terminate(self) -> _Call:
        async def terminate() -> None:
            self.terminated = True

        return _Call(terminate)


@dataclass
class _Sdk:
    sandboxes: dict[str, _Sandbox] = field(default_factory=dict)
    created: list[dict[str, Any]] = field(default_factory=list)
    conflict_once: bool = False
    create_error: Exception | None = None

    def module(self) -> types.ModuleType:
        sdk = self

        class App:
            def __init__(self, name: str) -> None:
                self.name = name

            lookup = _Call(lambda name, create_if_missing=False: _app(name))

        async def _app(name: str) -> App:
            return App(name)

        class Sandbox:
            @staticmethod
            async def _create(app: Any, name: str | None, image: Any, timeout: int) -> _Sandbox:
                sdk.created.append(
                    {"app": app.name, "name": name, "image": image, "timeout": timeout}
                )
                if sdk.create_error is not None:
                    raise sdk.create_error
                if sdk.conflict_once:
                    sdk.conflict_once = False
                    sandbox = _Sandbox(f"sbx-{len(sdk.sandboxes)}", name=name)
                    sdk.sandboxes[sandbox.object_id] = sandbox
                    raise _AlreadyExistsError(name)
                sandbox = _Sandbox(f"sbx-{len(sdk.sandboxes)}", name=name)
                sdk.sandboxes[sandbox.object_id] = sandbox
                return sandbox

            @staticmethod
            async def _from_id(sandbox_id: str) -> _Sandbox:
                if sandbox_id not in sdk.sandboxes:
                    raise _NotFoundError(sandbox_id)
                return sdk.sandboxes[sandbox_id]

            @staticmethod
            async def _from_name(app_name: str, name: str) -> _Sandbox:
                for sandbox in sdk.sandboxes.values():
                    if sandbox.name == name:
                        return sandbox
                raise _NotFoundError(name)

            create = _Call(_create)
            from_id = _Call(_from_id)
            from_name = _Call(_from_name)

        module = types.ModuleType("floo_sandbox")
        module.App = App  # type: ignore[attr-defined]
        module.Sandbox = Sandbox  # type: ignore[attr-defined]
        module.exception = types.SimpleNamespace(  # type: ignore[attr-defined]
            NotFoundError=_NotFoundError,
            AlreadyExistsError=_AlreadyExistsError,
            SandboxTerminatedError=_TerminatedError,
        )
        return module


@pytest.fixture
def sdk(monkeypatch: pytest.MonkeyPatch) -> _Sdk:
    fake = _Sdk()
    monkeypatch.setitem(sys.modules, "floo_sandbox", fake.module())
    return fake


async def test_first_operation_creates_a_sandbox_and_runs_in_it(sdk: _Sdk) -> None:
    backend = FlooWorkspace(env={"A": "1"}).backend()
    assert backend.ref is None
    result = await backend.run(["echo", "hi"], env={"B": "2"})
    assert (result.exit_code, result.stdout) == (0, "hi\n")
    assert backend.ref == WorkspaceRef(provider="floo", id="sbx-0")
    assert await backend.working_dir() == "/home/floo"
    assert sdk.created == [
        {"app": "pydantic-ai-backend", "name": None, "image": None, "timeout": 3600}
    ]
    argv, kwargs = sdk.sandboxes["sbx-0"].execs[-1]
    assert argv[-2:] == ("echo", "hi")
    assert kwargs == {
        "text": False,
        "workdir": "/home/floo",
        "env": {"A": "1", "B": "2"},
        "timeout": None,
    }


async def test_attach_to_a_ref_and_destroy_it(sdk: _Sdk) -> None:
    sdk.sandboxes["sbx-9"] = _Sandbox("sbx-9")
    capability = FlooWorkspace()
    backend = capability.backend(WorkspaceRef(provider="floo", id="sbx-9"))
    assert (await backend.run("true", shell=True)).exit_code == 0
    await capability.destroy(WorkspaceRef(provider="floo", id="sbx-9"))
    assert sdk.sandboxes["sbx-9"].terminated
    # Already gone is fine.
    await capability.destroy(WorkspaceRef(provider="floo", id="missing"))


async def test_a_finished_or_missing_sandbox_is_unavailable(sdk: _Sdk) -> None:
    sdk.sandboxes["done"] = _Sandbox("done", finished=0)
    for sandbox_id in ("done", "missing"):
        backend = FlooWorkspace().backend(WorkspaceRef(provider="floo", id=sandbox_id))
        with pytest.raises(WorkspaceUnavailableError):
            await backend.run(["true"])


async def test_sandbox_name_attaches_or_creates(sdk: _Sdk) -> None:
    capability = FlooWorkspace(sandbox_name="conv-1")
    first = capability.backend()
    await first.run(["true"])
    second = capability.backend()
    await second.run(["true"])
    assert first.ref == second.ref == WorkspaceRef(provider="floo", id="sbx-0")
    assert len(sdk.created) == 1


async def test_sandbox_name_create_race_attaches_to_the_winner(sdk: _Sdk) -> None:
    sdk.conflict_once = True
    backend = FlooWorkspace(sandbox_name="conv-1").backend()
    await backend.run(["true"])
    assert backend.ref == WorkspaceRef(provider="floo", id="sbx-0")


async def test_timeout_and_output_limit(sdk: _Sdk) -> None:
    backend = FlooWorkspace().backend()
    await backend.run(["true"])
    sandbox = sdk.sandboxes["sbx-0"]
    sandbox.response = _Process(exit_code=-1)
    with pytest.raises(WorkspaceTimeoutError):
        await backend.run(["sleep", "9"], timeout=1.5)
    assert sandbox.execs[-1][1]["timeout"] == 2
    sandbox.response = _Process(stdout_text="x" * (10 * 1024 * 1024 + 1))
    with pytest.raises(WorkspaceOutputLimitError):
        await backend.run(["yes"])


async def test_a_hung_command_is_stopped_on_timeout(sdk: _Sdk) -> None:
    backend = FlooWorkspace().backend()
    await backend.run(["true"])
    sandbox = sdk.sandboxes["sbx-0"]
    sandbox.response = _Process(hang=True)
    with pytest.raises(WorkspaceTimeoutError):
        await backend.run(["sleep", "30"], timeout=0.05)
    assert any("kill -TERM" in arg for argv, _ in sandbox.execs for arg in argv)


async def test_a_sandbox_gone_during_a_command(sdk: _Sdk) -> None:
    backend = FlooWorkspace().backend()
    await backend.run(["true"])
    sdk.sandboxes["sbx-0"].error = _TerminatedError()
    with pytest.raises(WorkspaceUnavailableError):
        await backend.run(["true"])


def test_other_providers_and_bad_configuration(sdk: _Sdk) -> None:
    capability = FlooWorkspace()
    other = WorkspaceRef(provider="daytona", id="x")
    assert capability.get_workspace(ctx(document()), ref=other) is None
    own = WorkspaceRef(provider="floo", id="sbx-1")
    backend = capability.get_workspace(ctx(document()), ref=own)
    assert backend is not None and backend.ref == own
    with pytest.raises(ValueError, match="timeout"):
        FlooWorkspaceBackend(timeout=-1)
    with pytest.raises(ValueError, match="expected a 'floo'"):
        capability.backend(WorkspaceRef(provider="daytona", id="x"))
    with pytest.raises(UserError, match="timeout"):
        FlooWorkspace(timeout=0)
    with pytest.raises(UserError, match="defer_loading"):
        FlooWorkspace(defer_loading=True)


async def test_validation_and_cleanup_before_first_use(sdk: _Sdk) -> None:
    capability = FlooWorkspace()
    await capability.backend().purge()
    with pytest.raises(ValueError, match="expected a 'floo'"):
        await capability.destroy(WorkspaceRef(provider="other", id="sbx-1"))
    with pytest.raises(ValueError, match="argv"):
        await _FlooSandbox(_Sandbox("test"), "/work").run_command([], run_id="empty")
    assert not sdk.created


async def test_sdk_errors_during_create_and_attach_propagate(sdk: _Sdk) -> None:
    sdk.create_error = RuntimeError("quota exceeded")
    with pytest.raises(RuntimeError, match="quota exceeded"):
        await FlooWorkspace(sandbox_name="example").backend().working_dir()
    sdk.sandboxes["id"] = _Sandbox("id", poll_error=RuntimeError("poll failed"))
    with pytest.raises(RuntimeError, match="poll failed"):
        await FlooWorkspace().backend(WorkspaceRef(provider="floo", id="id")).working_dir()


async def test_command_errors_are_classified_and_cleaned_up(sdk: _Sdk) -> None:
    backend = FlooWorkspace().backend()
    await backend.working_dir()
    sandbox = sdk.sandboxes["sbx-0"]
    sandbox.error = RuntimeError("exec failed")
    with pytest.raises(RuntimeError, match="exec failed"):
        await backend.run(["true"])
    sandbox.error = None
    sandbox.response = _Process(wait_error=RuntimeError("wait failed"))
    with pytest.raises(RuntimeError, match="wait failed"):
        await backend.run(["true"])
    sandbox.response = _Process(wait_error=_TerminatedError())
    with pytest.raises(WorkspaceUnavailableError, match="went away"):
        await backend.run(["true"])
    assert sum("kill -TERM" in arg for argv, _ in sandbox.execs for arg in argv) == 2


async def test_combined_stream_limit_stops_a_running_command(sdk: _Sdk) -> None:
    sandbox = _Sandbox("test", response=_Process(stdout_text="ab", stderr_text="é", hang=True))
    with anyio.fail_after(2):
        result = await _FlooSandbox(sandbox, "/work").run_command(
            ["test"], run_id="combined", output_limit=3
        )
    assert result.output_limited and not result.timed_out and result.exit_code is None
    assert (result.stdout, result.stderr) == ("ab", "é")
    assert any("kill -TERM" in arg for argv, _ in sandbox.execs for arg in argv)


async def test_reader_failure_after_exit_does_not_report_partial_output_as_success(
    sdk: _Sdk,
) -> None:
    backend = FlooWorkspace().backend()
    await backend.working_dir()
    sandbox = sdk.sandboxes["sbx-0"]
    sandbox.response = _Process(stdout_text="partial", stdout_error=RuntimeError("stream closed"))
    with pytest.raises(RuntimeError, match="stream closed"):
        await backend.run(["true"])
    assert any("kill -TERM" in arg for argv, _ in sandbox.execs for arg in argv)
