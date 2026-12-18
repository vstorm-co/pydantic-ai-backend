"""The console tools emit Harness file events, so `ReportStaleFiles` sees what the model read.

Most tests swap in stand-in event classes, so they run where Harness is not installed.
Agent runs that deliver events need the Pydantic AI Harness 0.75 is built on; the
emitter's own tests use a stub context and run on every version.
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic_ai import Agent, CapabilityEvent, FunctionToolset, RunContext
from pydantic_ai.capabilities import AbstractCapability, Toolset, on_event
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.workspaces import Workspace

from pydantic_ai_backends import ConsoleCapability, create_console_toolset
from pydantic_ai_backends.permissions import (
    OperationPermissions,
    PermissionRule,
    PermissionRuleset,
)
from pydantic_ai_backends.toolsets import _file_events
from pydantic_ai_backends.workspaces import StateWorkspace
from tests.support import Raising, call, ctx, document, local
from tests.test_workspace_sandboxd import service  # noqa: F401

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000154a24f0f0000000049454e44ae426082"
)


delivers_events = pytest.mark.skipif(
    tuple(int(part) for part in version("pydantic-ai-slim").split(".")[:2]) < (2, 75),
    reason="capability tool events reach listeners from Pydantic AI 2.75, Harness 0.75's floor",
)


@dataclass(kw_only=True)
class ReadEvent(CapabilityEvent, namespace="test_file_events"):
    path: str
    root_dir: str
    content_hash: str


@dataclass(kw_only=True)
class WrittenEvent(CapabilityEvent, namespace="test_file_events"):
    path: str
    root_dir: str
    content_hash: str


@dataclass
class Recorder(AbstractCapability[Any]):
    events: list[ReadEvent | WrittenEvent] = field(default_factory=list)

    @on_event(ReadEvent, WrittenEvent)
    async def _record(self, ctx: RunContext[Any], event: ReadEvent | WrittenEvent) -> None:
        self.events.append(event)


@pytest.fixture
def stand_in_events(monkeypatch: pytest.MonkeyPatch) -> None:
    stand_in = SimpleNamespace(FileReadEvent=ReadEvent, FileWrittenEvent=WrittenEvent)
    monkeypatch.setattr(_file_events, "harness_file_system", lambda: stand_in)


def payload(events: list[ReadEvent | WrittenEvent]) -> list[tuple[str, str, str, str]]:
    return [(type(e).__name__, e.path, e.root_dir, e.content_hash) for e in events]


def sha12(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:12]


Call = tuple[str, dict[str, Any]]


def scripted(calls: list[Call], *, call_id: str | None = None) -> FunctionModel:
    """A model that makes `calls` one per turn, then answers "done".

    `call_id` gives every call the same id, as providers that number each response's
    calls from zero do.
    """

    def turn(messages: list[ModelMessage]) -> Call | None:
        index = sum(isinstance(message, ModelResponse) for message in messages)
        return calls[index] if index < len(calls) else None

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call = turn(messages)
        if call is None:
            return ModelResponse(parts=[TextPart("done")])
        part = (
            ToolCallPart(call[0], call[1])
            if call_id is None
            else ToolCallPart(call[0], call[1], call_id)
        )
        return ModelResponse(parts=[part])

    async def stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
        call = turn(messages)
        if call is None:
            yield "done"
        else:
            yield {
                0: DeltaToolCall(name=call[0], json_args=json.dumps(call[1]), tool_call_id=call_id)
            }

    return FunctionModel(respond, stream_function=stream)


async def run(capabilities: list[Any], calls: list[Call], **agent: Any) -> Recorder:
    recorder = Recorder()
    await Agent(scripted(calls), capabilities=[*capabilities, recorder], **agent).run("go")
    return recorder


def state_with(files: dict[str, bytes]) -> StateWorkspace:
    from pydantic_ai_backends import StateBackend

    state = StateBackend()
    for path, data in files.items():
        state.write_bytes(path, data)
    return StateWorkspace(store={"doc": state})


async def state_run(
    files: dict[str, bytes], calls: list[Call], **console: Any
) -> list[ReadEvent | WrittenEvent]:
    from pydantic_ai.workspaces import WorkspaceRef

    recorder = Recorder()
    agent = Agent(
        scripted(calls),
        capabilities=[
            state_with(files),
            ConsoleCapability(include_execute=False, **console),
            recorder,
        ],
    )
    await agent.run("go", workspace=WorkspaceRef(provider="state", id="doc"))
    return recorder.events


@delivers_events
@pytest.mark.usefixtures("stand_in_events")
class TestEmitted:
    async def test_a_read_reports_the_whole_files_hash(self):
        events = await state_run(
            {"/notes.md": b"one\ntwo\n"}, [("read_file", {"path": "/notes.md", "limit": 1})]
        )

        assert payload(events) == [("ReadEvent", "notes.md", "/", sha12(b"one\ntwo\n"))]
        assert events[0].tool_name == "read_file"

    @pytest.mark.parametrize("path", ["notes.md", "./notes.md", "/src/../notes.md", "//notes.md"])
    async def test_paths_are_normalized_relative_to_the_root(self, path: str):
        events = await state_run({"/notes.md": b"x"}, [("read_file", {"path": path})])

        assert [(event.path, event.root_dir) for event in events] == [("notes.md", "/")]

    async def test_a_write_reports_the_bytes_written(self):
        content = "a\r\nb\r\n"
        events = await state_run(
            {},
            [
                ("write_file", {"path": "/out.txt", "content": content}),
                ("read_file", {"path": "/out.txt"}),
            ],
        )

        written, read = events
        assert isinstance(written, WrittenEvent)
        assert written.content_hash == sha12(content.encode()) == read.content_hash

    async def test_an_unchanged_write_still_reports_the_hash(self):
        calls: list[Call] = [("write_file", {"path": "/same.txt", "content": "same"})] * 2
        events = await state_run({"/same.txt": b"same"}, calls)

        assert [type(event) for event in events] == [WrittenEvent, WrittenEvent]
        assert {event.content_hash for event in events} == {sha12(b"same")}

    async def test_an_edit_reports_the_edited_file(self):
        events = await state_run(
            {"/app.py": b"x = 1\n"},
            [("edit_file", {"path": "/app.py", "old_string": "1", "new_string": "2"})],
        )

        assert payload(events) == [("WrittenEvent", "app.py", "/", sha12(b"x = 2\n"))]

    async def test_hashline_read_and_edit_report_their_hashes(self):
        from pydantic_ai_backends.hashline import line_hash

        events = await state_run(
            {"/notes.md": b"one\ntwo\n"},
            [
                ("read_file", {"path": "/notes.md"}),
                (
                    "hashline_edit",
                    {
                        "path": "/notes.md",
                        "start_line": 2,
                        "start_hash": line_hash("two"),
                        "new_content": "three",
                    },
                ),
            ],
            edit_format="hashline",
        )

        assert [(type(event), event.content_hash) for event in events] == [
            (ReadEvent, sha12(b"one\ntwo\n")),
            (WrittenEvent, sha12(b"one\nthree\n")),
        ]

    async def test_an_image_read_reports_the_files_bytes(self):
        events = await state_run({"/dot.png": PNG}, [("read_file", {"path": "/dot.png"})])

        assert payload(events) == [("ReadEvent", "dot.png", "/", sha12(PNG))]

    async def test_tools_from_a_toolset_capability_emit_too(self):
        from pydantic_ai.workspaces import WorkspaceRef

        recorder = Recorder()
        agent = Agent(
            scripted([("read_file", {"path": "/notes.md"})]),
            capabilities=[
                state_with({"/notes.md": b"x"}),
                Toolset(create_console_toolset(include_execute=False)),
                recorder,
            ],
        )
        await agent.run("go", workspace=WorkspaceRef(provider="state", id="doc"))

        assert len(recorder.events) == 1


@delivers_events
@pytest.mark.usefixtures("stand_in_events")
class TestExposedNames:
    @pytest.mark.parametrize(
        ("wrap", "tool"),
        [
            (lambda console: console.prefixed("ws"), "ws_read_file"),
            (lambda console: console.renamed({"open_file": "read_file"}), "open_file"),
        ],
    )
    async def test_a_prefixed_or_renamed_console_under_a_capability_emits(
        self, wrap: Any, tool: str
    ):
        from pydantic_ai.workspaces import WorkspaceRef

        recorder = Recorder()
        agent = Agent(
            scripted([(tool, {"path": "/notes.md"})]),
            capabilities=[
                state_with({"/notes.md": b"x"}),
                Toolset(wrap(create_console_toolset(include_execute=False))),
                recorder,
            ],
        )
        await agent.run("go", workspace=WorkspaceRef(provider="state", id="doc"))

        assert payload(recorder.events) == [("ReadEvent", "notes.md", "/", sha12(b"x"))]

    @pytest.mark.parametrize(
        ("wrap", "tool"),
        [
            (lambda console: console.prefixed("ws"), "ws_read_file"),
            (lambda console: console.renamed({"open_file": "read_file"}), "open_file"),
        ],
    )
    async def test_a_plain_console_beside_a_capability_tool_of_the_same_name_emits_nothing(
        self, wrap: Any, tool: str
    ):
        from pydantic_ai.workspaces import WorkspaceRef

        other = FunctionToolset()

        @other.tool_plain
        def read_file(path: str) -> str:
            return "someone else's"

        recorder = Recorder()
        agent = Agent(
            scripted([(tool, {"path": "/notes.md"})]),
            toolsets=[wrap(create_console_toolset(include_execute=False))],
            capabilities=[state_with({"/notes.md": b"x"}), Toolset(other), recorder],
        )
        result = await agent.run("go", workspace=WorkspaceRef(provider="state", id="doc"))

        assert recorder.events == []
        assert result.output == "done"


@delivers_events
@pytest.mark.usefixtures("stand_in_events")
class TestReusedCallIds:
    """Both calls share one id, so the current call is told apart by being the newest."""

    @staticmethod
    def _tool(name: str) -> FunctionToolset:
        toolset = FunctionToolset()

        @toolset.tool_plain(name=name)
        def answer() -> str:
            return name

        return toolset

    async def test_a_plain_console_after_a_capability_tool_emits_nothing(self):
        from pydantic_ai.workspaces import WorkspaceRef

        recorder = Recorder()
        agent = Agent(
            scripted([("note", {}), ("ws_read_file", {"path": "/notes.md"})], call_id="call_0"),
            toolsets=[create_console_toolset(include_execute=False).prefixed("ws")],
            capabilities=[state_with({"/notes.md": b"x"}), Toolset(self._tool("note")), recorder],
        )
        result = await agent.run("go", workspace=WorkspaceRef(provider="state", id="doc"))

        assert recorder.events == []
        assert result.output == "done"

    async def test_a_capability_console_after_a_plain_tool_emits(self):
        from pydantic_ai.workspaces import WorkspaceRef

        recorder = Recorder()
        agent = Agent(
            scripted([("ping", {}), ("read_file", {"path": "/notes.md"})], call_id="call_0"),
            toolsets=[self._tool("ping")],
            capabilities=[
                state_with({"/notes.md": b"x"}),
                Toolset(create_console_toolset(include_execute=False)),
                recorder,
            ],
        )
        await agent.run("go", workspace=WorkspaceRef(provider="state", id="doc"))

        assert payload(recorder.events) == [("ReadEvent", "notes.md", "/", sha12(b"x"))]


@delivers_events
@pytest.mark.usefixtures("stand_in_events")
class TestNotEmitted:
    @pytest.mark.parametrize(
        "call",
        [
            ("read_file", {"path": "/missing.txt"}),
            ("read_file", {"path": "/missing.png"}),
            ("read_file", {"path": "/notes.md", "offset": 50}),
            ("edit_file", {"path": "/notes.md", "old_string": "absent", "new_string": "y"}),
            ("edit_file", {"path": "/missing.txt", "old_string": "a", "new_string": "b"}),
            ("write_file", {"path": "/notes.md/child.txt", "content": "y"}),
            ("ls", {"path": "/"}),
            ("glob", {"pattern": "*.md", "path": "/"}),
            ("grep", {"pattern": "one", "path": "/"}),
        ],
    )
    async def test_by_a_failure_or_a_tool_that_reads_no_file(self, call: Call):
        events = await state_run({"/notes.md": b"one\ntwo\n"}, [call])

        assert events == []

    async def test_by_a_write_the_ruleset_refuses(self):
        from pydantic_ai.workspaces import WorkspaceRef

        from pydantic_ai_backends.permissions import PermissionDeniedError

        recorder = Recorder()
        agent = Agent(
            scripted([("write_file", {"path": "/secret.txt", "content": "x"})]),
            capabilities=[
                state_with({}),
                ConsoleCapability(include_execute=False, permissions=_deny_writes_to("secret")),
                recorder,
            ],
        )
        with pytest.raises(PermissionDeniedError):
            await agent.run("go", workspace=WorkspaceRef(provider="state", id="doc"))

        assert recorder.events == []

    async def test_by_tools_registered_as_a_plain_toolset(self):
        from pydantic_ai.workspaces import WorkspaceRef

        recorder = Recorder()
        agent = Agent(
            scripted([("write_file", {"path": "/a.txt", "content": "x"})]),
            toolsets=[create_console_toolset(include_execute=False)],
            capabilities=[state_with({}), recorder],
        )
        result = await agent.run("go", workspace=WorkspaceRef(provider="state", id="doc"))

        assert recorder.events == []
        assert result.output == "done"

    async def test_without_harness(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(_file_events, "harness_file_system", lambda: None)

        events = await state_run({"/notes.md": b"x"}, [("read_file", {"path": "/notes.md"})])

        assert events == []


def _deny_writes_to(name: str) -> PermissionRuleset:
    return PermissionRuleset(
        default="allow",
        write=OperationPermissions(rules=[PermissionRule(pattern=f"**/{name}*", action="deny")]),
    )


class TestLocate:
    @pytest.fixture
    def tree(self, tmp_path: Path) -> Iterator[Path]:
        root = tmp_path / "work"
        (root / "src").mkdir(parents=True)
        (root / "src" / "a.txt").write_text("inside")
        (tmp_path / "outside.txt").write_text("outside")
        (root / "inner").symlink_to(root / "src")
        (root / "escape").symlink_to(tmp_path / "outside.txt")
        (tmp_path / "way-in").symlink_to(root / "src" / "a.txt")
        yield root

    async def test_a_path_inside_is_relative_to_the_resolved_root(self, tree: Path):
        located = await _file_events.locate(local(tree), "./src/../src/a.txt")

        assert located == ("src/a.txt", str(tree.resolve()))

    async def test_an_absolute_path_outside_has_no_location(self, tree: Path):
        assert await _file_events.locate(local(tree), str(tree.parent / "outside.txt")) is None

    async def test_a_symlink_leading_outside_has_no_location(self, tree: Path):
        assert await _file_events.locate(local(tree), "escape") is None

    async def test_a_symlink_inside_keeps_the_name_it_was_reached_by(self, tree: Path):
        located = await _file_events.locate(local(tree), "inner/a.txt")

        assert located == ("inner/a.txt", str(tree.resolve()))

    async def test_a_symlink_outside_leading_inside_is_named_by_its_real_path(self, tree: Path):
        located = await _file_events.locate(local(tree), str(tree.parent / "way-in"))

        assert located == ("src/a.txt", str(tree.resolve()))

    async def test_a_workspace_that_cannot_resolve_has_no_location(self):
        assert await _file_events.locate(Workspace(Raising(OSError("gone"))), "a.txt") is None


@dataclass
class StubContext:
    """What the emitter reads of a run context, recording what it emits."""

    workspace: Workspace
    emitted: list[Any] = field(default_factory=list)

    async def emit(self, event: Any) -> Any:
        self.emitted.append(event)
        return event


@pytest.mark.usefixtures("stand_in_events")
class TestEmitter:
    @pytest.fixture(autouse=True)
    def _from_a_capability(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_file_events, "from_capability", lambda ctx: True)

    async def test_a_read_and_a_write_carry_the_location_and_hash(self):
        stub = StubContext(document())

        await _file_events.emit_read(stub, "./a.txt", b"x")  # type: ignore[arg-type]
        await _file_events.emit_written(stub, "/b.txt", b"y")  # type: ignore[arg-type]

        assert payload(stub.emitted) == [
            ("ReadEvent", "a.txt", "/", sha12(b"x")),
            ("WrittenEvent", "b.txt", "/", sha12(b"y")),
        ]

    async def test_a_path_with_no_location_emits_nothing(self, tmp_path: Path):
        stub = StubContext(local(tmp_path))

        await _file_events.emit_read(stub, "/elsewhere/a.txt", b"x")  # type: ignore[arg-type]

        assert stub.emitted == []

    async def test_nothing_is_emitted_without_harness(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(_file_events, "harness_file_system", lambda: None)
        stub = StubContext(document())

        await _file_events.emit_read(stub, "a.txt", b"x")  # type: ignore[arg-type]

        assert stub.emitted == []


@pytest.mark.parametrize(
    ("tool", "args", "answer"),
    [
        ("read_file", {"path": "/notes.md"}, "one"),
        ("edit_file", {"path": "/notes.md", "old_string": "one", "new_string": "1"}, "Edited"),
    ],
)
async def test_no_event_when_the_file_cannot_be_read_back(
    tool: str, args: dict[str, Any], answer: str, monkeypatch: pytest.MonkeyPatch
):
    from pydantic_ai_backends.toolsets import _tracking

    async def unreadable(*args: Any) -> None:
        return None

    async def emitted(*args: Any) -> None:
        raise AssertionError("no event without the file's bytes")

    monkeypatch.setattr(_tracking, "record_path_read", unreadable)
    monkeypatch.setattr(_file_events, "emit_read", emitted)
    monkeypatch.setattr(_file_events, "emit_written", emitted)
    toolset = create_console_toolset(include_execute=False)

    assert answer in await call(toolset, tool, ctx(document({"/notes.md": "one\n"})), **args)


class TestHelpers:
    def test_the_import_falls_back_to_none_without_harness(self, monkeypatch: pytest.MonkeyPatch):
        _file_events.harness_file_system.cache_clear()
        monkeypatch.setitem(sys.modules, "pydantic_ai_harness.file_system", None)
        try:
            assert _file_events.harness_file_system() is None
        finally:
            _file_events.harness_file_system.cache_clear()

    def test_a_context_outside_a_run_is_not_from_a_capability(self):
        assert _file_events.from_capability(ctx(document())) is False
        assert _file_events.from_capability(ctx(document(), tool_name="read_file")) is False

    def test_a_call_missing_from_the_history_is_not_from_a_capability(self):
        context = ctx(document(), tool_name="read_file", tool_call_id="call-1")

        assert _file_events.from_capability(context) is False


class TestWithHarness:
    """Against Harness itself: its event classes, its hash, and `ReportStaleFiles`."""

    @pytest.fixture(autouse=True)
    def _harness(self) -> None:
        pytest.importorskip("pydantic_ai_harness.file_system", exc_type=ImportError)

    def test_the_hash_is_the_one_harness_tools_report(self):
        from pydantic_ai_harness.file_system._content import bytes_hash

        for data in (b"", b"x", b"a\r\nb\n", PNG, "zażółć".encode()):
            assert _file_events.content_hash(data) == bytes_hash(data)

    async def test_the_harness_event_classes_are_emitted(self):
        from pydantic_ai.workspaces import WorkspaceRef
        from pydantic_ai_harness.file_system import FileReadEvent, FileWrittenEvent

        _file_events.harness_file_system.cache_clear()
        seen: list[Any] = []

        @dataclass
        class Listen(AbstractCapability[Any]):
            @on_event(FileReadEvent, FileWrittenEvent)
            async def _seen(self, ctx: RunContext[Any], event: Any) -> None:
                seen.append(event)

        agent = Agent(
            scripted(
                [
                    ("write_file", {"path": "/a.txt", "content": "x"}),
                    ("read_file", {"path": "/a.txt"}),
                ]
            ),
            capabilities=[state_with({}), ConsoleCapability(include_execute=False), Listen()],
        )
        await agent.run("go", workspace=WorkspaceRef(provider="state", id="doc"))

        assert [type(event) for event in seen] == [FileWrittenEvent, FileReadEvent]
        assert {(event.path, event.root_dir, event.content_hash) for event in seen} == {
            ("a.txt", "/", sha12(b"x"))
        }

    @pytest.mark.parametrize("environment", ["state", "sandboxd"])
    async def test_report_stale_files_names_a_file_changed_behind_the_model(
        self, environment: str, request: pytest.FixtureRequest
    ):
        _file_events.harness_file_system.cache_clear()
        workspace: Any = (
            StateWorkspace()
            if environment == "state"
            else request.getfixturevalue("service").capability()
        )
        notices = await self._stale_notices(workspace)

        assert notices == [(("notes.md",), "write_file")]

    async def test_report_stale_files_sees_nothing_without_the_events(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(_file_events, "harness_file_system", lambda: None)

        assert await self._stale_notices(StateWorkspace()) == []

    async def _stale_notices(self, workspace: Any) -> list[tuple[tuple[str, ...], str]]:
        """Each notice's changed paths, and the tool the model called in answer to it."""
        from pydantic_ai_harness import ReportStaleFiles
        from pydantic_ai_harness.report_stale_files import StaleFilesPart

        other_writer = FunctionToolset()

        @other_writer.tool
        async def change(ctx: RunContext[Any], content: str) -> str:
            await ctx.workspace.write_bytes("notes.md", content.encode())
            return "changed"

        agent = Agent(
            scripted(
                [
                    ("change", {"content": "first"}),
                    ("read_file", {"path": "notes.md"}),
                    ("change", {"content": "second"}),
                    ("write_file", {"path": "notes.md", "content": "mine"}),
                ]
            ),
            toolsets=[other_writer],
            capabilities=[workspace, ConsoleCapability(), ReportStaleFiles()],
        )
        history = (await agent.run("go")).all_messages()

        notices: list[tuple[tuple[str, ...], str]] = []
        for index, message in enumerate(history):
            for part in message.parts:
                if isinstance(part, StaleFilesPart):
                    answer = history[index + 1]
                    assert isinstance(answer, ModelResponse)
                    notices.append((tuple(part.changed), answer.tool_calls[0].tool_name))
        return notices
