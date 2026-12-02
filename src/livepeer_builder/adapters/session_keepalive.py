"""The engine's keepalive for a session with nothing open through its proxy (ISS-27; John's transport
decision of 2 December 2026, pending Mike's acceptance).

livepeer/node (v1.0.9 and later) releases a persistent session ``SessionIdleTimeout`` (30 s) after the
last request through its session proxy ends. An open WebSocket or SSE request holds it; WebRTC media,
Trickle channels and payments do not. A session whose caller's media goes peer to peer (a browser's
WebRTC call) therefore sends the node nothing, and would be released mid-call. While nothing is open
through the proxy, the engine sends ``GET {app_url}{keepalive}`` every ``KEEPALIVE_INTERVAL_S``.

``keepalive`` is the runner's own declared path, never a guess: ``endpoints.{name}.keepalive`` in a
runner contract envelope (live-runner-standard, optional), or a top-level ``keepalive`` in other
registration metadata, as the voice runner advertises (``"keepalive":"/healthz"``). A runner that declares
none gets no keepalive. The runner's answer does not matter; only livepeer/node's own
``404 {"error":"session not found"}`` does: the session is gone, and the keepalive returns ``released``,
the ending a renewal's 404 has. ``LiveSession`` then ends the session, which stops the reservation
(``SdkReservation.stop``).

A keepalive is the engine's, not the caller's: it never counts toward the session's idle limit
(``services/session_live.py``). No log line names the session's address.
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable
from typing import Any, Final, Literal

import aiohttp

from livepeer_builder.adapters.runner_address import as_built, runner_address
from livepeer_builder.contracts.http import request_path
from livepeer_builder.errors import RunnerCallError

_LOG = logging.getLogger(__name__)

KEEPALIVE_INTERVAL_S: Final = (
    20.0  # within livepeer/node's 30 s SessionIdleTimeout, with room for a slow answer
)
REQUEST_TIMEOUT_S: Final = 5.0
_GONE: Final = {"error": "session not found"}  # livepeer/node orchestrator/http.go, errSessionNotFound
_GONE_LIMIT: Final = 256  # the most of a 404 read to tell the node's answer from the runner's


def keepalive_path(metadata: str | None, endpoint: str | None = None) -> str | None:
    """The keepalive path a runner's registration metadata declares, or ``None``.

    A runner contract envelope (an object with ``endpoints``) declares it per endpoint: ``endpoint`` names
    the one the session reserved; with no name, the path all its declaring endpoints agree on, and
    ``None`` when they differ. Other metadata declares it at the top level. A path that is not an absolute,
    normal request path (``/healthz``) is not a declaration."""
    try:
        data: Any = json.loads(metadata) if metadata else None
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    endpoints = data.get("endpoints")
    if isinstance(endpoints, dict):
        if endpoint is not None:
            declared = endpoints.get(endpoint)
            return _path(declared.get("keepalive")) if isinstance(declared, dict) else None
        paths = {_path(entry.get("keepalive")) for entry in endpoints.values() if isinstance(entry, dict)} - {
            None
        }
        return paths.pop() if len(paths) == 1 else None
    return _path(data.get("keepalive"))


def _path(value: object) -> str | None:
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//"):
        return None
    try:
        return request_path(value)
    except ValueError:
        return None


async def keep_alive(
    app_url: str,
    path: str,
    *,
    in_flight: Callable[[], bool],
    interval_s: float = KEEPALIVE_INTERVAL_S,
) -> Literal["released"]:
    """Keep a session alive until livepeer/node says it is gone, then return ``released``.

    Every ``interval_s`` it sends ``GET {app_url}{path}``, unless ``in_flight()`` says a request or socket
    is open through the proxy now, which holds the session by itself. Any other answer, and any failure
    to send, is ignored until the next interval. Cancel the task to stop it."""
    address = _address(app_url, path)
    timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S)
    async with aiohttp.ClientSession(timeout=timeout) as http:
        while True:
            await asyncio.sleep(interval_s)
            if in_flight():
                continue
            if await _gone(http, address):
                return "released"


def _address(app_url: str, path: str) -> str:
    """The keepalive's address, under ``app_url``. A path that is not a declaration ``keepalive_path``
    would return, or that leaves the session, is a ``ValueError`` that names no address."""
    if _path(path) != path:
        raise ValueError(f"the keepalive path {path!r} leaves the session or is not a normal path")
    try:
        return runner_address(app_url, path)
    except RunnerCallError:  # its text names the session's address
        raise ValueError(f"the keepalive path {path!r} leaves the session") from None


async def _gone(http: aiohttp.ClientSession, address: str) -> bool:
    try:
        async with http.get(as_built(address), allow_redirects=False) as answer:
            if answer.status != 404 or (answer.content_length or 0) > _GONE_LIMIT:
                return False
            head = await answer.content.read(_GONE_LIMIT + 1)
    except (aiohttp.ClientError, OSError) as error:
        _LOG.info(
            "a session keepalive was not answered",
            extra={"event": "sessions.keepalive_failed", "error_type": type(error).__name__},
        )
        return False
    with contextlib.suppress(ValueError):
        return bool(json.loads(head) == _GONE)
    return False
