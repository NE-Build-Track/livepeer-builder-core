"""A loopback persistent runner behind its orchestrator, for session tests (ISS-27).

One aiohttp server plays livepeer/node's persistent routes (``orchestrator/http.go`` at v1.0.10) and the
remote signer, so the engine's reserve, the SDK's payment loop and the session proxy run for real:

- ``POST /apps/{app}/session``: a 402 challenge, then ``{session_id, app_url, control_url}`` for a paid
  retry. The session id is the challenge's manifest, as the node's is.
- ``POST /pay/{manifest}``: a renewal (``renewal_status``; 404 once the session is released).
- ``POST /apps/{app}/session/{id}/stop``: the client stop, with no credential check. 404 once released.
- ``/apps/{app}/session/{id}/app/{path}``: the session proxy. ``/ws`` is a WebSocket echo (``close``
  closes it with 4001), ``/sse`` streams three events, anything else echoes the request as JSON. A
  released session answers ``404 {"error":"session not found"}``.
- ``/sign-orchestrator-info`` and ``/generate-live-payment``: the signer. ``sign`` scripts each signing
  (``"ok"``, an HTTP status such as 482, which the SDK reads as a skipped cycle).
"""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestServer

from livepeer_builder.contracts import PriceInfo, Runner

GONE = {"error": "session not found"}


@dataclass
class SessionNet:
    server: TestServer
    reserve_status: list[int] = field(default_factory=list)  # paid reserve answers, in order (200 default)
    reserve_body: dict[str, Any] | None = None  # replaces the paid reserve reply
    renewal_status: int = 200
    sign: list[int | str] = field(default_factory=list)
    released: set[str] = field(default_factory=set)
    log: list[str] = field(default_factory=list)
    requests: list[dict[str, Any]] = field(default_factory=list)  # what the runner saw through the proxy
    signer_calls: int = 0
    _challenges: int = 0

    @property
    def url(self) -> str:
        return str(self.server.make_url("")).rstrip("/")

    def runner(
        self,
        app_id: str = "live-1",
        app: str = "example/live",
        host: str | None = None,
        metadata: str | None = None,
    ) -> Runner:
        """A persistent runner on this server. ``host`` names it another way (``localhost``), so it is
        another origin, and so another orchestrator, for failover. ``metadata`` is its registration's."""
        url = self.url if host is None else self.url.replace("127.0.0.1", host)
        return Runner(
            url=f"{url}/apps/{app_id}/session",
            app=app,
            mode="persistent",
            orchestrator_url=url,
            capacity=1,
            capacity_available=1,
            metadata=metadata,
            price_info=PriceInfo(price=Decimal("0.01"), currency="wei", unit="seconds"),
        )

    def stops(self) -> list[str]:
        return [line for line in self.log if line.startswith("stop ")]

    def renewals(self) -> list[str]:
        return [line for line in self.log if line.startswith("renewal ")]

    # -- the signer ---------------------------------------------------------------------------------------

    async def _sign_info(self, _: web.Request) -> web.Response:
        return web.json_response({"address": "0x" + "ab" * 20, "signature": "0xsig"})

    async def _generate(self, request: web.Request) -> web.Response:
        self.signer_calls += 1
        manifest = (await request.json())["ManifestID"]
        step = self.sign.pop(0) if self.sign else "ok"
        self.log.append(f"sign {manifest}")
        if isinstance(step, int):
            return web.Response(status=step, text="signer says no")
        return web.json_response(
            {"payment": f"pay-{manifest}", "segCreds": f"seg-{manifest}", "state": {"n": 1}}
        )

    # -- the orchestrator ---------------------------------------------------------------------------------

    async def _reserve(self, request: web.Request) -> web.Response:
        app_id = request.match_info["app"]
        here = f"{request.scheme}://{request.host}"  # the origin the runner was called on
        if not request.headers.get("Livepeer-Payment"):
            self._challenges += 1
            manifest = f"session_{self._challenges}"
            self.log.append(f"challenge {app_id} {manifest}")
            body = {
                "payment_params": "params",
                "manifest_id": manifest,
                "payment_url": f"{here}/pay/{manifest}",
            }
            return web.json_response(body, status=402)
        manifest = request.headers["Livepeer-Segment"].removeprefix("seg-")
        status = self.reserve_status.pop(0) if self.reserve_status else 200
        self.log.append(f"reserve {app_id} {manifest} {status}")
        if status != 200:
            return web.json_response({"error": "runner at capacity"}, status=status)
        base = f"{here}/apps/{app_id}/session/{manifest}"
        body = self.reserve_body or {"session_id": manifest, "app_url": f"{base}/app", "control_url": base}
        return web.json_response(body)

    async def _renewal(self, request: web.Request) -> web.Response:
        manifest = request.match_info["manifest"]
        self.log.append(f"renewal {manifest}")
        if manifest in self.released:
            return web.json_response(GONE, status=404)
        return web.Response(status=self.renewal_status)

    async def _stop(self, request: web.Request) -> web.Response:
        session_id = request.match_info["session"]
        self.log.append(f"stop {session_id}")
        if session_id in self.released:
            return web.json_response(GONE, status=404)
        self.released.add(session_id)
        return web.json_response({"ok": True})

    async def _app(self, request: web.Request) -> web.StreamResponse:
        session_id, path = request.match_info["session"], request.match_info["path"]
        if session_id in self.released:
            return web.json_response(GONE, status=404)
        if path == "/ws":
            return await self._socket(request)
        body = await request.read()
        seen = {
            "method": request.method,
            "path": path,
            "query": request.query_string,
            "headers": {name.lower(): value for name, value in request.headers.items()},
            "body": body.decode(errors="replace"),
        }
        self.requests.append(seen)
        if path == "/sse":
            response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await response.prepare(request)
            for number in range(3):
                await response.write(f"data: {number}\n\n".encode())
                await asyncio.sleep(0.05)
            await response.write_eof()
            return response
        if path == "/missing":
            return web.json_response({"error": "no such thing"}, status=404)
        return web.json_response(seen, headers={"X-Runner": "yes", "Livepeer-Internal": "no"})

    async def _socket(self, request: web.Request) -> web.WebSocketResponse:
        socket = web.WebSocketResponse(protocols=("echo.v1",))
        await socket.prepare(request)
        self.log.append("socket open")
        async for message in socket:
            if message.type == WSMsgType.TEXT and message.data == "close":
                await socket.close(code=4001, message=b"bye")
                break
            if message.type == WSMsgType.TEXT:
                await socket.send_str(message.data)
            elif message.type == WSMsgType.BINARY:
                await socket.send_bytes(message.data)
        self.log.append("socket closed")
        return socket


async def start() -> AsyncIterator[SessionNet]:
    app = web.Application()
    holder: list[SessionNet] = []

    def route(name: str) -> Any:
        async def handle(request: web.Request) -> web.StreamResponse:
            response: web.StreamResponse = await getattr(holder[0], name)(request)
            return response

        return handle

    app.router.add_post("/sign-orchestrator-info", route("_sign_info"))
    app.router.add_post("/generate-live-payment", route("_generate"))
    app.router.add_post("/pay/{manifest}", route("_renewal"))
    app.router.add_post("/apps/{app}/session", route("_reserve"))
    app.router.add_post("/apps/{app}/session/{session}/stop", route("_stop"))
    app.router.add_route("*", "/apps/{app}/session/{session}/app{path:.*}", route("_app"))
    async with TestServer(app) as server:
        holder.append(SessionNet(server))
        yield holder[0]


def dumped(*values: Any) -> str:
    """Everything a caller or a record could show, as one text, to look for an address in."""
    return json.dumps([value.model_dump(mode="json") for value in values])
