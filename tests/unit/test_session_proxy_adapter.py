"""ISS-27, slice 4b: a reservation forwards one proxied request to its app (``SdkReservation.forward``),
against a real HTTP app on loopback.

The request reaches ``app_url`` + its path, with its query, headers and body; no redirect is followed and
nothing is decompressed. The answer streams back with the app's status, and its headers less those that
may name an address (P2). An app that cannot be reached is ``SessionAppUnavailable``, whose words do not
name it; a stopped reservation forwards nothing, and a reply streaming when it stops ends there.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import aiohttp
import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestServer

from livepeer_builder.adapters import reservation as reservation_module
from livepeer_builder.adapters.payment_events import PaymentEvents
from livepeer_builder.adapters.reservation import SdkReservation
from livepeer_builder.contracts import ProxiedRequest
from livepeer_builder.contracts.sessions import from_app
from livepeer_builder.errors import InvalidRequest, SessionAppUnavailable

RELEASE = web.AppKey("release", asyncio.Event)
CALLS = web.AppKey("calls", dict[str, int])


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
        elif message.type == WSMsgType.TEXT and message.data == "quiet":
            # a close with no status code (RFC 6455 5.5.1), and the connection held: no reply is read
            await answer._writer.send_frame(b"", WSMsgType.CLOSE)
            await asyncio.sleep(5)
            break
        elif message.type == WSMsgType.TEXT:
            await answer.send_str(message.data)
        elif message.type == WSMsgType.BINARY:
            await answer.send_bytes(message.data)


async def seen(request: web.Request) -> web.Response:
    """What reached the app: the request target as sent, and the headers the proxy may have added."""
    calls = request.app[CALLS]
    calls[request.path] = calls.get(request.path, 0) + 1
    said = {
        "target": request.raw_path,
        "content_type": request.headers.get("Content-Type"),
        "cookie": request.headers.get("Cookie"),
    }
    return web.json_response(said, headers={"Set-Cookie": "runner=1; Path=/"})


async def hops(request: web.Request) -> web.Response:
    """Answers a socket's handshake with a redirect to wherever ``to`` names."""
    raise web.HTTPFound(request.query["to"])


async def calls(request: web.Request) -> web.Response:
    return web.json_response(request.app[CALLS])


async def drops_first(request: web.Request) -> web.Response:
    """Drops the connection before any answer the first time, as a runner restarting would."""
    calls = request.app[CALLS]
    calls[request.path] = calls.get(request.path, 0) + 1
    if calls[request.path] == 1 and request.transport is not None:
        request.transport.close()
    return web.Response(text="done")


async def breaks_off(request: web.Request) -> web.StreamResponse:
    """Begins a chunked answer, then the connection drops: the body is not complete."""
    answer = web.StreamResponse(headers={"Content-Type": "application/json"})
    await answer.prepare(request)
    await answer.write(b'{"half": ')
    await asyncio.sleep(0.05)
    if request.transport is not None:
        request.transport.close()
    return answer


@pytest.fixture
async def app_url() -> AsyncIterator[tuple[str, asyncio.Event]]:
    app = web.Application()
    release = asyncio.Event()
    app[RELEASE] = release
    app[CALLS] = {}
    app.router.add_route("*", "/app/echo", echo)
    app.router.add_get("/app/events", events)
    app.router.add_get("/app/moved", moved)
    app.router.add_get("/app/socket", socket)

    app.router.add_route("*", "/app/seen{tail:.*}", seen)
    app.router.add_route("*", "/app/drops", drops_first)
    app.router.add_get("/calls", calls)
    app.router.add_get("/app/hops", hops)
    app.router.add_get("/app/breaks", breaks_off)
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


async def test_an_app_that_closes_with_no_status_code_closed_normally_and_at_once(
    app_url: tuple[str, asyncio.Event], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A close frame with no status is a normal close, which the relay sends on as 1000 (1005, no status).
    aiohttp reads its code as 0 and, closing by itself, waited for the app's next close frame until its
    ws_close timeout, then reported 1006, an internal error (Cursor, #229). The adapter closes the socket
    itself, keeps the app's word, and waits for the app's answer to its own close a bounded time."""
    monkeypatch.setattr(reservation_module, "SOCKET_CLOSE_S", 0.2)
    held = reservation(app_url[0])
    opened = await held.connect(ProxiedRequest(method="GET", path="/socket"))
    assert await opened.receive() is not None  # the greeting
    await opened.send("quiet")
    async with asyncio.timeout(1):  # never the ten seconds of aiohttp's ws_close
        assert await opened.receive() is None
        await opened.close()
    assert opened.close_code == 1005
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


async def said(reply: object) -> dict[str, object]:
    return json.loads(await body_of(reply))  # type: ignore[no-any-return]


async def test_the_target_is_sent_as_the_caller_wrote_it(app_url: tuple[str, asyncio.Event]) -> None:
    """Built as a runner call's address is (#113, C3): an escape is never decoded on the way, and a ``#``
    in the query is part of the query, not the start of a fragment that would drop the rest."""
    proxy = reservation(app_url[0])
    reply = await proxy.forward(ProxiedRequest(method="GET", path="/seen/%2ehidden", query="a=1#rest"))
    assert (await said(reply))["target"] == "/app/seen/%2ehidden?a=1%23rest"


async def test_a_target_that_cannot_be_sent_is_refused_without_naming_the_app(
    app_url: tuple[str, asyncio.Event],
) -> None:
    proxy = reservation(app_url[0])
    unsendable = ProxiedRequest(method="GET", path="/seen").model_copy(update={"path": "/\ud800"})
    with pytest.raises(InvalidRequest) as refused:
        await proxy.forward(unsendable)
    assert "127.0.0.1" not in str(refused.value) and "/app" not in str(refused.value)


async def test_no_cookie_is_kept_between_requests(app_url: tuple[str, asyncio.Event]) -> None:
    """The proxy passes no ``Set-Cookie`` back and no ``Cookie`` on, so it keeps none of its own either:
    the next request carries only the headers its caller sent (a host name, which a jar would trust)."""
    proxy = reservation(app_url[0].replace("127.0.0.1", "localhost"))
    for _ in range(2):
        answer = await said(await proxy.forward(ProxiedRequest(method="GET", path="/seen")))
        assert answer["cookie"] is None


async def test_a_request_goes_out_once_when_its_connection_drops(app_url: tuple[str, asyncio.Event]) -> None:
    """aiohttp sends a GET, PUT or DELETE again when the connection drops before the answer. A proxied
    request is the caller's one attempt: it is unavailable, and the app saw it once."""
    proxy = reservation(app_url[0])
    with pytest.raises(SessionAppUnavailable):
        await proxy.forward(ProxiedRequest(method="PUT", path="/drops", body=b"x"))
    calls: dict[str, int] = await calls_of(app_url[0])
    assert calls.get("/app/drops") == 1


@pytest.mark.parametrize(
    ("method", "reached", "may_have_acted"),
    [("POST", True, True), ("DELETE", True, True), ("GET", True, False), ("POST", False, False)],
)
async def test_an_app_that_took_the_request_and_dropped_it_may_have_acted_on_it(
    app_url: tuple[str, asyncio.Event], method: Any, reached: bool, may_have_acted: bool
) -> None:
    """Only an app that was never connected to did nothing for certain: sending again is then safe."""
    proxy = reservation(app_url[0] if reached else "http://127.0.0.1:1/app")
    with pytest.raises(SessionAppUnavailable) as lost:
        await proxy.forward(ProxiedRequest(method=method, path="/drops"))
    assert lost.value.may_have_acted is may_have_acted
    assert ("could not be reached" in str(lost.value)) is not reached
    assert (await calls_of(app_url[0])).get("/app/drops", 0) == int(reached)
    await proxy.stop()


async def test_a_body_without_a_type_gets_none_added(app_url: tuple[str, asyncio.Event]) -> None:
    proxy = reservation(app_url[0])
    answer = await said(await proxy.forward(ProxiedRequest(method="POST", path="/seen", body=b"raw")))
    assert answer["content_type"] is None


async def test_a_body_the_app_breaks_off_is_not_a_complete_one(app_url: tuple[str, asyncio.Event]) -> None:
    """A dropped connection after the answer began is not the end of the body: it is unavailable, so the
    caller's response is cut off and not closed as if the app had finished (as a job stream's is)."""
    reply = await reservation(app_url[0]).forward(ProxiedRequest(method="GET", path="/breaks"))
    chunks = reply.chunks()
    assert await anext(chunks) == b'{"half": '
    with pytest.raises(SessionAppUnavailable):
        await anext(chunks)


async def calls_of(app_url: str) -> dict[str, int]:
    async with (
        aiohttp.ClientSession() as client,
        client.get(app_url.removesuffix("/app") + "/calls") as answer,
    ):
        return await answer.json()  # type: ignore[no-any-return]


def test_no_header_back_names_where_the_app_runs() -> None:
    """``Via``, ``Forwarded`` and ``Alt-Svc`` carry a host, and an authentication challenge a realm URL: an
    honest proxy in front of the app, or its 401, would hand the caller the runner's address (P2, D9)."""
    sent = [
        ("Via", "1.1 runner.internal:8000"),
        ("Forwarded", "for=10.0.0.5;host=runner.internal"),
        ("Alt-Svc", 'h3="runner.internal:443"'),
        ("WWW-Authenticate", 'Bearer realm="http://10.0.0.5/app"'),
        ("Proxy-Authenticate", 'Basic realm="runner.internal"'),
        ("Set-Cookie2", "a=1"),
        ("X-App", "kept"),
    ]
    assert from_app(sent) == (("x-app", "kept"),)


async def test_a_socket_follows_no_redirect(app_url: tuple[str, asyncio.Event]) -> None:
    """The proxy follows no redirect (engine.md), a socket's handshake included: a 3xx to another origin is
    the app unavailable, and the engine never connects there (Cursor, #229: SSRF through the upgrade)."""
    reached: list[str] = []

    async def elsewhere(request: web.Request) -> web.Response:
        reached.append(request.path)
        return web.Response(text="reached")

    other = web.Application()
    other.router.add_get("/{tail:.*}", elsewhere)
    server = TestServer(other, host="127.0.0.1")
    await server.start_server()
    try:
        target = str(server.make_url("/internal"))
        with pytest.raises(SessionAppUnavailable) as refused:
            await reservation(app_url[0]).connect(
                ProxiedRequest(method="GET", path="/hops", query=f"to={target}")
            )
    finally:
        await server.close()
    assert reached == []
    assert "127.0.0.1" not in str(refused.value)
