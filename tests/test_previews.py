"""Drive sandboxd over ASGI and run the real stdlib exec helper against loopback."""

from __future__ import annotations

import asyncio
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
from pydantic_ai_backends.remote._previews import ERROR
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
        self._container = SimpleNamespace(id="original", client=SimpleNamespace(api=None))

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
    assert client.post(BASE, json={"port": port}).status_code == 409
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
    item = register(client, port)
    url = item + "/http/"
    assert client.get(url, headers={"large": "x" * 16384}).status_code == 431
    monkeypatch.setattr(LIMITS, "body_bytes", 3)
    for data in [b"1234", iter([b"12", b"34"])]:
        response = client.post(url, content=data)
        assert response.status_code == 413 and response.headers[ERROR] == "limit"
    monkeypatch.setattr(LIMITS, "connections", 0)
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


def test_ws_limits_and_close(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from websockets.exceptions import ConnectionClosed

    closed = threading.Event()

    def echo(ws: ServerConnection) -> None:
        try:
            assert ws.ping().wait(3)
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
                ws.send_text(msg)
                assert ws.receive()["code"] == 1009
        with client.websocket_connect(url) as ws:
            ws.send_text("ok")
            ws.close(4003)
            assert closed.wait(4)
        server.shutdown()
        thread.join()


async def test_corrupt_helper() -> None:
    import socket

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

            await service.previews(scope, body.get, send)
            assert sent[-1] == {"type": "http.response.body", "body": b""}

        events = [asyncio.Event(), asyncio.Event()]
        tasks = [asyncio.create_task(stream(event)) for event in events]
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in events)), 3)
        assert (await http.get(item + "/http/")).status_code == 404
        assert (await http.delete(item)).status_code == 204
        await asyncio.wait_for(asyncio.gather(*tasks), 2)
