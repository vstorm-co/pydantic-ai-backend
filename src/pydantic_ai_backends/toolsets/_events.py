"""Pydantic AI Harness's file events, emitted by the console tools.

`ReportStaleFiles` and other Harness capabilities learn which files the model
has seen from `FileReadEvent` and `FileWrittenEvent`, and a file tool of any
origin takes part by emitting them. The console tools do, after a read or write
succeeds, so the files they touch are tracked like the Harness's own.

The Harness is optional, and it is imported only here, lazily. Without it nothing
can listen for these events - the classes a listener names are the Harness's -
so the tools emit nothing and do no work towards it. Emitting never fails a tool
call: the operation it reports has already succeeded.

Only the console tools' own file operations are covered. A file a shell command
changes through `execute` produces no event.
"""

from __future__ import annotations

import functools
import hashlib
import posixpath
import weakref
from typing import Any, Literal

from pydantic_ai import RunContext
from pydantic_ai.exceptions import UserError
from pydantic_ai.workspaces import Workspace, WorkspaceError

HASH_CHARS = 12
"""Hex characters of the SHA-256 the Harness reports as a file's `content_hash`.

Listeners compare hashes as strings, so this is the contract, not a detail; a
test checks it against the Harness's own function."""

_roots: weakref.WeakKeyDictionary[Workspace, str] = weakref.WeakKeyDictionary()
"""Each workspace's working directory with its symlinks resolved, found once."""


def content_hash(data: bytes) -> str:
    """The hash a Harness file event carries for a file holding `data`."""
    return hashlib.sha256(data).hexdigest()[:HASH_CHARS]


@functools.cache
def event_classes() -> tuple[Any, Any] | None:
    """`(FileReadEvent, FileWrittenEvent)`, or `None` when the Harness is absent.

    Cached either way, so a process without it tries the import once.
    """
    try:
        from pydantic_ai_harness.file_system import FileReadEvent, FileWrittenEvent
    except ImportError:
        return None
    return FileReadEvent, FileWrittenEvent


async def _root(workspace: Workspace, working_dir: str) -> str:
    """`working_dir` with its symlinks resolved, or as written when that fails."""
    root = _roots.get(workspace)
    if root is None:
        try:
            root = await workspace.realpath(working_dir)
        except (OSError, WorkspaceError):
            return working_dir
        _roots[workspace] = root
    return root


async def location(workspace: Workspace, path: str) -> tuple[str, str]:
    """An event's `(path, root_dir)` for `path` as a tool was given it.

    Inside the working directory, `path` is relative to it and `root_dir` is the
    working directory with its symlinks resolved. Outside it, as a console tool
    may reach, `root_dir` is the filesystem root. Either way `path` is never
    absolute, and joining it onto `root_dir` names the file the tool opened.
    """
    # Older Workspace.resolve implementations always use POSIX paths.
    paths = getattr(workspace, "paths", posixpath)
    working_dir = await workspace.working_dir()
    resolved = await workspace.resolve(path)
    inside = paths.join(working_dir, "")
    if paths.normcase(resolved).startswith(paths.normcase(inside)):
        relative = paths.relpath(resolved, working_dir)
        root = await _root(workspace, working_dir)
    else:
        root = paths.splitdrive(resolved)[0] + paths.sep
        relative = paths.relpath(resolved, root)
    return relative.replace(paths.sep, "/"), root


async def _emit(
    ctx: RunContext[Any], kind: Literal["read", "written"], path: str, data: bytes
) -> None:
    classes = event_classes()
    if classes is None:
        return
    try:
        relative, root = await location(ctx.workspace, path)
    except (OSError, WorkspaceError):
        return
    try:
        event_class = classes[0] if kind == "read" else classes[1]
        await ctx.emit(event_class(path=relative, root_dir=root, content_hash=content_hash(data)))
    except UserError:
        # Outside a run, or from a toolset no capability contributed: Pydantic AI
        # lets only a capability's tools emit its events, and nothing is lost,
        # since nothing could have listened.
        return


async def emit_read(ctx: RunContext[Any], path: str, data: bytes) -> None:
    """Report that the model read `path`, whose whole content is `data`."""
    await _emit(ctx, "read", path, data)


async def emit_written(ctx: RunContext[Any], path: str, data: bytes) -> None:
    """Report that the model wrote `path`, which now holds `data`."""
    await _emit(ctx, "written", path, data)
