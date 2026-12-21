"""ISS-27, slice 5: the WebSocket relay on ``{proxy_path}/{path}`` (``http/sessions.py``, D70 point 2), served
by uvicorn on loopback with the ``websockets`` implementation the ``[server]`` extra installs.

An accepted socket begins with the engine's ``start`` frame and ends with its ``end`` frame; every frame
between is the app's or the caller's, text as text and binary as binary. The app's close code reaches the
caller; a session that ends closes the socket with its ending as the reason. An upgrade the engine refuses
is answered with its problem, as HTTP would answer it.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Literal

import aiohttp
import pytest
import uvicorn
from fastapi import FastAPI
from yarl import URL

from livepeer_builder import EngineSupply
from livepeer_builder.contracts import ActorContext, ProxiedRequest, SessionRequest
from livepeer_builder.errors import SessionAppUnavailable
from livepeer_builder.http import create_app
from livepeer_builder.runtime import BuilderEngine
from livepeer_builder.testing import (
    MemorySecretStore,
    ScriptedReservation,
    ScriptedReservations,
    ScriptedSocket,
)
from tests.conftest import EngineFactory, allot
from tests.unit.test_job_deadline import LoopTime, loop_time  # noqa: F401 - loop_time: a fixture
from tests.unit.test_listener_serving import started
from tests.unit.test_sessions import ALICE, APP, BOB, persistent, session_engine, settled, watcher_of

OPERATOR = ActorContext(actor_id="operator", credential_kind="clearinghouse_admin")


@dataclass
class Served:
    base: str
    engine: BuilderEngine
    held: list[ScriptedReservation]
    alice: dict[str, str]
    bob: dict[str, str]


@pytest.fixture
async def served(make_engine: EngineFactory) -> AsyncIterator[Served]:
    held = [ScriptedReservation(session_id=f"s-{n}") for n in range(3)]
    supply = EngineSupply(
        transport=ScriptedReservations(reservations=list(held)), secret_store=MemorySecretStore()
    )
    engine = await make_engine((persistent(),), supply=supply)
    await allot(engine, ALICE, BOB)
    assert engine.keys is not None
    alice = await engine.keys.issue(OPERATOR, kind="actor", actor_id="alice", operation_ref="key-alice")
    bob = await engine.keys.issue(OPERATOR, kind="actor", actor_id="bob", operation_ref="key-bob")
    async with serving(create_app(engine, manage_lifecycle=False)) as base:
        yield Served(
            base, engine, held,
            {"Authorization": f"Bearer {alice.token}"}, {"Authorization": f"Bearer {bob.token}"},
        )  # fmt: skip


@contextlib.asynccontextmanager
async def serving(app: FastAPI) -> AsyncIterator[str]:
    """``app`` served by uvicorn on loopback; yields its ``host:port``."""
    # ws "auto", as lpb serve has it: the websockets library the [server] extra installs
    config = uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off", log_level="warning")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    await started([server])
    try:
        yield f"127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        await task


async def opened(served: Served, relay: str = "frames") -> dict[str, str]:
    """A session of alice's; ``frames`` unless asked, for the cases that read the engine's frames."""
    async with aiohttp.ClientSession() as client:
        answer = await client.post(
            f"http://{served.base}/v1/sessions", json={"app": APP, "relay": relay}, headers=served.alice
        )
        assert answer.status == 201, await answer.text()
        return await answer.json()  # type: ignore[no-any-return]


async def test_frames_pass_both_ways_between_the_engines_start_and_end(served: Served) -> None:
    session = await opened(served)
    served.held[0].sockets.append(ScriptedSocket(greeting=("ready",), protocol="chat"))
    url = f"ws://{served.base}{session['proxy_path']}/stream?lang=en"
    async with (
        aiohttp.ClientSession() as client,
        client.ws_connect(url, headers=served.alice, protocols=("chat",)) as socket,
    ):
        assert socket.protocol == "chat"
        start = await socket.receive_json()
        assert start == {"type": "start", "job_id": session["job_id"], "session_id": session["id"]}
        assert await socket.receive_str() == "ready"
        await socket.send_str("hello")
        assert await socket.receive_str() == "hello"
        await socket.send_bytes(b"\x00\x01")
        assert await socket.receive_bytes() == b"\x00\x01"  # binary stays binary
        (app_side,) = served.held[0].connected
        app_side.close_from_app(4001)
        end = await socket.receive_json()
        assert end == {"type": "end", "job_id": session["job_id"], "reason": "app_closed"}
        assert (await socket.receive()).type == aiohttp.WSMsgType.CLOSE and socket.close_code == 4001
    asked = app_side.request
    assert asked is not None and (asked.path, asked.query) == ("/stream", "lang=en")
    assert "authorization" not in dict(asked.headers)  # the caller's credential stays with the engine
    assert app_side.received == ["hello", b"\x00\x01"]


async def test_a_socket_s_path_is_the_app_s_whatever_escapes_come_before_it(served: Served) -> None:
    """Review of #106: with a letter of ``/app`` written as an escape, the app was connected at ``/``."""
    session = await opened(served, relay="verbatim")
    written = f"/v1/sessions/{session['id']}/%61pp/stream/a%20b?lang=en"
    url = URL(f"ws://{served.base}{written}", encoded=True)  # as written: yarl would decode the ``%61``
    async with aiohttp.ClientSession() as client, client.ws_connect(url, headers=served.alice) as socket:
        await socket.send_str("hello")
        assert await socket.receive_str() == "hello"
    asked = served.held[0].connected[0].request
    assert asked is not None and (asked.path, asked.query) == ("/stream/a%20b", "lang=en")


@pytest.mark.parametrize("after_app", ["%2Fa%2Fb", "%2Fa/b"])
async def test_a_socket_with_the_slash_before_the_app_s_path_escaped_is_refused(
    served: Served, after_app: str
) -> None:
    """Review of #347: as over HTTP, the upgrade is answered 400 and the app is not connected."""
    session = await opened(served, relay="verbatim")
    url = URL(f"ws://{served.base}/v1/sessions/{session['id']}/app{after_app}", encoded=True)
    async with aiohttp.ClientSession() as client:
        with pytest.raises(aiohttp.WSServerHandshakeError) as refused:
            await client.ws_connect(url, headers=served.alice)
    assert refused.value.status == 400
    assert served.held[0].connected == []


async def test_a_session_that_ends_closes_its_socket_with_its_ending(served: Served) -> None:
    session = await opened(served)
    url = f"ws://{served.base}{session['proxy_path']}/stream"
    async with aiohttp.ClientSession() as client, client.ws_connect(url, headers=served.alice) as socket:
        assert (await socket.receive_json())["type"] == "start"
        closed = await client.post(
            f"http://{served.base}/v1/sessions/{session['id']}/close", headers=served.alice
        )
        assert closed.status == 200
        assert await socket.receive_json() == {"type": "end", "job_id": session["job_id"], "reason": "closed"}
        assert (await socket.receive()).type == aiohttp.WSMsgType.CLOSE and socket.close_code == 1000


async def test_a_refused_upgrade_is_answered_with_its_problem(served: Served) -> None:
    session = await opened(served)
    url = f"ws://{served.base}{session['proxy_path']}/stream"
    served.held[0].sockets.append(
        SessionAppUnavailable("the session's app refused or did not answer the socket")
    )
    async with aiohttp.ClientSession() as client:
        for headers, status in (({}, 401), (served.bob, 404), (served.alice, 502)):
            with pytest.raises(aiohttp.WSServerHandshakeError) as refused:
                await client.ws_connect(url, headers=headers)
            assert refused.value.status == status
    assert served.held[0].connected == []  # nothing reached the app


async def test_the_public_listener_refuses_a_clearinghouse_admin_key_at_the_upgrade(served: Served) -> None:
    """The socket authenticates as every route does, then asks the listener (#167): a public listener
    takes no clearinghouse admin credential, and the upgrade is refused 403 before the app is asked (A15)."""
    session = await opened(served)
    assert served.engine.keys is not None
    admin = await served.engine.keys.issue(
        OPERATOR, kind="clearinghouse_admin", actor_id="operator", operation_ref="key-operator"
    )
    headers = {"Authorization": f"Bearer {admin.token}"}
    public = create_app(served.engine, manage_lifecycle=False, listener="public")
    async with serving(public) as base, aiohttp.ClientSession() as client:
        with pytest.raises(aiohttp.WSServerHandshakeError) as refused:
            await client.ws_connect(f"ws://{base}{session['proxy_path']}/stream", headers=headers)
        assert refused.value.status == 403
        # The same upgrade read as HTTP, for its problem: the listener's refusal, not the policy's.
        upgrade = {
            "Upgrade": "websocket",
            "Connection": "Upgrade",
            "Sec-WebSocket-Version": "13",
            "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
        }
        url = f"http://{base}{session['proxy_path']}/stream"
        async with client.get(url, headers={**headers, **upgrade}) as answer:
            assert answer.status == 403
            assert "public listener" in (await answer.json(content_type=None))["detail"]
    assert served.held[0].connected == []  # nothing reached the app


@pytest.mark.parametrize("kind", ["clearinghouse_admin", "tenant_admin"])
async def test_an_admins_key_uses_nobodys_session_over_rest(
    served: Served, kind: Literal["clearinghouse_admin", "tenant_admin"]
) -> None:
    """404 on the socket and on the HTTP proxy, as for any other actor; reading the session is 200."""
    session = await opened(served)
    assert served.engine.keys is not None
    key = await served.engine.keys.issue(OPERATOR, kind=kind, actor_id="boss", operation_ref="key-boss")
    headers = {"Authorization": f"Bearer {key.token}"}
    app = f"{served.base}{session['proxy_path']}"
    async with aiohttp.ClientSession() as client:
        with pytest.raises(aiohttp.WSServerHandshakeError) as refused:
            await client.ws_connect(f"ws://{app}/stream", headers=headers)
        assert refused.value.status == 404
        async with client.post(f"http://{app}/say", data=b"hi", headers=headers) as answer:
            assert answer.status == 404
        async with client.get(f"http://{served.base}/v1/sessions/{session['id']}", headers=headers) as read:
            assert read.status == 200
    assert (served.held[0].connected, served.held[0].forwarded) == ([], [])  # nothing reached the app


async def test_no_idle_ending_while_a_socket_is_open(
    make_engine: EngineFactory,
    loop_time: LoopTime,  # noqa: F811
) -> None:
    held = ScriptedReservation()
    engine, _ = await session_engine(make_engine, [held])
    session = await engine.sessions.open(
        ALICE, SessionRequest(app=APP, idle_timeout_s=30, max_duration_s=600)
    )
    watcher = watcher_of(engine.sessions, session.id)
    socket = await engine.sessions.connect(ALICE, session.id, ProxiedRequest(method="GET", path="/live"))
    for _ in range(3):  # 75 seconds with the socket open and quiet: no idle ending
        loop_time.advance(25)
        await settled()
    assert not watcher.done()
    await socket.close()  # the timer counts from here
    loop_time.advance(31)
    assert (await asyncio.wait_for(watcher, 2)).ending == "idle"


async def test_a_socket_asks_only_jobs_run_as_the_proxy_does(served: Served) -> None:
    """The socket is ``jobs.run`` for the session's own actor, as a request through the HTTP proxy is
    (rest.md, engine.md): a key that may run jobs and not read them opens it, with its start frame."""
    assert served.engine.keys is not None
    runs = await served.engine.keys.issue(
        OPERATOR, kind="actor", actor_id="alice", permissions=["jobs.run"], operation_ref="key-alice-runs"
    )
    session = await opened(served)
    url = f"ws://{served.base}{session['proxy_path']}/stream"
    headers = {"Authorization": f"Bearer {runs.token}"}
    async with aiohttp.ClientSession() as client, client.ws_connect(url, headers=headers) as socket:
        start = await socket.receive_json()
    assert start == {"type": "start", "job_id": session["job_id"], "session_id": session["id"]}


async def test_a_verbatim_socket_carries_only_the_apps_frames_and_ends_in_its_close(served: Served) -> None:
    """The default: no engine frame, so the app's protocol reaches its caller unchanged. The ids are in the
    upgrade's headers (and in the open's answer), the ending in the close code and reason (ISS-27)."""
    session = await opened(served, relay="verbatim")
    assert session["relay"] == "verbatim"
    served.held[0].sockets.append(ScriptedSocket(greeting=("session.created",)))
    url = f"ws://{served.base}{session['proxy_path']}/stream"
    async with aiohttp.ClientSession() as client, client.ws_connect(url, headers=served.alice) as socket:
        headers = socket._response.headers  # the upgrade's answer
        assert (headers["Livepeer-Job-Id"], headers["Livepeer-Session-Id"]) == (
            session["job_id"],
            session["id"],
        )
        assert await socket.receive_str() == "session.created"  # the app's own first frame comes first
        await socket.send_str("hello")
        assert await socket.receive_str() == "hello"
        closed = await client.post(
            f"http://{served.base}/v1/sessions/{session['id']}/close", headers=served.alice
        )
        assert closed.status == 200
        message = await socket.receive()
        assert (message.type, socket.close_code, message.extra) == (aiohttp.WSMsgType.CLOSE, 1000, "closed")


@pytest.mark.parametrize("relay", ["verbatim", "frames"])
async def test_a_released_session_closes_its_socket_with_its_own_code(served: Served, relay: str) -> None:
    """The orchestrator released the session (a renewal 404 nobody asked for): every ending stops the
    reservation, which closes the app's socket, and the caller's closes with the ending's code (Cursor,
    #229: the socket stayed up)."""
    session = await opened(served, relay=relay)
    url = f"ws://{served.base}{session['proxy_path']}/stream"
    async with aiohttp.ClientSession() as client, client.ws_connect(url, headers=served.alice) as socket:
        if relay == "frames":
            assert (await socket.receive_json())["type"] == "start"
        served.held[0].release()
        if relay == "frames":
            end = await asyncio.wait_for(socket.receive_json(), 2)
            assert end == {"type": "end", "job_id": session["job_id"], "reason": "interrupted"}
        message = await asyncio.wait_for(socket.receive(), 2)
        assert (message.type, socket.close_code, message.extra) == (
            aiohttp.WSMsgType.CLOSE,
            1012,
            "interrupted",
        )
