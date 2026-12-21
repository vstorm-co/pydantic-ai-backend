"""Reading a file without taking more than a caller's byte limit from the workspace."""

from __future__ import annotations

import base64
import binascii
import shlex
from typing import Protocol, runtime_checkable

from pydantic_ai.workspaces import (
    SupportsCommands,
    SupportsFilesystem,
    WorkspaceBackend,
    WorkspaceError,
)

_CHUNK_BYTES = 64 * 1024
"""Bytes one shell command reads, so each command's output stays small."""

_EXIT_NOT_FOUND = 102
_EXIT_PERMISSION = 113
_EXIT_IS_DIRECTORY = 121
_EXIT_NOT_REGULAR = 122
_EXIT_MISSING_TOOLS = 199

_TOOLS = ("dd", "head", "base64")
"""What a shell read runs beyond `sh` builtins. A pipe reports only its last
command's status, so a missing one would otherwise read as an empty chunk."""


class ReadLimitExceeded(OSError):
    """A file larger than the limit it was read with.

    An `OSError`, so a caller already handling unreadable files handles this one.

    Attributes:
        path: The path that was read.
        limit: The limit it was read with.
        fetched: Bytes taken from the workspace before the read stopped. Zero
            when the workspace refused before sending any, and over `limit` by
            at most one transfer chunk through sandboxd or commands. A backend
            with only a filesystem is read whole, so it is the file's size.
    """

    def __init__(self, path: str, limit: int, *, fetched: int) -> None:
        super().__init__(f"{path} is larger than the {limit}-byte read limit")
        self.path = path
        self.limit = limit
        self.fetched = fetched


@runtime_checkable
class SupportsLimitedRead(Protocol):
    """A backend that can stop reading a file at a byte limit itself."""

    async def read_bytes_limited(self, path: str, limit: int) -> bytes:
        """`path`'s bytes, refused with `ReadLimitExceeded` past `limit`."""
        ...


async def read_limited(backend: WorkspaceBackend, path: str, limit: int) -> bytes:
    """Read `path`, taking no more than about `limit` bytes from the workspace.

    A file that grows while it is read is refused at the limit rather than read
    whole, which a size checked beforehand cannot promise.

    A backend with neither its own limited read nor commands, such as the
    in-memory `StateWorkspaceBackend`, is read whole and refused afterwards.

    It goes to `backend` directly, under every wrapper a `Workspace` adds, so a
    caller that confines paths checks `path` through its own workspace first.

    Args:
        backend: The provider backend, such as `Workspace.backend`.
        path: An absolute path in the workspace.
        limit: The most bytes the result may hold.

    Raises:
        ReadLimitExceeded: The file holds more than `limit` bytes.
        FileNotFoundError, IsADirectoryError, PermissionError: As the protocol says.
        TypeError: The backend has neither commands nor a filesystem.
        ValueError: `limit` is negative.
    """
    if limit < 0:
        raise ValueError(f"a read limit cannot be negative, got {limit}")
    if isinstance(backend, SupportsLimitedRead):
        return await backend.read_bytes_limited(path, limit)
    if isinstance(backend, SupportsCommands):
        return await shell_read_limited(backend, path, limit)
    if isinstance(backend, SupportsFilesystem):
        data = await backend.read_bytes(path)
        if len(data) > limit:
            raise ReadLimitExceeded(path, limit, fetched=len(data))
        return data
    raise TypeError(f"{type(backend).__name__} has neither commands nor a filesystem to read from")


async def shell_read_limited(backend: SupportsCommands, path: str, limit: int) -> bytes:
    """Read `path` through shell commands, taking at most `limit + 1` bytes.

    One `dd` per chunk, base64-encoded so any byte survives the command's
    output. It needs a POSIX `sh` with `test`, plus `dd`, `head` and `base64`.
    A `dd` that fails part-way, on an I/O error say, ends its chunk early, which
    reads as the end of the file.

    Raises:
        ReadLimitExceeded: The file holds more than `limit` bytes.
        FileNotFoundError, IsADirectoryError, PermissionError: As the protocol says.
        OSError: The path is not a regular file.
        WorkspaceError: A command failed or its output was damaged.
    """
    quoted = shlex.quote(path)
    data = bytearray()
    index = 0
    while True:
        wanted = min(_CHUNK_BYTES, limit + 1 - len(data))
        result = await backend.run(
            f"missing=; for tool in {' '.join(_TOOLS)}; do "
            'command -v "$tool" >/dev/null 2>&1 || missing="$missing $tool"; done; '
            f'test -z "$missing" || {{ printf "%s" "$missing"; exit {_EXIT_MISSING_TOOLS}; }}; '
            f"test -e {quoted} || exit {_EXIT_NOT_FOUND}; "
            f"test -d {quoted} && exit {_EXIT_IS_DIRECTORY}; "
            f"test -f {quoted} || exit {_EXIT_NOT_REGULAR}; "
            f"test -r {quoted} || exit {_EXIT_PERMISSION}; "
            f"dd if={quoted} bs={_CHUNK_BYTES} skip={index} count=1 2>/dev/null "
            f"| head -c {wanted} | base64",
            shell=True,
        )
        chunk = _chunk(result.exit_code, result.stdout, result.stderr, path)
        if len(chunk) > wanted:
            raise WorkspaceError(f"shell read returned more than it asked for from {path!r}")
        data += chunk
        if len(data) > limit:
            raise ReadLimitExceeded(path, limit, fetched=len(data))
        if len(chunk) < wanted:
            return bytes(data)
        index += 1


def _chunk(exit_code: int, stdout: str, stderr: str, path: str) -> bytes:
    if exit_code == _EXIT_MISSING_TOOLS:
        names = ", ".join(f"`{tool}`" for tool in stdout.split())
        raise WorkspaceError(f"the workspace has no {names}, which a limited read needs")
    if exit_code == _EXIT_NOT_FOUND:
        raise FileNotFoundError(path)
    if exit_code == _EXIT_IS_DIRECTORY:
        raise IsADirectoryError(path)
    if exit_code == _EXIT_NOT_REGULAR:
        raise OSError(f"{path} is not a regular file")
    if exit_code == _EXIT_PERMISSION:
        raise PermissionError(path)
    if exit_code != 0:
        raise WorkspaceError(f"shell read of {path!r} failed: {stderr.strip()}")
    try:
        return base64.b64decode(stdout)
    except binascii.Error:
        raise WorkspaceError(f"shell read returned damaged output for {path!r}") from None
