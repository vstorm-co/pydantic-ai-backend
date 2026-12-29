"""HTTP/1.1 and WebSocket framing over an already authorized loopback stream."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable

import anyio
import h11
import wsproto
from fastapi import HTTPException, Request, WebSocket, WebSocketDisconnect
from starlette.requests import ClientDisconnect
from starlette.types import Receive, Scope, Send
from wsproto import events
from wsproto.connection import ConnectionState

from pydantic_ai_backends.previews import PreviewLimits
from pydantic_ai_backends.remote._preview_pipe import Stream

LIMITS = PreviewLimits()
# How long an app may take to answer a WebSocket upgrade.
HANDSHAKE_SECONDS = 10
Headers = list[tuple[bytes, bytes]]


def clean(headers: Iterable[tuple[bytes, bytes]]) -> Headers:
    pairs = [(name.lower(), value) for name, value in headers]
    drop = set(
        b"host connection upgrade keep-alive proxy-connection "
        b"proxy-authenticate proxy-authorization te trailer transfer-encoding expect".split()
    )
    for name, value in pairs:
        if name == b"connection":
            drop.update(token.strip().lower() for token in value.split(b","))
    return [
        (name, value)
        for name, value in pairs
        if name not in drop and not name.startswith(b"x-sandbox-")
    ]


def target(scope: Scope) -> bytes:
    marker = b"/ws/" if scope["type"] == "websocket" else b"/http/"
    raw = scope.get("raw_path") or scope["path"].encode()
    _, sep, path = raw.partition(
        b"/previews/" + scope["path_params"]["preview_id"].encode() + marker
    )
    if not sep or any(c <= 32 or c >= 127 for c in path + scope["query_string"]):
        raise HTTPException(400, "Invalid preview path")
    return b"/" + path + (b"?" + scope["query_string"] if scope["query_string"] else b"")


async def responses(stream: Stream, http: h11.Connection) -> AsyncIterator[h11.Response | h11.Data]:
    while True:
        event = http.next_event()
        if event is h11.NEED_DATA:
            http.receive_data(await stream.read())
        elif isinstance(event, h11.Response):
            if (
                len(event.reason) + sum(len(k) + len(v) + 4 for k, v in event.headers)
                > LIMITS.header_bytes
            ):
                raise ValueError("Oversized response headers")
            yield event
        elif isinstance(event, h11.Data):
            yield event
        elif isinstance(event, h11.EndOfMessage):
            return
        elif not isinstance(event, h11.InformationalResponse):
            raise ValueError("Invalid preview response")


async def probe(stream: Stream, host: bytes) -> None:
    http = h11.Connection(h11.CLIENT, max_incomplete_event_size=LIMITS.header_bytes)
    await stream.write(
        http.send(h11.Request(method=b"HEAD", target=b"/", headers=[(b"host", host)])) or b""
    )
    await stream.write(http.send(h11.EndOfMessage()) or b"")
    await anext(responses(stream, http))


async def relay_http(
    stream: Stream, host: bytes, path: bytes, scope: Scope, receive: Receive, send: Send
) -> None:
    request = Request(scope, receive)
    headers = clean(scope["headers"])
    headers.append((b"host", host))
    if (
        "content-length" in request.headers
        and int(request.headers["content-length"]) > LIMITS.body_bytes
    ):
        raise HTTPException(413, "Request body too large")
    if not any(k == b"content-length" for k, _ in headers) and (
        "transfer-encoding" in request.headers or request.method not in ("GET", "HEAD")
    ):
        headers.append((b"transfer-encoding", b"chunked"))
    http = h11.Connection(h11.CLIENT, max_incomplete_event_size=LIMITS.header_bytes)
    await stream.write(
        http.send(h11.Request(method=request.method, target=path, headers=headers)) or b""
    )
    # Send the body while reading the response: an app may answer, for example
    # with 413, and close before it has read the whole body.
    failures: list[HTTPException | ClientDisconnect] = []
    async with anyio.create_task_group() as group:

        async def upload() -> None:
            size = 0
            try:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > LIMITS.body_bytes:
                        raise HTTPException(413, "Request body too large")
                    await stream.write(http.send(h11.Data(data=chunk)) or b"")
                await stream.write(http.send(h11.EndOfMessage()) or b"")
            except OSError:
                # The app stopped reading. A response it sent first is still relayed.
                return
            except (HTTPException, ClientDisconnect) as error:
                # Raised after the group, so the caller aborts the upstream connection
                # rather than ending a truncated body.
                failures.append(error)
                group.cancel_scope.cancel()
                return
            # Request.stream() consumed the final body event. Only disconnect remains.
            await receive()
            group.cancel_scope.cancel()

        group.start_soon(upload)
        async for event in responses(stream, http):
            if isinstance(event, h11.Response):
                await send(
                    dict(
                        type="http.response.start",
                        status=event.status_code,
                        headers=clean(event.headers),
                    )
                )
            else:
                await send(dict(type="http.response.body", body=bytes(event.data), more_body=True))
        await send(dict(type="http.response.body", body=b""))
        group.cancel_scope.cancel()
    if failures:
        raise failures[0]


async def answer(stream: Stream, protocol: wsproto.WSConnection) -> events.AcceptConnection:
    """Read the app's answer to the upgrade. Frames sent right after it stay in `protocol`."""
    received = bytearray()
    while True:
        chunk = await stream.read()
        received.extend(chunk)
        if len(received.partition(b"\r\n\r\n")[0]) > LIMITS.header_bytes:
            raise ValueError("Oversized handshake")
        if not chunk:
            raise OSError("Preview socket closed")
        protocol.receive_data(chunk)
        item = next(protocol.events(), None)
        if isinstance(item, events.AcceptConnection):
            return item
        if item is not None:
            raise ValueError("WebSocket refused")


async def handshake(
    ws: WebSocket, stream: Stream, protocol: wsproto.WSConnection, request: events.Request
) -> events.AcceptConnection:
    """Open the app's side, until it answers, the client leaves or the time runs out."""
    await ws.receive()  # websocket.connect

    async def watch() -> None:
        # Before it is accepted, a client can only leave.
        await ws.receive()
        raise WebSocketDisconnect(1006)

    with anyio.fail_after(HANDSHAKE_SECONDS):
        async with anyio.create_task_group() as group:
            group.start_soon(watch)
            await stream.write(protocol.send(request))
            accepted = await answer(stream, protocol)
            group.cancel_scope.cancel()
    return accepted


async def relay_ws(
    stream: Stream, host: bytes, path: bytes, scope: Scope, receive: Receive, send: Send
) -> None:
    ws = WebSocket(scope, receive, send)
    protocol = wsproto.WSConnection(wsproto.ConnectionType.CLIENT)
    # Dev servers compare Origin with Host, and Host is rewritten too. Of the client's
    # own headers only its cookies reach the app.
    headers = [(b"origin", b"http://" + host)]
    headers += [(k, v) for k, v in clean(scope["headers"]) if k == b"cookie"]
    request = events.Request(
        host=host.decode(),
        target=path.decode(),
        subprotocols=scope["subprotocols"],
        extra_headers=headers,
    )
    accepted = await handshake(ws, stream, protocol, request)
    await ws.accept(subprotocol=accepted.subprotocol)

    async with anyio.create_task_group() as group:

        async def pump() -> None:
            await outgoing(ws, stream, protocol)
            group.cancel_scope.cancel()

        group.start_soon(pump)
        buffer = bytearray()
        while True:
            for item in protocol.events():
                if isinstance(item, events.Ping):
                    # Once the client's close frame is on its way, no pong may follow it.
                    if protocol.state is ConnectionState.OPEN:
                        await stream.write(protocol.send(item.response()))
                elif isinstance(item, (events.BytesMessage, events.TextMessage)):
                    buffer.extend(item.data.encode() if isinstance(item.data, str) else item.data)
                    if len(buffer) > LIMITS.body_bytes:
                        await ws.close(1009)
                        group.cancel_scope.cancel()
                        return
                    if item.message_finished:
                        if isinstance(item, events.TextMessage):
                            await ws.send_text(buffer.decode())
                        else:
                            await ws.send_bytes(bytes(buffer))
                        buffer.clear()
                elif isinstance(item, events.CloseConnection):
                    code = 1011 if item.code in (1005, 1006, 1015) else item.code
                    await ws.close(code, item.reason or "")
                    group.cancel_scope.cancel()
                    return
            chunk = await stream.read()
            if not chunk:
                raise OSError("Preview socket closed")
            protocol.receive_data(chunk)


async def outgoing(ws: WebSocket, stream: Stream, protocol: wsproto.WSConnection) -> None:
    while True:
        msg = await ws.receive()
        if msg["type"] == "websocket.disconnect":
            code = msg["code"]
            if code not in (1005, 1006, 1015):
                await stream.write(
                    protocol.send(events.CloseConnection(code=code, reason=msg.get("reason", "")))
                )
            return
        data = msg.get("text")
        event = (
            events.TextMessage(data=data)
            if data is not None
            else events.BytesMessage(data=msg["bytes"])
        )
        if len(data.encode() if data is not None else event.data) > LIMITS.body_bytes:
            await ws.close(1009)
            return
        await stream.write(protocol.send(event))
