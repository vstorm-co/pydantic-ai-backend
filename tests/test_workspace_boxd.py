"""`BoxdWorkspace` against a fake boxd client.

The real SDK is installed; only its `AsyncBoxd` is replaced, so the error types
are boxd's own. Not a substitute for a live account:
`tests/test_workspace_boxd_conformance.py` runs the conformance suite when
`BOXD_API_KEY` is set.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import anyio
import boxd
import pytest
from pydantic_ai.exceptions import UserError
from pydantic_ai.workspaces import (
    WorkspaceError,
    WorkspaceOutputLimitError,
    WorkspaceRef,
    WorkspaceTimeoutError,
    WorkspaceUnavailableError,
)

from pydantic_ai_backends._limits import MAX_RUN_OUTPUT_BYTES
from pydantic_ai_backends.workspaces import BoxdWorkspace, BoxdWorkspaceBackend
from pydantic_ai_backends.workspaces import _boxd as module


@dataclass
class _Networking:
    isolated: bool = True


@dataclass
class _Machine:
    id: str
    name: str
    status: str = "running"
    networking: _Networking = field(default_factory=_Networking)


@dataclass
class _Chunk:
    data: bytes
    is_stderr: bool = False


@dataclass
class _Result:
    stdout: str
    exit_code: int


@dataclass
class _Script:
    """What the next command does."""

    chunks: list[_Chunk] = field(default_factory=list)
    exit_code: int | None = 0
    hang: bool = False
    error: Exception | None = None
    raise_on_open: Exception | None = None
    before: Callable[[], object] | None = None


class _Stream:
    def __init__(self, script: _Script) -> None:
        self.script = script
        self.exit_code: int | None = None
        self.closed = False

    async def iter_chunks(self) -> AsyncIterator[_Chunk]:
        if self.script.before is not None:
            self.script.before()
        if self.script.raise_on_open is not None:
            raise self.script.raise_on_open
        for chunk in self.script.chunks:
            yield chunk
        if self.script.hang:
            await anyio.sleep(30)
        if self.script.error is not None:
            raise self.script.error
        self.exit_code = self.script.exit_code

    async def close(self) -> None:
        self.closed = True


@dataclass
class _Machines:
    machines: dict[str, _Machine] = field(default_factory=dict)
    created: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    started: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    streams: list[_Stream] = field(default_factory=list)
    scripts: list[_Script] = field(default_factory=list)
    get_errors: list[Exception | None] = field(default_factory=list)
    """Raised by the next `get` calls, one each (`None`: answer normally)."""
    pwd_answers: list[_Result | Exception] = field(default_factory=list)
    create_error: Exception | None = None
    lost_answer: Exception | None = None
    """Raised by the next create after it made the machine, as when its answer is lost."""
    create_delay: float = 0
    delete_error: Exception | None = None
    start_status: str = "running"

    async def create(self, name: str, **options: Any) -> _Machine:
        self.created.append((name, options))
        await anyio.sleep(self.create_delay)
        if self.create_error is not None:
            error, self.create_error = self.create_error, None
            raise error
        machine = _Machine(f"m-{len(self.machines)}", name)
        self.machines[machine.id] = machine
        if self.lost_answer is not None:
            error, self.lost_answer = self.lost_answer, None
            raise error
        return machine

    async def get(self, id_or_name: str) -> _Machine:
        if self.get_errors and (error := self.get_errors.pop(0)) is not None:
            raise error
        for machine in self.machines.values():
            if id_or_name in (machine.id, machine.name):
                return machine
        raise boxd.NotFoundError(f"machine {id_or_name} not found")

    start_error: Exception | None = None
    start_delay: float = 0

    async def start(self, machine_id: str) -> None:
        self.started.append(machine_id)
        await anyio.sleep(self.start_delay)
        if self.start_error is not None:
            raise self.start_error
        self.machines[machine_id].status = self.start_status

    async def delete(self, machine_id: str) -> None:
        self.deleted.append(machine_id)
        if self.delete_error is not None:
            raise self.delete_error
        self.machines.pop(machine_id)

    async def exec(self, machine_id: str, argv: list[str], *, timeout: float) -> _Result:
        assert argv == ["pwd", "-P"]
        if self.pwd_answers:
            answer = self.pwd_answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return _Result(stdout="/home/boxd\n", exit_code=0)

    def stream_exec(self, machine_id: str, *, command: str, close_stdin: bool) -> _Stream:
        assert close_stdin
        self.commands.append(command)
        stream = _Stream(self.scripts.pop(0) if self.scripts else _Script())
        self.streams.append(stream)
        return stream


@dataclass
class _Boxd:
    machines: _Machines = field(default_factory=_Machines)
    opened: list[dict[str, Any]] = field(default_factory=list)
    closed: int = 0

    def __call__(self, **options: Any) -> _Boxd:
        self.opened.append(options)
        return self

    async def close(self) -> None:
        self.closed += 1

    async def __aenter__(self) -> _Boxd:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> _Boxd:
    client = _Boxd()
    monkeypatch.setattr(boxd, "AsyncBoxd", client)
    monkeypatch.setattr(module, "POLL_SECONDS", 0)
    return client


def _ref(machine_id: str) -> WorkspaceRef:
    return WorkspaceRef(provider="boxd", id=machine_id)


class TestCreateAndRun:
    async def test_creates_an_isolated_machine_and_runs_in_its_home(self, fake: _Boxd) -> None:
        capability = BoxdWorkspace(
            api_key="key",
            region="fra",
            org="acme",
            create_options={"vcpu": 4, "labels": {"team": "a"}},
            env={"A": "1"},
            name_prefix="t-",
        )
        backend = capability.backend()
        assert backend.ref is None
        assert await backend.working_dir() == "/home/boxd"
        assert backend.ref == _ref("m-0")
        name, options = fake.machines.created[0]
        assert name.startswith("t-")
        assert options == {"vcpu": 4, "labels": {"team": "a"}, "org": "acme", "isolated": True}
        assert fake.opened == [{"api_key": "key", "region": "fra"}]

        fake.machines.scripts.append(
            _Script(chunks=[_Chunk(b"out"), _Chunk(b"err", is_stderr=True)], exit_code=3)
        )
        result = await backend.run(["prog", "a b"], env={"B": "2"})

        assert (result.stdout, result.stderr, result.exit_code) == ("out", "err", 3)
        assert fake.machines.commands == [
            "cd -- /home/boxd || exit; exec env -- A=1 B=2 prog 'a b' </dev/null"
        ]
        assert fake.machines.streams[0].closed
        assert len(fake.opened) == 1

    async def test_a_shell_string_runs_under_sh_without_env(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        await backend.run("echo $HOME", shell=True)
        assert fake.machines.commands == [
            "cd -- /home/boxd || exit; exec /bin/sh -c 'echo $HOME' </dev/null"
        ]

    async def test_undecodable_bytes_are_replaced(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        fake.machines.scripts.append(_Script(chunks=[_Chunk(b"\xff")]))
        assert (await backend.run(["prog"])).stdout == "�"

    async def test_a_create_that_was_taken_attaches_to_the_machine(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        name = backend._new_name  # pyright: ignore[reportPrivateUsage]
        fake.machines.machines["m-7"] = _Machine("m-7", name)
        fake.machines.create_error = boxd.ConflictError("name taken")
        await backend.working_dir()
        assert backend.ref == _ref("m-7")

    async def test_a_machine_briefly_unknown_after_create_is_waited_for(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        fake.machines.get_errors.append(boxd.NotFoundError("not yet"))
        fake.machines.pwd_answers.extend(
            [boxd.APIConnectionError("agent not up"), _Result(stdout="", exit_code=1)]
        )
        assert await backend.working_dir() == "/home/boxd"

    async def test_refused_credentials_are_not_retried(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        fake.machines.get_errors.append(boxd.AuthenticationError("bad key"))
        with pytest.raises(boxd.AuthenticationError):
            await backend.working_dir()

    async def test_a_machine_that_never_gets_ready_times_out(
        self, fake: _Boxd, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(module, "READY_TIMEOUT_SECONDS", 0.05)
        fake.machines.machines["m-0"] = _Machine("m-0", "pending", status="starting")
        with pytest.raises(TimeoutError, match="did not accept commands"):
            await BoxdWorkspace().backend(_ref("m-0")).working_dir()

    async def test_a_machine_that_failed_while_starting_is_unavailable(self, fake: _Boxd) -> None:
        fake.machines.machines["m-0"] = _Machine("m-0", "kept", status="stopped")
        fake.machines.start_status = "failed"
        with pytest.raises(WorkspaceUnavailableError, match="is failed"):
            await BoxdWorkspace().backend(_ref("m-0")).working_dir()


class TestAttach:
    @pytest.mark.parametrize("status", ["running", "suspended", "hibernated"])
    async def test_a_ref_attaches_without_creating(self, fake: _Boxd, status: str) -> None:
        fake.machines.machines["m-0"] = _Machine("m-0", "kept", status=status)
        backend = BoxdWorkspace().backend(_ref("m-0"))
        await backend.run(["true"])
        assert fake.machines.created == [] and fake.machines.started == []

    async def test_a_stopped_machine_is_started(self, fake: _Boxd) -> None:
        fake.machines.machines["m-0"] = _Machine("m-0", "kept", status="stopped")
        await BoxdWorkspace().backend(_ref("m-0")).run(["true"])
        assert fake.machines.started == ["m-0"]

    @pytest.mark.parametrize(
        ("machine", "message"),
        [
            (None, "no longer exists"),
            (_Machine("m-0", "kept", status="destroyed"), "is destroyed"),
            (_Machine("m-0", "kept", networking=_Networking(isolated=False)), "not isolated"),
        ],
    )
    async def test_a_ref_it_cannot_use_is_unavailable(
        self, fake: _Boxd, machine: _Machine | None, message: str
    ) -> None:
        if machine is not None:
            fake.machines.machines["m-0"] = machine
        with pytest.raises(WorkspaceUnavailableError, match=message):
            await BoxdWorkspace().backend(_ref("m-0")).working_dir()
        assert fake.machines.created == []

    def test_a_ref_from_another_provider_is_refused(self) -> None:
        with pytest.raises(ValueError, match="'boxd' workspace ref"):
            BoxdWorkspaceBackend(ref=WorkspaceRef(provider="docker", id="x"))


class TestNamedMachines:
    """`machine_name`: the configurer names the machine, so any client finds it."""

    async def test_the_first_operation_creates_it_under_the_name(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace(machine_name="conv-1").backend()
        await backend.run(["true"])
        assert fake.machines.created[0][0] == "conv-1"
        assert backend.ref == _ref("conv-1")

    async def test_an_existing_one_is_attached(self, fake: _Boxd) -> None:
        fake.machines.machines["m-9"] = _Machine("m-9", "conv-2")
        backend = BoxdWorkspace(machine_name="conv-2").backend()
        await backend.run(["true"])
        assert fake.machines.created == []
        assert backend.ref == _ref("conv-2")

    async def test_one_gone_for_good_is_unavailable(self, fake: _Boxd) -> None:
        fake.machines.machines["m-9"] = _Machine("m-9", "conv-3", status="failed")
        with pytest.raises(WorkspaceUnavailableError, match="is failed"):
            await BoxdWorkspace(machine_name="conv-3").backend().run(["true"])
        assert fake.machines.created == []

    def test_a_ref_naming_another_machine_is_left_to_another_capability(self) -> None:
        capability = BoxdWorkspace(machine_name="conv-4")
        ctx: Any = _Context()
        assert capability.get_workspace(ctx, ref=_ref("x")) is None
        assert isinstance(capability.get_workspace(ctx, ref=_ref("conv-4")), BoxdWorkspaceBackend)


class TestCommandEnds:
    async def test_a_deadline_ends_the_command_with_its_output_so_far(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        fake.machines.scripts.append(_Script(chunks=[_Chunk(b"first\n")], hang=True))
        with pytest.raises(WorkspaceTimeoutError, match="after 0.2 seconds") as caught:
            await backend.run(["sleep", "30"], timeout=0.2)
        assert caught.value.stdout == "first\n"
        assert fake.machines.streams[0].closed

    async def test_cancellation_closes_the_stream(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        await backend.working_dir()
        fake.machines.scripts.append(_Script(hang=True))
        with anyio.move_on_after(0.2):
            await backend.run(["sleep", "30"])
        assert fake.machines.streams[0].closed

    async def test_output_over_the_limit_is_an_error(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        fake.machines.scripts.append(
            _Script(chunks=[_Chunk(b"x" * MAX_RUN_OUTPUT_BYTES), _Chunk(b"y", is_stderr=True)])
        )
        with pytest.raises(WorkspaceOutputLimitError):
            await backend.run(["yes"])
        assert fake.machines.streams[0].closed

    async def test_a_silent_command_ended_by_boxd_is_a_timeout(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        silent = boxd.APIStatusError("no output", code="deadline_exceeded")
        fake.machines.scripts.append(_Script(chunks=[_Chunk(b"started")], error=silent))
        with pytest.raises(WorkspaceTimeoutError, match="time limit") as caught:
            await backend.run(["sleep", "3600"])
        assert caught.value.stdout == "started"

    async def test_a_stream_without_an_exit_status_is_an_error(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        fake.machines.scripts.append(_Script(exit_code=None))
        with pytest.raises(WorkspaceError, match="without an exit status"):
            await backend.run(["true"])

    @pytest.mark.parametrize("status", [None, "destroyed"])
    async def test_a_machine_lost_mid_command_is_unavailable(
        self, fake: _Boxd, status: str | None
    ) -> None:
        backend = BoxdWorkspace().backend()
        await backend.working_dir()
        if status is None:
            del fake.machines.machines["m-0"]
        else:
            fake.machines.machines["m-0"].status = status
        fake.machines.scripts.append(_Script(error=boxd.APIConnectionError("stream reset")))
        with pytest.raises(WorkspaceUnavailableError, match="went away"):
            await backend.run(["sleep", "30"])

    @pytest.mark.parametrize(
        "error",
        [boxd.APIStatusError("internal", code="internal"), boxd.APIConnectionError("reset")],
    )
    async def test_other_failures_pass_through_while_the_machine_runs(
        self, fake: _Boxd, error: boxd.BoxdError
    ) -> None:
        backend = BoxdWorkspace().backend()
        await backend.working_dir()
        fake.machines.scripts.append(_Script(error=error))
        with pytest.raises(type(error)):
            await backend.run(["true"])

    async def test_a_failure_whose_cause_cannot_be_read_passes_through(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        await backend.working_dir()
        fake.machines.scripts.append(_Script(error=boxd.APIConnectionError("reset")))
        fake.machines.get_errors.append(boxd.APIConnectionError("still unreachable"))
        with pytest.raises(boxd.APIConnectionError, match="reset"):
            await backend.run(["true"])


class TestStoppedMachines:
    async def test_a_machine_stopped_between_commands_is_started_and_the_command_runs(
        self, fake: _Boxd
    ) -> None:
        backend = BoxdWorkspace().backend()
        await backend.working_dir()
        fake.machines.machines["m-0"].status = "stopped"
        fake.machines.scripts.extend(
            [_Script(raise_on_open=boxd.ConflictError("stopped")), _Script(exit_code=0)]
        )
        assert (await backend.run(["true"])).exit_code == 0
        assert fake.machines.started == ["m-0"]
        assert len(fake.machines.commands) == 2

    async def test_a_conflict_on_a_running_machine_passes_through(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        await backend.working_dir()
        fake.machines.scripts.append(_Script(raise_on_open=boxd.ConflictError("agent outdated")))
        with pytest.raises(boxd.ConflictError):
            await backend.run(["true"])
        assert fake.machines.started == []

    async def test_a_machine_deleted_during_the_second_try_is_unavailable(
        self, fake: _Boxd
    ) -> None:
        backend = BoxdWorkspace().backend()
        await backend.working_dir()
        fake.machines.machines["m-0"].status = "stopped"
        fake.machines.scripts.extend(
            [
                _Script(raise_on_open=boxd.ConflictError("stopped")),
                _Script(
                    before=lambda: fake.machines.machines.pop("m-0"),
                    raise_on_open=boxd.APIConnectionError("reset"),
                ),
            ]
        )
        with pytest.raises(WorkspaceUnavailableError, match="went away"):
            await backend.run(["true"])

    async def test_the_second_try_passes_other_failures_through(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        await backend.working_dir()
        fake.machines.machines["m-0"].status = "stopped"
        fake.machines.scripts.extend(
            [
                _Script(raise_on_open=boxd.ConflictError("stopped")),
                _Script(raise_on_open=boxd.APIConnectionError("reset")),
            ]
        )
        with pytest.raises(boxd.APIConnectionError):
            await backend.run(["true"])


class TestClients:
    async def test_a_shared_client_is_used_and_not_closed(self, fake: _Boxd) -> None:
        shared = _Boxd(machines=fake.machines)
        capability = BoxdWorkspace(client=shared)  # type: ignore[arg-type]
        backend = capability.backend()
        await backend.run(["true"])
        await backend.aclose()
        await backend.purge()
        assert fake.opened == [] and shared.closed == 0
        assert fake.machines.deleted == ["m-0"]

    async def test_a_standalone_backend_closes_its_own_client(self, fake: _Boxd) -> None:
        backend = BoxdWorkspaceBackend()
        await backend.aclose()
        await backend.run(["true"])
        await backend.aclose()
        assert fake.closed == 1
        await backend.run(["true"])
        assert len(fake.opened) == 2

    async def test_backends_of_one_capability_share_its_client(self, fake: _Boxd) -> None:
        capability = BoxdWorkspace()
        for _ in range(3):
            backend = capability.backend()
            await backend.run(["true"])
            await backend.aclose()
        assert len(fake.opened) == 1 and fake.closed == 0
        await capability.aclose()
        assert fake.closed == 1

    async def test_a_client_from_another_event_loop_is_replaced_not_closed(
        self, fake: _Boxd
    ) -> None:
        backend = BoxdWorkspaceBackend()
        await backend.run(["true"])
        backend._clients._loop = None  # pyright: ignore[reportPrivateUsage]
        await backend.aclose()
        assert fake.closed == 0
        await backend.run(["true"])
        backend._clients._loop = None  # pyright: ignore[reportPrivateUsage]
        await backend.run(["true"])
        assert len(fake.opened) == 3


class TestDestroy:
    async def test_purge_deletes_the_machine_once(self, fake: _Boxd) -> None:
        await BoxdWorkspace().backend().purge()
        backend = BoxdWorkspace().backend()
        await backend.working_dir()
        await backend.purge()
        await backend.purge()
        assert fake.machines.deleted == ["m-0"]

    async def test_destroy(self, fake: _Boxd) -> None:
        fake.machines.machines["kept"] = _Machine("kept", "kept")
        await BoxdWorkspace().destroy(_ref("kept"))
        assert fake.machines.deleted == ["kept"]
        with pytest.raises(ValueError, match="'boxd' workspace ref"):
            await BoxdWorkspace().destroy(WorkspaceRef(provider="docker", id="x"))

    async def test_a_machine_not_isolated_is_never_deleted(self, fake: _Boxd) -> None:
        fake.machines.machines["other"] = _Machine(
            "other", "other", networking=_Networking(isolated=False)
        )
        with pytest.raises(ValueError, match="not isolated"):
            await BoxdWorkspace().destroy(_ref("other"))
        assert fake.machines.deleted == []

    async def test_a_machine_deleted_meanwhile_is_fine(self, fake: _Boxd) -> None:
        fake.machines.machines["kept"] = _Machine("kept", "kept")
        fake.machines.delete_error = boxd.NotFoundError("already gone")
        await BoxdWorkspace().destroy(_ref("kept"))


@dataclass
class _Context:
    run_id: str | None = "run-1"


class TestBoxdWorkspace:
    def test_a_foreign_ref_is_left_to_another_capability(self) -> None:
        capability = BoxdWorkspace()
        ctx: Any = _Context()
        assert capability.get_workspace(ctx, ref=WorkspaceRef(provider="e2b", id="x")) is None
        assert isinstance(capability.get_workspace(ctx, ref=None), BoxdWorkspaceBackend)

    def test_deferred_loading_is_refused(self) -> None:
        with pytest.raises(UserError, match="defer_loading"):
            BoxdWorkspace(defer_loading=True)

    def test_create_options_cannot_override_name_org_or_isolation(self) -> None:
        with pytest.raises(UserError, match="isolated, name"):
            BoxdWorkspace(create_options={"isolated": False, "name": "x"})

    @pytest.mark.parametrize(
        "option", ["isolated", "name", "org", "networks", "shared", "region", "os", "spec"]
    )
    def test_create_options_cannot_break_isolation_or_placement(self, option: str) -> None:
        with pytest.raises(UserError, match=option):
            BoxdWorkspace(create_options={option: "x"})
        with pytest.raises(UserError, match=option):
            BoxdWorkspaceBackend(create_options={option: "x"})

    async def test_destroy_uses_the_shared_client(self, fake: _Boxd) -> None:
        fake.machines.machines["kept"] = _Machine("kept", "kept")
        shared = _Boxd(machines=fake.machines)
        await BoxdWorkspace(client=shared).destroy(_ref("kept"))  # type: ignore[arg-type]
        assert fake.opened == [] and fake.machines.deleted == ["kept"]


class TestCreateIsNeverLost:
    """A machine boxd made is found again: by its ref, or by the name it was created under."""

    async def test_concurrent_first_use_creates_one_machine(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        fake.machines.create_delay = 0.05
        async with anyio.create_task_group() as group:
            for _ in range(5):
                group.start_soon(backend.run, ["true"])
        assert len(fake.machines.created) == 1

    async def test_a_cancelled_first_operation_still_records_the_ref(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        fake.machines.create_delay = 0.2
        with anyio.move_on_after(0.05):
            await backend.working_dir()
        assert backend.ref == _ref("m-0")
        await backend.purge()
        assert fake.machines.deleted == ["m-0"]

    async def test_a_lost_answer_is_found_by_name(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        fake.machines.lost_answer = boxd.APIConnectionError("reset after create")
        await backend.working_dir()
        assert backend.ref == _ref("m-0") and len(fake.machines.created) == 1

    async def test_a_failed_create_is_retried_under_the_same_name(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        fake.machines.create_error = boxd.APIConnectionError("unreachable")
        with pytest.raises(boxd.APIConnectionError):
            await backend.working_dir()
        assert backend.ref is None
        await backend.purge()
        await backend.working_dir()
        names = [name for name, _ in fake.machines.created]
        assert len(names) == 2 and names[0] == names[1]
        assert backend.ref == _ref("m-0")

    async def test_purge_after_a_lost_answer_deletes_by_name(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        fake.machines.lost_answer = boxd.APIConnectionError("reset after create")
        fake.machines.get_errors.append(boxd.APIConnectionError("also unreachable"))
        with pytest.raises(boxd.APIConnectionError):
            await backend.working_dir()
        assert backend.ref is None
        await backend.purge()
        assert fake.machines.deleted == ["m-0"]

    async def test_a_conflict_with_nothing_under_the_name_is_raised(self, fake: _Boxd) -> None:
        fake.machines.create_error = boxd.ConflictError("snapshot is archived")
        with pytest.raises(boxd.ConflictError, match="archived"):
            await BoxdWorkspace().backend().working_dir()

    async def test_a_taken_name_on_a_machine_not_isolated_is_refused(self, fake: _Boxd) -> None:
        fake.machines.machines["m-5"] = _Machine(
            "m-5", "conv-x", networking=_Networking(isolated=False)
        )
        fake.machines.get_errors.append(boxd.NotFoundError("not yet"))
        fake.machines.create_error = boxd.ConflictError("name taken")
        with pytest.raises(WorkspaceUnavailableError, match="not isolated"):
            await BoxdWorkspace(machine_name="conv-x").backend().working_dir()

    async def test_a_named_machine_that_was_stopped_is_started(self, fake: _Boxd) -> None:
        fake.machines.machines["m-9"] = _Machine("m-9", "conv-y", status="stopped")
        await BoxdWorkspace(machine_name="conv-y").backend().run(["true"])
        assert fake.machines.started == ["m-9"]


class TestNothingRunsTwice:
    async def test_a_conflict_after_output_is_raised_not_retried(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        await backend.working_dir()
        fake.machines.machines["m-0"].status = "stopped"
        fake.machines.scripts.append(
            _Script(chunks=[_Chunk(b"charged card")], error=boxd.ConflictError("stopped"))
        )
        with pytest.raises(boxd.ConflictError):
            await backend.run(["charge"])
        assert len(fake.machines.commands) == 1 and fake.machines.started == []

    async def test_a_second_refusal_is_raised(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        await backend.working_dir()
        fake.machines.machines["m-0"].status = "stopped"
        fake.machines.scripts.extend(
            [
                _Script(raise_on_open=boxd.ConflictError("stopped")),
                _Script(raise_on_open=boxd.ConflictError("still refused")),
            ]
        )
        with pytest.raises(boxd.ConflictError, match="still refused"):
            await backend.run(["true"])
        assert len(fake.machines.commands) == 2

    async def test_the_restart_counts_against_the_timeout(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        await backend.working_dir()
        fake.machines.machines["m-0"].status = "stopped"
        fake.machines.start_delay = 0.2
        fake.machines.scripts.append(_Script(raise_on_open=boxd.ConflictError("stopped")))
        with pytest.raises(WorkspaceTimeoutError):
            await backend.run(["true"], timeout=0.1)
        assert len(fake.machines.commands) == 1

    async def test_a_machine_another_command_is_starting_is_waited_for(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        await backend.working_dir()
        fake.machines.machines["m-0"].status = "starting"
        fake.machines.scripts.append(_Script(raise_on_open=boxd.ConflictError("starting")))
        fake.machines.get_errors.extend([None, None])

        async def started() -> None:
            await anyio.sleep(0.05)
            fake.machines.machines["m-0"].status = "running"

        async with anyio.create_task_group() as group:
            group.start_soon(started)
            assert (await backend.run(["true"])).exit_code == 0
        assert fake.machines.started == []

    async def test_a_start_that_conflicts_is_tolerated(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        await backend.working_dir()
        fake.machines.machines["m-0"].status = "stopped"
        fake.machines.start_error = boxd.ConflictError("already starting")
        fake.machines.scripts.append(_Script(raise_on_open=boxd.ConflictError("stopped")))

        async def running() -> None:
            await anyio.sleep(0.05)
            fake.machines.machines["m-0"].status = "running"

        async with anyio.create_task_group() as group:
            group.start_soon(running)
            assert (await backend.run(["true"])).exit_code == 0

    async def test_a_refused_command_on_a_failed_machine_is_unavailable(self, fake: _Boxd) -> None:
        backend = BoxdWorkspace().backend()
        await backend.working_dir()
        fake.machines.machines["m-0"].status = "failed"
        fake.machines.scripts.append(_Script(raise_on_open=boxd.ConflictError("failed")))
        with pytest.raises(WorkspaceUnavailableError, match="is failed"):
            await backend.run(["true"])

    async def test_a_machine_deleted_while_waiting_is_unavailable(self, fake: _Boxd) -> None:
        fake.machines.machines["m-0"] = _Machine("m-0", "kept")
        fake.machines.get_errors.extend([None, boxd.NotFoundError("deleted")])
        with pytest.raises(WorkspaceUnavailableError, match="no longer exists"):
            await BoxdWorkspace().backend(_ref("m-0")).working_dir()
