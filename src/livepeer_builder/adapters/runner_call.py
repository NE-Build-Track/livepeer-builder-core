# Portions of this file are adapted from livepeer-python-gateway (src/livepeer_gateway/live_runner.py,
# ``call_runner``, at 2017a80), https://github.com/livepeer/livepeer-python-gateway, under this license:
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

"""The engine's paid runner call (D53).

Adapted from livepeer-python-gateway ``call_runner`` at ``2017a80`` (MIT; the notice above).
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

import aiohttp
from livepeer_gateway.errors import LivepeerGatewayError, LivepeerHTTPError, SignerRefreshRequired
from livepeer_gateway.remote_signer import (
    GetPaymentResponse,
    LivePaymentChallenge,
    SignerMaterial,
    get_signer_info,
)

from livepeer_builder.adapters.payment_events import PaymentEvents, translated
from livepeer_builder.adapters.reply_body import CHALLENGE_LIMIT, ReplyBody, answer_text, read_reply
from livepeer_builder.adapters.runner_address import as_built, origin
from livepeer_builder.adapters.runner_content_type import content_type_as_sent, headers_as_sent
from livepeer_builder.adapters.runner_price import max_price, no_ceiling, payment_type
from livepeer_builder.adapters.signer_failures import (
    classify,
    signer_message,
    unavailable_before_signing,
)
from livepeer_builder.adapters.signer_state import CountedPaymentSession, storable_id
from livepeer_builder.contracts import AttemptOutcome, CallTimings, NetworkRate, PaymentReport
from livepeer_builder.errors import RunnerCallError
from livepeer_builder.utils import BODY_LIMIT

_LOG = logging.getLogger(__name__)

PAYMENT_HEADER = "Livepeer-Payment"
SEGMENT_HEADER = "Livepeer-Segment"
PAYER_ADDRESS_HEADER = "Livepeer-Payer-Address"


class PaidRequest:
    def __init__(
        self,
        url: str,
        *,
        method: str,
        body: bytes,
        app: str,
        rate: NetworkRate | None,
        signer_url: str | None,
        signer_headers: dict[str, str] | None,
        retries: int,
        events: PaymentEvents,
        orchestrator_url: str | None = None,
        content_type: str = "application/json",
        headers: tuple[tuple[str, str], ...] = (),
        return_http_errors: bool = False,
    ) -> None:
        self.url = url
        # A challenge may only send renewals and refreshes to the runner's own host or its orchestrator's.
        origins = {origin(url), origin(orchestrator_url) if orchestrator_url else None} - {None}
        if origin(url) is None:  # unpaid, before any request
            raise RunnerCallError("http", f"invalid runner URL {url!r}", payment_sent=False)
        self._payment_origins = origins
        self._method = method.upper()
        self._body = body
        self._content_type = content_type
        self._headers = headers  # validated by the contract: no credentials, framing or Livepeer headers
        # Opt in (#55): every non-402 answer is the caller's, unchanged and undecoded.
        self._return_http_errors = return_http_errors
        self._app = app
        self._signer_url = signer_url
        self._signer_headers = signer_headers or {}
        self._retries = self._refreshes_left = max(0, retries)  # per call, each (#112, C1)
        self._events = events
        self._rate = rate
        self._payment_type = ""  # set by the first 402: a unit matters only when payment is asked for
        self._max_price = max_price(rate) if signer_url is not None else None
        self.identifying = False  # waiting on /sign-orchestrator-info: nothing signed, no runner asked
        self.connected = False  # a runner connection exists; a later deadline may follow a send

    async def respond(self, timeout_s: float, max_bytes: int | None = None) -> tuple[int, ReplyBody, str]:
        async with self.client_session(aiohttp.ClientTimeout(total=timeout_s)) as session:
            with translated(self._events):
                response, funding = await self.answer(session)
                try:
                    body = await read_reply(response, max_bytes)  # whole, or in pieces with a bound
                finally:
                    try:
                        await stop_funding(funding)
                    finally:
                        self._events.ended()
                    response.release()
        return response.status, body, content_type_as_sent(response.raw_headers)

    async def open(self, connect_timeout_s: float) -> "SdkRunnerStream":
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=connect_timeout_s, sock_read=None)
        session = self.client_session(timeout)
        try:
            with translated(self._events):
                response, funding = await self.answer(session)
        except BaseException:
            await session.close()
            raise
        return SdkRunnerStream(session, response, funding, self._events)

    def _note_connected(self, *_args: object, **_kwargs: object) -> asyncio.Future[None]:
        """Already-done future: awaiting it inside TCPConnector.connect does not yield."""
        self.connected = True
        done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        done.set_result(None)
        return done

    def client_session(self, timeout: aiohttp.ClientTimeout) -> aiohttp.ClientSession:
        trace = aiohttp.TraceConfig()
        trace.on_connection_create_end.append(self._note_connected)
        trace.on_connection_reuseconn.append(self._note_connected)
        session = aiohttp.ClientSession(
            timeout=timeout, auto_decompress=not self._return_http_errors, trace_configs=[trace]
        )
        # aiohttp sends an idempotent request again when a reused connection drops; a paid request
        # carries a payment, so it goes out once (tests/unit/test_native_runner_call.py).
        session._retry_connection = False
        return session

    async def answer(
        self, session: aiohttp.ClientSession
    ) -> tuple[aiohttp.ClientResponse, asyncio.Task[Any] | None]:
        try:
            return await self._answered(session)
        except BaseException:  # a cancel too. Whatever funding there was has been stopped
            self._events.ended()
            raise
        finally:
            self._events.timer.log(self._events.ids, self._events.signed)

    async def _answered(
        self, session: aiohttp.ClientSession
    ) -> tuple[aiohttp.ClientResponse, asyncio.Task[Any] | None]:
        headers = {"Accept": "*/*", "Content-Type": self._content_type, "User-Agent": "livepeer-builder"}
        if self._return_http_errors:
            headers["Accept-Encoding"] = "identity"
        # The caller's replace a default of the same name (aiohttp merges names case-insensitively, the
        # last one winning); the payment headers below are never the caller's (contracts/http.py).
        headers.update(self._headers)
        if self._signer_url is not None:
            material = await self._signer_identity(self._signer_url)
            headers[PAYER_ADDRESS_HEADER] = str(material.address)
        challenge: LivePaymentChallenge | None = None
        while len(self._events.manifest_ids) <= self._retries:  # signatures, not passes (#112, C1)
            sent = dict(headers)
            payment: CountedPaymentSession | None = None
            if challenge is not None and self._signer_url is not None:
                payment = self._payment_session(challenge)
                try:
                    signed = await self._sign(payment)
                except SignerRefreshRequired as error:
                    _LOG.info(
                        "payment challenge needs refresh",
                        extra={
                            "event": "runner.signer_refresh",
                            "error_type": type(error).__name__,
                            "manifest_id": payment.manifest_id,
                            "paid": self._events.signed,
                        },
                    )
                    if not self._refreshes_left:  # unsigned requests: the first, then one per refresh
                        raise
                    challenge, self._refreshes_left = None, self._refreshes_left - 1  # expired params
                    continue
                sent[PAYMENT_HEADER] = signed.payment
                sent[SEGMENT_HEADER] = signed.seg_creds or ""
            funding = start_funding(payment) if self._payment_type == "live" else None
            started = self._events.timer.start()
            try:
                # As built, never re-normalized (#113, C3). A redirect would replay the payment headers.
                response = await session.request(
                    self._method, as_built(self.url), data=self._body, headers=sent, allow_redirects=False
                )
            except BaseException:
                # No answer came, and the wait still counts: without a payment it waited for the challenge.
                unpaid = payment is None and self._signer_url is not None
                self._events.timer.spent("challenge" if unpaid else "response", started)
                await stop_funding(funding)
                raise
            self._events.timer.spent("challenge" if response.status == 402 else "response", started)
            if response.status < 300 or (self._return_http_errors and response.status != 402):
                return response, funding
            await stop_funding(funding)
            text, whole = await answer_text(response)
            if response.status != 402:
                kind: AttemptOutcome = "refused" if response.status == 503 else "http"
                message = f"HTTP {response.status} from {self.url}"
                raise self._events.error(
                    kind, message, status_code=response.status, body=text[:BODY_LIMIT] or None
                )
            if self._signer_url is None:
                raise self._events.error(
                    "http", f"{self.url} asks for payment; the call is unpaid", status_code=402
                )
            if self._rate is not None:  # with none, there is no ceiling either: refused just below
                self._payment_type = self._payable_type(self._rate)
            if self._max_price is None:  # the signer checks no ceiling without one: never sign uncapped
                raise self._events.error(
                    "payment_refused",
                    f"{self.url} asks for payment but advertised {no_ceiling(self._rate)}",
                    status_code=402,
                )
            challenge = self._challenge(text, whole)
        raise self._events.error("http", f"{self.url} kept asking for payment", status_code=402)

    async def _signer_identity(self, signer_url: str) -> SignerMaterial:
        """Before any runner is asked to work. Nothing is signed here, and every runner shares the signer,
        so a signer that cannot answer fails the job ``payment`` / ``signer_unavailable`` (D58)."""
        self.identifying = True  # left set if the stream's deadline cancels the call (adapters/sdk.py)
        try:
            material = await get_signer_info(signer_url, frozenset(self._signer_headers.items()))
        except LivepeerGatewayError as error:
            self._log_signer_error(None, error)
            if not unavailable_before_signing(error):
                kind, message, status, reason = classify(error, unknown=False)
                # A 200 that is no identity (not JSON, not an object) is the signer's: no runner was asked,
                # so it is not a runner's ``http``, and the reference may run again (D57)
                kind = "payment" if kind == "http" else kind
                raise self._events.error(kind, message, status_code=status, reason=reason) from error
            status = error.status_code if isinstance(error, LivepeerHTTPError) else None
            message = signer_message(error, "signer_unavailable", unknown=False)
            raise self._events.error(
                "payment", message, status_code=status, reason="signer_unavailable"
            ) from error
        self.identifying = False
        return material

    def _payable_type(self, rate: NetworkRate) -> str:
        """The payment type for this rate's unit; a unit the engine does not pay is refused, unsigned."""
        try:
            return payment_type(rate)
        except RunnerCallError as error:
            raise self._events.error(
                error.kind, f"{self.url} asks for payment: {error}", status_code=402
            ) from None

    async def _sign(self, session: CountedPaymentSession) -> GetPaymentResponse:
        """``manifest_id`` is known before ``get_payment`` returns."""
        manifest_id = session.manifest_id
        try:
            await self._events.remember(session)
        except Exception as error:  # fail closed: nothing is signed without the intent on record (D54)
            raise self._events.error("payment", f"could not record payment intent: {error}") from error
        try:
            signed = await self._signer_answer(session)
        except SignerRefreshRequired as error:
            await self._events.note_failure(error)
            raise
        except Exception as error:
            self._log_signer_error(manifest_id, error)  # before the write: a cancel there skips the rest
            await self._events.note_failure(error)
            raise
        except BaseException as error:  # cancelled while signing: the signer may have charged
            self._events.unknown = True
            self._log_signer_error(manifest_id, error)
            raise
        await self._events.confirmed()
        return signed

    async def _signer_answer(self, session: CountedPaymentSession) -> GetPaymentResponse:
        started = self._events.timer.start()
        try:
            return await session.get_payment()
        finally:  # the signer's answer alone: the store writes that follow a refusal are not signing
            self._events.timer.spent("signing", started)

    def _log_signer_error(self, manifest_id: str | None, error: BaseException) -> None:
        """``detail`` is the SDK's text: the signer URL and its own words, for the operator only (D58).
        ``manifest_id`` is None at ``/sign-orchestrator-info``, before any challenge."""
        _LOG.warning(
            "signer error",
            extra={
                "event": "runner.signer_error",
                "error_type": type(error).__name__,
                "manifest_id": manifest_id,
                "paid": self._events.signed,
                "detail": str(error)[:BODY_LIMIT],
            },
        )

    def _payment_session(self, challenge: LivePaymentChallenge) -> CountedPaymentSession:
        return CountedPaymentSession(
            self._signer_url,
            signer_headers=self._signer_headers,
            type=self._payment_type,
            challenge=challenge,
            app=self._app,
            max_price=self._max_price,
        )

    def _challenge(self, body: str, whole: bool = True) -> LivePaymentChallenge:
        if not whole:  # only its start was read: it is not parsed, and nothing is signed
            message = f"payment challenge from {self.url} is over {CHALLENGE_LIMIT} bytes"
            raise self._events.error("http", message, status_code=402)
        with contextlib.suppress(json.JSONDecodeError, RecursionError):  # nested past what the decoder reads
            data = json.loads(body)
            if isinstance(data, dict):
                fields = {key: data.get(key) for key in ("payment_params", "manifest_id", "payment_url")}
                valid = all(isinstance(value, str) and value for value in fields.values())
                if valid and origin(str(fields["payment_url"])) in self._payment_origins:
                    self._refuse_unstorable(str(fields["manifest_id"]))
                    return LivePaymentChallenge(**fields)
        # Malformed, or payment_url names another host: nothing is signed.
        raise self._events.error("http", f"invalid payment challenge from {self.url}", status_code=402)

    def _refuse_unstorable(self, manifest_id: str) -> None:
        """The manifest is stored before the signer is asked (D54), so one the store cannot keep is refused
        here, unsigned (#114, C13): the orchestrator chose it, and another orchestrator may do the work."""
        if not storable_id(manifest_id):
            message = f"{self.url} sent a payment challenge whose manifest id the engine cannot record"
            raise self._events.error("payment_refused", message, status_code=402)


class SdkRunnerStream:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        response: aiohttp.ClientResponse,
        funding: asyncio.Task[Any] | None,
        events: PaymentEvents,
    ) -> None:
        self._session = session
        self._response = response
        self._funding = funding
        self._events = events
        self._released = False

    @property
    def status_code(self) -> int:
        return self._response.status

    @property
    def content_type(self) -> str:
        return content_type_as_sent(self._response.raw_headers)

    @property
    def headers(self) -> tuple[tuple[str, str], ...]:
        """Every response header pair, repeated names included, as the runner sent them."""
        return headers_as_sent(self._response.raw_headers)

    @property
    def payments(self) -> tuple[PaymentReport, ...]:
        return self._events.payments

    @property
    def payment_sent(self) -> bool:
        return self._events.signed

    @property
    def timings(self) -> CallTimings:
        return self._events.timer.timings

    @property
    def released(self) -> bool:
        """The payment loop ended on its own with ``True``: a renewal answered 404 (T17). It is kept after
        ``aclose``: a 404 that lands while the engine stops the loop is still the release."""
        return self._released or _returned_true(self._funding)

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[bytes]:
        with translated(self._events, prefix="stream failed: "):
            async for chunk in self._response.content.iter_any():  # b"" ends the stream
                yield chunk

    async def aclose(self) -> None:
        try:
            await stop_funding(self._funding)
        finally:
            self._released = self.released  # a cancel of a loop that had returned keeps its result
            self._funding = None
            self._events.ended()
            self._response.close()
            await self._session.close()


def _returned_true(task: asyncio.Task[Any] | None) -> bool:
    if task is None or not task.done() or task.cancelled() or task.exception() is not None:
        return False
    return task.result() is True


def start_funding(payment: CountedPaymentSession | None) -> asyncio.Task[Any] | None:
    return None if payment is None else asyncio.create_task(payment.run_payments())


async def stop_funding(task: asyncio.Task[Any] | None) -> None:
    """The funding's own cancellation is absorbed. A cancel of the caller still propagates."""
    if task is None:
        return
    task.cancel()
    await asyncio.wait([task])
    if not task.cancelled():
        task.exception()  # retrieved, so asyncio does not warn about it
