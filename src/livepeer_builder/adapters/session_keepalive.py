"""The engine's keepalive for a session with nothing open through its proxy (ISS-27; ported from John's
41857267, as agreed on 2 and 3 December 2026).

livepeer/node (v1.0.9 and later) releases a persistent session ``SessionIdleTimeout`` (30 s) after it is
admitted (a priced session when it is activated, not at its pending reserve), or after the last request
it forwarded through the session's proxy ends, whichever is later (``orchestrator/registry.go``). An open
WebSocket or SSE request holds it; WebRTC media, Trickle channels and payments do not. A session whose
caller's media goes peer to peer (a browser's WebRTC call) therefore sends the node nothing, and would be
released mid-call. While nothing is open through the proxy, the engine sends ``GET {app_url}{keepalive}``
every ``KEEPALIVE_INTERVAL_S``.

The path is the open request's ``keepalive_path`` when the caller gives one, else the runner's own
declaration, else there is no keepalive (``services/sessions.py`` chooses); never a guess. A runner
declares it as ``endpoints.{name}.keepalive`` in a runner contract envelope (live-runner-standard,
optional), or as a top-level ``keepalive`` in other registration metadata, as the voice runner advertises
(``"keepalive":"/healthz"``). The runner's answer does not end the session, nor does a failure to send:
only livepeer/node's own 404 does, ``{"error":"session not found"}`` on the session's route or
``{"error":"proxy not found"}`` on a generated proxy (``/run/{id}``, ``/proxy/{id}``). The session is gone,
``keep_alive`` returns, and the session service ends it as a renewal's 404 is ended, which stops the
reservation.

The node moves its idle deadline only for a probe it forwarded. A probe that failed to send, or that a 5xx
answered (the node's own, perhaps), is tried again after ``RETRY_S``, not a whole interval: two misses that
each take the whole request timeout still leave a third probe inside the 30 s.

A keepalive is the engine's, not the caller's: it never counts toward the session's idle limit. No log
line names the session's address.
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable
from typing import Any, Final

import aiohttp

from livepeer_builder.adapters.runner_address import as_built, runner_address
from livepeer_builder.contracts.http import request_path
from livepeer_builder.errors import RunnerCallError

_LOG = logging.getLogger(__name__)

KEEPALIVE_INTERVAL_S: Final = 10.0  # livepeer/node's SessionIdleTimeout is 30 s
REQUEST_TIMEOUT_S: Final = 5.0
RETRY_S: Final = 2.0  # after a miss: 10 + 2 * (5 + 2) = 24, so two misses leave a third inside the 30 s
# livepeer/node orchestrator/http.go: the session's route (errSessionNotFound), and a released session's
# generated proxy (proxyGenerated)
_GONE: Final = ({"error": "session not found"}, {"error": "proxy not found"})
_GONE_LIMIT: Final = 256  # the most of a 404 read to tell the node's answer from the runner's


def keepalive_path(metadata: str | None, endpoint: str | None = None) -> str | None:
    """The keepalive path a runner's registration metadata declares, or ``None``.

    A runner contract envelope (an object with ``endpoints``) declares it per endpoint: ``endpoint`` names
    the one the session reserved; with no name, the path all its declaring endpoints agree on, and
    ``None`` when they differ. Other metadata declares it at the top level. A path that is not an absolute,
    normal request path (``/healthz``) is not a declaration."""
    try:
        data: Any = json.loads(metadata) if metadata else None
    except (ValueError, TypeError, RecursionError):  # not JSON, or nested past what the decoder reads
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
    retry_s: float = RETRY_S,
) -> None:
    """Keep a session alive until livepeer/node says it is gone, then return.

    Every ``interval_s`` it sends ``GET {app_url}{path}``, unless ``in_flight()`` says a request or socket
    is open through the proxy now, which holds the session by itself. A probe that failed to send or that a
    5xx answered is tried again after ``retry_s``; any other answer waits the interval. Cancel the task to
    stop it."""
    address = _address(app_url, path)
    timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S)
    wait = interval_s
    async with aiohttp.ClientSession(timeout=timeout) as http:
        while True:
            await asyncio.sleep(wait)
            if in_flight():
                wait = interval_s
                continue
            answered = await _probe(http, address)
            if answered is None:
                return
            wait = interval_s if answered else min(retry_s, interval_s)


def _address(app_url: str, path: str) -> str:
    """The keepalive's address, under ``app_url``. A path that is not a declaration ``keepalive_path``
    would return, or that leaves the session, is a ``ValueError`` that names no address."""
    if _path(path) != path:
        raise ValueError(f"the keepalive path {path!r} leaves the session or is not a normal path")
    try:
        return runner_address(app_url, path)
    except RunnerCallError:  # its text names the session's address
        raise ValueError(f"the keepalive path {path!r} leaves the session") from None


async def _probe(http: aiohttp.ClientSession, address: str) -> bool | None:
    """One probe: ``None`` when the node says the session is gone, ``True`` when it was answered below 500
    (forwarded to the runner), ``False`` when it may not have been (a failure to send, or a 5xx)."""
    try:
        async with http.get(as_built(address), allow_redirects=False) as answer:
            if answer.status != 404 or (answer.content_length or 0) > _GONE_LIMIT:
                return answer.status < 500
            head = await answer.content.read(_GONE_LIMIT + 1)
    except (aiohttp.ClientError, OSError) as error:
        _LOG.info(
            "a session keepalive was not answered",
            extra={"event": "sessions.keepalive_failed", "error_type": type(error).__name__},
        )
        return False
    with contextlib.suppress(ValueError):
        if json.loads(head) in _GONE:
            return None
    return True  # the runner's own 404
