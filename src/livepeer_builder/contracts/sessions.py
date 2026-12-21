"""Persistent sessions (ISS-27, D70; docs/contracts/engine.md#persistent-sessions).

A session is a job that holds one paid reservation of a persistent runner. The engine reserves it, keeps
it funded, proxies every request to it and ends it; a caller sees the session and its ``proxy_path``,
never the runner's addresses (D9, P2).
"""

from collections.abc import Iterable
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator

from livepeer_builder.contracts.common import Contract, StoredText
from livepeer_builder.contracts.http import request_path
from livepeer_builder.contracts.jobs import HttpMethod
from livepeer_builder.contracts.operations import OperationRef

# How a session's relayed WebSocket carries its start and end, the caller's wire protocol and not an
# operator's setting. "verbatim" (the default) adds no frame: the ids are in POST /v1/sessions's answer and
# the upgrade's headers, the ending in the close code and reason. "frames" sends the engine's first
# {"type": "start", ...} and last {"type": "end", ...} frames around the app's (D70 point 2 as amended).
SessionRelay = Literal["verbatim", "frames"]


class SessionRequest(Contract):
    app: StoredText = Field(min_length=1)
    operation_ref: OperationRef | None = None  # as a job's: never "", at most 200 characters (#113, C19)
    max_duration_s: int = Field(default=3600, gt=0)  # at most LPB_SESSION_MAX_DURATION_S
    idle_timeout_s: int = Field(default=30, gt=0)  # at most LPB_SESSION_MAX_IDLE_S; caller traffic resets it
    # The path the engine's keepalive asks under the session's app while nothing is open through the proxy:
    # a GET with no side effect. Given, it comes before the one the runner declares; neither, no keepalive.
    keepalive_path: str | None = None
    relay: SessionRelay = "verbatim"  # how its relayed WebSocket carries its start and end (ISS-27)

    @field_validator("keepalive_path")
    @classmethod
    def _normal(cls, value: str | None) -> str | None:
        if value is not None and (not value.startswith("/") or "?" in value or "#" in value):
            raise ValueError("a keepalive path starts with '/' and carries no query")
        return None if value is None else request_path(value)


# "opening": reserving, before the runner answered. "open": reserved and funded. "closed": ended after it
# was open. "failed": never opened (its job says why).
SessionState = Literal["opening", "open", "closed", "failed"]
# Why a session ended. "closed": its owner closed it. "idle": no traffic from its caller for idle_timeout_s,
# or none within 10 s of the open. "max_duration": it reached max_duration_s. "released": kept for a 404 the
# engine or its caller asked for (ISS-28 will name more). "funding_stopped": a renewal was refused for good.
# "engine_stopped": the engine stopped and closed it. "interrupted": the engine stopped without closing it
# (a restart), or the orchestrator answered a renewal or keepalive 404 nobody asked for: the 404 carries no
# reason, and an orchestrator that restarted answers it too. "open_failed": it never opened.
SessionEnding = Literal[
    "closed",
    "idle",
    "max_duration",
    "released",
    "funding_stopped",
    "engine_stopped",
    "interrupted",
    "open_failed",
]


class Session(Contract):
    """A persistent runner session. The engine proxies all traffic; clients never see the app URL. Its
    ``id`` is its job's: ``id == job_id``, from the session's open on."""

    id: UUID
    job_id: UUID
    tenant_id: str
    actor_id: str
    app: str
    state: SessionState
    proxy_path: str  # engine-relative path that forwards HTTP, SSE and WebSocket traffic
    created_at: datetime
    opened_at: datetime | None
    closed_at: datetime | None
    max_duration_s: int = 3600
    idle_timeout_s: int = 30
    # The path the engine keeps it alive with while nothing is open through the proxy, or None: then only an
    # open request or socket holds it at the node, and idle_timeout_s counts. While a keepalive holds it,
    # idle_timeout_s does not run and max_duration_s is what ends a session its caller left (ISS-27).
    keepalive_path: str | None = None
    relay: SessionRelay = "verbatim"
    ending: SessionEnding | None = None  # set when the session ended


PROXY_PATH = "/v1/sessions/{session_id}/app"


def proxy_path(session_id: UUID) -> str:
    return PROXY_PATH.format(session_id=session_id)


# What a caller's request may not carry to a session's app, nor its answer back (P2, D9): the caller's own
# credentials, the connection's framing, and anything that names the runner's addresses or the payment. A
# credential in a header of an authenticator's own is refused by the name the authenticator gives it.
_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-connection",
        "te",
        "trailer",
        "upgrade",
        "transfer-encoding",
        "content-length",
        "host",
        "expect",
    }
)
_NOT_TO_APP = _HOP | {"authorization", "proxy-authorization", "cookie", "x-api-key", "api-key", "forwarded"}
_NOT_FROM_APP = _HOP | {
    *("set-cookie", "set-cookie2", "location", "content-location", "refresh", "link", "server"),
    *("forwarded", "via", "alt-svc", "www-authenticate", "proxy-authenticate"),  # a host or realm URL (P2)
}


def _passes(name: str, refused: frozenset[str]) -> bool:
    # A socket's own handshake headers are the engine's to send, but the subprotocols its caller offers
    if name.startswith("sec-websocket-") and name != "sec-websocket-protocol":
        return False
    return name not in refused and not name.startswith(("livepeer-", "x-forwarded-"))


def credential_headers(authenticator: object) -> frozenset[str]:
    """The header names an authenticator says carry its credential (``HeaderCredentialAuthenticator`` in
    ``protocols``), lowercase; none for one that names none. One string is one name, not its letters."""
    names = getattr(authenticator, "credential_headers", None) or ()
    return frozenset(name.lower() for name in ((names,) if isinstance(names, str) else names))


def to_app(
    headers: Iterable[tuple[str, str]],
    credentials: frozenset[str] = frozenset(),
) -> tuple[tuple[str, str], ...]:
    """The caller's headers a session's app receives: all but credentials, framing and ``Livepeer-*``.
    ``credentials`` adds the engine's authenticators' own (``credential_headers(engine.authenticator)``)."""
    refused = _NOT_TO_APP | credentials
    return tuple((name.lower(), value) for name, value in headers if _passes(name.lower(), refused))


def from_app(headers: Iterable[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    """The app's headers its caller receives: all but framing, cookies and any that may name an address
    (``Location``, ``Link``, ...), which would hand the caller the runner's (P2)."""
    return tuple((name.lower(), value) for name, value in headers if _passes(name.lower(), _NOT_FROM_APP))


class ProxiedRequest(Contract):
    """One request through a session's proxy (ISS-27): what follows ``proxy_path``, its query, the
    caller's headers as ``to_app`` passes them, and its body (bounded as every ``/v1/`` body is)."""

    method: HttpMethod
    path: str = "/"  # appended to the session's app address; normal, as a job's path (request_path)
    query: str = ""
    headers: tuple[tuple[str, str], ...] = ()
    body: bytes = b""

    @field_validator("path")
    @classmethod
    def _normal(cls, value: str) -> str:
        if not value.startswith("/") or "?" in value:
            raise ValueError("a proxied path starts with '/' and carries no query")
        return request_path(value)
