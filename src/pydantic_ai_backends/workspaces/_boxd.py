"""A boxd machine as a Pydantic AI workspace.

Commands run through `stream_exec`, which reports stdout and stderr apart and the
exit status as soon as the command exits. Each command is its own `sh -c` line
that `exec`s the program, so nothing one command does to its shell carries into
the next. Closing the stream ends the command: boxd signals its process group,
so a command whose caller timed out or gave up needs no second command to stop it.

Not checked against a live boxd account in this repository's CI: the unit tests
drive a fake SDK, and `tests/test_workspace_boxd_conformance.py` runs Pydantic
AI's conformance suite only when `BOXD_API_KEY` is set.
"""

from __future__ import annotations

import asyncio
import contextlib
import shlex
import time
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
    WorkspaceError,
    WorkspaceRef,
    WorkspaceTimeoutError,
    WorkspaceUnavailableError,
)

from pydantic_ai_backends._limits import MAX_RUN_OUTPUT_BYTES
from pydantic_ai_backends._optional import load
from pydantic_ai_backends.backends._runner import Sink
from pydantic_ai_backends.types import CommandOutcome
from pydantic_ai_backends.workspaces._commands import (
    check_timeout,
    command_argv,
    command_result,
    layered_env,
)

if TYPE_CHECKING:
    from boxd import AsyncBoxd, Machine

BOXD_PROVIDER = "boxd"
"""`WorkspaceRef.provider` of a boxd workspace."""

READY_TIMEOUT_SECONDS = 180.0
"""Longest a machine may take to accept commands after it is created or started."""

POLL_SECONDS = 0.5
"""Pause between two looks at a machine that is not ready yet."""

CLOSE_GRACE_SECONDS = 5.0
"""Longest closing a command's stream may take under cancellation."""

GONE_STATES = frozenset({"destroyed", "failed"})
"""States in which a machine can no longer run anything."""

DEFAULT_NAME_PREFIX = "pab-"
"""Start of the name of a machine the workspace creates without `machine_name`."""

RESERVED_CREATE_OPTIONS = frozenset(
    {"name", "org", "isolated", "networks", "shared", "region", "os", "spec"}
)
"""`machines.create` arguments the workspace sets itself, or that would break its promises."""


def _boxd() -> Any:
    return load("boxd", purpose="BoxdWorkspace")


def _command_line(argv: list[str], working_dir: str, env: Mapping[str, str] | None) -> str:
    """The `sh -c` line that runs `argv` in `working_dir` with `env` added, stdin at EOF.

    `exec` replaces the shell, so the exit status is the program's own and closing
    the stream reaches the program itself. `env --` passes any variable name as is.
    """
    if env:
        argv = ["env", "--", *(f"{name}={value}" for name, value in env.items()), *argv]
    return f"cd -- {shlex.quote(working_dir)} || exit; exec {shlex.join(argv)} </dev/null"


class _NotStarted(Exception):
    """boxd refused the command before it started, with `error`."""

    def __init__(self, error: Exception) -> None:
        super().__init__(str(error))
        self.error = error


class _Clients:
    """One `AsyncBoxd` for the event loop in use, opened on first use.

    A client serves the loop it was opened on. One left on an earlier loop, such
    as a previous `run_sync`, is dropped with that loop rather than closed.
    """

    def __init__(self, api_key: str | None, region: str | None) -> None:
        self._api_key = api_key
        self._region = region
        self._client: AsyncBoxd | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def get(self) -> AsyncBoxd:
        loop = asyncio.get_running_loop()
        client = self._client
        if client is None or self._loop is not loop:
            client = self._client = _boxd().AsyncBoxd(api_key=self._api_key, region=self._region)
            self._loop = loop
        return client

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None and self._loop is asyncio.get_running_loop():
            with anyio.CancelScope(shield=True):
                await client.close()


class BoxdWorkspaceBackend(WorkspaceBackend, SupportsCommands):
    """One boxd machine, as the environment an agent run works in.

    Commands only: `Workspace` derives the file operations through the shell.
    The first operation creates an isolated machine, or attaches to the one the
    ref names, starting it when it was stopped; a suspended or hibernated machine
    wakes on its first command. A machine that is gone fails with
    `WorkspaceUnavailableError`, and so does one that is not isolated: the
    workspace never created it. It lives until :meth:`BoxdWorkspace.destroy`.

    Built on its own, the backend opens one `AsyncBoxd` for the event loop it
    runs on (asyncio only) and :meth:`aclose` closes it. Built by
    `BoxdWorkspace`, it uses the capability's client instead.

    Args:
        api_key: A boxd API key; the environment's `BOXD_API_KEY` or `BOXD_TOKEN`
            when `None`.
        region: The region to create and find machines in (`"fra"`, `"nyc"`);
            `BOXD_REGION`, or the account's home region, when `None`.
        org: The organization a new machine belongs to; the key's own when `None`.
        create_options: More keyword arguments for `machines.create`, such as
            `vcpu`, `memory`, `from_snapshot`, `labels` or `auto_suspend_timeout`.
        ref: The workspace to attach to; `None` creates one on first use.
        env: Variables every command gets, under any a call passes.
        client: An `AsyncBoxd` to share, owned and closed by the caller.
        machine_name: A machine name chosen by whoever configures the workspace:
            with no ref, the first operation creates the machine under it, or
            attaches to the one that already has it. A ref is still attach-only.
        name_prefix: Start of a generated name, used without `machine_name`.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        region: str | None = None,
        org: str | None = None,
        create_options: Mapping[str, Any] | None = None,
        ref: WorkspaceRef | None = None,
        env: Mapping[str, str] | None = None,
        client: AsyncBoxd | None = None,
        machine_name: str | None = None,
        name_prefix: str = DEFAULT_NAME_PREFIX,
    ) -> None:
        if ref is not None and ref.provider != BOXD_PROVIDER:
            raise ValueError(f"expected a {BOXD_PROVIDER!r} workspace ref, got {ref.provider!r}")
        _check_create_options(create_options)
        self._api_key = api_key
        self._region = region
        self._org = org
        self._create_options = dict(create_options) if create_options else {}
        self._ref = ref
        self._env = dict(env) if env else None
        self._shared_client = client
        self._clients = _Clients(api_key, region)
        self._owns_clients = True
        self._machine_name = machine_name
        # Kept across retries, so a create whose answer was lost is found by name.
        self._new_name = machine_name or f"{name_prefix}{uuid.uuid4().hex[:12]}"
        self._create_tried = False
        self._machine_id: str | None = None
        self._working_dir: str | None = None
        self._lock = anyio.Lock()

    @property
    def ref(self) -> WorkspaceRef | None:
        """The machine's id, or its `machine_name`, once it exists; `None` before."""
        return self._ref

    def _api(self) -> AsyncBoxd:
        return self._shared_client or self._clients.get()

    async def aclose(self) -> None:
        """Close the client this backend opened. The machine keeps running.

        A later operation opens a new client. A client passed as `client=`, or
        one `BoxdWorkspace` shares, is left to its owner.
        """
        if self._owns_clients:
            await self._clients.aclose()

    async def _machine(self) -> tuple[AsyncBoxd, str]:
        """The client and the id of a machine that takes commands, created or attached once."""
        client = self._api()
        async with self._lock:
            just_created = False
            if self._machine_id is None:
                if self._ref is not None:
                    machine = await _attach(client, self._ref.id)
                elif self._machine_name is not None or self._create_tried:
                    machine, just_created = await self._open_named(client)
                else:
                    machine, just_created = await self._create(client), True
                self._machine_id = machine.id
            if self._working_dir is None:
                self._working_dir = await _ready(client, self._machine_id, just_created)
            return client, self._machine_id

    async def _create(self, client: AsyncBoxd) -> Machine:
        """A new isolated machine under `_new_name`, its ref recorded before anything else."""
        boxd = _boxd()
        name = self._new_name
        # Shielded so a caller cancelled mid-create still leaves the ref of a
        # machine boxd has already made.
        with anyio.CancelScope(shield=True):
            self._create_tried = True
            try:
                machine = await client.machines.create(
                    name, **self._create_options, org=self._org, isolated=True
                )
            except boxd.BoxdError:
                # The name is taken, or the answer was lost after boxd made the
                # machine: the machine under the name, if there is one, is ours.
                found = await _find(client, name)
                if found is None:
                    raise
                _check_usable(name, found)
                machine = found
            self._ref = WorkspaceRef(
                provider=BOXD_PROVIDER, id=name if self._machine_name else machine.id
            )
        return machine

    async def _open_named(self, client: AsyncBoxd) -> tuple[Machine, bool]:
        """The machine called `_new_name`: the existing one, or a new one created under it."""
        machine = await _find(client, self._new_name)
        if machine is None:
            return await self._create(client), True
        _check_usable(self._new_name, machine)
        if machine.status == "stopped":
            await client.machines.start(machine.id)
        self._ref = WorkspaceRef(
            provider=BOXD_PROVIDER, id=self._new_name if self._machine_name else machine.id
        )
        return machine, False

    async def working_dir(self) -> str:
        """The directory commands start in: the home of the machine's user."""
        await self._machine()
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
        """Run a command in the machine, stdin at EOF; see `SupportsCommands.run`.

        A machine stopped since the last command is started, and the command
        runs then, within the same `timeout`; one boxd refuses for another
        reason raises boxd's error, and nothing is run twice.

        Raises:
            WorkspaceUnavailableError: The machine is gone, before or during it.
            WorkspaceTimeoutError: The command reached `timeout`, or boxd ended
                it; its output so far comes with it.
            WorkspaceOutputLimitError: Its combined output passed 10 MiB.
        """
        argv = command_argv(command, shell)
        check_timeout(timeout)
        client, machine_id = await self._machine()
        assert self._working_dir is not None
        line = _command_line(argv, self._working_dir, layered_env(self._env, env))
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            outcome = await _stream_or_gone(client, machine_id, line, timeout)
        except _NotStarted as refused:
            await self._start_if_stopped(client, machine_id, refused)
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                outcome = CommandOutcome(stdout="", stderr="", timed_out=True)
            else:
                try:
                    outcome = await _stream_or_gone(client, machine_id, line, left)
                except _NotStarted as again:
                    raise again.error from None
        return command_result(outcome, timeout=timeout, limit=MAX_RUN_OUTPUT_BYTES)

    async def _start_if_stopped(
        self, client: AsyncBoxd, machine_id: str, refused: _NotStarted
    ) -> None:
        """Start the machine if a stop is why boxd refused the command; else raise boxd's error."""
        boxd = _boxd()
        async with self._lock:
            machine = await _lookup(client, machine_id)
            if machine.status in GONE_STATES:
                raise WorkspaceUnavailableError(f"boxd machine {machine_id!r} is {machine.status}")
            if machine.status != "stopped":
                if machine.status in ("starting", "pending"):
                    # Another command on this backend is starting it already.
                    await _ready(client, machine_id, False)
                    return
                raise refused.error from None
            with contextlib.suppress(boxd.ConflictError):
                await client.machines.start(machine_id)
            await _ready(client, machine_id, False)

    async def purge(self) -> None:
        """Delete this backend's machine. Already gone is fine."""
        target = self._ref.id if self._ref is not None else None
        if target is None and self._create_tried:
            target = self._new_name
        if target is None:
            return
        async with _one_client(self._shared_client, self._api_key, self._region) as client:
            await _delete(client, target)


async def _stream(
    client: AsyncBoxd, machine_id: str, line: str, timeout: float | None
) -> CommandOutcome:
    """Run `line` and collect both streams, closing the call on a deadline or an overflow.

    Raises:
        _NotStarted: boxd refused the command before any output, so it never ran.
        WorkspaceTimeoutError: boxd ended the command.
    """
    boxd = _boxd()
    sink = Sink(MAX_RUN_OUTPUT_BYTES)
    # `Any`: the SDK leaves the stream's chunk iterator unannotated.
    stream: Any = client.machines.stream_exec(machine_id, command=line, close_stdin=True)
    received = False
    try:
        with anyio.move_on_after(timeout) as deadline:
            async for chunk in stream.iter_chunks():
                received = True
                stderr = bool(chunk.is_stderr)
                if not sink.add(None if stderr else chunk.data, chunk.data if stderr else None):
                    break
    except boxd.ConflictError as error:
        if received:
            raise
        raise _NotStarted(error) from error
    except boxd.APIStatusError as error:
        if getattr(error, "code", None) != "deadline_exceeded":
            raise
        stdout, stderr_text = sink.text(partial=True)
        raise WorkspaceTimeoutError(
            "Command reached the sandbox's time limit", stdout=stdout, stderr=stderr_text
        ) from error
    finally:
        # Closing the call is what stops a command that is still running.
        with anyio.CancelScope(shield=True), anyio.move_on_after(CLOSE_GRACE_SECONDS):
            await stream.close()
    if deadline.cancelled_caught or sink.over_limit:
        stdout, stderr_text = sink.text(partial=True)
        return CommandOutcome(
            stdout=stdout,
            stderr=stderr_text,
            timed_out=deadline.cancelled_caught,
            output_limited=sink.over_limit,
        )
    if stream.exit_code is None:
        raise WorkspaceError(
            f"boxd ended the command in machine {machine_id!r} without an exit status"
        )
    stdout, stderr_text = sink.text(partial=False)
    return CommandOutcome(stdout=stdout, stderr=stderr_text, exit_code=stream.exit_code)


async def _stream_or_gone(
    client: AsyncBoxd, machine_id: str, line: str, timeout: float | None
) -> CommandOutcome:
    """`_stream`, with a machine that went away meanwhile reported as unavailable."""
    boxd = _boxd()
    try:
        return await _stream(client, machine_id, line, timeout)
    except boxd.BoxdError as error:
        await _raise_if_gone(client, machine_id, error)
        raise


async def _find(client: AsyncBoxd, id_or_name: str) -> Machine | None:
    """The machine `id_or_name` names, or `None` when there is none."""
    boxd = _boxd()
    try:
        return await client.machines.get(id_or_name)
    except boxd.NotFoundError:
        return None


async def _lookup(client: AsyncBoxd, id_or_name: str) -> Machine:
    """The machine `id_or_name` names, as boxd reports it now.

    Raises:
        WorkspaceUnavailableError: It does not exist.
    """
    machine = await _find(client, id_or_name)
    if machine is None:
        raise WorkspaceUnavailableError(f"boxd machine {id_or_name!r} no longer exists")
    return machine


def _check_usable(id_or_name: str, machine: Machine) -> None:
    """Raise `WorkspaceUnavailableError` for a machine that is gone or not isolated."""
    if machine.status in GONE_STATES:
        raise WorkspaceUnavailableError(f"boxd machine {id_or_name!r} is {machine.status}")
    if not machine.networking.isolated:
        raise WorkspaceUnavailableError(
            f"boxd machine {id_or_name!r} is not isolated, so BoxdWorkspace does not use it: "
            "a command in it could reach the organization's other machines"
        )


async def _attach(client: AsyncBoxd, id_or_name: str) -> Machine:
    """The existing machine `id_or_name` names, started when it was stopped.

    Raises:
        WorkspaceUnavailableError: It does not exist, is gone for good, or is not
            isolated, so this workspace did not create it.
    """
    machine = await _lookup(client, id_or_name)
    _check_usable(id_or_name, machine)
    if machine.status == "stopped":
        await client.machines.start(machine.id)
    return machine


async def _ready(client: AsyncBoxd, machine_id: str, just_created: bool) -> str:
    """Wait until the machine runs commands, and return the directory they start in.

    Polls `get` until the machine is running, suspended or hibernated, then runs
    `pwd -P`, which also wakes a suspended or hibernated machine. For a machine
    just created, not found yet is one more state to wait out.

    Raises:
        WorkspaceUnavailableError: The machine is gone.
        TimeoutError: It was not ready within `READY_TIMEOUT_SECONDS`.
    """
    boxd = _boxd()
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            machine = await client.machines.get(machine_id)
            if machine.status in GONE_STATES:
                raise WorkspaceUnavailableError(f"boxd machine {machine_id!r} is {machine.status}")
            if machine.status in ("running", "suspended", "hibernated"):
                result = await client.machines.exec(machine_id, ["pwd", "-P"], timeout=30)
                printed = str(result.stdout).strip()
                if result.exit_code == 0 and printed.startswith("/"):
                    return printed
        except boxd.NotFoundError as error:
            if not just_created:
                raise WorkspaceUnavailableError(
                    f"boxd machine {machine_id!r} no longer exists"
                ) from error
            last = error
        except (boxd.AuthenticationError, boxd.PermissionDeniedError):
            raise
        except boxd.BoxdError as error:
            last = error
        await anyio.sleep(POLL_SECONDS)
    raise TimeoutError(
        f"boxd machine {machine_id!r} did not accept commands within {READY_TIMEOUT_SECONDS:g}s"
    ) from last


async def _raise_if_gone(client: AsyncBoxd, machine_id: str, error: Exception) -> None:
    """Raise `WorkspaceUnavailableError` from `error` when the machine was deleted or failed."""
    boxd = _boxd()
    with anyio.CancelScope(shield=True):
        try:
            machine = await client.machines.get(machine_id)
        except boxd.NotFoundError:
            gone = True
        except boxd.BoxdError:
            return
        else:
            gone = machine.status in GONE_STATES
    if gone:
        raise WorkspaceUnavailableError(
            f"boxd machine {machine_id!r} went away during the command"
        ) from error


async def _delete(client: AsyncBoxd, id_or_name: str) -> None:
    """Delete the machine `id_or_name` names; already gone is fine. Never one not isolated."""
    boxd = _boxd()
    machine = await _find(client, id_or_name)
    if machine is None:
        return
    if not machine.networking.isolated:
        raise ValueError(
            f"boxd machine {id_or_name!r} is not isolated, so BoxdWorkspace did not create it"
        )
    with contextlib.suppress(boxd.NotFoundError):
        await client.machines.delete(machine.id)


@contextlib.asynccontextmanager
async def _one_client(
    shared: AsyncBoxd | None, api_key: str | None, region: str | None
) -> AsyncGenerator[AsyncBoxd, None]:
    if shared is not None:
        yield shared
        return
    async with _boxd().AsyncBoxd(api_key=api_key, region=region) as client:
        yield client


def _check_create_options(options: Mapping[str, Any] | None) -> None:
    reserved = RESERVED_CREATE_OPTIONS & set(options or {})
    if reserved:
        raise UserError(
            f"`create_options` cannot set {', '.join(sorted(reserved))}: the workspace names "
            "the machine, sets `org` and `region` from its own fields, and keeps it isolated "
            "on no network."
        )


@dataclass(kw_only=True)
class BoxdWorkspace(AbstractCapability[object]):
    """Supply an isolated [boxd](https://boxd.sh?ref=pydantic-ai-backend) machine as the workspace.

    A run with no ref creates a machine; one carrying a `"boxd"` ref attaches to
    it, starting it when it was stopped. Machines are kept after the run, with
    their disk, and a suspended or hibernated one wakes on its next command. The
    ref is how to come back, and :meth:`destroy` deletes one.

    The machine is isolated: it holds no boxd credentials and has no route to
    the organization's other machines. Commands run as the machine's user, in
    its home directory.

    The capability opens one `AsyncBoxd` for the event loop it is used on and
    shares it between its backends; :meth:`aclose` closes it.

    Not checked against a live boxd account in this repository's CI.

    Example:
        ```python
        from pydantic_ai import Agent

        from pydantic_ai_backends import ConsoleCapability
        from pydantic_ai_backends.workspaces import BoxdWorkspace

        machines = BoxdWorkspace(region="fra")
        agent = Agent("anthropic:claude-opus-5-5", capabilities=[machines, ConsoleCapability()])
        ```
    """

    api_key: str | None = field(default=None, repr=False)
    """A boxd API key; the environment's `BOXD_API_KEY` or `BOXD_TOKEN` when `None`."""

    region: str | None = None
    """`"fra"` or `"nyc"`; `BOXD_REGION`, or the account's home region, when `None`."""

    org: str | None = None
    """The organization a new machine belongs to; the API key's own when `None`."""

    create_options: Mapping[str, Any] | None = None
    """More keyword arguments for `machines.create`, such as `vcpu`, `memory`,
    `from_snapshot`, `labels` or `auto_suspend_timeout`. The name, `org`,
    `region`, `isolated`, `networks`, `shared`, `os` and `spec` are the
    workspace's own."""

    env: Mapping[str, str] | None = field(default=None, repr=False)
    """Variables every command gets. Nothing is read from the host's environment."""

    client: AsyncBoxd | None = field(default=None, repr=False, compare=False)
    """An `AsyncBoxd` to share across runs on one event loop, owned and closed by the caller."""

    machine_name: str | None = None
    """One machine for every run, named by you: created on first use, attached after.

    Without it each run without a ref gets a new machine and only the ref leads
    back to it. With it a later process finds the same machine by name. A ref
    naming another machine is left to another capability.
    """

    name_prefix: str = DEFAULT_NAME_PREFIX
    """Start of the generated name of a machine created without `machine_name`."""

    _clients: _Clients = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.defer_loading:
            raise UserError(
                "`BoxdWorkspace` does not support `defer_loading=True`: "
                "the workspace is selected before deferred capabilities load."
            )
        _check_create_options(self.create_options)
        self._clients = _Clients(self.api_key, self.region)

    def backend(self, ref: WorkspaceRef | None = None) -> BoxdWorkspaceBackend:
        """A backend for `ref`, or for a new machine; no API call until its first operation."""
        backend = BoxdWorkspaceBackend(
            api_key=self.api_key,
            region=self.region,
            org=self.org,
            create_options=self.create_options,
            ref=ref,
            env=self.env,
            client=self.client,
            machine_name=self.machine_name,
            name_prefix=self.name_prefix,
        )
        backend._clients = self._clients  # pyright: ignore[reportPrivateUsage]
        backend._owns_clients = False  # pyright: ignore[reportPrivateUsage]
        return backend

    def get_workspace(
        self, ctx: RunContext[object], *, ref: WorkspaceRef | None
    ) -> WorkspaceBackend | None:
        """This run's backend, or `None` for a ref another provider owns."""
        del ctx
        if ref is not None and ref.provider != BOXD_PROVIDER:
            return None
        if ref is not None and self.machine_name is not None and ref.id != self.machine_name:
            return None
        return self.backend(ref)

    async def aclose(self) -> None:
        """Close the client this capability opened. Machines keep running.

        A later run opens a new one. A client passed as `client=` is left to its owner.
        """
        await self._clients.aclose()

    async def destroy(self, ref: WorkspaceRef) -> None:
        """Delete the machine `ref` names. Already gone is fine.

        Raises:
            ValueError: `ref` belongs to another provider, or names a machine that
                is not isolated, which this workspace never creates.
        """
        if ref.provider != BOXD_PROVIDER:
            raise ValueError(f"expected a {BOXD_PROVIDER!r} workspace ref, got {ref.provider!r}")
        client = self.client or self._clients.get()
        await _delete(client, ref.id)
