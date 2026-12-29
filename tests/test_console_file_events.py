"""The console tools emit Pydantic AI Harness's file events.

`ReportStaleFiles` learns which files the model has seen from `FileReadEvent`
and `FileWrittenEvent`; any file tool takes part by emitting them. These tests
run real agents, because a capability event only reaches its listeners from a
capability's tool during a run, and check the events against the Harness's own
contract: the hash format, and a `path` that `root_dir` locates.
"""

from __future__ import annotations

import io
import json
import posixpath
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("pydantic_ai_harness")

from pydantic_ai import Agent
from pydantic_ai.capabilities import AbstractCapability, LocalWorkspace, on_event
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.workspaces import Workspace, WorkspaceError, WorkspaceRef
from pydantic_ai_harness import ReportStaleFiles
from pydantic_ai_harness.file_system import FileReadEvent, FileWrittenEvent
from pydantic_ai_harness.file_system._content import bytes_hash
from pydantic_ai_harness.report_stale_files import StaleFilesState

from pydantic_ai_backends import (
    ConsoleCapability,
    StateBackend,
    create_console_toolset,
)
from pydantic_ai_backends.toolsets import _events
from pydantic_ai_backends.workspaces import SandboxdWorkspace, StateWorkspace
from tests.support import Raising, call, ctx, document
from tests.test_workspace_sandboxd import TOKEN, Service
from tests.test_workspace_sandboxd import service as service

NOTES = b"one\ntwo\nthree\n"
DOC = WorkspaceRef(provider="state", id="doc")

Step = tuple[str, dict[str, Any]]


@dataclass
class Recorder(AbstractCapability[Any]):
    """Every file event the run emitted, in order."""

    events: list[FileReadEvent | FileWrittenEvent] = field(default_factory=list)

    @on_event(FileReadEvent, FileWrittenEvent)
    async def _record(self, ctx: Any, event: FileReadEvent | FileWrittenEvent) -> None:
        self.events.append(event)


@dataclass
class Script:
    """A model that makes `steps` one tool call at a time, then answers.

    `before` runs a hook ahead of the step with that index, which is how a test
    changes a file between two model requests. `history` is the finished run's
    messages, where `ReportStaleFiles` states the stale files; the model is shown
    them as a prompt.
    """

    steps: list[Step]
    before: dict[int, Callable[[], Any]] = field(default_factory=dict)
    history: list[ModelMessage] = field(default_factory=list)
    returns: list[str] = field(default_factory=list)

    def _next(self, messages: list[ModelMessage]) -> Step | None:
        last = messages[-1]
        assert isinstance(last, ModelRequest)
        self.returns.extend(
            str(part.content) for part in last.parts if isinstance(part, ToolReturnPart)
        )
        index = sum(isinstance(message, ModelResponse) for message in messages)
        hook = self.before.get(index)
        if hook is not None:
            hook()
        return self.steps[index] if index < len(self.steps) else None

    def model(self) -> FunctionModel:
        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            step = self._next(messages)
            if step is None:
                return ModelResponse(parts=[TextPart("done")])
            return ModelResponse(parts=[ToolCallPart(step[0], step[1])])

        async def stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[Any]:
            step = self._next(messages)
            if step is None:
                yield "done"
            else:
                yield {0: DeltaToolCall(name=step[0], json_args=json.dumps(step[1]))}

        return FunctionModel(respond, stream_function=stream)


def _state(files: dict[str, bytes] | None = None) -> tuple[StateBackend, StateWorkspace]:
    state = StateBackend()
    for path, data in (files if files is not None else {"/notes.md": NOTES}).items():
        state.write_bytes(path, data)
    return state, StateWorkspace(store={"doc": state})


async def _run(
    workspace: AbstractCapability[Any],
    steps: list[Step],
    *,
    console: ConsoleCapability | None = None,
    script: Script | None = None,
    extra: list[AbstractCapability[Any]] | None = None,
    ref: WorkspaceRef | None = DOC,
) -> tuple[list[FileReadEvent | FileWrittenEvent], Script]:
    recorder = Recorder()
    script = script or Script(steps)
    agent = Agent(
        script.model(),
        capabilities=[workspace, console or ConsoleCapability(), recorder, *(extra or [])],
    )
    result = await agent.run("go", workspace=ref)
    script.history = result.all_messages()
    return recorder.events, script


def _bare(events: list[Any]) -> list[Any]:
    """`events` without the attribution Pydantic AI stamps on them as they are emitted."""
    return [
        replace(event, capability_id=None, tool_call_id=None, tool_name=None) for event in events
    ]


def _sha(data: bytes) -> str:
    return bytes_hash(data)


def _png() -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (2048, 2), "red").save(buffer, format="PNG")
    return buffer.getvalue()


class TestHash:
    def test_matches_the_harness_hash_exactly(self):
        """`ReportStaleFiles` compares hashes as strings, so the format is the contract."""
        for data in (b"", NOTES, bytes(range(256))):
            assert _events.content_hash(data) == bytes_hash(data)


class TestRead:
    async def test_a_read_emits_the_whole_files_hash(self):
        _, workspace = _state()

        events, _ = await _run(workspace, [("read_file", {"path": "notes.md"})])

        assert _bare(events) == [
            FileReadEvent(path="notes.md", root_dir="/", content_hash=_sha(NOTES))
        ]

    async def test_a_window_of_the_file_still_hashes_the_whole_file(self):
        _, workspace = _state()

        events, script = await _run(
            workspace, [("read_file", {"path": "notes.md", "offset": 1, "limit": 1})]
        )

        assert "two" in script.returns[0]
        assert "one" not in script.returns[0]
        assert [event.content_hash for event in events] == [_sha(NOTES)]

    async def test_a_hashline_read_emits(self):
        _, workspace = _state()

        events, _ = await _run(
            workspace,
            [("read_file", {"path": "notes.md"})],
            console=ConsoleCapability(edit_format="hashline"),
        )

        assert _bare(events) == [
            FileReadEvent(path="notes.md", root_dir="/", content_hash=_sha(NOTES))
        ]

    async def test_an_image_read_hashes_the_file_not_the_image_sent(self):
        png = _png()
        state = _Vanishing(gone_at=2)
        state.write_bytes("/dot.png", png)
        workspace = StateWorkspace(store={"doc": state})

        events, _ = await _run(
            workspace,
            [("read_file", {"path": "dot.png"})],
            console=ConsoleCapability(image_support=True),
        )

        assert state.reads == 1
        assert _bare(events) == [
            FileReadEvent(path="dot.png", root_dir="/", content_hash=_sha(png))
        ]

    @pytest.mark.parametrize("edit_format", ["str_replace", "hashline"])
    async def test_a_missing_file_emits_nothing(self, edit_format: str):
        _, workspace = _state()

        events, script = await _run(
            workspace,
            [("read_file", {"path": "missing.md"})],
            console=ConsoleCapability(edit_format=edit_format),  # type: ignore[arg-type]
        )

        assert "not found" in script.returns[0]
        assert events == []

    async def test_an_offset_past_the_end_emits_nothing(self):
        """A failed read must not look like a successful one to a listener."""
        _, workspace = _state()

        events, script = await _run(workspace, [("read_file", {"path": "notes.md", "offset": 99})])

        assert "exceeds file length" in script.returns[0]
        assert events == []

    async def test_an_image_too_large_to_send_emits_nothing(self):
        _, workspace = _state({"/dot.png": _png()})

        events, script = await _run(
            workspace,
            [("read_file", {"path": "dot.png"})],
            console=ConsoleCapability(image_support=True, max_image_bytes=1),
        )

        assert "Error" in script.returns[0]
        assert events == []


class TestWrite:
    async def test_a_write_emits_the_hash_of_the_bytes_written(self):
        _, workspace = _state()

        events, _ = await _run(workspace, [("write_file", {"path": "new.md", "content": "hi\n"})])

        assert _bare(events) == [
            FileWrittenEvent(path="new.md", root_dir="/", content_hash=_sha(b"hi\n"))
        ]

    async def test_a_write_that_changes_nothing_still_emits(self):
        """It succeeded, and the model now knows the content: the Harness emits too."""
        state, workspace = _state()

        events, _ = await _run(
            workspace, [("write_file", {"path": "notes.md", "content": NOTES.decode()})]
        )

        assert _bare(events) == [
            FileWrittenEvent(path="notes.md", root_dir="/", content_hash=_sha(NOTES))
        ]
        assert state.read_bytes("/notes.md") == NOTES

    async def test_a_failed_write_emits_nothing(self):
        _, workspace = _state()

        events, script = await _run(
            workspace, [("write_file", {"path": "notes.md/inside.md", "content": "x"})]
        )

        assert script.returns[0].startswith("Error")
        assert events == []

    async def test_an_edit_emits_the_hash_of_the_edited_file(self):
        state, workspace = _state()

        events, _ = await _run(
            workspace,
            [("edit_file", {"path": "notes.md", "old_string": "two", "new_string": "2"})],
        )

        assert state.read_bytes("/notes.md") == b"one\n2\nthree\n"
        assert _bare(events) == [
            FileWrittenEvent(path="notes.md", root_dir="/", content_hash=_sha(b"one\n2\nthree\n"))
        ]

    async def test_an_edit_that_changes_nothing_still_emits(self):
        _, workspace = _state()

        events, _ = await _run(
            workspace,
            [("edit_file", {"path": "notes.md", "old_string": "two", "new_string": "two"})],
        )

        assert [event.content_hash for event in events] == [_sha(NOTES)]

    async def test_a_failed_edit_emits_nothing(self):
        _, workspace = _state()

        events, script = await _run(
            workspace,
            [("edit_file", {"path": "notes.md", "old_string": "absent", "new_string": "x"})],
        )

        assert "not found" in script.returns[0]
        assert events == []

    async def test_a_hashline_edit_emits_the_hash_of_the_edited_file(self):
        from pydantic_ai_backends.hashline import line_hash

        state, workspace = _state()

        events, _ = await _run(
            workspace,
            [
                (
                    "hashline_edit",
                    {
                        "path": "notes.md",
                        "start_line": 2,
                        "start_hash": line_hash("two"),
                        "new_content": "2",
                    },
                )
            ],
            console=ConsoleCapability(edit_format="hashline"),
        )

        edited = state.read_bytes("/notes.md")
        assert edited == b"one\n2\nthree\n"
        assert _bare(events) == [
            FileWrittenEvent(path="notes.md", root_dir="/", content_hash=_sha(edited))
        ]

    async def test_a_failed_hashline_edit_emits_nothing(self):
        _, workspace = _state()

        events, script = await _run(
            workspace,
            [
                (
                    "hashline_edit",
                    {"path": "notes.md", "start_line": 2, "start_hash": "zz", "new_content": "2"},
                )
            ],
            console=ConsoleCapability(edit_format="hashline"),
        )

        assert script.returns[0].startswith("Error")
        assert events == []


class TestPaths:
    @pytest.mark.parametrize("spelling", ["notes.md", "./notes.md", "sub/../notes.md", "/notes.md"])
    async def test_every_spelling_of_one_file_is_one_path(self, spelling: str):
        _, workspace = _state()

        events, _ = await _run(workspace, [("read_file", {"path": spelling})])

        assert [(event.path, event.root_dir) for event in events] == [("notes.md", "/")]

    async def test_root_dir_is_the_working_directory_with_symlinks_resolved(self, tmp_path: Path):
        real = tmp_path / "real"
        (real / "src").mkdir(parents=True)
        (real / "src" / "app.py").write_bytes(b"x = 1\n")
        link = tmp_path / "link"
        link.symlink_to(real)

        events, _ = await _run(
            LocalWorkspace(link), [("read_file", {"path": "src/app.py"})], ref=None
        )

        assert [(event.path, event.root_dir) for event in events] == [
            ("src/app.py", str(real.resolve()))
        ]

    async def test_a_file_outside_the_working_directory_is_located_from_the_filesystem_root(
        self, tmp_path: Path
    ):
        project = tmp_path / "project"
        project.mkdir()
        outside = tmp_path / "outside.md"
        outside.write_bytes(NOTES)

        events, _ = await _run(
            LocalWorkspace(project), [("read_file", {"path": str(outside)})], ref=None
        )

        assert len(events) == 1
        assert events[0].root_dir == "/"
        assert not events[0].path.startswith("/")
        assert posixpath.join(events[0].root_dir, events[0].path) == str(outside)

    async def test_the_root_falls_back_to_the_working_directory_when_unresolvable(self):
        """A failed `realpath` must not cost the event, nor the tool call that emits it."""
        workspace = Workspace(Raising(WorkspaceError("no shell")))

        assert await _events.location(workspace, "a/../b.md") == ("b.md", "/work")


class TestReportStaleFiles:
    """The point of the events: Harness's `ReportStaleFiles` tracks console tools' files."""

    @staticmethod
    def _stale(script: Script) -> dict[str, list[str]] | None:
        """The stale files the model was last told of, or `None` when there are none."""
        state = StaleFilesState.current(script.history, "stale_files")
        return None if state is None else state.content.value

    async def test_a_file_changed_after_a_read_is_reported(self):
        state, workspace = _state()
        script = Script(
            [("read_file", {"path": "notes.md"}), ("ls", {"path": "/"})],
            before={1: lambda: state.write_bytes("/notes.md", b"changed\n")},
        )

        await _run(workspace, script.steps, script=script, extra=[ReportStaleFiles()])

        assert self._stale(script) == {"changed": ["notes.md"], "deleted": []}

    async def test_a_file_changed_after_a_write_is_reported(self):
        state, workspace = _state()
        script = Script(
            [("write_file", {"path": "new.md", "content": "mine\n"}), ("ls", {"path": "/"})],
            before={1: lambda: state.write_bytes("/new.md", b"theirs\n")},
        )

        await _run(workspace, script.steps, script=script, extra=[ReportStaleFiles()])

        assert self._stale(script) == {"changed": ["new.md"], "deleted": []}

    async def test_an_unchanged_file_is_not_reported(self):
        """A wrong hash format would make every file look changed."""
        _, workspace = _state()
        script = Script(
            [
                ("read_file", {"path": "notes.md"}),
                ("write_file", {"path": "new.md", "content": "mine\n"}),
                ("edit_file", {"path": "new.md", "old_string": "mine", "new_string": "ours"}),
                ("ls", {"path": "/"}),
            ]
        )

        await _run(workspace, script.steps, script=script, extra=[ReportStaleFiles()])

        assert self._stale(script) is None

    async def test_reproducible_on_sandboxd(self, service: Service):
        """Over real HTTP into a sandbox that runs real commands, as `SandboxdWorkspace` does."""
        workspace = SandboxdWorkspace(service_url=service.url, token=TOKEN)

        def change() -> None:
            (sandbox,) = service.built.values()
            (sandbox.directory / "notes.md").write_bytes(b"changed\n")  # type: ignore[attr-defined]

        script = Script(
            [
                ("write_file", {"path": "notes.md", "content": NOTES.decode()}),
                ("read_file", {"path": "./notes.md"}),
                ("ls", {"path": "."}),
            ],
            before={2: change},
        )

        events, _ = await _run(
            workspace, script.steps, script=script, extra=[ReportStaleFiles()], ref=None
        )

        assert [type(event) for event in events] == [FileWrittenEvent, FileReadEvent]
        assert {(event.path, event.content_hash) for event in events} == {("notes.md", _sha(NOTES))}
        assert self._stale(script) == {"changed": ["notes.md"], "deleted": []}


class TestWithoutEmitting:
    @pytest.fixture
    def no_harness(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        _events.event_classes.cache_clear()
        monkeypatch.setitem(sys.modules, "pydantic_ai_harness.file_system", None)
        yield
        _events.event_classes.cache_clear()

    @pytest.mark.usefixtures("no_harness")
    async def test_without_the_harness_the_tools_work_and_emit_nothing(self):
        state, workspace = _state()

        events, script = await _run(
            workspace,
            [
                ("read_file", {"path": "notes.md"}),
                ("write_file", {"path": "new.md", "content": "hi\n"}),
            ],
        )

        assert "one" in script.returns[0]
        assert script.returns[1].startswith("Wrote")
        assert state.read_bytes("/new.md") == b"hi\n"
        assert events == []

    async def test_a_toolset_outside_a_capability_works_and_emits_nothing(self):
        """Pydantic AI lets only a capability's tools emit a capability event."""
        _, workspace = _state()
        recorder = Recorder()
        script = Script([("read_file", {"path": "notes.md"})])
        agent = Agent(
            script.model(), capabilities=[workspace, recorder], toolsets=[create_console_toolset()]
        )

        await agent.run("go", workspace=DOC)

        assert "one" in script.returns[0]
        assert recorder.events == []

    async def test_a_tool_called_outside_a_run_works(self):
        out = await call(
            create_console_toolset(),
            "read_file",
            ctx(document({"/notes.md": NOTES})),
            path="/notes.md",
        )

        assert "one" in out

    async def test_an_unlocatable_file_costs_the_event_not_the_tool_call(self):
        class Lost(Raising):
            async def working_dir(self) -> str:
                raise WorkspaceError("gone")

        await _events.emit_read(ctx(Workspace(Lost(OSError("x")))), "a.md", b"")


class _Vanishing(StateBackend):
    """A document whose workspace stops answering at the `gone_at`-th read."""

    def __init__(self, gone_at: int) -> None:
        super().__init__()
        self.gone_at = gone_at
        self.reads = 0

    def read_bytes(self, path: str) -> bytes:
        self.reads += 1
        if self.reads >= self.gone_at:
            raise WorkspaceError("sandbox gone")
        return super().read_bytes(path)


class TestUnreadableAfterward:
    """The tool succeeded but the file cannot be read back to hash: no event, same answer.

    A read hashes the whole file with a second read, and an edit hashes the file
    it wrote by reading it back; a workspace gone in between has no hash to give.
    """

    async def test_a_read_still_answers(self):
        state = _Vanishing(gone_at=2)
        state.write_bytes("/notes.md", NOTES)

        events, script = await _run(
            StateWorkspace(store={"doc": state}), [("read_file", {"path": "notes.md"})]
        )

        assert "one" in script.returns[0]
        assert events == []

    async def test_an_edit_still_answers(self):
        state = _Vanishing(gone_at=2)
        state.write_bytes("/notes.md", NOTES)

        events, script = await _run(
            StateWorkspace(store={"doc": state}),
            [("edit_file", {"path": "notes.md", "old_string": "two", "new_string": "2"})],
        )

        assert script.returns[0].startswith("Edited")
        assert events == []
