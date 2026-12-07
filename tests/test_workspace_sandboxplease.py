"""`SandboxPleaseWorkspace` against a fake SandboxPlease client.

The real SDK is installed; only its `AsyncSandboxPlease` is replaced, so the
error types are SandboxPlease's own. Not a substitute for a live account:
`tests/test_workspace_sandboxplease_conformance.py` runs the conformance suite
when `SANDBOXPLEASE_API_KEY` is set.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import anyio
import pytest
import sandboxplease
from pydantic_ai.exceptions import UserError
from pydantic_ai.workspaces import (
    WorkspaceOutputLimitError,
    WorkspaceRef,
    WorkspaceTimeoutError,
    WorkspaceUnavailableError,
)

from pydantic_ai_backends._limits import MAX_RUN_OUTPUT_BYTES
from pydantic_ai_backends.backends._runner import PARTIAL_OUTPUT_BYTES, STOPPER
from pydantic_ai_backends.workspaces import (
    SandboxPleaseWorkspace,
    SandboxPleaseWorkspaceBackend,
    _sandboxplease,
)

Callback = Callable[[str], object]


@dataclass
class _Answer:
    stdout: str = ""
    stderr: str = ""
    exit_code: int = 0
    chunks: list[tuple[str, str]] = field(default_factory=list)
    """Streamed before the answer, as `("stdout" | "stderr", data)`."""
    hang: bool = False
    error: Exception | None = None


@dataclass
class _Files:
    written: dict[str, str] = field(default_factory=dict)

    async def write(self, path: str, content: str) -> None:
        self.written[path] = content


class _Sandbox:
    def __init__(self, sandbox_id: str, status: str = "running") -> None:
        self.id = sandbox_id
        self.status = status
        self.resumed = 0
        self.files = _Files()
        self.commands: list[str] = []
        self.stoppers: list[str] = []
        self.answer = _Answer()

    async def exec(
        self,
        cmd: str,
        *,
        check: bool = False,
        on_stdout: Callback | None = None,
        on_stderr: Callback | None = None,
    ) -> sandboxplease.ExecResult:
        if cmd == "pwd -P":
            return sandboxplease.ExecResult("/home/user\n", "", 0)
        if STOPPER in cmd:
            self.stoppers.append(cmd)
            raise RuntimeError("a failing stop must not matter")
        self.commands.append(cmd)
        answer = self.answer
        if answer.error is not None:
            raise answer.error
        for stream, data in answer.chunks:
            callback = on_stdout if stream == "stdout" else on_stderr
            assert callback is not None
            callback(data)
        if answer.hang:
            await anyio.sleep(30)
        return sandboxplease.ExecResult(answer.stdout, answer.stderr, answer.exit_code)

    async def resume(self) -> None:
        self.resumed += 1
        self.status = "running"

    async def kill(self) -> None:
        self.status = "killed"


def _not_found(sandbox_id: str) -> sandboxplease.NotFoundError:
    return sandboxplease.NotFoundError(404, "not_found", f"No sandbox {sandbox_id}")


@dataclass
class _Sandboxes:
    known: dict[str, _Sandbox] = field(default_factory=dict)
    created: list[dict[str, Any]] = field(default_factory=list)

    async def create(self, sandbox: str = "auto", **options: Any) -> _Sandbox:
        self.created.append({"sandbox": sandbox, **options})
        new = _Sandbox(f"sbx_{len(self.known)}")
        self.known[new.id] = new
        return new

    async def get(self, sandbox_id: str) -> _Sandbox:
        if sandbox_id not in self.known:
            raise _not_found(sandbox_id)
        return self.known[sandbox_id]


@dataclass
class _Client:
    sandboxes: _Sandboxes = field(default_factory=_Sandboxes)
    opened: int = 0
    closed: int = 0
    keys: list[Any] = field(default_factory=list)

    def __call__(self, api_key: str | None = None, *, base_url: str | None = None) -> _Client:
        self.keys.append((api_key, base_url))
        return self

    async def __aenter__(self) -> _Client:
        self.opened += 1
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.closed += 1


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> _Client:
    client = _Client()
    monkeypatch.setattr(sandboxplease, "AsyncSandboxPlease", client)
    return client


async def _started(fake: _Client, **options: Any) -> tuple[SandboxPleaseWorkspaceBackend, _Sandbox]:
    backend = SandboxPleaseWorkspace(**options).backend()
    await backend.working_dir()
    return backend, fake.sandboxes.known["sbx_0"]


class TestSandboxPleaseWorkspaceBackend:
    async def test_creates_a_sandbox_and_runs_in_its_working_dir(self, fake: _Client) -> None:
        backend = SandboxPleaseWorkspace(
            api_key="key",
            base_url="https://api.example",
            sandbox="e2b/small",
            provider={"sort": "price", "allow_fallbacks": False},
            template="python:3.12-slim",
            lifetime=900,
            env={"A": "1"},
        ).backend()
        assert await backend.working_dir() == "/home/user"
        assert backend.ref == WorkspaceRef(provider="sandboxplease", id="sbx_0")
        sandbox = fake.sandboxes.known["sbx_0"]
        sandbox.answer = _Answer(stdout="out", stderr="err", exit_code=3)

        result = await backend.run(["prog", "a b"], env={"B": "2"})

        assert (result.stdout, result.stderr, result.exit_code) == ("out", "err", 3)
        command = sandbox.commands[0]
        assert command.endswith("</dev/null")
        assert "/home/user" in command and "A=1 B=2" in command
        assert "prog 'a b'" in command
        assert fake.sandboxes.created == [
            {
                "sandbox": "e2b/small",
                "provider": {"sort": "price", "allow_fallbacks": False},
                "template": "python:3.12-slim",
                "timeout": 900,
            }
        ]
        assert fake.keys[0] == ("key", "https://api.example")
        assert fake.opened == fake.closed == 2

    async def test_size_and_idle_timeout_are_passed_through(self, fake: _Client) -> None:
        await _started(fake, size={"cpu": 4, "memory_gb": 8}, idle_timeout=300)
        assert fake.sandboxes.created == [
            {"sandbox": "auto", "size": {"cpu": 4, "memory_gb": 8}, "idle_timeout": 300}
        ]

    async def test_a_ref_attaches_and_resumes_a_paused_sandbox(self, fake: _Client) -> None:
        fake.sandboxes.known["kept"] = _Sandbox("kept", "paused")
        backend = SandboxPleaseWorkspace().backend(
            WorkspaceRef(provider="sandboxplease", id="kept")
        )
        await backend.run(["true"])
        assert fake.sandboxes.known["kept"].resumed == 1
        assert fake.sandboxes.created == []

    @pytest.mark.parametrize(
        ("sandbox", "message"),
        [(None, "no longer exists"), (_Sandbox("gone", "killed"), "is killed")],
    )
    async def test_a_ref_whose_sandbox_is_gone_is_unavailable(
        self, fake: _Client, sandbox: _Sandbox | None, message: str
    ) -> None:
        if sandbox is not None:
            fake.sandboxes.known["gone"] = sandbox
        backend = SandboxPleaseWorkspace().backend(
            WorkspaceRef(provider="sandboxplease", id="gone")
        )
        with pytest.raises(WorkspaceUnavailableError, match=message):
            await backend.working_dir()

    @pytest.mark.parametrize(
        "error",
        [
            _not_found("sbx_0"),
            sandboxplease.SandboxEndedError(409, "sandbox_ended", "The sandbox ended"),
        ],
    )
    async def test_a_sandbox_lost_mid_command_is_unavailable(
        self, fake: _Client, error: Exception
    ) -> None:
        backend, sandbox = await _started(fake)
        sandbox.answer = _Answer(error=error)
        with pytest.raises(WorkspaceUnavailableError, match="went away"):
            await backend.run(["true"])
        assert sandbox.stoppers

    @pytest.mark.parametrize("after", ["running", "killed", "deleted"])
    async def test_a_provider_error_is_unavailable_only_once_the_sandbox_is_gone(
        self, fake: _Client, after: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_sandboxplease, "GONE_CHECK_INTERVAL", 0)
        backend, sandbox = await _started(fake)

        async def fail(cmd: str, **_: Any) -> sandboxplease.ExecResult:
            if after == "deleted":
                del fake.sandboxes.known[sandbox.id]
            sandbox.status = after
            raise sandboxplease.ProviderError(502, "provider_error", "exec failed: interrupted")

        sandbox.exec = fail  # type: ignore[method-assign]
        if after == "running":
            with pytest.raises(sandboxplease.ProviderError):
                await backend.run(["true"])
        else:
            with pytest.raises(WorkspaceUnavailableError, match="went away"):
                await backend.run(["true"])

    async def test_a_long_command_runs_from_an_uploaded_script(self, fake: _Client) -> None:
        backend, sandbox = await _started(fake)
        payload = "y" * (40 * 1024)
        await backend.run(f"printf %s {payload} > big", shell=True)
        [(path, script)] = sandbox.files.written.items()
        assert path.startswith("/tmp/.pydantic-ai-command-")
        assert script.startswith(f"rm -f {path}\n") and payload in script
        assert sandbox.commands == [f"sh {path} </dev/null"]

    async def test_a_deadline_stops_the_command_with_its_output_so_far(self, fake: _Client) -> None:
        backend, sandbox = await _started(fake)
        sandbox.answer = _Answer(chunks=[("stdout", "started\n"), ("stderr", "warn\n")], hang=True)
        with pytest.raises(WorkspaceTimeoutError, match="after 0.2 seconds") as raised:
            await backend.run(["sleep", "30"], timeout=0.2)
        assert (raised.value.stdout, raised.value.stderr) == ("started\n", "warn\n")
        assert STOPPER in sandbox.stoppers[0]

    async def test_cancellation_stops_the_command(self, fake: _Client) -> None:
        backend, sandbox = await _started(fake)
        sandbox.answer = _Answer(hang=True)
        with anyio.move_on_after(0.2):
            await backend.run(["sleep", "30"])
        assert sandbox.stoppers

    @pytest.mark.parametrize("stream", ["stdout", "stderr"])
    async def test_output_over_the_limit_stops_the_command(
        self, fake: _Client, stream: str
    ) -> None:
        backend, sandbox = await _started(fake)
        sandbox.answer = _Answer(chunks=[(stream, "x" * (MAX_RUN_OUTPUT_BYTES + 1))], hang=True)
        with pytest.raises(WorkspaceOutputLimitError) as raised:
            await backend.run(["yes"])
        output = raised.value.stdout if stream == "stdout" else raised.value.stderr
        assert len(output) == PARTIAL_OUTPUT_BYTES
        assert sandbox.stoppers

    async def test_a_shared_client_is_not_closed(self, fake: _Client) -> None:
        backend = SandboxPleaseWorkspace(client=fake).backend()  # type: ignore[arg-type]
        await backend.run(["true"])
        assert fake.opened == fake.closed == 0

    async def test_purge(self, fake: _Client) -> None:
        await SandboxPleaseWorkspace().backend().purge()
        backend, sandbox = await _started(fake)
        await backend.purge()
        assert sandbox.status == "killed"
        await backend.purge()
        del fake.sandboxes.known["sbx_0"]
        await backend.purge()

    def test_a_ref_from_another_provider_is_refused(self) -> None:
        with pytest.raises(ValueError, match="'sandboxplease' workspace ref"):
            SandboxPleaseWorkspaceBackend(ref=WorkspaceRef(provider="docker", id="x"))


class TestSandboxPleaseWorkspace:
    async def test_destroy(self, fake: _Client) -> None:
        fake.sandboxes.known["kept"] = _Sandbox("kept")
        await SandboxPleaseWorkspace().destroy(WorkspaceRef(provider="sandboxplease", id="kept"))
        assert fake.sandboxes.known["kept"].status == "killed"
        with pytest.raises(ValueError, match="'sandboxplease' workspace ref"):
            await SandboxPleaseWorkspace().destroy(WorkspaceRef(provider="docker", id="x"))

    def test_a_foreign_ref_is_left_to_another_capability(self) -> None:
        capability = SandboxPleaseWorkspace()
        ctx: Any = None
        assert capability.get_workspace(ctx, ref=WorkspaceRef(provider="e2b", id="x")) is None
        assert isinstance(capability.get_workspace(ctx, ref=None), SandboxPleaseWorkspaceBackend)

    def test_the_api_key_is_kept_out_of_the_repr(self) -> None:
        assert "secret" not in repr(SandboxPleaseWorkspace(api_key="secret"))

    def test_deferred_loading_is_refused(self) -> None:
        with pytest.raises(UserError, match="defer_loading"):
            SandboxPleaseWorkspace(defer_loading=True)
