"""Drive sandboxd over ASGI and run the real stdlib exec helper against loopback."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, cast

import anyio
import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse
from websockets.sync.server import ServerConnection, serve
from websockets.typing import Subprotocol

from pydantic_ai_backends import SupportsPreviews
from pydantic_ai_backends.backends.docker._browser_bridge import (
    BrowserChannelError,
    DockerBrowserChannel,
)
from pydantic_ai_backends.remote._preview_relay import LIMITS, target
from pydantic_ai_backends.remote._previews import ERROR, PreviewAborted
from pydantic_ai_backends.remote.env import config_from_env
from pydantic_ai_backends.remote.server import SandboxdConfig, create_app
from pydantic_ai_backends.workspaces._sandboxd import SandboxdWorkspaceBackend
from tests.test_remote_sandbox import SERVICE_TOKEN, FakeSandbox, _open_session, _service_headers

BASE = "/sessions/test/previews"


class LocalChannel:
    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc

    async def send(self, message: str) -> None:
        assert self.proc.stdin
        self.proc.stdin.write(message.encode() + b"\n")
        await self.proc.stdin.drain()

    async def receive(self) -> str:
        assert self.proc.stdout
        return (await self.proc.stdout.readline()).decode()

    async def aclose(self) -> None:
        assert self.proc.stdin
        self.proc.stdin.close()
        await self.proc.wait()


class Sandbox(FakeSandbox):
    def __init__(self, sid: str, runtime: Any) -> None:
        super().__init__(sid, runtime)
        self._container = SimpleNamespace(
            id="original",
            client=SimpleNamespace(api=None),
            attrs={"HostConfig": {"NetworkMode": "bridge"}},
        )

    def is_alive_fresh(self) -> bool:
        return self.alive


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    async def start(api: object, cid: str, *, command: list[str]) -> LocalChannel:
        assert cid == "original" and command[:5] == ["python3", "-I", "-S", "-u", "-c"]
        proc = await asyncio.create_subprocess_exec(
            sys.executable, *command[1:], stdin=-1, stdout=-1
        )
        return LocalChannel(proc)

    monkeypatch.setattr(DockerBrowserChannel, "open", start)
    app = create_app(
        SandboxdConfig(token=SERVICE_TOKEN, runtimes={"workbench": "image"}, previews_enabled=True),
        sandbox_builder=Sandbox,
    )
    with TestClient(app, headers=_service_headers()) as c:
        _open_session(c, session_id="test")
        yield c


class Handler(BaseHTTPRequestHandler):
    def do_HEAD(self) -> None:
        self.send_response(404)
        self.end_headers()

    def do_GET(self) -> None:
        if self.path == "/stream":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"first")
            self.connection.settimeout(5)
            self.rfile.read(1)
            return
        if self.path == "/empty":
            return
        if self.path == "/cut":
            self.wfile.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n")
            return
        if self.path == "/hold":
            # Answer nothing until the relay closes the connection.
            self.connection.settimeout(5)
            self.rfile.read(1)
            return
        if self.path == "/early":
            self.wfile.write(b"HTTP/1.1 103 Early Hints\r\n\r\n")
        if self.path == "/bad":
            self.wfile.write(b"not http\r\n\r\n")
            return
        self.send_response(302 if self.path == "/redirect" else 404)
        self.send_header("Location", "https://example.invalid/")
        self.send_header(ERROR, "spoofed")
        self.send_header("Connection", "X-Private")
        self.send_header("X-Private", "secret")
        if self.path == "/large":
            self.send_header("X-Large", "x" * 20000)
        self.end_headers()
        self.wfile.write((self.path + "\n" + str(self.headers)).encode())
        self.wfile.write(self.rfile.read(int(self.headers.get("Content-Length", 0))))

    do_PROPFIND = do_GET

    def do_POST(self) -> None:
        try:
            if self.headers.get("Transfer-Encoding") == "chunked":
                body = b""
                while size := int(self.rfile.readline(), 16):
                    body += self.rfile.read(size)
                    self.rfile.readline()
                self.rfile.readline()
            else:
                body = self.rfile.read(int(self.headers["Content-Length"]))
        except OSError:
            UPLOADS.append(b"reset")
            return
        except ValueError:
            UPLOADS.append(b"truncated")
            return
        UPLOADS.append(body)
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


UPLOADS: list[bytes] = []


@pytest.fixture
def port() -> Iterator[int]:
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def register(client: TestClient, port: int) -> str:
    cast(FastAPI, client.app).state.service.config.preview_ports = (port,)
    response = client.post(BASE, json={"port": port})
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "starting"
    return BASE + "/" + response.json()["id"]


def test_controls_and_http(client: TestClient, port: int) -> None:
    service = cast(FastAPI, client.app).state.service
    before = service.peek("test")._last_activity
    item = register(client, port)
    assert client.get(item).json()["state"] == "ready"
    assert client.get(BASE).json() == [client.get(item).json()]
    url = item + "/http/"
    response = client.request(
        "PROPFIND",
        url + "a%2Fb?x=%26&x=3",
        headers={"X-Sandbox-Foo": "foo", "Connection": "X-Other", "X-Other": "bad"},
        content=b"x" * 100000,
    )
    assert response.status_code == 404
    assert ERROR not in response.headers and "x-private" not in response.headers
    assert response.text.startswith("/a%2Fb?x=%26&x=3")
    assert f"host: localhost:{port}" in response.text.lower()
    assert "sandbox" not in response.text.lower() and "x-other" not in response.text.lower()
    assert response.content.endswith(b"x" * 100000)
    assert client.get(url + "redirect", follow_redirects=False).status_code == 302
    assert client.head(url).status_code == 404
    assert client.get(url + "early").status_code == 404
    for path in ["bad", "large"]:
        assert client.get(url + path).headers[ERROR] == "unreachable"
    assert service.peek("test")._last_activity == before
    assert client.delete(item).status_code == 204
    assert client.delete(item).status_code == client.get(item).status_code == 404
    assert client.get(url).headers[ERROR] == "expired"


def test_refusals(client: TestClient) -> None:
    assert client.post("/sessions/gone/previews", json={"port": 5173}).status_code == 409
    config = cast(FastAPI, client.app).state.service.config
    config.previews_enabled = False
    assert not client.get(BASE + "/capabilities").json()["supported"]
    assert client.post(BASE, json={"port": 5173}).status_code == 403
    config.previews_enabled = True
    config.preview_runtimes = ("other",)
    assert client.post(BASE, json={"port": 5173}).status_code == 403
    config.preview_runtimes = ("workbench",)
    for value in [b"bad", b'{"port":true}', b'{"port":5173,"url":"x"}']:
        response = client.post(BASE, content=value)
        assert response.status_code == 422 and isinstance(response.json()["detail"], str)
    assert client.post(BASE, json={"port": 1234}).status_code == 403
    _, token = _open_session(client)
    denied = client.get(BASE + "/gone/http/", headers={"x-sandbox-token": token})
    assert denied.status_code == 401 and denied.headers[ERROR] == "unauthorized"
    with (
        pytest.raises(WebSocketDenialResponse) as error,
        client.websocket_connect(BASE + "/gone/ws/", headers={"x-sandbox-token": "bad"}),
    ):
        pytest.fail()
    assert error.value.status_code == 401 and ERROR in error.value.headers


def test_limits(client: TestClient, port: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic_ai_backends.remote import _previews

    item = register(client, port)
    url = item + "/http/"
    assert client.get(url, headers={"large": "x" * 16384}).status_code == 431
    monkeypatch.setattr(LIMITS, "body_bytes", 3)
    for data in [b"1234", iter([b"12", b"34"])]:
        response = client.post(url, content=data)
        assert response.status_code == 413 and response.headers[ERROR] == "limit"
    monkeypatch.setattr(LIMITS, "connections", 0)
    monkeypatch.setattr(_previews, "QUEUE_SECONDS", 0.05)
    assert client.get(url).status_code == 429
    assert client.get(item).json()["state"] == "starting"
    monkeypatch.setattr(LIMITS, "connections", 1)
    monkeypatch.setattr(LIMITS, "lifetime_seconds", 0)
    assert client.get(url).headers[ERROR] == "expired"


@pytest.mark.parametrize("event", ["replace", "hibernate", "expire"])
def test_retirement(client: TestClient, event: str, unused_tcp_port: int) -> None:
    service = cast(FastAPI, client.app).state.service
    sandbox = service.peek("test")
    item = register(client, unused_tcp_port)
    assert client.get(item).json()["state"] == "starting"
    assert client.get(item + "/http/").headers[ERROR] == "unreachable"
    assert client.portal
    if event == "replace":
        sandbox._container.id = "new"
    elif event == "hibernate":
        client.portal.call(service.hibernate, "test")
        assert client.post(BASE, json={"port": unused_tcp_port}).status_code == 409
    else:
        client.portal.call(service.manager.release, "test")
        assert client.get(item).status_code == 404
        assert client.get(item + "/http/").headers[ERROR] == "expired"
        return
    assert client.get(item).json()["state"] == "stopped"
    assert client.get(item + "/http/").headers[ERROR] == "stopped"
    assert sandbox.started == 1


def test_websocket(client: TestClient) -> None:
    def echo(ws: ServerConnection) -> None:
        assert ws.request and "X-Sandbox-Token" not in ws.request.headers
        assert ws.request.path == "/vite?token=abc"
        ws.pong(b"test")
        for message in ws:
            if message == "bye":
                ws.close(4001, "bye")
                return
            ws.send(message)

    with serve(echo, "127.0.0.1", 0, subprotocols=[Subprotocol("vite-hmr")]) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        item = register(client, server.socket.getsockname()[1])
        for revoke in [False, True]:
            with client.websocket_connect(
                item + "/ws/vite?token=abc", subprotocols=[Subprotocol("vite-hmr")]
            ) as ws:
                assert ws.accepted_subprotocol == "vite-hmr"
                ws.send_text("abc")
                assert ws.receive_text() == "abc"
                ws.send_bytes(b"\x00" * 70000)
                assert ws.receive_bytes() == b"\x00" * 70000
                if revoke:
                    assert client.delete(item).status_code == 204
                    assert ws.receive()["code"] == 1011
                else:
                    ws.send_text("bye")
                    assert ws.receive()["code"] == 4001
        server.shutdown()
        thread.join()


def test_settings() -> None:
    cfg = config_from_env(
        {
            "SANDBOXD_TOKEN": "x",
            "SANDBOXD_PREVIEWS_ENABLED": "yes",
            "SANDBOXD_PREVIEW_PORTS": "123, 456",
            "SANDBOXD_PREVIEW_RUNTIMES": "a, b",
        }
    )
    assert (
        cfg.previews_enabled
        and cfg.preview_ports == (123, 456)
        and cfg.preview_runtimes == ("a", "b")
    )
    with pytest.raises(ValueError, match="TCP ports"):
        SandboxdConfig(token="x", preview_ports=(0,))
    with pytest.raises(ValueError, match="network namespace"):
        SandboxdConfig(
            token="x", runtimes={"workbench": "img"}, network_mode="host", previews_enabled=True
        )


async def test_workspace(client: TestClient, port: int) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app)) as http:
        backend = SandboxdWorkspaceBackend("http://test", token=SERVICE_TOKEN, client=http)
        assert isinstance(backend, SupportsPreviews)
        await backend._connect()
        assert (await backend.preview_capabilities()).supported
        cast(FastAPI, client.app).state.service.config.preview_ports = (port,)
        item = await backend.register_preview(port)
        assert await backend.list_previews() == [item]
        assert (await backend.inspect_preview(item.id)).state == "ready"
        await backend.close_preview(item.id)
        with pytest.raises(ValueError):
            await backend.inspect_preview("../bad")
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(404))
        ) as old:
            backend._client = old
            assert not (await backend.preview_capabilities()).supported


def test_attach_failures(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox = cast(FastAPI, client.app).state.service.peek("test")
    sandbox.alive = False
    assert client.post(BASE, json={"port": 5173}).status_code == 409
    sandbox.alive = True
    original = DockerBrowserChannel.open

    async def replaced(*args: Any, **kwargs: Any) -> object:
        channel = await original(*args, **kwargs)
        sandbox._container = None
        return channel

    async def unavailable(*args: Any, **kwargs: Any) -> None:
        raise BrowserChannelError("offline")

    for fn in (unavailable, replaced):
        monkeypatch.setattr(DockerBrowserChannel, "open", fn)
        assert client.post(BASE, json={"port": 5173}).status_code == 409
    assert client.get(BASE).json() == []


def test_probe_errors(client: TestClient, port: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic_ai_backends.remote import _previews

    item = register(client, port)

    async def malformed(*args: object) -> None:
        raise ValueError

    monkeypatch.setattr(_previews, "probe", malformed)
    assert client.get(item).json()["state"] == "error"
    monkeypatch.setattr(_previews.anyio, "move_on_after", lambda _: anyio.CancelScope(deadline=0))
    assert client.get(item).json()["state"] == "starting"


def test_stopped_server(client: TestClient, port: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic_ai_backends.remote import _previews

    item = register(client, port)
    assert client.get(item).json()["state"] == "ready"

    async def refused(*args: object) -> None:
        raise ConnectionRefusedError

    with monkeypatch.context() as patch:
        patch.setattr(_previews, "probe", refused)
        assert client.get(item).json() == {
            "id": item.rsplit("/", 1)[1],
            "state": "error",
            "reason": "The server stopped listening.",
            "port": port,
        }
    assert client.get(item).json()["state"] == "ready"


def test_ws_refusal(client: TestClient, port: int) -> None:
    item = register(client, port)
    for path in ["large", "missing", "empty"]:
        with (
            pytest.raises(WebSocketDenialResponse) as error,
            client.websocket_connect(item + "/ws/" + path),
        ):
            pytest.fail()
        assert error.value.headers[ERROR] == "unreachable"


def test_ws_request_headers(client: TestClient) -> None:
    seen: list[list[tuple[str, str]]] = []

    def record(ws: ServerConnection) -> None:
        assert ws.request
        seen.append([(k.lower(), v) for k, v in ws.request.headers.raw_items()])

    with serve(record, "127.0.0.1", 0) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        port = server.socket.getsockname()[1]
        headers = {
            "Cookie": "sid=1; theme=dark",
            "Origin": "https://preview.example.net",
            "Authorization": "Bearer secret",
            "X-Sandbox-Foo": "foo",
            "X-Other": "other",
        }
        with client.websocket_connect(register(client, port) + "/ws/", headers=headers) as ws:
            assert ws.receive()["code"] == 1000
        server.shutdown()
        thread.join()
    kept = {k: v for k, v in seen[0] if not k.startswith("sec-websocket-")}
    assert len(seen[0]) == len({k for k, _ in seen[0]})
    assert kept == {
        "host": f"localhost:{port}",
        "upgrade": "websocket",
        "connection": "Upgrade",
        "origin": f"http://localhost:{port}",
        "cookie": "sid=1; theme=dark",
    }


def test_ws_app_dies(client: TestClient) -> None:
    def die(ws: ServerConnection) -> None:
        ws.socket.shutdown(socket.SHUT_RDWR)

    with serve(die, "127.0.0.1", 0) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        url = register(client, server.socket.getsockname()[1]) + "/ws/"
        with client.websocket_connect(url) as ws:
            assert ws.receive()["code"] == 1011
        server.shutdown()
        thread.join()


async def test_ws_stalled_handshake(asgi: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic_ai_backends.remote import _preview_relay

    http, service = asgi
    # The kernel accepts connections for a listener that never answers them.
    with socket.create_server(("127.0.0.1", 0)) as stalled:
        port = stalled.getsockname()[1]
        service.config.preview_ports = (port,)
        item = await open_item(http, port)
        entry = service.previews.entries["test"]
        scope = http_scope(item, "")
        scope.update(
            type="websocket",
            path=item + "/ws/",
            subprotocols=[],
            extensions={"websocket.http.response": {}},
        )

        leaving = Exchange({"type": "websocket.connect"})
        task = asyncio.create_task(service.previews(scope, leaving.receive, leaving.send))
        app_side, _ = await asyncio.to_thread(stalled.accept)
        with app_side:
            assert (await asyncio.to_thread(app_side.recv, 1024)).startswith(b"GET / ")
            assert len(entry.active) == 1 and not task.done()
            leaving.inbound.put_nowait({"type": "websocket.disconnect", "code": 1006})
            await asyncio.wait_for(task, 3)
        assert not leaving.sent and entry.active == set()

        monkeypatch.setattr(_preview_relay, "HANDSHAKE_SECONDS", 0.05)
        waiting = Exchange({"type": "websocket.connect"})
        await asyncio.wait_for(service.previews(scope, waiting.receive, waiting.send), 3)
        assert waiting.status() == 502 and entry.active == set()
        assert (b"x-sandbox-preview-error", b"unreachable") in waiting.sent[0]["headers"]


def test_ws_limits_and_close(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from websockets.exceptions import ConnectionClosed

    answered = threading.Semaphore(0)
    closed = threading.Event()

    def echo(ws: ServerConnection) -> None:
        try:
            # A close can overtake the pong, so the client holds its close until then.
            assert ws.ping().wait(10)
            answered.release()
            if ws.recv() == "big":
                ws.send("12345")
            ws.recv()
        except ConnectionClosed:
            if ws.close_code == 4003:
                closed.set()

    with serve(echo, "127.0.0.1", 0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = register(client, server.socket.getsockname()[1]) + "/ws/"
        monkeypatch.setattr(LIMITS, "body_bytes", 4)
        for msg in ("big", "ééé"):
            with client.websocket_connect(url) as ws:
                assert answered.acquire(timeout=10)
                ws.send_text(msg)
                assert ws.receive()["code"] == 1009
        with client.websocket_connect(url) as ws:
            assert answered.acquire(timeout=10)
            ws.send_text("ok")
            ws.close(4003)
            assert closed.wait(10)
        server.shutdown()
        thread.join()


async def test_ws_ping_crossing_a_close() -> None:
    """A ping that arrives while the browser's close is being written does not lose it."""
    import wsproto
    from wsproto import events

    from pydantic_ai_backends.remote._preview_relay import relay_ws

    class App:
        def __init__(self) -> None:
            self.protocol = wsproto.WSConnection(wsproto.ConnectionType.SERVER)
            self.outbound = asyncio.Queue[bytes]()
            self.idle = asyncio.Event()
            self.closed: list[int] = []

        async def read(self) -> bytes:
            if self.outbound.empty():
                self.idle.set()
            return await self.outbound.get()

        async def write(self, data: bytes) -> None:
            self.protocol.receive_data(data)
            for event in self.protocol.events():
                if isinstance(event, events.Request):
                    # The app's answer can arrive in pieces.
                    accept = self.protocol.send(events.AcceptConnection())
                    self.outbound.put_nowait(accept[:20])
                    self.outbound.put_nowait(accept[20:])
                elif isinstance(event, events.CloseConnection):
                    self.idle.clear()
                    self.outbound.put_nowait(b"\x89\x00")
                    # The relay reads again only once it has handled the ping.
                    await self.idle.wait()
                    self.closed.append(event.code)

    app = App()
    exchange = Exchange({"type": "websocket.connect"})

    async def send(message: Any) -> None:
        await exchange.send(message)
        exchange.inbound.put_nowait({"type": "websocket.disconnect", "code": 4003})

    scope = {"type": "websocket", "headers": [], "subprotocols": []}
    await asyncio.wait_for(
        relay_ws(cast(Any, app), b"localhost:1", b"/", scope, exchange.receive, send), 3
    )
    assert app.closed == [4003]
    assert [message["type"] for message in exchange.sent] == ["websocket.accept"]


async def test_corrupt_helper() -> None:
    from pydantic_ai_backends.remote._preview_pipe import Pipe
    from tests.test_browser_bridge import ExecAPI, frame

    local, peer = socket.socketpair()
    with peer:
        api = ExecAPI(local)
        channel = await DockerBrowserChannel.open(api, "owned-container", command=["python3"])
        assert api.command == ["python3"]
        pipe = Pipe(channel)

        async def open_stream() -> None:
            async with pipe.connect():
                pytest.fail()

        opening = asyncio.create_task(open_stream())
        await asyncio.to_thread(peer.recv, 1024)
        done = asyncio.get_running_loop().create_future()
        done.cancel()
        pipe.pending[9, "read"] = done
        peer.sendall(frame(b'[9,"read",""]\n[1,"open",null]\n'))
        await pipe.reader
        with pytest.raises(OSError):
            await opening
        with pytest.raises(OSError):
            await pipe.call(1, "read")


def test_no_control_over_destination(client: TestClient) -> None:
    assert client.post(BASE, content=b" " * 1025).status_code == 422
    with pytest.raises(HTTPException):
        target(
            {
                "type": "http",
                "path_params": {"preview_id": "test"},
                "path": "/",
                "query_string": b"",
            }
        )


async def test_asgi_failures(
    client: TestClient, port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from exceptiongroup import ExceptionGroup
    from starlette.types import Message, Scope

    from pydantic_ai_backends.remote import _previews

    app = cast(FastAPI, client.app)
    service = app.state.service
    service.config.preview_ports = (port,)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=_service_headers()
    ) as http:
        item = BASE + "/" + (await http.post(BASE, json={"port": port})).json()["id"]
        scope: Scope = {
            "type": "http",
            "headers": [(b"x-sandbox-token", SERVICE_TOKEN.encode())],
            "method": "GET",
            "path": item + "/http/",
            "query_string": b"",
            "path_params": {"session_id": "test", "preview_id": item.split("/")[-1]},
        }
        sent: list[Message] = []

        async def send(message: Message) -> None:
            sent.append(message)

        async def receive() -> Message:
            return {"type": "http.disconnect"}

        await service.previews(scope, receive, send)
        assert not sent

        async def bug(*args: object) -> None:
            raise ExceptionGroup("bug", [RuntimeError("unexpected")])

        monkeypatch.setattr(_previews, "relay_http", bug)
        with pytest.raises(ExceptionGroup):
            await http.get(item + "/http/")
        await http.delete(item)
        scope["type"] = "websocket"
        await service.previews(scope, receive, send)
        assert sent[0]["code"] == 1008


async def test_reserved_close_and_unexpected_http_event() -> None:
    from unittest.mock import AsyncMock, Mock

    from pydantic_ai_backends.remote._preview_relay import outgoing, responses

    socket = AsyncMock()
    socket.receive.return_value = {"type": "websocket.disconnect", "code": 1006}
    stream = AsyncMock()
    await outgoing(socket, stream, Mock())
    stream.write.assert_not_called()
    with pytest.raises(ValueError, match="Invalid preview response"):
        await anext(responses(stream, Mock()))


async def test_revoke_streams(client: TestClient, port: int) -> None:
    from starlette.types import Message, Scope

    app = cast(FastAPI, client.app)
    service = app.state.service
    service.config.preview_ports = (port,)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=_service_headers()
    ) as http:
        ident = (await http.post(BASE, json={"port": port})).json()["id"]
        item = BASE + "/" + ident
        scope: Scope = {
            "type": "http",
            "headers": [(b"x-sandbox-token", SERVICE_TOKEN.encode())],
            "method": "GET",
            "path": item + "/http/stream",
            "query_string": b"",
            "path_params": {"session_id": "test", "preview_id": ident},
        }

        async def stream(ready: asyncio.Event) -> None:
            sent: list[Message] = []
            body = asyncio.Queue[Message]()
            body.put_nowait({"type": "http.request", "body": b""})

            async def send(message: Message) -> None:
                sent.append(message)
                if message.get("body") == b"first":
                    ready.set()

            with pytest.raises(PreviewAborted):
                await service.previews(scope, body.get, send)
            assert sent[-1] == {"type": "http.response.body", "body": b"first", "more_body": True}

        events = [asyncio.Event(), asyncio.Event()]
        tasks = [asyncio.create_task(stream(event)) for event in events]
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in events)), 3)
        assert (await http.get(item + "/http/")).status_code == 404
        assert (await http.delete(item)).status_code == 204
        await asyncio.wait_for(asyncio.gather(*tasks), 2)


def http_scope(item: str, path: str, method: str = "GET", **headers: str) -> dict[str, Any]:
    return {
        "type": "http",
        "headers": [(b"x-sandbox-token", SERVICE_TOKEN.encode())]
        + [(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()],
        "method": method,
        "path": item + "/http/" + path,
        "query_string": b"",
        "path_params": {"session_id": "test", "preview_id": item.rsplit("/", 1)[1]},
    }


class Exchange:
    """One direct ASGI call: scripted receive messages, recorded sends."""

    def __init__(self, *messages: dict[str, Any]) -> None:
        self.inbound = asyncio.Queue[dict[str, Any]]()
        for message in messages:
            self.inbound.put_nowait(message)
        self.sent: list[dict[str, Any]] = []
        self.first = asyncio.Event()

    async def receive(self) -> Any:
        return await self.inbound.get()

    async def send(self, message: Any) -> None:
        self.sent.append(message)
        self.first.set()

    def status(self) -> int:
        return self.sent[0]["status"]


GET = {"type": "http.request", "body": b""}


@pytest.fixture
async def asgi(client: TestClient, port: int) -> Any:
    app = cast(FastAPI, client.app)
    app.state.service.config.preview_ports = (port,)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=_service_headers()
    ) as http:
        yield http, app.state.service
        # Helpers started on this test's loop must exit before it closes.
        await app.state.service.previews.shutdown()


async def open_item(http: httpx.AsyncClient, port: int) -> str:
    response = await http.post(BASE, json={"port": port})
    assert response.status_code == 200, response.text
    return BASE + "/" + response.json()["id"]


async def test_registration_replaces(asgi: Any, port: int) -> None:
    http, service = asgi
    old = await open_item(http, port)
    previous = service.previews.entries["test"]
    streaming, holding = Exchange(GET), Exchange(GET)
    tasks = [
        asyncio.create_task(
            service.previews(http_scope(old, "stream"), streaming.receive, streaming.send)
        ),
        asyncio.create_task(
            service.previews(http_scope(old, "hold"), holding.receive, holding.send)
        ),
    ]
    await asyncio.wait_for(streaming.first.wait(), 3)
    while len(previous.active) < 2:
        await asyncio.sleep(0.01)
    service.previews.opening.add("test")
    busy = await http.post(BASE, json={"port": port})
    assert busy.status_code == 409 and "in progress" in busy.json()["detail"]
    service.previews.opening.discard("test")

    new = await open_item(http, port)
    assert new != old and previous.pipe.reader.done()
    with pytest.raises(PreviewAborted):
        await asyncio.wait_for(tasks[0], 3)
    await asyncio.wait_for(tasks[1], 3)
    assert holding.status() == 410
    assert (await http.get(old)).status_code == 404
    assert (await http.get(old + "/http/")).headers[ERROR] == "expired"
    assert (await http.get(new)).json()["state"] == "ready"
    assert [p["id"] for p in (await http.get(BASE)).json()] == [new.rsplit("/", 1)[1]]


async def test_registration_replaces_unanswered(asgi: Any, unused_tcp_port: int) -> None:
    http, service = asgi
    service.config.preview_ports = (unused_tcp_port,)
    old = await open_item(http, unused_tcp_port)
    assert (await http.get(old)).json()["state"] == "starting"
    new = await open_item(http, unused_tcp_port)
    assert (await http.get(new)).json()["state"] == "starting"
    assert (await http.get(old)).status_code == 404


async def test_connection_queue(asgi: Any, port: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic_ai_backends.remote import _previews

    http, service = asgi
    item = await open_item(http, port)
    entry = service.previews.entries["test"]
    monkeypatch.setattr(LIMITS, "connections", 1)
    held = anyio.CancelScope()
    entry.active.add(held)

    # A request waits for the slot and then proceeds.
    waiting = Exchange(GET)
    task = asyncio.create_task(
        service.previews(http_scope(item, ""), waiting.receive, waiting.send)
    )
    await asyncio.sleep(0.2)
    assert not task.done() and not waiting.sent
    # A probe does not queue and leaves the state alone.
    assert (await http.get(item)).json()["state"] == "starting"
    entry.release(held)
    await asyncio.wait_for(task, 3)
    assert waiting.status() == 404 and entry.active == set()

    # An upload is held while it waits and reaches the app intact.
    entry.active.add(held)
    UPLOADS.clear()
    upload = Exchange(
        {"type": "http.request", "body": b"ab", "more_body": True},
        {"type": "http.request", "body": b"cd"},
    )
    task = asyncio.create_task(
        service.previews(http_scope(item, "", "POST"), upload.receive, upload.send)
    )
    await asyncio.sleep(0.1)
    entry.release(held)
    await asyncio.wait_for(task, 3)
    assert upload.status() == 200 and upload.sent[1]["body"] == b"abcd"
    assert UPLOADS == [b"abcd"]

    # A client that leaves while it waits leaves the queue.
    entry.active.add(held)
    leaving = Exchange(GET, {"type": "http.disconnect"})
    await asyncio.wait_for(service.previews(http_scope(item, ""), leaving.receive, leaving.send), 3)
    assert not leaving.sent and entry.active == {held}

    # Nothing frees in time.
    monkeypatch.setattr(_previews, "QUEUE_SECONDS", 0.05)
    refused = Exchange(GET)
    await service.previews(http_scope(item, ""), refused.receive, refused.send)
    assert refused.status() == 429
    assert (b"x-sandbox-preview-error", b"limit") in refused.sent[0]["headers"]

    # A registration that stops while a request waits ends the wait.
    monkeypatch.setattr(_previews, "QUEUE_SECONDS", 30)
    stopped = Exchange(GET)
    task = asyncio.create_task(
        service.previews(http_scope(item, ""), stopped.receive, stopped.send)
    )
    await asyncio.sleep(0.1)
    service.previews.retire("test", forget=False)
    await asyncio.wait_for(task, 3)
    assert stopped.status() == 410


def test_busy_server_stays_ready(
    client: TestClient, port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pydantic_ai_backends.remote import _previews

    item = register(client, port)
    assert client.get(item).json()["state"] == "ready"
    monkeypatch.setattr(_previews.anyio, "move_on_after", lambda _: anyio.CancelScope(deadline=0))
    assert client.get(item).json() == {
        "id": item.rsplit("/", 1)[1],
        "state": "ready",
        "reason": None,
        "port": port,
    }


def test_slow_restarted_server_is_starting(
    client: TestClient, port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pydantic_ai_backends.remote import _previews

    async def refused(*args: object) -> None:
        raise ConnectionRefusedError

    item = register(client, port)
    assert client.get(item).json()["state"] == "ready"
    with monkeypatch.context() as patch:
        patch.setattr(_previews, "probe", refused)
        assert client.get(item).json()["state"] == "error"
    with monkeypatch.context() as patch:
        patch.setattr(_previews.anyio, "move_on_after", lambda _: anyio.CancelScope(deadline=0))
        for _ in range(2):
            preview = client.get(item).json()
            assert preview["state"] == "starting"
            assert preview["reason"] == "Waiting for an HTTP response."
    assert client.get(item).json()["state"] == "ready"


def test_restarted_server(client: TestClient) -> None:
    def serve_on(port: int) -> tuple[ThreadingHTTPServer, threading.Thread]:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        return server, thread

    def halt(server: ThreadingHTTPServer, thread: threading.Thread) -> None:
        server.shutdown()
        server.server_close()
        thread.join()

    server, thread = serve_on(0)
    port = server.server_port
    item = register(client, port)
    assert client.get(item).json()["state"] == "ready"
    halt(server, thread)
    assert client.get(item).json()["reason"] == "The server stopped listening."
    server, thread = serve_on(port)
    try:
        assert client.get(item).json()["state"] == "ready"
    finally:
        halt(server, thread)


async def test_aborted_upload(asgi: Any, port: int) -> None:
    http, service = asgi
    item = await open_item(http, port)
    UPLOADS.clear()
    exchange = Exchange(
        {"type": "http.request", "body": b"12345", "more_body": True}, {"type": "http.disconnect"}
    )
    scope = http_scope(item, "", "POST", content_length="10")
    await service.previews(scope, exchange.receive, exchange.send)
    assert not exchange.sent
    for _ in range(300):
        if UPLOADS:
            break
        await asyncio.sleep(0.01)
    assert UPLOADS == [b"reset"]


def test_cut_response_is_aborted(client: TestClient, port: int) -> None:
    item = register(client, port)
    with pytest.raises(PreviewAborted):
        client.get(item + "/http/cut")


async def test_early_response() -> None:
    from pydantic_ai_backends.remote._preview_relay import relay_http

    class Early:
        def __init__(self) -> None:
            self.closed = asyncio.Event()
            self.writes = 0

        async def write(self, data: bytes) -> None:
            self.writes += 1
            if self.writes > 1:
                self.closed.set()
                raise OSError("Preview connection failed")

        async def read(self) -> bytes:
            await self.closed.wait()
            return b"HTTP/1.1 413 Payload Too Large\r\ncontent-length: 4\r\n\r\nnope"

    exchange = Exchange({"type": "http.request", "body": b"12345678"})
    scope = {"type": "http", "method": "POST", "headers": [(b"content-length", b"8")]}
    await relay_http(
        cast(Any, Early()), b"localhost:1", b"/", scope, exchange.receive, exchange.send
    )
    assert exchange.status() == 413
    assert [m.get("body") for m in exchange.sent[1:]] == [b"nope", b""]


async def test_ws_client_gone(asgi: Any) -> None:
    from websockets.exceptions import ConnectionClosed

    http, service = asgi
    ended = threading.Event()

    def greet(ws: ServerConnection) -> None:
        ws.send("hello")
        with contextlib.suppress(ConnectionClosed):
            ws.recv()
        ended.set()

    with serve(greet, "127.0.0.1", 0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.socket.getsockname()[1]
        service.config.preview_ports = (port,)
        item = await open_item(http, port)
        scope = http_scope(item, "")
        scope.update(type="websocket", path=item + "/ws/", subprotocols=[])
        sent: list[dict[str, Any]] = []
        inbound = asyncio.Queue[dict[str, Any]]()
        inbound.put_nowait({"type": "websocket.connect"})

        async def send(message: Any) -> None:
            if message["type"] == "websocket.send":
                raise OSError("browser gone")
            sent.append(message)

        await asyncio.wait_for(service.previews(scope, inbound.get, send), 3)
        assert [m["type"] for m in sent] == ["websocket.accept"]
        # The relay ends the app's connection once the browser has gone.
        assert await asyncio.to_thread(ended.wait, 3)
        server.shutdown()
        thread.join()


@pytest.mark.parametrize("mode", ["host", "container:other"])
def test_shared_network_refused(client: TestClient, mode: str) -> None:
    sandbox = cast(FastAPI, client.app).state.service.peek("test")
    sandbox._container.attrs = {"HostConfig": {"NetworkMode": mode}}
    response = client.post(BASE, json={"port": 5173})
    assert response.status_code == 409
    assert response.json()["detail"] == "Previews require a private network namespace."
    assert client.get(BASE).json() == []


def test_stop_wins_over_teardown(
    client: TestClient, port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pydantic_ai_backends.remote import _previews

    item = register(client, port)
    service = cast(FastAPI, client.app).state.service

    async def stopped(*args: object) -> None:
        service.previews.entries["test"].stop()
        raise OSError("Preview helper stopped")

    monkeypatch.setattr(_previews, "relay_http", stopped)
    response = client.get(item + "/http/")
    assert response.status_code == 410 and response.headers[ERROR] == "stopped"
