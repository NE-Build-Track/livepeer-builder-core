"""ISS-27, slice 4b: a reservation forwards one proxied request to its app (``SdkReservation.forward``),
against a real HTTP app on loopback.

The request reaches ``app_url`` + its path, with its query, headers and body; no redirect is followed and
nothing is decompressed. The answer streams back with the app's status, and its headers less those that
may name an address (P2). An app that cannot be reached is ``SessionAppUnavailable``, whose words do not
name it; a stopped reservation forwards nothing, and a reply streaming when it stops ends there.
"""

import asyncio
from collections.abc import AsyncIterator

import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestServer

from livepeer_builder.adapters.payment_events import PaymentEvents
from livepeer_builder.adapters.reservation import SdkReservation
from livepeer_builder.contracts import ProxiedRequest
from livepeer_builder.errors import SessionAppUnavailable

RELEASE = web.AppKey("release", asyncio.Event)


async def echo(request: web.Request) -> web.Response:
    body = await request.read()
    headers = {
        "Content-Type": request.headers.get("Content-Type", "application/octet-stream"),
        "X-Seen-Path": request.path_qs,
        "X-Seen-Auth": request.headers.get("Authorization", "none"),
        "X-Custom": request.headers.get("X-Custom", "none"),
        "Location": "http://127.0.0.1/private",
        "Set-Cookie": "runner=1",
    }
    return web.Response(body=body, status=207, headers=headers)


async def events(request: web.Request) -> web.StreamResponse:
    answer = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await answer.prepare(request)
    await answer.write(b"data: one\n\n")
    await request.app[RELEASE].wait()
    await answer.write(b"data: two\n\n")
    return answer


async def moved(_: web.Request) -> web.Response:
    raise web.HTTPFound("http://127.0.0.1:1/elsewhere")


async def socket(request: web.Request) -> web.WebSocketResponse:
    """Greets with what it was asked for, echoes every frame, and closes with 4001 when told "bye"."""
    answer = web.WebSocketResponse(protocols=("chat",))
    await answer.prepare(request)
    await answer.send_str(f"hello {request.path_qs} {request.headers.get('X-Custom', 'none')}")
    async for message in answer:
        if message.type == WSMsgType.TEXT and message.data == "bye":
            await answer.close(code=4001)
        elif message.type == WSMsgType.TEXT:
            await answer.send_str(message.data)
        elif message.type == WSMsgType.BINARY:
            await answer.send_bytes(message.data)
    return answer


@pytest.fixture
async def app_url() -> AsyncIterator[tuple[str, asyncio.Event]]:
    app = web.Application()
    release = asyncio.Event()
    app[RELEASE] = release
    app.router.add_route("*", "/app/echo", echo)
    app.router.add_get("/app/events", events)
    app.router.add_get("/app/moved", moved)
    app.router.add_get("/app/socket", socket)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    try:
        yield str(server.make_url("/app")), release
    finally:
        release.set()
        await server.close()


def reservation(app_url: str) -> SdkReservation:
    return SdkReservation("s-1", app_url, "http://127.0.0.1:1/control", PaymentEvents(), None)


async def body_of(reply: object) -> bytes:
    return b"".join([chunk async for chunk in reply.chunks()])  # type: ignore[attr-defined]


async def test_a_request_reaches_the_app_and_its_answer_comes_back_without_an_address(
    app_url: tuple[str, asyncio.Event],
) -> None:
    held = reservation(app_url[0])
    sent = ProxiedRequest(
        method="POST", path="/echo", query="a=1&b=two", body=b'{"x": 1}',
        headers=(("content-type", "application/json"), ("x-custom", "yes")),
    )  # fmt: skip
    reply = await held.forward(sent)
    shown = dict(reply.headers)
    assert reply.status_code == 207 and await body_of(reply) == b'{"x": 1}'
    assert (shown["x-seen-path"], shown["x-custom"], shown["x-seen-auth"]) == (
        "/app/echo?a=1&b=two",
        "yes",
        "none",
    )
    assert "location" not in shown and "set-cookie" not in shown  # P2, and the runner's cookies
    await held.stop()


async def test_a_redirect_is_the_apps_answer_and_is_not_followed(app_url: tuple[str, asyncio.Event]) -> None:
    held = reservation(app_url[0])
    reply = await held.forward(ProxiedRequest(method="GET", path="/moved"))
    assert reply.status_code == 302 and "location" not in dict(reply.headers)
    await reply.aclose()
    await held.stop()


async def test_an_event_stream_arrives_as_it_is_written(app_url: tuple[str, asyncio.Event]) -> None:
    url, release = app_url
    held = reservation(url)
    reply = await held.forward(ProxiedRequest(method="GET", path="/events"))
    chunks = reply.chunks()
    assert await anext(chunks) == b"data: one\n\n"  # before the app wrote the rest
    release.set()
    assert b"".join([chunk async for chunk in chunks]) == b"data: two\n\n"
    await held.stop()


async def test_a_stop_ends_a_reply_that_streams_and_forwards_nothing_more(
    app_url: tuple[str, asyncio.Event],
) -> None:
    held = reservation(app_url[0])
    reply = await held.forward(ProxiedRequest(method="GET", path="/events"))
    chunks = reply.chunks()
    assert await anext(chunks) == b"data: one\n\n"
    await held.stop()
    assert [chunk async for chunk in chunks] == []  # ended, without an error
    with pytest.raises(SessionAppUnavailable):
        await held.forward(ProxiedRequest(method="GET", path="/echo"))


async def test_an_app_that_cannot_be_reached_is_unavailable_and_not_named() -> None:
    held = reservation("http://127.0.0.1:1/app")
    with pytest.raises(SessionAppUnavailable) as unavailable:
        await held.forward(ProxiedRequest(method="GET", path="/echo"))
    assert "127.0.0.1" not in str(unavailable.value)
    await held.stop()


async def test_a_socket_relays_frames_as_they_are_and_the_apps_close_code(
    app_url: tuple[str, asyncio.Event],
) -> None:
    held = reservation(app_url[0])
    offered = (("sec-websocket-protocol", "chat, other"), ("x-custom", "yes"))
    opened = await held.connect(ProxiedRequest(method="GET", path="/socket", query="room=1", headers=offered))
    assert opened.protocol == "chat"
    assert await opened.receive() == "hello /app/socket?room=1 yes"
    await opened.send("text")
    assert await opened.receive() == "text"
    await opened.send(b"\x00\x01binary")
    assert await opened.receive() == b"\x00\x01binary"  # binary stays binary
    await opened.send("bye")
    assert await opened.receive() is None and opened.close_code == 4001
    await held.stop()


async def test_a_stop_closes_an_open_socket(app_url: tuple[str, asyncio.Event]) -> None:
    held = reservation(app_url[0])
    opened = await held.connect(ProxiedRequest(method="GET", path="/socket"))
    assert await opened.receive() is not None
    await held.stop()
    assert await opened.receive() is None
    await opened.send("after")  # dropped, not raised
    with pytest.raises(SessionAppUnavailable):
        await held.connect(ProxiedRequest(method="GET", path="/socket"))


async def test_an_upgrade_the_app_refuses_or_cannot_answer_is_unavailable(
    app_url: tuple[str, asyncio.Event],
) -> None:
    held = reservation(app_url[0])
    with pytest.raises(SessionAppUnavailable):  # a route with no socket: the app answers 404 to the upgrade
        await held.connect(ProxiedRequest(method="GET", path="/echo"))
    await held.stop()
    gone = reservation("http://127.0.0.1:1/app")
    with pytest.raises(SessionAppUnavailable) as unavailable:
        await gone.connect(ProxiedRequest(method="GET", path="/socket"))
    assert "127.0.0.1" not in str(unavailable.value)
    await gone.stop()
