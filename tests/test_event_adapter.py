"""Exercise the file event adapter even on Python versions without Harness."""

from __future__ import annotations

import hashlib
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from types import ModuleType
from unittest.mock import AsyncMock

import pytest
from pydantic_ai import RunContext
from pydantic_ai.workspaces import Workspace, WorkspaceError

from pydantic_ai_backends import create_console_toolset
from pydantic_ai_backends.toolsets import _events, _tracking
from tests.support import Raising, call, ctx, document


@dataclass
class Read:
    path: str
    root_dir: str
    content_hash: str


class Written(Read):
    pass


@pytest.fixture
def file_events(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    module = ModuleType("pydantic_ai_harness.file_system")
    monkeypatch.setattr(module, "FileReadEvent", Read, raising=False)
    monkeypatch.setattr(module, "FileWrittenEvent", Written, raising=False)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    _events.event_classes.cache_clear()
    yield
    _events.event_classes.cache_clear()


@pytest.mark.usefixtures("file_events")
async def test_events_use_the_original_bytes_and_resolve_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[Read] = []

    async def record(self: RunContext[None], event: Read) -> None:
        seen.append(event)

    monkeypatch.setattr(RunContext, "emit", record)
    context = ctx(document())
    await _events.emit_read(context, "sub/../a", b"first")
    await _events.emit_written(context, "a", b"next")
    assert seen == [
        Read("a", "/", hashlib.sha256(b"first").hexdigest()[:12]),
        Written("a", "/", hashlib.sha256(b"next").hexdigest()[:12]),
    ]


@pytest.mark.usefixtures("file_events")
async def test_unavailable_workspace_and_standalone_tools() -> None:
    class Lost(Raising):
        async def working_dir(self) -> str:
            raise WorkspaceError("gone")

    workspace = Workspace(Raising(WorkspaceError("unavailable")))
    assert await _events.location(workspace, "a") == ("a", "/work")
    assert await _events.location(workspace, "/outside") == ("outside", "/")
    await _events.emit_read(ctx(Workspace(Lost(WorkspaceError("gone")))), "a", b"")
    await _events.emit_written(ctx(document()), "b", b"data")


@pytest.mark.usefixtures("file_events")
async def test_no_event_when_readback_cannot_supply_a_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    emit = AsyncMock()
    monkeypatch.setattr(RunContext, "emit", emit)
    monkeypatch.setattr(_tracking, "record_path_read", AsyncMock(return_value=None))
    tools = create_console_toolset()
    context = ctx(document({"/notes.md": "first"}))

    assert "first" in await call(tools, "read_file", context, path="notes.md")
    result = await call(
        tools, "edit_file", context, path="notes.md", old_string="first", new_string="next"
    )

    assert result.startswith("Edited")
    assert await context.workspace.read_bytes("notes.md") == b"next"
    emit.assert_not_awaited()
