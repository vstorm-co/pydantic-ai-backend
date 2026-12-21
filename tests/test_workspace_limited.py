"""`read_limited`: a file read never takes much more than the caller's byte limit."""

from __future__ import annotations

import base64
import json
import os
import shutil
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from pydantic_ai.workspaces import (
    CommandResult,
    LocalWorkspaceBackend,
    WorkspaceCommand,
    WorkspaceError,
    WorkspaceUnavailableError,
)

from pydantic_ai_backends.remote import wire
from pydantic_ai_backends.workspaces import (
    ReadLimitExceeded,
    SandboxdWorkspaceBackend,
    StateWorkspaceBackend,
    read_limited,
)
from pydantic_ai_backends.workspaces._limited import _CHUNK_BYTES, shell_read_limited
from tests.support import document
from tests.test_workspace_sandboxd import _native, _opened


class _Body(httpx.AsyncByteStream):
    """A body sent in small chunks, counting what the client took."""

    def __init__(self, data: bytes, chunk: int = 4) -> None:
        self.data, self.chunk, self.sent = data, chunk, 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self.data), self.chunk):
            piece = self.data[start : start + self.chunk]
            self.sent += len(piece)
            yield piece


def _ran(stdout: str = "", exit_code: int = 0) -> httpx.Response:
    ran = wire.RunResponse(stdout=stdout, stderr="", exit_code=exit_code)
    return httpx.Response(200, content=ran.model_dump_json())


async def _read(handler: httpx.MockTransport, limit: int) -> bytes:
    async with httpx.AsyncClient(transport=handler) as client:
        backend = SandboxdWorkspaceBackend("http://x", token="t", client=client)
        return await read_limited(backend, "/workspace/a", limit)


class TestSandboxdNativeRead:
    async def test_the_limit_is_sent_and_a_file_within_it_is_read(self) -> None:
        sent: list[object] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if (opened := _native(request)) is not None:
                return opened
            sent.append(json.loads(request.content))
            return httpx.Response(200, content=b"four")

        assert await _read(httpx.MockTransport(handler), 4) == b"four"
        assert sent == [{"path": "/workspace/a", "limit": 4}]

    async def test_a_service_that_refuses_past_the_limit_sends_nothing(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return _native(request) or httpx.Response(wire.OVER_LIMIT_STATUS, text="too big")

        with pytest.raises(ReadLimitExceeded) as raised:
            await _read(httpx.MockTransport(handler), 4)
        error = raised.value
        assert (error.fetched, error.limit, error.path) == (0, 4, "/workspace/a")
        assert isinstance(raised.value, OSError)

    async def test_a_service_that_ignores_the_limit_is_cut_off_at_it(self) -> None:
        body = _Body(b"x" * 64)

        def handler(request: httpx.Request) -> httpx.Response:
            return _native(request) or httpx.Response(200, stream=body)

        with pytest.raises(ReadLimitExceeded) as raised:
            await _read(httpx.MockTransport(handler), 6)
        assert raised.value.fetched == 8
        assert body.sent == 8

    async def test_a_path_handed_back_is_read_by_bounded_shell_commands(self) -> None:
        commands: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if (opened := _native(request)) is not None:
                return opened
            if request.url.path.endswith("/files/read"):
                return httpx.Response(wire.NOT_NATIVE_STATUS, text="a link")
            commands.append(json.loads(request.content)["argv"][-1])
            return _ran(base64.b64encode(b"via shell").decode())

        assert await _read(httpx.MockTransport(handler), 100) == b"via shell"
        assert "head -c 101" in commands[0]

    async def test_without_native_reads_the_shell_reads(self) -> None:
        paths: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if (opened := _opened(request)) is not None:
                return opened
            paths.append(request.url.path)
            return _ran(base64.b64encode(b"abc").decode())

        assert await _read(httpx.MockTransport(handler), 3) == b"abc"
        assert all(path.endswith("/run") for path in paths)

    @pytest.mark.parametrize(
        ("response", "raised"),
        [
            (
                httpx.Response(
                    404, json={"detail": {"error": "FileNotFoundError", "message": "a"}}
                ),
                FileNotFoundError,
            ),
            (httpx.Response(410, text="gone"), WorkspaceUnavailableError),
            (httpx.Response(500, text="broken"), httpx.HTTPStatusError),
        ],
        ids=["missing", "gone", "failed"],
    )
    async def test_a_failure_is_raised_not_read_by_the_shell(
        self, response: httpx.Response, raised: type[Exception]
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if (opened := _native(request)) is not None:
                return opened
            assert request.url.path.endswith("/files/read")
            return response

        with pytest.raises(raised):
            await _read(httpx.MockTransport(handler), 4)


@pytest.fixture
def local(tmp_path: Path) -> LocalWorkspaceBackend:
    return LocalWorkspaceBackend(tmp_path)


class TestShellRead:
    @pytest.mark.parametrize("size", [0, 5, _CHUNK_BYTES, _CHUNK_BYTES + 7, 3 * _CHUNK_BYTES])
    async def test_a_file_within_the_limit_is_read_whole(
        self, local: LocalWorkspaceBackend, tmp_path: Path, size: int
    ) -> None:
        data = os.urandom(size)
        (tmp_path / "it's a file").write_bytes(data)
        path = str(tmp_path / "it's a file")
        assert await read_limited(local, path, 3 * _CHUNK_BYTES) == data

    async def test_a_file_exactly_at_the_limit_is_read(
        self, local: LocalWorkspaceBackend, tmp_path: Path
    ) -> None:
        (tmp_path / "a").write_bytes(b"x" * (_CHUNK_BYTES + 3))
        data = await read_limited(local, str(tmp_path / "a"), _CHUNK_BYTES + 3)
        assert len(data) == _CHUNK_BYTES + 3

    @pytest.mark.parametrize("limit", [0, 10, _CHUNK_BYTES, _CHUNK_BYTES + 10])
    async def test_a_larger_file_is_refused_one_byte_past_the_limit(
        self, local: LocalWorkspaceBackend, tmp_path: Path, limit: int
    ) -> None:
        (tmp_path / "big").write_bytes(b"x" * (4 * _CHUNK_BYTES))
        with pytest.raises(ReadLimitExceeded) as raised:
            await read_limited(local, str(tmp_path / "big"), limit)
        assert raised.value.fetched == limit + 1

    async def test_path_errors_are_the_builtin_ones(
        self, local: LocalWorkspaceBackend, tmp_path: Path
    ) -> None:
        (tmp_path / "dir").mkdir()
        os.mkfifo(tmp_path / "pipe")
        locked = tmp_path / "locked"
        locked.write_bytes(b"secret")
        locked.chmod(0)
        with pytest.raises(FileNotFoundError):
            await read_limited(local, str(tmp_path / "missing"), 10)
        with pytest.raises(IsADirectoryError):
            await read_limited(local, str(tmp_path / "dir"), 10)
        with pytest.raises(OSError, match="not a regular file"):
            await read_limited(local, str(tmp_path / "pipe"), 10)
        if os.geteuid() != 0:  # pragma: no branch
            with pytest.raises(PermissionError):
                await read_limited(local, str(locked), 10)

    @pytest.mark.parametrize("absent", ["head", "dd", "base64"])
    async def test_a_missing_tool_is_named_not_read_as_an_empty_file(
        self, tmp_path: Path, absent: str
    ) -> None:
        tools = tmp_path / "bin"
        tools.mkdir()
        for tool in ("sh", "dd", "head", "base64"):
            found = shutil.which(tool)
            if tool != absent and found is not None:
                (tools / tool).symlink_to(found)
        (tmp_path / "a").write_bytes(b"x" * 24)
        backend = LocalWorkspaceBackend(tmp_path, env={"PATH": str(tools)})
        with pytest.raises(WorkspaceError, match=f"no `{absent}`"):
            await read_limited(backend, str(tmp_path / "a"), 1024)


class _Answers:
    """A commands-only backend answering every command with one result."""

    def __init__(self, result: CommandResult) -> None:
        self.result = result

    async def run(
        self,
        command: WorkspaceCommand,
        *,
        shell: bool = False,
        env: object = None,
        timeout: float | None = None,
    ) -> CommandResult:
        return self.result


class TestShellOutput:
    async def test_a_failed_command_is_a_workspace_error(self) -> None:
        backend = _Answers(CommandResult(stdout="", stderr="dd: broken\n", exit_code=1))
        with pytest.raises(WorkspaceError, match="dd: broken"):
            await shell_read_limited(backend, "/a", 10)  # type: ignore[arg-type]

    async def test_damaged_output_is_a_workspace_error(self) -> None:
        backend = _Answers(CommandResult(stdout="not base64!", stderr="", exit_code=0))
        with pytest.raises(WorkspaceError, match="damaged"):
            await shell_read_limited(backend, "/a", 10)  # type: ignore[arg-type]

    async def test_more_than_was_asked_for_is_a_workspace_error(self) -> None:
        encoded = base64.b64encode(b"x" * 20).decode()
        backend = _Answers(CommandResult(stdout=encoded, stderr="", exit_code=0))
        with pytest.raises(WorkspaceError, match="more than it asked for"):
            await shell_read_limited(backend, "/a", 10)  # type: ignore[arg-type]


class TestDispatch:
    async def test_a_negative_limit_is_refused(self, local: LocalWorkspaceBackend) -> None:
        with pytest.raises(ValueError, match="negative"):
            await read_limited(local, "/a", -1)

    async def test_files_held_in_memory_are_read_and_checked(self) -> None:
        backend = document({"/workspace/notes.md": "hello"}).backend
        path = "/workspace/notes.md"
        data = await backend.read_bytes(path)
        assert isinstance(backend, StateWorkspaceBackend) and data == b"hello"
        assert await read_limited(backend, path, len(data)) == data
        with pytest.raises(ReadLimitExceeded) as raised:
            await read_limited(backend, path, len(data) - 1)
        assert raised.value.fetched == len(data)

    async def test_a_backend_with_its_own_limited_read_is_used(self) -> None:
        class Own:
            async def read_bytes_limited(self, path: str, limit: int) -> bytes:
                return f"{path}:{limit}".encode()

        assert await read_limited(Own(), "/a", 3) == b"/a:3"  # type: ignore[arg-type]

    async def test_a_backend_with_nothing_to_read_from_is_refused(self) -> None:
        with pytest.raises(TypeError, match="neither"):
            await read_limited(object(), "/a", 3)  # type: ignore[arg-type]
