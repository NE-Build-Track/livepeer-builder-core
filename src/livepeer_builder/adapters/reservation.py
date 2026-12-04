# Portions of this file are adapted from livepeer-python-gateway (src/livepeer_gateway/selection.py,
# ``reserve_session``, and src/livepeer_gateway/live_runner.py, ``stop_runner_session``, at 7dc2a07),
# https://github.com/livepeer/livepeer-python-gateway, under this license:
#
# MIT License
#
# Copyright (c) 2026 Livepeer Foundation
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
"""The engine's own reserve of a persistent runner (ISS-27, D70; ``protocols.ReservationTransport``).

The SDK's ``reserve_session`` runs its own discovery and pays inside its cursor, so it cannot keep D54,
D52 and D55, or D43. The engine reserves through its own paid call (``PaidRequest``): a ``POST`` to the
runner's reserve route (its discovery URL), paid as any job is, and answered with the session's
``session_id``, ``app_url`` and ``control_url``. The answer is read as the SDK reads it, and both
addresses must be on the runner's own origin or its orchestrator's, as a challenge's payment address must.
The payment loop the paid call starts keeps running for the reservation, and its result says how the
session ended: a renewal 404 is ``released``, any other 4xx but 408 and 429 ``funding_stopped`` (Q8).

The addresses never leave the engine (D9, P2): the reservation holds them, and a caller sees the engine's
proxy path only. ``stop`` ends the funding and posts to ``{control_url}/stop`` once, as the SDK's
``stop_runner_session`` does, without following a redirect. It never raises: a session the orchestrator
did not hear stop lapses when its credit runs out.
"""

import asyncio
import json
import logging
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from livepeer_builder.adapters.reply_body import ReplyBody, read_reply
from livepeer_builder.adapters.runner_address import as_built, origin, runner_address
from livepeer_builder.adapters.runner_call import PaidRequest, PaymentEvents, stop_funding, translated
from livepeer_builder.adapters.session_keepalive import KEEPALIVE_INTERVAL_S, keep_alive, keepalive_path
from livepeer_builder.contracts import CallTimings, Runner
from livepeer_builder.errors import RunnerCallError
from livepeer_builder.protocols import FundingEnd

_LOG = logging.getLogger(__name__)
RESERVE_LIMIT = 64 * 1024  # a reserve answer is three addresses; more is not one
STOP_TIMEOUT_S = 5.0  # the SDK's stop_runner_session default
_FIELDS = ("session_id", "app_url", "control_url")


class SdkReservation:
    """One paid reservation, held by the engine until it is stopped or the orchestrator releases it."""

    def __init__(
        self,
        session_id: str,
        app_url: str,
        control_url: str,
        events: PaymentEvents,
        funding: "asyncio.Task[Any] | None",
        keepalive: str | None = None,
    ) -> None:
        self.session_id = session_id
        self.keepalive = keepalive  # the keepalive path the runner declares, or None
        self.keepalive_interval_s = KEEPALIVE_INTERVAL_S
        self.app_url = app_url  # never on a record or in a log (P2)
        self.control_url = control_url  # to the SecretStore only, for a stop after a restart
        self.manifest_ids = events.ids
        self.payment_sent = events.signed
        self.timings: CallTimings = events.timer.timings
        self._funding = funding
        self._stopped = False
        self._stopping: asyncio.Future[None] | None = None

    async def ended(self) -> FundingEnd | None:
        """How the funding ended, once it has: ``released`` or ``funding_stopped``. ``None`` for a free
        runner, which is not funded, and for a reservation the engine stopped."""
        funding = self._funding
        if funding is None:
            return None
        await asyncio.wait([funding])  # a cancel of the caller stays the caller's; the funding runs on
        if funding.cancelled():
            return None  # the engine's own stop
        return "released" if funding.result() else "funding_stopped"

    async def kept_alive(self, path: str, in_flight: Callable[[], bool]) -> None:
        """Keep the session alive through its proxy with ``GET {app_url}{path}`` while ``in_flight()`` is
        false, and return once livepeer/node answers that it is gone (``adapters/session_keepalive.py``)."""
        await keep_alive(self.app_url, path, in_flight=in_flight, interval_s=self.keepalive_interval_s)

    async def stop(self) -> None:
        """End the funding, then tell the orchestrator, once. Best effort: errors are logged.

        Every caller awaits the one stop, whichever ending asked first, and a caller cancelled while it
        waits does not cancel it: while the session's credit covers the next interval the signer answers
        482 and the SDK's loop skips the cycle without asking the orchestrator, so it never stops by
        itself, and a stop cut short would leave it paying (ported from John's 893b235c)."""
        self._stopped = True
        if self._stopping is None:
            self._stopping = asyncio.ensure_future(self._stop())
        await asyncio.shield(self._stopping)

    async def _stop(self) -> None:
        await stop_funding(self._funding)
        await post_stop(self.control_url)


async def reserve(
    paid: PaidRequest, runner: Runner, events: PaymentEvents, timeout_s: float
) -> SdkReservation:
    """The paid reserve. A refusal is the paid call's own error (a 503 after signing fails over, D52). An
    answer without the three addresses, or with one on another origin, is a paid failure: what it
    reserved is stopped, when its stop address may be called."""
    keepalive = keepalive_path(runner.metadata)  # before the paid call: nothing after it may fail unstopped
    async with paid.client_session(aiohttp.ClientTimeout(total=timeout_s)) as session:
        with translated(events):
            response, funding = await paid.answer(session)
            try:
                body = await read_reply(response, RESERVE_LIMIT)
            except BaseException:
                await stop_funding(funding)
                raise
            finally:
                response.release()
    try:
        session_id, app_url, control_url = _reserved(body, runner)
    except _Unusable as unusable:
        await stop_funding(funding)
        if unusable.control_url:
            await post_stop(unusable.control_url)
        raise events.error("http", str(unusable), status_code=response.status) from None
    return SdkReservation(session_id, app_url, control_url, events, funding, keepalive)


class _Unusable(Exception):
    def __init__(self, message: str, control_url: str) -> None:
        super().__init__(message)
        self.control_url = control_url  # one the engine may call, to stop what it reserved, or ""


def _reserved(body: ReplyBody, runner: Runner) -> tuple[str, str, str]:
    """The three addresses, read as ``reserve_session`` reads them, each on an origin the engine calls."""
    if body.size_bytes is not None and body.size_bytes > RESERVE_LIMIT:  # read_reply kept none of it
        raise _Unusable(f"runner session response is larger than {RESERVE_LIMIT} bytes", "")
    try:
        data = json.loads(body.content) if body.content else None
    except (ValueError, RecursionError):
        data = None
    found = {name: _text(data.get(name)) if isinstance(data, dict) else "" for name in _FIELDS}
    allowed = {origin(runner.url), origin(runner.orchestrator_url) if runner.orchestrator_url else None}
    allowed.discard(None)
    control = found["control_url"] if origin(found["control_url"]) in allowed else ""
    for name in _FIELDS:
        if not found[name]:
            raise _Unusable(f"runner session response missing {name}", control)
    for name in ("app_url", "control_url"):
        if origin(found[name]) not in allowed:
            raise _Unusable(f"runner session response names {name} on another origin", control)
    return found["session_id"], found["app_url"], found["control_url"]


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def stop_address(control_url: str) -> str:
    """``{control_url}/stop`` as the SDK's ``_join_endpoint`` builds it: ``/stop`` ends the path, a query
    stays and a fragment goes. Built by ``runner_address`` (#113, C3), so it is sent as written, never
    decoded or resolved, and stays under the control URL's path; a ``RunnerCallError`` when it cannot."""
    parts = urlsplit(control_url)
    query = f"?{parts.query}" if parts.query else ""
    return runner_address(urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")), "/stop" + query)


async def post_stop(control_url: str) -> None:
    """``POST {control_url}/stop``, as ``stop_runner_session`` sends it: no body, no credential (the node
    checks none), no redirect followed. Logged, never raised."""
    try:
        url = as_built(stop_address(control_url))
        timeout = aiohttp.ClientTimeout(total=STOP_TIMEOUT_S)
        async with (
            aiohttp.ClientSession(timeout=timeout) as session,
            session.post(url, allow_redirects=False) as answer,
        ):
            if answer.status == 404:  # the orchestrator released it already: stopped all the same
                _LOG.info("a session was already released", extra={"event": "sessions.stop_released"})
            elif answer.status >= 300:
                _LOG.warning(
                    "a session stop was refused",
                    extra={"event": "sessions.stop_refused", "status": answer.status},
                )
    except (aiohttp.ClientError, OSError, RunnerCallError) as error:  # TimeoutError is an OSError
        _LOG.warning(
            "a session stop could not be sent",
            extra={"event": "sessions.stop_failed", "error_type": type(error).__name__},
        )
