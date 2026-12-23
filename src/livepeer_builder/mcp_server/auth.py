"""The gate in front of the MCP transport: Origin first, then the engine's authenticator chain, then the
rule of the listener that serves the endpoint.

Refusals are plain HTTP, before any JSON-RPC is read: 403 for an Origin outside ``LPB_MCP_ALLOWED_ORIGINS``
(the spec's DNS-rebinding rule; a request without an Origin, such as a CLI or a backend, passes), 401
with the chain's ``WWW-Authenticate`` challenge when no authenticator recognizes the request, and 403 for
a credential the listener does not take (#167: a clearinghouse admin's on the public listener, any other
on the private one), as a REST route answers it. Any authenticator works: ``lpk_`` keys sent as a static
header, JWTs, a trusted backend, an enterprise's own header or mTLS reader. The SDK's own auth
(``TokenVerifier``) is not used: it sees only a bearer string.

The actor rides on the ASGI scope under ``ACTOR_SCOPE_KEY``; the tools read it from the request the SDK
hands them, so nothing is looked up globally. Beside it rides the request's ``Delivery``, which knows
whether an answer was sent.
"""

import json
from collections.abc import Awaitable, Callable, MutableMapping, Sequence
from typing import Any

from livepeer_builder.api import WorkApi
from livepeer_builder.contracts import ActorContext, AuthRequest
from livepeer_builder.errors import EngineError, NotAuthenticated
from livepeer_builder.mcp_server.delivery import DELIVERY_SCOPE_KEY, Delivery
from livepeer_builder.problems import describe

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]
Accepts = Callable[[ActorContext], None]
"""A listener's rule about the credentials it takes: it raises ``AccessDenied`` for one it does not."""

ACTOR_SCOPE_KEY = "livepeer_builder.actor"


class McpGate:
    """ASGI middleware: authenticate like a REST route, then hand the request to the MCP transport."""

    def __init__(
        self,
        app: ASGIApp,
        engine: WorkApi,
        allowed_origins: Sequence[str] = (),
        accepts: Accepts | None = None,
        resource_metadata: str | None = None,
    ) -> None:
        self._app = app
        self._resource_metadata = resource_metadata  # RFC 9728: named in a 401's challenge when served
        self._engine = engine
        self._origins = frozenset(origin.rstrip("/") for origin in allowed_origins)
        self._accepts = accepts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        headers = {key.decode("latin-1").lower(): value.decode("latin-1") for key, value in scope["headers"]}
        origin = headers.get("origin")
        if origin is not None and origin.rstrip("/") not in self._origins:
            body = {"error": f"origin {origin!r} is not allowed", "code": "origin_not_allowed"}
            await _send_json(send, 403, body)
            return
        try:
            actor = await self._authenticate(scope, headers)
        except EngineError as exc:
            await self._refuse(send, exc)
            return
        if scope["method"] == "GET":
            # No server-initiated stream (ISS-30 guide, Q5). The SDK would hold an idle SSE stream open per
            # GET even when stateless; 405 is the spec's answer for a server that offers none.
            body = {"error": "this endpoint offers no server-initiated stream", "code": "method_not_allowed"}
            await _send_json(send, 405, body, {"Allow": "POST, DELETE"})
            return
        scope[ACTOR_SCOPE_KEY] = actor
        delivery = scope[DELIVERY_SCOPE_KEY] = Delivery(receive, send)
        try:
            await self._app(scope, delivery.receive, delivery.send)
        finally:
            delivery.close()

    async def _authenticate(self, scope: Scope, headers: dict[str, str]) -> ActorContext:
        client = scope.get("client")
        request = AuthRequest(
            method=scope["method"],
            path=scope["path"],
            headers=headers,
            client_address=client[0] if client else None,
            endpoint="mcp",
        )
        actor = await self._engine.authenticator.authenticate(request)
        if actor is None:
            raise NotAuthenticated("a credential is required")
        if self._accepts is not None:  # asked where the request authenticates, as http/auth.py asks it
            self._accepts(actor)
        return actor

    async def _refuse(self, send: Send, exc: EngineError) -> None:
        problem = describe(exc)
        if problem.code == "internal":
            raise exc
        headers = dict(problem.headers)
        if isinstance(exc, NotAuthenticated) and (challenge := self._engine.authenticator.challenge()):
            headers["WWW-Authenticate"] = challenge
            if self._resource_metadata is not None:  # RFC 9728 5.1: where the client learns its issuer
                headers["WWW-Authenticate"] = f'{challenge}, resource_metadata="{self._resource_metadata}"'
        await _send_json(send, problem.status, {**problem.body, "code": problem.code}, headers)


def delivery_of(scope: Scope) -> Delivery:
    """What became of this request's answer: ``McpGate`` set it with the actor."""
    delivery = scope[DELIVERY_SCOPE_KEY]
    assert isinstance(delivery, Delivery)
    return delivery


def actor_of(scope: Scope) -> ActorContext:
    """The actor ``McpGate`` authenticated for this request."""
    actor = scope.get(ACTOR_SCOPE_KEY)
    if not isinstance(actor, ActorContext):  # only reachable when the transport is mounted without the gate
        raise NotAuthenticated("the MCP transport was mounted without its authentication gate")
    return actor


async def _send_json(
    send: Send, status: int, body: dict[str, Any], headers: dict[str, str] | None = None
) -> None:
    payload = json.dumps(body).encode()
    raw = [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]
    raw += [
        (key.lower().encode("latin-1"), value.encode("latin-1")) for key, value in (headers or {}).items()
    ]
    await send({"type": "http.response.start", "status": status, "headers": raw})
    await send({"type": "http.response.body", "body": payload})
