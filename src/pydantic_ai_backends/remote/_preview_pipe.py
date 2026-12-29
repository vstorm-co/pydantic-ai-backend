"""One Docker exec per registration, with independent flow control per TCP stream."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import anyio

from pydantic_ai_backends.backends.docker._browser_bridge import BrowserChannel, BrowserChannelError

# The only address is a literal. Each direction has one outstanding operation per
# stream. A slow reader never queues more data or stalls another stream.
HELPER = r"""
import asyncio, base64, json, socket, struct, sys

async def main():
    source = asyncio.StreamReader(limit=131072)
    await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(source), sys.stdin.buffer)
    sockets = {}
    tasks = {}

    async def perform(key, data):
        ident, op = key
        result = ""
        try:
            if op == "open":
                sockets[ident] = await asyncio.open_connection("127.0.0.1", int(sys.argv[1]))
            elif op == "read":
                result = base64.b64encode(await sockets[ident][0].read(32768)).decode()
            else:
                writer = sockets[ident][1]
                writer.write(base64.b64decode(data))
                await writer.drain()
        except ConnectionRefusedError:
            result = "refused!"
        except OSError:
            result = "failed!"
        finally:
            tasks.pop(key, None)
        print(json.dumps([ident, op, result]))

    while line := await source.readline():
        message = json.loads(line)
        ident, op, data = message["id"], message["op"], message["data"]
        if op in ("close", "abort"):
            for key in list(tasks):
                if key[0] == ident:
                    tasks.pop(key).cancel()
            if ident in sockets:
                writer = sockets.pop(ident)[1]
                if op == "abort":
                    # A reset, not a FIN: the app must not see a truncated request as whole.
                    writer.get_extra_info("socket").setsockopt(
                        socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                writer.close()
        else:
            key = (ident, op)
            tasks[key] = asyncio.create_task(perform(key, data))

asyncio.run(main())
"""


class Pipe:
    def __init__(self, channel: BrowserChannel) -> None:
        self.channel = channel
        self.sequence = 0
        self.pending: dict[tuple[int, str], asyncio.Future[str]] = {}
        self.reader = asyncio.create_task(self._receive())

    async def _receive(self) -> None:
        try:
            while True:
                ident, op, result = json.loads(await self.channel.receive())
                future = self.pending.get((ident, op))
                if future is not None and not future.done():
                    if not isinstance(result, str) or len(result) > 43692:
                        raise ValueError("Invalid preview frame")
                    future.set_result(result)
        except (BrowserChannelError, ValueError, TypeError, RecursionError):
            pass
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_result("failed!")
            await self.channel.aclose()

    async def send(self, ident: int, op: str, data: bytes = b"") -> None:
        # A cancelled Docker send would tear down every other stream.
        with anyio.CancelScope(shield=True):
            await self.channel.send(
                json.dumps(dict(id=ident, op=op, data=base64.b64encode(data).decode()))
            )

    async def call(self, ident: int, op: str, data: bytes = b"") -> bytes:
        if self.reader.done():
            raise OSError("Preview helper stopped")
        future = asyncio.get_running_loop().create_future()
        self.pending[ident, op] = future
        try:
            await self.send(ident, op, data)
            result = await future
        finally:
            del self.pending[ident, op]
        if result == "refused!":
            raise ConnectionRefusedError
        if result == "failed!":
            raise OSError("Preview connection failed")
        return base64.b64decode(result, validate=True)

    @asynccontextmanager
    async def connect(self) -> AsyncGenerator[Stream]:
        self.sequence += 1
        ident = self.sequence
        # Any exit but a completed exchange resets the app's connection.
        op = "abort"
        try:
            await self.call(ident, "open")
            yield Stream(self, ident)
            op = "close"
        finally:
            if not self.reader.done():
                await self.send(ident, op)


class Stream:
    def __init__(self, pipe: Pipe, ident: int) -> None:
        self.pipe = pipe
        self.ident = ident
        self.lock = asyncio.Lock()

    async def read(self) -> bytes:
        return await self.pipe.call(self.ident, "read")

    async def write(self, data: bytes) -> None:
        async with self.lock:
            for offset in range(0, len(data), 32768):
                await self.pipe.call(self.ident, "write", data[offset : offset + 32768])
