"""The Harness file events the console tools emit, for `ReportStaleFiles` and other listeners.

`FileReadEvent` and `FileWrittenEvent` come from `pydantic-ai-harness`, an optional
extra: without it, or on a Python it does not support, nothing is emitted. Pydantic AI
takes a capability event only from a tool a capability contributed, so the events reach
listeners when the console tools come through `ConsoleCapability` or
`pydantic_ai.capabilities.Toolset`; registered with `toolsets=` they are not emitted.

An event's `path` is relative to `root_dir`, the workspace's working directory with its
symlinks resolved; both are POSIX paths, as Harness defines them. A path whose real
location is outside that directory gets no event, so no event names a location the
workspace does not own.
"""

from __future__ import annotations

import functools
import hashlib
import importlib
import posixpath
from types import ModuleType
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.workspaces import Workspace, WorkspaceError


@functools.cache
def harness_file_system() -> ModuleType | None:
    """`pydantic_ai_harness.file_system`, or `None` when Harness is not installed."""
    try:
        return importlib.import_module("pydantic_ai_harness.file_system")
    except ImportError:
        return None


def content_hash(data: bytes) -> str:
    """The hash Harness file tools report: SHA-256 of the bytes, first 12 hex characters."""
    return hashlib.sha256(data).hexdigest()[:12]


def from_capability(ctx: RunContext[Any]) -> bool:
    """Whether the calling tool was contributed by one of the run's capabilities.

    Pydantic AI refuses a capability event from any other tool, and a context outside
    a run has no calling tool at all. The tool is looked up by the name the model
    called, which a prefixed or renamed toolset hides from `ctx.tool_name`. Newest
    first, since some providers number tool calls afresh in every response.
    """
    if ctx.tool_call_id is None:
        return False
    called = next(
        (
            part.tool_name
            for message in reversed(ctx.messages)
            if isinstance(message, ModelResponse)
            for part in message.parts
            if isinstance(part, ToolCallPart) and part.tool_call_id == ctx.tool_call_id
        ),
        None,
    )
    tool = None if called is None else ctx.tools.get(called)
    return tool is not None and tool.capability_id in ctx.capabilities


async def locate(workspace: Workspace, path: str) -> tuple[str, str] | None:
    """`path` relative to the workspace root and the root itself, or `None` outside it."""
    try:
        working_dir = await workspace.working_dir()
        root = await workspace.realpath(working_dir)
        resolved = await workspace.resolve(path)
        real = await workspace.realpath(resolved)
    except (OSError, WorkspaceError):
        return None
    if not _within(real, root):
        return None
    if _within(resolved, working_dir):
        return posixpath.relpath(resolved, working_dir), root
    return posixpath.relpath(real, root), root


def _within(path: str, root: str) -> bool:
    relative = posixpath.relpath(path, root)
    return relative != ".." and not relative.startswith("../")


async def emit_read(ctx: RunContext[Any], path: str, data: bytes) -> None:
    """Tell listeners the model read `data` from `path`."""
    await _emit(ctx, "FileReadEvent", path, data)


async def emit_written(ctx: RunContext[Any], path: str, data: bytes) -> None:
    """Tell listeners `path` now holds `data`, written by the model."""
    await _emit(ctx, "FileWrittenEvent", path, data)


async def _emit(ctx: RunContext[Any], event_name: str, path: str, data: bytes) -> None:
    file_system = harness_file_system()
    if file_system is None or not from_capability(ctx):
        return
    location = await locate(ctx.workspace, path)
    if location is None:
        return
    relative, root = location
    event = getattr(file_system, event_name)(
        path=relative, root_dir=root, content_hash=content_hash(data)
    )
    await ctx.emit(event)
