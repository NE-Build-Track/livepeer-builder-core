"""ISS-27: the engine keeps a socketless session alive through its proxy (adapters/session_keepalive.py).

The path is the runner's own declaration, never a guess. While a request or socket is open through the
proxy, no keepalive is sent. The runner's answer does not matter; only livepeer/node's own
``404 {"error":"session not found"}`` ends the keepalive. A loopback server plays the
node's session proxy and the runner behind it.
"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from livepeer_builder.adapters.session_keepalive import KEEPALIVE_INTERVAL_S, keep_alive, keepalive_path

INTERVAL_S = 0.02
VOICE_RUNNER = json.dumps({"protocol": "openai-realtime-webrtc", "keepalive": "/healthz"})


def envelope(**endpoints: dict[str, object]) -> str:
    return json.dumps({"runner_contract": "v1", "endpoints": endpoints})


@pytest.mark.parametrize(
    ("metadata", "endpoint", "path"),
    [
        (VOICE_RUNNER, None, "/healthz"),  # a top-level declaration, as the voice runner registers
        (envelope(stream={"path": "/stream", "keepalive": "/health"}), None, "/health"),
        (envelope(stream={"keepalive": "/health"}, chat={"path": "/chat"}), None, "/health"),
        (envelope(a={"keepalive": "/a"}, b={"keepalive": "/b"}), "b", "/b"),
        (envelope(a={"keepalive": "/a"}, b={"keepalive": "/b"}), None, None),  # they differ: no guess
        (envelope(stream={"path": "/stream"}), None, None),  # declared nowhere
        (envelope(stream={"keepalive": "/health"}), "missing", None),
        (json.dumps({"keepalive": "healthz"}), None, None),  # not an absolute path
        (json.dumps({"keepalive": "//elsewhere.example/x"}), None, None),
        (json.dumps({"keepalive": "/a/../b"}), None, None),  # not a normal path
        (json.dumps({"keepalive": 20}), None, None),
        (json.dumps({"protocol": "x"}), None, None),
        ("not json", None, None),
        ("[]", None, None),
        (None, None, None),
    ],
)
def test_the_path_is_the_runners_declaration_and_never_a_guess(
    metadata: str | None, endpoint: str | None, path: str | None
) -> None:
    assert keepalive_path(metadata, endpoint) == path


def test_the_interval_is_inside_the_nodes_idle_timeout() -> None:
    assert KEEPALIVE_INTERVAL_S == 10 < 30  # agreed 2 December: two lost beats still hold the session


@dataclass
class Proxy:
    server: TestServer
    released: bool = False
    runner_status: int = 200
    seen: list[str] = field(default_factory=list)

    @property
    def app_url(self) -> str:
        return str(self.server.make_url("/apps/live-1/session/session_1/app"))


@pytest.fixture
async def proxy() -> AsyncIterator[Proxy]:
    holder: list[Proxy] = []

    async def app(request: web.Request) -> web.Response:
        held = holder[0]
        held.seen.append(f"{request.method} {request.match_info['path']}")
        if held.released:
            return web.json_response({"error": "session not found"}, status=404)
        return web.json_response({"error": "no such route"} if held.runner_status == 404 else {"ok": True},
                                 status=held.runner_status)  # fmt: skip

    application = web.Application()
    application.router.add_route("*", "/apps/{app}/session/{session}/app{path:.*}", app)
    async with TestServer(application) as server:
        holder.append(Proxy(server))
        yield holder[0]


async def test_a_socketless_session_is_kept_alive_until_the_node_says_it_is_gone(proxy: Proxy) -> None:
    task = asyncio.ensure_future(
        keep_alive(proxy.app_url, "/healthz", in_flight=lambda: False, interval_s=INTERVAL_S)
    )
    await asyncio.sleep(INTERVAL_S * 5)
    assert len(proxy.seen) >= 3 and set(proxy.seen) == {"GET /healthz"}
    proxy.released = True
    await asyncio.wait_for(task, 1)  # it returns: the session is gone


async def test_nothing_is_sent_while_a_request_or_socket_is_open(proxy: Proxy) -> None:
    held = [True]
    task = asyncio.ensure_future(
        keep_alive(proxy.app_url, "/healthz", in_flight=lambda: held[0], interval_s=INTERVAL_S)
    )
    await asyncio.sleep(INTERVAL_S * 5)
    assert proxy.seen == []
    held[0] = False
    await asyncio.sleep(INTERVAL_S * 3)
    assert proxy.seen
    task.cancel()


@pytest.mark.parametrize("status", [404, 500, 503])
async def test_the_runners_own_answer_does_not_end_the_session(proxy: Proxy, status: int) -> None:
    proxy.runner_status = status  # a 404 from the runner is not the node's "session not found"
    task = asyncio.ensure_future(
        keep_alive(proxy.app_url, "/healthz", in_flight=lambda: False, interval_s=INTERVAL_S)
    )
    await asyncio.sleep(INTERVAL_S * 5)
    assert not task.done() and len(proxy.seen) >= 3
    task.cancel()


async def test_an_unreachable_proxy_is_retried_and_logged_without_its_address(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    app_url = "http://127.0.0.1:9/apps/live-1/session/session_1/app"
    task = asyncio.ensure_future(
        keep_alive(app_url, "/healthz", in_flight=lambda: False, interval_s=INTERVAL_S)
    )
    await asyncio.sleep(INTERVAL_S * 5)
    assert not task.done()
    task.cancel()
    assert [r for r in caplog.records if getattr(r, "event", "") == "sessions.keepalive_failed"]
    assert "session_1" not in caplog.text and "127.0.0.1" not in caplog.text


async def test_a_path_that_leaves_the_session_is_refused_before_anything_is_sent(proxy: Proxy) -> None:
    with pytest.raises(ValueError, match="leaves the session") as refused:
        await keep_alive(proxy.app_url, "/../../other/app", in_flight=lambda: False, interval_s=INTERVAL_S)
    assert "session_1" not in str(refused.value)
    assert proxy.seen == []
