"""Ephemeral preview registrations, owned by a single sandboxd process."""

from __future__ import annotations

import asyncio
import json
import secrets
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import anyio
import h11
from exceptiongroup import ExceptionGroup
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from starlette.requests import ClientDisconnect, HTTPConnection
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.types import Message, Receive, Scope, Send
from wsproto.utilities import ProtocolError

from pydantic_ai_backends.backends.docker._browser_bridge import (
    BrowserChannelError,
    DockerBrowserChannel,
)
from pydantic_ai_backends.previews import Preview, PreviewCapabilities
from pydantic_ai_backends.protocol import SandboxProbeError
from pydantic_ai_backends.remote._preview_pipe import HELPER, Pipe
from pydantic_ai_backends.remote._preview_relay import LIMITS, probe, relay_http, relay_ws, target

if TYPE_CHECKING:
    from pydantic_ai_backends.remote.server import _Service

BASE = "/sessions/{session_id}/previews"
ITEM = BASE + "/{preview_id}"
ERROR = "X-Sandbox-Preview-Error"
FAILURES = (OSError, BrowserChannelError, h11.ProtocolError, ProtocolError, ValueError)
# The downstream client has gone; nothing more can be sent to it.
GONE = (ClientDisconnect, WebSocketDisconnect)
# How long a request waits for one of the registration's connections to free up.
QUEUE_SECONDS = 10


class PreviewAborted(RuntimeError):
    """Raised after a response started, so the ASGI server drops the connection.

    A clean final body would present a truncated response as a complete one.
    """


@dataclass
class Registration:
    info: Preview
    sandbox: object
    container_id: str
    pipe: Pipe
    active: set[anyio.CancelScope] = field(default_factory=set)
    answered: bool = False
    freed: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def host(self) -> bytes:
        return f"localhost:{self.info.port}".encode()

    def stop(self) -> None:
        if self.info.state == "stopped":
            return
        self.info.state = "stopped"
        self.info.reason = "The original sandbox or preview has stopped."
        for scope in self.active:
            scope.cancel()
        self.pipe.reader.cancel()
        self.freed.set()

    def release(self, scope: anyio.CancelScope) -> None:
        self.active.discard(scope)
        self.freed.set()
        self.freed = asyncio.Event()

    async def admit(self, scope: anyio.CancelScope) -> bool:
        """Wait for a free connection and reserve it for `scope`.

        Returns False when none frees within the queue time.
        """
        with anyio.move_on_after(QUEUE_SECONDS):
            while len(self.active) >= LIMITS.connections and self.info.state != "stopped":
                await self.freed.wait()
            self.active.add(scope)
            return True
        return False

    def check(self, sandbox: object) -> None:
        container = getattr(sandbox, "_container", None)
        if (
            sandbox is not self.sandbox
            or getattr(container, "id", None) != self.container_id
            or self.pipe.reader.done()
        ):
            self.stop()

    async def inspect(self) -> Preview:
        if self.info.state == "stopped" or len(self.active) >= LIMITS.connections:
            return self.info
        with anyio.move_on_after(3) as scope:
            self.active.add(scope)
            try:
                async with self.pipe.connect() as stream:
                    await probe(stream, self.host)
                self.info.state, self.info.reason = "ready", None
                self.answered = True
            except ConnectionRefusedError:
                # A refusal before the first answer is a server still starting; after
                # it, the server has exited and nothing will bring it back unasked.
                self.info.state, self.info.reason = (
                    ("error", "The server stopped listening.")
                    if self.answered
                    else ("starting", "Waiting for the server to listen.")
                )
            except FAILURES:
                self.info.state, self.info.reason = "error", "The server did not answer HTTP."
            finally:
                self.release(scope)
        # A "ready" server is only busy, for example compiling on demand. After an
        # "error", one that takes connections again is back and starting up.
        if scope.cancel_called and self.info.state in ("starting", "error"):
            self.info.state, self.info.reason = "starting", "Waiting for an HTTP response."
        return self.info


class Inbox:
    """ASGI receive that replays the messages read while a request waited for a slot."""

    def __init__(self, receive: Receive) -> None:
        self.source = receive
        self.held: deque[Message] = deque()

    async def __call__(self) -> Message:
        return self.held.popleft() if self.held else await self.source()

    async def gone(self) -> bool:
        """Read until the client disconnects (True) or a request body follows (False).

        At most one body chunk is held, so an upload waits for its slot unwatched.
        """
        while True:
            message = await self.source()
            self.held.append(message)
            if message["type"] in ("http.disconnect", "websocket.disconnect"):
                return True
            if message.get("more_body"):
                return False

    async def queue(self, entry: Registration, scope: anyio.CancelScope) -> bool:
        """Reserve a connection for `scope`, waiting for one to free up.

        Raises ClientDisconnect if the client leaves first.
        """
        admitted = left = False
        async with anyio.create_task_group() as group:

            async def watch() -> None:
                nonlocal left
                if await self.gone():
                    left = True
                    group.cancel_scope.cancel()

            group.start_soon(watch)
            admitted = await entry.admit(scope)
            group.cancel_scope.cancel()
        if left:
            raise ClientDisconnect
        return admitted


class Previews:
    def __init__(self, service: _Service) -> None:
        self.service = service
        self.entries: dict[str, Registration] = {}
        self.readers: set[asyncio.Task[None]] = set()
        self.opening: set[str] = set()

    async def shutdown(self) -> None:
        for sid in list(self.entries):
            self.retire(sid)
        await asyncio.gather(*self.readers, return_exceptions=True)

    def retire(self, sid: str, *, forget: bool = True) -> None:
        entry = self.entries.get(sid)
        if entry:
            entry.stop()
            if forget:
                del self.entries[sid]

    def authorize(self, request: HTTPConnection) -> str:
        sid = request.path_params["session_id"]
        self.service.check_session_token(sid, request.headers.get("x-sandbox-token"))
        return sid

    def capabilities(self, sid: str) -> PreviewCapabilities:
        config = self.service.config
        if not config.previews_enabled:
            return PreviewCapabilities(supported=False, reason="Previews are disabled.")
        if self.service.preview_runtime(sid) not in config.preview_runtimes:
            return PreviewCapabilities(
                supported=False, reason="This runtime does not support previews."
            )
        return PreviewCapabilities(
            supported=True, allowed_ports=config.preview_ports, limits=LIMITS
        )

    def current(self, sid: str) -> Registration | None:
        entry = self.entries.get(sid)
        if entry:
            entry.check(self.service.peek(sid))
        return entry

    def find(self, sid: str, preview_id: str) -> Registration:
        entry = self.current(sid)
        if not entry or entry.info.id != preview_id:
            raise HTTPException(404, "Unknown preview")
        return entry

    async def register(self, request: Request) -> Preview:
        # A 404 on POST means the service predates the preview API.
        try:
            return await self._register(request)
        except HTTPException as error:
            if error.status_code == 404:
                raise HTTPException(409, "Session is not running.") from error
            raise

    async def _register(self, request: Request) -> Preview:
        sid = self.authorize(request)
        caps = self.capabilities(sid)
        if not caps.supported:
            raise HTTPException(403, caps.reason)
        try:
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > 1024:
                    raise HTTPException(422, "Expected a JSON port.")
                raw.extend(chunk)
            body = json.loads(raw)
        except ValueError:
            raise HTTPException(422, "Expected a JSON port.") from None
        if not isinstance(body, dict) or set(body) != {"port"} or type(body["port"]) is not int:
            raise HTTPException(422, "Supply only an integer port.")
        # A slow body can outlive the session that authenticated the request.
        self.authorize(request)
        port = body["port"]
        if port not in caps.allowed_ports:
            raise HTTPException(403, "Port is not allowed.")
        # A registration whose response was lost must not block the next one, so a
        # new registration replaces the current one in any state.
        if sid in self.opening:
            raise HTTPException(409, "A preview registration is already in progress.")
        previous = self.current(sid)
        self.opening.add(sid)
        try:
            return await self.attach(sid, port, previous)
        finally:
            self.opening.remove(sid)

    async def attach(self, sid: str, port: int, previous: Registration | None) -> Preview:
        sandbox = self.service.peek(sid)
        container = getattr(sandbox, "_container", None)
        if container is None or not isinstance(container.id, str) or container.client is None:
            raise HTTPException(409, "Session is not running.")
        cid = container.id
        try:
            with anyio.fail_after(10):
                if not await anyio.to_thread.run_sync(
                    sandbox.is_alive_fresh, abandon_on_cancel=True
                ):
                    raise HTTPException(409, "Session is not running.")
                # is_alive_fresh reloaded the container. A persisted container can
                # predate the runtime settings that sandboxd validated at startup.
                mode = container.attrs.get("HostConfig", {}).get("NetworkMode") or ""
                if mode == "host" or mode.startswith("container:"):
                    raise HTTPException(409, "Previews require a private network namespace.")
                channel = await DockerBrowserChannel.open(
                    container.client.api,
                    cid,
                    command=["python3", "-I", "-S", "-u", "-c", HELPER, str(port)],
                )
        except (BrowserChannelError, SandboxProbeError, TimeoutError) as exc:
            raise HTTPException(409, "Could not attach the preview helper.") from exc
        # Session retirement or a competing registration can win during Docker I/O.
        try:
            if (
                self.service.peek(sid) is not sandbox
                or sandbox._container is not container
                or self.entries.get(sid) is not previous
                or self.service.preview_runtime(sid) not in self.service.config.preview_runtimes
            ):
                raise HTTPException(409, "Session or preview changed during registration.")
        except BaseException:
            await channel.aclose()
            raise
        info = Preview(id=secrets.token_urlsafe(24), port=port, state="starting")
        entry = Registration(info, sandbox, cid, Pipe(channel))
        self.entries[sid] = entry
        reader = entry.pipe.reader
        self.readers.add(reader)
        reader.add_done_callback(self.readers.discard)
        reader.add_done_callback(lambda _: entry.stop())
        # Enter the reader's cleanup block before a DELETE can cancel it.
        await asyncio.sleep(0)
        if previous:
            previous.stop()
            await asyncio.gather(previous.pipe.reader, return_exceptions=True)
        return info

    def routes(self, app: FastAPI) -> None:
        app.post(BASE)(self.register)

        @app.get(BASE + "/capabilities")
        async def capabilities(request: Request) -> PreviewCapabilities:
            return self.capabilities(self.authorize(request))

        @app.get(BASE)
        async def listing(request: Request) -> list[Preview]:
            entry = self.current(self.authorize(request))
            return [entry.info] if entry else []

        @app.get(ITEM)
        async def inspect(request: Request, preview_id: str) -> Preview:
            return await self.find(self.authorize(request), preview_id).inspect()

        @app.delete(ITEM, status_code=204)
        async def close(request: Request, preview_id: str) -> Response:
            sid = self.authorize(request)
            entry = self.find(sid, preview_id)
            self.retire(sid)
            await asyncio.gather(entry.pipe.reader, return_exceptions=True)
            return Response(status_code=204)

        app.router.routes.append(Route(ITEM + "/http/{path:path}", self, name="preview_http"))
        app.router.routes.append(WebSocketRoute(ITEM + "/ws/{path:path}", self, name="preview_ws"))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        websocket = scope["type"] == "websocket"
        inbox = Inbox(receive)
        started = False

        async def forward(message: Message) -> None:
            nonlocal started
            started = True
            await send(message)

        status, reason = 502, "unreachable"
        failure: BaseException | None = None
        try:
            if await self._relay(scope, inbox, forward):
                return
            status, reason = 410, "expired"
        except HTTPException as error:
            status = error.status_code
            reason = {
                401: "unauthorized",
                404: "expired",
                410: "stopped",
                413: "limit",
                429: "limit",
                431: "limit",
            }.get(status, "error")
        except GONE:
            return
        except ExceptionGroup as group:
            # AnyIO groups failures from the two halves of a relay.
            gone, rest = group.split(GONE)
            if rest is not None:
                _, unexpected = rest.split(FAILURES)
                if unexpected:
                    raise unexpected from group
            if gone:
                return
            failure = group
        except FAILURES as error:
            failure = error
        if started:
            if not websocket:
                raise PreviewAborted("The preview response ended early.") from failure
            await send({"type": "websocket.close", "code": 1011})
            return
        response = JSONResponse({"detail": reason}, status_code=status, headers={ERROR: reason})
        if websocket:
            ws = WebSocket(scope, inbox, send)
            if "websocket.http.response" in scope.get("extensions", {}):
                await ws.send_denial_response(response)
            else:
                await ws.close(1008)
        else:
            await response(scope, inbox, send)

    async def _relay(self, scope: Scope, inbox: Inbox, send: Send) -> bool:
        """Relay one connection. False when its lifetime ran out first."""
        sid = self.authorize(HTTPConnection(scope))
        entry = self.find(sid, scope["path_params"]["preview_id"])
        if entry.info.state == "stopped":
            raise HTTPException(410, "stopped")
        path = target(scope)
        if len(path) + sum(len(k) + len(v) + 4 for k, v in scope["headers"]) > LIMITS.header_bytes:
            raise HTTPException(431, "limit")
        lifetime = anyio.CancelScope()
        try:
            if len(entry.active) < LIMITS.connections:
                entry.active.add(lifetime)
            elif not await inbox.queue(entry, lifetime):
                raise HTTPException(429, "limit")
            if entry.info.state == "stopped":
                raise HTTPException(410, "stopped")
            lifetime.deadline = anyio.current_time() + LIMITS.lifetime_seconds
            with lifetime:
                async with entry.pipe.connect() as stream:
                    relay = relay_ws if scope["type"] == "websocket" else relay_http
                    await relay(stream, entry.host, path, scope, inbox, send)
                    return True
        except (*FAILURES, ExceptionGroup) as error:
            # stop() closes the helper too, so its teardown can surface before the
            # cancellation does.
            if entry.info.state != "stopped" or (
                isinstance(error, ExceptionGroup) and error.split(FAILURES)[1]
            ):
                raise
        finally:
            entry.release(lifetime)
        if entry.info.state == "stopped":
            raise HTTPException(410, "stopped")
        return False
