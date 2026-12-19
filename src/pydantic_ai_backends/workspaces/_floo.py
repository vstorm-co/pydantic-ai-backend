"""A Floo sandbox as a Pydantic AI workspace.

Commands run through the `floo-sandbox` SDK's `Sandbox.exec`, which reports
stdout and stderr apart along with the exit code. Each runs as its own `sh`
under the stoppable wrapper, so nothing a command does carries into the next
one, and a command whose caller gave up is stopped through a second one. A
Floo sandbox's files need no machine; a micro-VM attaches while a command
runs and lets go once the sandbox goes idle.

Not checked against a live Floo account in this repository's CI: the unit
tests drive a fake SDK, and `tests/test_workspace_floo_conformance.py` runs
Pydantic AI's conformance suite only when `FLOO_API_KEY` is set.
"""

from __future__ import annotations

import contextlib
import math
import shlex
from collections.abc import AsyncIterable, Generator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import anyio
from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import UserError
from pydantic_ai.workspaces import WorkspaceBackend, WorkspaceRef

from pydantic_ai_backends._limits import MAX_RUN_OUTPUT_BYTES
from pydantic_ai_backends._optional import load
from pydantic_ai_backends.backends._runner import (
    STOPPER,
    Sink,
    pid_file,
    wrapped_argv,
)
from pydantic_ai_backends.protocol import SandboxUnavailableError
from pydantic_ai_backends.types import CommandOutcome
from pydantic_ai_backends.workspaces._container import ContainerWorkspaceBackend

if TYPE_CHECKING:
    from floo_sandbox import Image
    from floo_sandbox.container_process import ContainerProcess

FLOO_PROVIDER = "floo"
"""`WorkspaceRef.provider` of a Floo workspace."""

DEFAULT_APP_NAME = "pydantic-ai-backend"
"""The Floo app sandboxes are created on when none is named."""

DEFAULT_TIMEOUT_SECONDS = 3600
"""How long a new sandbox lives, in seconds, unless told otherwise."""

STOP_GRACE_SECONDS = 5.0
"""Longest a stop may take under cancellation."""


def _sdk() -> Any:
    return load("floo_sandbox", purpose="FlooWorkspace")


def _gone(error: BaseException) -> bool:
    """Whether `error` is the SDK saying the sandbox is no longer there."""
    exception = _sdk().exception
    return isinstance(error, (exception.NotFoundError, exception.SandboxTerminatedError))


async def _collect(process: ContainerProcess[bytes], sink: Sink) -> int | None:
    """Drain both pipes while the command runs, stopping at their combined byte limit."""
    failure: Exception | None = None
    exit_code: int | None = None

    @contextlib.contextmanager
    def capture_failure() -> Generator[None, None, None]:
        # Preserve the SDK exception for the workspace error mapping. AnyIO would
        # otherwise wrap an error leaving one of the tasks in an ExceptionGroup.
        nonlocal failure
        try:
            yield
        except Exception as error:
            failure = error
            group.cancel_scope.cancel()

    async def read(reader: AsyncIterable[bytes], stderr: bool) -> None:
        with capture_failure():
            async for chunk in reader:
                if not sink.add(None if stderr else chunk, chunk if stderr else None):
                    group.cancel_scope.cancel()
                    return

    async with anyio.create_task_group() as group:
        group.start_soon(read, process.stdout, False)
        group.start_soon(read, process.stderr, True)
        with capture_failure():
            exit_code = await process.wait.aio()
    if failure is not None:
        raise failure
    return exit_code


class _FlooSandbox:
    """One Floo sandbox behind the `CommandRunner` contract."""

    def __init__(self, sandbox: Any, work_dir: str) -> None:
        self._sandbox = sandbox
        self._work_dir = work_dir

    @property
    def work_dir(self) -> str:
        return self._work_dir

    async def run_command(
        self,
        argv: Sequence[str],
        *,
        run_id: str,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        output_limit: int | None = None,
    ) -> CommandOutcome:
        """Run `argv` in the sandbox, stdin at EOF; see `CommandRunner.run_command`.

        Raises:
            SandboxUnavailableError: The sandbox is gone, before or during it.
        """
        if not argv:
            raise ValueError("argv must name a program")
        limit = output_limit if output_limit is not None else MAX_RUN_OUTPUT_BYTES
        try:
            process = await self._sandbox.exec.aio(
                *wrapped_argv(argv, run_id),
                text=False,
                workdir=self._work_dir,
                env=dict(env) if env else None,
                timeout=math.ceil(timeout) if timeout is not None else None,
            )
        except Exception as error:
            if _gone(error):
                raise SandboxUnavailableError(
                    f"Floo sandbox {self._sandbox.object_id!r} is gone"
                ) from error
            raise
        sink = Sink(limit)
        exit_code: int | None = None
        try:
            with anyio.move_on_after(timeout) as deadline:
                process.stdin.write_eof()
                await process.stdin.drain.aio()
                exit_code = await _collect(process, sink)
        except Exception as error:
            if _gone(error):
                raise SandboxUnavailableError(
                    f"Floo sandbox {self._sandbox.object_id!r} went away during the command"
                ) from error
            raise
        finally:
            if exit_code is None or sink.over_limit:
                await self.stop_command(run_id)
        # The SDK reports -1 when its own timeout expires.
        timed_out = deadline.cancelled_caught or exit_code == -1
        stopped = timed_out or sink.over_limit
        stdout, stderr = sink.text(partial=stopped)
        return CommandOutcome(
            stdout=stdout,
            stderr=stderr,
            exit_code=None if stopped else exit_code,
            timed_out=timed_out,
            output_limited=sink.over_limit and not timed_out,
        )

    async def stop_command(self, run_id: str) -> None:
        """Stop the command started under `run_id`, and everything it started.

        Best effort: the caller is already leaving with its own outcome.
        """
        stopper = shlex.join(["sh", "-c", STOPPER, "sh", pid_file(run_id)])
        with (
            anyio.CancelScope(shield=True),
            anyio.move_on_after(STOP_GRACE_SECONDS),
            contextlib.suppress(Exception),
        ):
            process = await self._sandbox.exec.aio(
                "sh", "-c", stopper, workdir=self._work_dir, timeout=int(STOP_GRACE_SECONDS)
            )
            process.stdin.write_eof()
            await process.stdin.drain.aio()
            await process.wait.aio()


async def _probe_work_dir(sandbox: Any) -> str:
    """The directory commands start in, asked of the sandbox itself."""
    process = await sandbox.exec.aio("pwd")
    process.stdin.write_eof()
    await process.stdin.drain.aio()
    stdout = await process.stdout.read.aio()
    await process.wait.aio()
    return stdout.strip() or "/"


class FlooWorkspaceBackend(ContainerWorkspaceBackend):
    """One Floo sandbox, as the environment an agent run works in.

    Commands only: `Workspace` derives the file operations through the shell.
    The first operation creates the sandbox, or attaches to the one the ref
    names; a sandbox that has finished or is gone fails with
    `WorkspaceUnavailableError`. It lives until :meth:`FlooWorkspace.destroy`
    or its own `timeout`.

    Args:
        app_name: The Floo app sandboxes are created on, made if missing.
        image: A `floo_sandbox.Image` for a new sandbox; the SDK's default
            Debian slim image when `None`.
        timeout: Seconds a new sandbox lives before Floo ends it.
        sandbox_name: A sandbox name chosen by whoever configures the
            workspace: with no ref, the first operation creates the sandbox
            under it, or attaches to the one that already has it. A ref is
            still attach-only, so a caller that knows the sandbox existed
            learns that it is gone instead of starting over in a new one.
        work_dir: Directory commands start in; asked of the sandbox with
            `pwd` on first use when `None`.
        ref: The workspace to attach to; `None` creates one on first use.
        env: Variables every command gets, under any a call passes.
    """

    def __init__(
        self,
        *,
        app_name: str = DEFAULT_APP_NAME,
        image: Image | None = None,
        timeout: int = DEFAULT_TIMEOUT_SECONDS,
        sandbox_name: str | None = None,
        work_dir: str | None = None,
        ref: WorkspaceRef | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be a positive number of seconds")
        self._app_name = app_name
        self._image = image
        self._timeout = timeout
        self._sandbox_name = sandbox_name
        self._work_dir = work_dir

        async def open_sandbox(sandbox_id: str | None) -> tuple[str, _FlooSandbox]:
            sandbox = await self._open(sandbox_id)
            work_dir = self._work_dir or await _probe_work_dir(sandbox)
            return sandbox.object_id, _FlooSandbox(sandbox, work_dir)

        super().__init__(provider=FLOO_PROVIDER, opener=open_sandbox, ref=ref, env=env)

    async def _open(self, sandbox_id: str | None) -> Any:
        """The sandbox `sandbox_id` names, the named one, or a new one."""
        sdk = _sdk()
        if sandbox_id is not None:
            try:
                sandbox = await sdk.Sandbox.from_id.aio(sandbox_id)
                finished = await sandbox.poll.aio()
            except Exception as error:
                if _gone(error):
                    raise SandboxUnavailableError(
                        f"Floo sandbox {sandbox_id!r} no longer exists"
                    ) from error
                raise
            if finished is not None:
                raise SandboxUnavailableError(f"Floo sandbox {sandbox_id!r} has finished")
            return sandbox
        if self._sandbox_name is not None:
            try:
                return await sdk.Sandbox.from_name.aio(self._app_name, self._sandbox_name)
            except sdk.exception.NotFoundError:
                pass
        app = await sdk.App.lookup.aio(self._app_name, create_if_missing=True)
        try:
            return await sdk.Sandbox.create.aio(
                app=app, name=self._sandbox_name, image=self._image, timeout=self._timeout
            )
        except Exception as error:
            # Another client created the named sandbox between our lookup and
            # our create; attach to theirs.
            if self._sandbox_name is None or not isinstance(
                error, sdk.exception.AlreadyExistsError
            ):
                raise
            return await sdk.Sandbox.from_name.aio(self._app_name, self._sandbox_name)

    async def purge(self) -> None:
        """Terminate this backend's sandbox. Already gone is fine."""
        if self.ref is None:
            return
        sdk = _sdk()
        try:
            sandbox = await sdk.Sandbox.from_id.aio(self.ref.id)
        except sdk.exception.NotFoundError:
            return
        await sandbox.terminate.aio()


@dataclass(kw_only=True)
class FlooWorkspace(AbstractCapability[object]):
    """Supply a Floo sandbox as the run's workspace.

    A run with no ref creates a sandbox; one carrying a `"floo"` ref attaches
    to it. Sandboxes are kept after the run until their `timeout` ends them;
    the ref is how to come back, and :meth:`destroy` terminates one. The SDK
    reads `FLOO_API_KEY` (and `FLOO_ORG_ID` for a person's key) from the
    environment.

    Not checked against a live Floo account in this repository's CI.

    Example:
        ```python
        from pydantic_ai import Agent

        from pydantic_ai_backends import ConsoleCapability
        from pydantic_ai_backends.workspaces import FlooWorkspace

        sandboxes = FlooWorkspace()
        agent = Agent("anthropic:claude-opus-5-5", capabilities=[sandboxes, ConsoleCapability()])
        ```
    """

    app_name: str = DEFAULT_APP_NAME
    """The Floo app sandboxes are created on, made if missing."""

    image: Image | None = field(default=None, repr=False)
    """A `floo_sandbox.Image` for a new sandbox; the SDK's default when `None`."""

    timeout: int = DEFAULT_TIMEOUT_SECONDS
    """Seconds a new sandbox lives before Floo ends it."""

    sandbox_name: str | None = None
    """One sandbox for every run, named by you: created on first use, attached after.

    Without it each run without a ref gets a new sandbox and only the ref leads
    back to it. With it a later process finds the same sandbox by name.
    """

    work_dir: str | None = None
    """Directory commands start in; asked of the sandbox when `None`."""

    env: Mapping[str, str] | None = field(default=None, repr=False)
    """Variables every command gets. Nothing is read from the host's environment."""

    def __post_init__(self) -> None:
        if self.defer_loading:
            raise UserError(
                "`FlooWorkspace` does not support `defer_loading=True`: "
                "the workspace is selected before deferred capabilities load."
            )
        if self.timeout <= 0:
            raise UserError("`timeout` must be a positive number of seconds")

    def backend(self, ref: WorkspaceRef | None = None) -> FlooWorkspaceBackend:
        """A backend for `ref`, or for a new sandbox; no API call until its first operation."""
        return FlooWorkspaceBackend(
            app_name=self.app_name,
            image=self.image,
            timeout=self.timeout,
            sandbox_name=self.sandbox_name,
            work_dir=self.work_dir,
            ref=ref,
            env=self.env,
        )

    def get_workspace(
        self, ctx: RunContext[object], *, ref: WorkspaceRef | None
    ) -> WorkspaceBackend | None:
        """This run's backend, or `None` for a ref another provider owns."""
        del ctx
        if ref is not None and ref.provider != FLOO_PROVIDER:
            return None
        return self.backend(ref)

    async def destroy(self, ref: WorkspaceRef) -> None:
        """Terminate the sandbox `ref` names. Already gone is fine.

        Raises:
            ValueError: `ref` belongs to another provider.
        """
        if ref.provider != FLOO_PROVIDER:
            raise ValueError(f"expected a {FLOO_PROVIDER!r} workspace ref, got {ref.provider!r}")
        await self.backend(ref).purge()
