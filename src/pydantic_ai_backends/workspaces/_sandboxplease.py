"""A SandboxPlease sandbox as a Pydantic AI workspace.

SandboxPlease runs sandboxes on several providers behind one API. Commands run
through its streamed exec, which reports stdout and stderr apart along with the
exit code. Each runs as its own `sh` under the stoppable wrapper: closing the
stream does not stop a command on every provider, so a command whose caller gave
up, or whose output passed the limit, is stopped through a second one. Some
providers start a command inside their own shell's process group, so the wrapper
starts a session of its own with `setsid -w` where the image has it.

Some providers refuse an exec request over 64 KiB, and `Workspace` writes files
in chunks of that size, so a longer command line is uploaded as a script and run
from there.

Not checked against a live account in this repository's CI: the unit tests drive
a fake SDK, and `tests/test_workspace_sandboxplease_conformance.py` runs Pydantic
AI's conformance suite only when `SANDBOXPLEASE_API_KEY` is set.
"""

from __future__ import annotations

import contextlib
import shlex
import uuid
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import anyio
from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import UserError
from pydantic_ai.workspaces import (
    CommandResult,
    SupportsCommands,
    WorkspaceBackend,
    WorkspaceCommand,
    WorkspaceRef,
    WorkspaceUnavailableError,
)

from pydantic_ai_backends._limits import MAX_RUN_OUTPUT_BYTES
from pydantic_ai_backends._optional import load
from pydantic_ai_backends.backends._runner import STOPPER, Sink, pid_file, wrapped_argv
from pydantic_ai_backends.types import CommandOutcome
from pydantic_ai_backends.workspaces._commands import (
    check_timeout,
    command_argv,
    command_result,
    layered_env,
)

if TYPE_CHECKING:
    from sandboxplease import AsyncSandbox, AsyncSandboxPlease, CustomSize, ProviderPreferences

SANDBOXPLEASE_PROVIDER = "sandboxplease"
"""`WorkspaceRef.provider` of a SandboxPlease workspace."""

STOP_GRACE_SECONDS = 5.0
"""Longest a stop may take under cancellation."""

GONE_STATES = frozenset({"killed"})
"""States in which a sandbox can no longer run anything."""

GONE_CHECKS = 6
"""How often a sandbox's status is read after a provider error, before it counts as running."""

GONE_CHECK_INTERVAL = 0.5
"""Seconds between those reads."""

INLINE_COMMAND_BYTES = 32 * 1024
"""Longest command line sent in the exec request itself; longer ones go as a script."""

_CD_THEN_EXEC = (
    'cd "$1" && shift && '
    'if setsid -w true >/dev/null 2>&1; then exec setsid -w "$@"; else exec "$@"; fi'
)


class _OutputLimitReached(Exception):
    """Raised from the output callback to close the stream."""


class SandboxPleaseWorkspaceBackend(WorkspaceBackend, SupportsCommands):
    """One SandboxPlease sandbox, as the environment an agent run works in.

    Commands only: `Workspace` derives the file operations through the shell.
    The first operation creates the sandbox, or attaches to the one the ref
    names, resuming it when it was paused; a sandbox that was killed or is gone
    fails with `WorkspaceUnavailableError`. It lives until
    :meth:`SandboxPleaseWorkspace.destroy`, its lifetime, or its idle timeout.

    Args:
        api_key: The API key; `SANDBOXPLEASE_API_KEY` when `None`.
        base_url: The API's address; `SANDBOXPLEASE_BASE_URL`, then the public
            API, when `None`.
        sandbox: `"auto"`, a provider id such as `"e2b"`, or a provider and size
            such as `"e2b/standard"`.
        size: A size name such as `"small"`, or `{"cpu": 4, "memory_gb": 8}`.
        provider: Routing preferences passed through as is: `sort`, `order`,
            `only`, `ignore`, `require`, `region`, `allow_fallbacks`.
        template: The image to start from; SandboxPlease's default when `None`.
        lifetime: Seconds the sandbox may live, the API's `timeout`.
        idle_timeout: Seconds without a call after which the sandbox is killed.
        ref: The workspace to attach to; `None` creates one on first use.
        env: Variables every command gets, under any a call passes.
        client: An `AsyncSandboxPlease` to share, owned and closed by the
            caller; without one each operation opens and closes its own.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        sandbox: str = "auto",
        size: str | CustomSize | None = None,
        provider: ProviderPreferences | None = None,
        template: str | None = None,
        lifetime: int | None = None,
        idle_timeout: int | None = None,
        ref: WorkspaceRef | None = None,
        env: Mapping[str, str] | None = None,
        client: AsyncSandboxPlease | None = None,
    ) -> None:
        if ref is not None and ref.provider != SANDBOXPLEASE_PROVIDER:
            raise ValueError(
                f"expected a {SANDBOXPLEASE_PROVIDER!r} workspace ref, got {ref.provider!r}"
            )
        self._api_key = api_key
        self._base_url = base_url
        self._create_options: dict[str, Any] = {
            "size": size,
            "provider": provider,
            "template": template,
            "timeout": lifetime,
            "idle_timeout": idle_timeout,
        }
        self._sandbox_choice = sandbox
        self._ref = ref
        self._env = dict(env) if env else None
        self._client = client
        self._working_dir: str | None = None
        self._lock = anyio.Lock()

    @property
    def ref(self) -> WorkspaceRef | None:
        """The sandbox's id once it exists; `None` before the first operation."""
        return self._ref

    @contextlib.asynccontextmanager
    async def _sandboxplease(self) -> AsyncGenerator[AsyncSandboxPlease, None]:
        if self._client is not None:
            yield self._client
            return
        sandboxplease = load("sandboxplease", purpose="SandboxPleaseWorkspace")
        async with sandboxplease.AsyncSandboxPlease(
            self._api_key, base_url=self._base_url
        ) as client:
            yield client

    async def _sandbox(self, client: AsyncSandboxPlease) -> AsyncSandbox:
        """The sandbox, created or attached under the lock."""
        async with self._lock:
            if self._ref is not None:
                sandbox = await _attach(client, self._ref.id)
            else:
                # Shielded so a caller cancelled mid-create still leaves the ref
                # of a sandbox SandboxPlease has already started.
                with anyio.CancelScope(shield=True):
                    sandbox = await client.sandboxes.create(
                        self._sandbox_choice,
                        **{k: v for k, v in self._create_options.items() if v is not None},
                    )
                    self._ref = WorkspaceRef(provider=SANDBOXPLEASE_PROVIDER, id=sandbox.id)
            if self._working_dir is None:
                answer = await sandbox.exec("pwd -P", check=True)
                self._working_dir = answer.stdout.strip()
            return sandbox

    async def working_dir(self) -> str:
        """The directory the sandbox's commands start in, as `pwd -P` reports it."""
        async with self._sandboxplease() as client:
            await self._sandbox(client)
        assert self._working_dir is not None
        return self._working_dir

    async def run(
        self,
        command: WorkspaceCommand,
        *,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> CommandResult:
        """Run a command in the sandbox, stdin at EOF; see `SupportsCommands.run`.

        Raises:
            WorkspaceUnavailableError: The sandbox was killed or is gone.
            WorkspaceTimeoutError: The command reached `timeout`; the output so
                far comes with it.
            WorkspaceOutputLimitError: Its combined output passed 10 MiB.
        """
        argv = command_argv(command, shell)
        check_timeout(timeout)
        sandboxplease = load("sandboxplease", purpose="SandboxPleaseWorkspace")
        run_id = uuid.uuid4().hex
        assignments = [f"{k}={v}" for k, v in (layered_env(self._env, env) or {}).items()]
        sink = Sink(MAX_RUN_OUTPUT_BYTES)

        def on_stdout(chunk: str) -> None:
            if not sink.add(chunk.encode(), None):
                raise _OutputLimitReached

        def on_stderr(chunk: str) -> None:
            if not sink.add(None, chunk.encode()):
                raise _OutputLimitReached

        async with self._sandboxplease() as client:
            sandbox = await self._sandbox(client)
            assert self._working_dir is not None
            line = shlex.join(
                [
                    "sh",
                    "-c",
                    _CD_THEN_EXEC,
                    "sh",
                    self._working_dir,
                    "env",
                    *assignments,
                    *wrapped_argv(argv, run_id),
                ]
            )
            if len(line.encode()) > INLINE_COMMAND_BYTES:
                script = f"/tmp/.pydantic-ai-command-{run_id}"
                await sandbox.files.write(script, f"rm -f {script}\n{line}\n")
                line = f"sh {script}"
            answered = False
            try:
                with anyio.move_on_after(timeout) as deadline:
                    response = await sandbox.exec(
                        f"{line} </dev/null", on_stdout=on_stdout, on_stderr=on_stderr
                    )
                    answered = True
            except _OutputLimitReached:
                pass
            except sandboxplease.SandboxPleaseError as error:
                if isinstance(
                    error, (sandboxplease.NotFoundError, sandboxplease.SandboxEndedError)
                ) or await _gone(client, sandbox.id):
                    raise WorkspaceUnavailableError(
                        f"SandboxPlease sandbox {sandbox.id!r} went away during the command"
                    ) from error
                raise
            finally:
                if not answered:
                    await self._stop(sandbox, run_id)
        if not answered:
            stdout, stderr = sink.text(partial=True)
            outcome = CommandOutcome(
                stdout=stdout,
                stderr=stderr,
                timed_out=deadline.cancelled_caught,
                output_limited=sink.over_limit,
            )
        else:
            outcome = CommandOutcome(
                stdout=response.stdout, stderr=response.stderr, exit_code=response.exit_code
            )
        return command_result(outcome, timeout=timeout, limit=MAX_RUN_OUTPUT_BYTES)

    async def _stop(self, sandbox: AsyncSandbox, run_id: str) -> None:
        """Stop a command whose caller stopped waiting, and everything it started."""
        stopper = shlex.join(["sh", "-c", STOPPER, "sh", pid_file(run_id)])
        with (
            anyio.CancelScope(shield=True),
            anyio.move_on_after(STOP_GRACE_SECONDS),
            contextlib.suppress(Exception),
        ):
            await sandbox.exec(stopper)

    async def purge(self) -> None:
        """Kill this backend's sandbox. Already gone is fine."""
        if self._ref is None:
            return
        sandboxplease = load("sandboxplease", purpose="SandboxPleaseWorkspace")
        async with self._sandboxplease() as client:
            try:
                sandbox = await client.sandboxes.get(self._ref.id)
            except sandboxplease.NotFoundError:
                return
            if sandbox.status not in GONE_STATES:
                await sandbox.kill()


async def _gone(client: AsyncSandboxPlease, sandbox_id: str) -> bool:
    """Whether the sandbox was killed or no longer exists.

    Asked a few times: a command interrupted by a kill can fail before the
    sandbox's status says so.
    """
    sandboxplease = load("sandboxplease", purpose="SandboxPleaseWorkspace")
    for attempt in range(GONE_CHECKS):
        if attempt:
            await anyio.sleep(GONE_CHECK_INTERVAL)
        try:
            sandbox = await client.sandboxes.get(sandbox_id)
        except sandboxplease.NotFoundError:
            return True
        if sandbox.status in GONE_STATES:
            return True
    return False


async def _attach(client: AsyncSandboxPlease, sandbox_id: str) -> AsyncSandbox:
    """The existing sandbox `sandbox_id` names, resumed when it was paused.

    Raises:
        WorkspaceUnavailableError: It does not exist, or was killed.
    """
    sandboxplease = load("sandboxplease", purpose="SandboxPleaseWorkspace")
    try:
        sandbox = await client.sandboxes.get(sandbox_id)
    except sandboxplease.NotFoundError as error:
        raise WorkspaceUnavailableError(
            f"SandboxPlease sandbox {sandbox_id!r} no longer exists"
        ) from error
    if sandbox.status in GONE_STATES:
        raise WorkspaceUnavailableError(f"SandboxPlease sandbox {sandbox_id!r} is {sandbox.status}")
    if sandbox.status == "paused":
        await sandbox.resume()
    return sandbox


@dataclass(kw_only=True)
class SandboxPleaseWorkspace(AbstractCapability[object]):
    """Supply a SandboxPlease sandbox as the run's workspace.

    A run with no ref creates a sandbox on the provider SandboxPlease routes it
    to; one carrying a `"sandboxplease"` ref attaches to it, resuming it when it
    was paused. Sandboxes are kept after the run until their `lifetime` or
    `idle_timeout` ends them; the ref is how to come back, and :meth:`destroy`
    kills one.

    Not checked against a live account in this repository's CI.

    Example:
        ```python
        from pydantic_ai import Agent

        from pydantic_ai_backends import ConsoleCapability
        from pydantic_ai_backends.workspaces import SandboxPleaseWorkspace

        sandboxes = SandboxPleaseWorkspace(size="small", provider={"sort": "price"}, lifetime=900)
        agent = Agent("anthropic:claude-opus-5-5", capabilities=[sandboxes, ConsoleCapability()])
        ```
    """

    api_key: str | None = field(default=None, repr=False)
    """The API key; `SANDBOXPLEASE_API_KEY` when `None`."""

    base_url: str | None = None
    """The API's address; `SANDBOXPLEASE_BASE_URL`, then the public API, when `None`."""

    sandbox: str = "auto"
    """`"auto"`, a provider id such as `"e2b"`, or a provider and size such as `"e2b/standard"`."""

    size: str | CustomSize | None = None
    """A size name such as `"small"`, or `{"cpu": 4, "memory_gb": 8}`."""

    provider: ProviderPreferences | None = None
    """Routing preferences such as `{"sort": "price", "only": ["e2b"]}`, passed through as is."""

    template: str | None = None
    """The image a new sandbox starts from; SandboxPlease's default when `None`."""

    lifetime: int | None = None
    """Seconds a new sandbox may live, the API's `timeout`; SandboxPlease's default when `None`."""

    idle_timeout: int | None = None
    """Seconds without a call after which a sandbox is killed; off when `None`."""

    env: Mapping[str, str] | None = field(default=None, repr=False)
    """Variables every command gets. Nothing is read from the host's environment."""

    client: AsyncSandboxPlease | None = field(default=None, repr=False, compare=False)
    """An `AsyncSandboxPlease` to share across runs, owned and closed by the caller."""

    def __post_init__(self) -> None:
        if self.defer_loading:
            raise UserError(
                "`SandboxPleaseWorkspace` does not support `defer_loading=True`: "
                "the workspace is selected before deferred capabilities load."
            )

    def backend(self, ref: WorkspaceRef | None = None) -> SandboxPleaseWorkspaceBackend:
        """A backend for `ref`, or for a new sandbox; no API call until its first operation."""
        return SandboxPleaseWorkspaceBackend(
            api_key=self.api_key,
            base_url=self.base_url,
            sandbox=self.sandbox,
            size=self.size,
            provider=self.provider,
            template=self.template,
            lifetime=self.lifetime,
            idle_timeout=self.idle_timeout,
            ref=ref,
            env=self.env,
            client=self.client,
        )

    def get_workspace(
        self, ctx: RunContext[object], *, ref: WorkspaceRef | None
    ) -> WorkspaceBackend | None:
        """This run's backend, or `None` for a ref another provider owns."""
        del ctx
        if ref is not None and ref.provider != SANDBOXPLEASE_PROVIDER:
            return None
        return self.backend(ref)

    async def destroy(self, ref: WorkspaceRef) -> None:
        """Kill the sandbox `ref` names. Already gone is fine.

        Raises:
            ValueError: `ref` belongs to another provider.
        """
        if ref.provider != SANDBOXPLEASE_PROVIDER:
            raise ValueError(
                f"expected a {SANDBOXPLEASE_PROVIDER!r} workspace ref, got {ref.provider!r}"
            )
        await self.backend(ref).purge()
