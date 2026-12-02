"""ISS-27: a session's traffic through the engine's routes, as a caller sends it (D70).

The proxy and the relay are the engine's HTTP routes in front of a real reservation and payment loop
(``tests/unit/session_net.py``). The relay is driven as an ASGI server drives it, one message at a time,
so each frame and each close the caller would see is checked in order.
"""

import asyncio
import dataclasses
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from livepeer_gateway import remote_signer

from livepeer_builder import EngineSupply
from livepeer_builder.adapters.sdk import SdkRunnerTransport
from livepeer_builder.contracts import ActorContext, AuthRequest, Session, SessionRequest
from livepeer_builder.http import create_app
from livepeer_builder.runtime import BuilderEngine
from tests.conftest import EngineFactory, allot
from tests.unit.session_net import SessionNet, start

APP = "example/live"
AS_ALICE = {"x-actor": "alice"}


@pytest.fixture
async def net(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SessionNet]:
    monkeypatch.setattr(remote_signer, "PAYMENT_INTERVAL_S", 0.02)
    async for value in start():
        yield value


@dataclasses.dataclass
class Named:
    """A deployment's own authenticator: ``x-actor`` names one of ``actors``."""

    actors: dict[str, ActorContext]

    async def authenticate(self, request: AuthRequest) -> ActorContext | None:
        return self.actors.get(request.header("x-actor") or "")

    def challenge(self) -> str | None:
        return None


async def served(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext, **settings: object
) -> tuple[BuilderEngine, FastAPI, Session]:
    """An engine whose one runner is ``net``'s, its app, and a session alice opened on it."""
    supply = EngineSupply(
        transport=SdkRunnerTransport(net.url), api_keys=None, authenticators=(Named({"alice": alice}),)
    )
    engine = await make_engine(runners=(net.runner(),), supply=supply, **settings)
    await allot(engine, alice)
    own = engine._own_sessions
    assert own is not None
    own.limits = dataclasses.replace(own.limits, check_s=0.02)
    session = await engine.sessions.open(alice, SessionRequest(app=APP))
    return engine, create_app(engine, manage_lifecycle=False), session


class Caller:
    """One WebSocket caller of ``app``, as an ASGI server hands it the connection."""

    def __init__(
        self, app: FastAPI, path: str, headers: dict[str, str], subprotocols: tuple[str, ...]
    ) -> None:
        self._to_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._from_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        path, _, query = path.partition("?")
        scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "scheme": "ws",
            "path": path,
            "raw_path": path.encode(),
            "query_string": query.encode(),
            "root_path": "",
            "headers": [(name.encode(), value.encode()) for name, value in headers.items()],
            "client": ("127.0.0.1", 50000),
            "server": ("engine", 80),
            "subprotocols": list(subprotocols),
            "state": {},
        }
        self.served = asyncio.ensure_future(app(scope, self._to_app.get, self._from_app.put))

    async def connect(self) -> dict[str, Any]:
        await self._to_app.put({"type": "websocket.connect"})
        return await self.next()

    async def next(self) -> dict[str, Any]:
        return await asyncio.wait_for(self._from_app.get(), 3)

    async def text(self) -> str:
        message = await self.next()
        assert message["type"] == "websocket.send", message
        return str(message["text"])

    async def send(self, text: str) -> None:
        await self._to_app.put({"type": "websocket.receive", "text": text})

    async def leave(self) -> None:
        await self._to_app.put({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self.served, 3)


def caller(app: FastAPI, session: Session, path: str, headers: dict[str, str] = AS_ALICE) -> Caller:
    return Caller(app, f"{session.proxy_path}{path}", headers, ("echo.v1",))


# -- the proxy ----------------------------------------------------------------------------------------------


async def test_the_proxy_forwards_the_runners_whole_query_and_only_the_routes_path(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext
) -> None:
    """A runner's own query names reach it (no 422 for a name the engine does not declare), and a query
    named ``path`` is the runner's like any other: it never chooses the runner's path."""
    engine, app, session = await served(make_engine, net, alice)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        echoed = await client.get(f"{session.proxy_path}/echo?language=en&path=/ws", headers=AS_ALICE)
        bare = await client.post(f"{session.proxy_path}?path=/admin", content=b"hi", headers=AS_ALICE)
        nobody = await client.get(f"{session.proxy_path}/echo?language=en")
    assert echoed.status_code == 200 and echoed.headers["x-runner"] == "yes"
    assert [(seen["method"], seen["path"], seen["query"]) for seen in net.requests] == [
        ("GET", "/echo", "language=en&path=/ws"),
        ("POST", "/", "path=/admin"),  # the runner's app_url itself
    ]
    assert bare.status_code == 200 and net.requests[1]["body"] == "hi"
    assert nobody.status_code == 401  # a request without a credential reaches no runner
    await engine.sessions.close(alice, session.id)


# -- the relay ----------------------------------------------------------------------------------------------


async def test_the_relay_frames_the_runners_socket_and_passes_its_close_on(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext
) -> None:
    engine, app, session = await served(make_engine, net, alice)
    socket = caller(app, session, "/ws")
    assert await socket.connect() == {"type": "websocket.accept", "subprotocol": "echo.v1", "headers": []}
    start_frame = {"type": "start", "job_id": str(session.job_id), "session_id": str(session.id)}
    assert json.loads(await socket.text()) == start_frame
    await socket.send("hello")
    assert await socket.text() == "hello"
    await socket.send("close")  # the runner closes its socket with 4001 "bye"
    assert json.loads(await socket.text()) == {
        "type": "end",
        "job_id": str(session.job_id),
        "reason": "socket_closed",
    }
    assert await socket.next() == {"type": "websocket.close", "code": 4001, "reason": "bye"}
    await asyncio.wait_for(socket.served, 3)
    assert (await engine.sessions.get(alice, session.id)).state == "open"  # the session outlives a socket
    await engine.sessions.close(alice, session.id)


async def test_a_session_that_ends_ends_its_socket_with_the_ending(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext
) -> None:
    engine, app, session = await served(make_engine, net, alice)
    socket = caller(app, session, "/ws")
    await socket.connect()
    await socket.text()  # the start frame
    await engine.sessions.close(alice, session.id)
    assert json.loads(await socket.text()) == {
        "type": "end",
        "job_id": str(session.job_id),
        "reason": "closed",
    }
    assert await socket.next() == {"type": "websocket.close", "code": 1000, "reason": "closed"}
    await asyncio.wait_for(socket.served, 3)


async def test_a_socket_without_a_credential_is_refused_before_the_upgrade(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext
) -> None:
    engine, app, session = await served(make_engine, net, alice)
    socket = caller(app, session, "/ws", headers={})
    assert (await socket.connect())["type"] == "websocket.close"
    await asyncio.wait_for(socket.served, 3)
    assert "socket open" not in net.log  # the runner never saw it
    await engine.sessions.close(alice, session.id)


async def test_a_caller_that_leaves_closes_only_its_socket(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext
) -> None:
    engine, app, session = await served(make_engine, net, alice)
    socket = caller(app, session, "/ws")
    await socket.connect()
    await socket.text()
    await socket.leave()
    for _ in range(100):
        if "socket closed" in net.log:
            break
        await asyncio.sleep(0.01)
    assert "socket closed" in net.log
    assert (await engine.sessions.get(alice, session.id)).state == "open"
    await engine.sessions.close(alice, session.id)


async def test_a_verbatim_relay_adds_no_frame_and_starts_in_the_upgrade_headers(
    make_engine: EngineFactory, net: SessionNet, alice: ActorContext
) -> None:
    """``LPB_SESSION_RELAY=verbatim`` (pending Mike): the runner's protocol reaches the caller unchanged."""
    engine, app, session = await served(make_engine, net, alice, session_relay="verbatim")
    socket = caller(app, session, "/ws")
    accepted = await socket.connect()
    assert (accepted["type"], accepted["subprotocol"]) == ("websocket.accept", "echo.v1")
    assert dict(accepted["headers"]) == {
        b"livepeer-job-id": str(session.job_id).encode(),
        b"livepeer-session-id": str(session.id).encode(),
    }
    await socket.send("hello")
    assert await socket.text() == "hello"  # the runner's first frame is the caller's first
    await socket.send("close")
    assert await socket.next() == {"type": "websocket.close", "code": 4001, "reason": "bye"}
    await asyncio.wait_for(socket.served, 3)
    socket = caller(app, session, "/ws")
    await socket.connect()
    await engine.sessions.close(alice, session.id)
    assert await socket.next() == {"type": "websocket.close", "code": 1000, "reason": "closed"}
    await asyncio.wait_for(socket.served, 3)
