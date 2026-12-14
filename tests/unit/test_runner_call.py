"""D53: the engine's own paid runner call, run against a loopback runner and signer.

The SDK's signer client is real; only the network is local. Each test reads ``net.log`` to check the
order the parties saw: the intent before the signer, the evidence before the paid request.
"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from decimal import Decimal

import livepeer_gateway.remote_signer as remote_signer
import pytest

from livepeer_builder.adapters.payment_events import PaymentEvents
from livepeer_builder.adapters.runner_call import PaidRequest, stop_funding
from livepeer_builder.adapters.runner_price import max_price, payment_type
from livepeer_builder.adapters.sdk import SdkRunnerTransport
from livepeer_builder.contracts import JobRequest, NetworkRate, PriceInfo, Runner
from livepeer_builder.errors import RunnerCallError
from tests.unit.livepeer_net import Net, Reply, start

APP = "example/echo"
# JSON nested past the depth the decoder reads (about 10,000); 40 KB, under CHALLENGE_LIMIT
NESTED = b"[" * 20_000 + b"]" * 20_000


@pytest.fixture
async def net() -> AsyncIterator[Net]:
    async for value in start():
        yield value


class Recorder:
    """The engine's recorder: ``remember`` before ``get_payment``, ``__call__`` once it returns."""

    def __init__(self, net: Net) -> None:
        self.net = net

    async def remember(self, manifest_id: str) -> None:
        self.net.log.append(f"intent {manifest_id}")

    async def __call__(self, manifest_id: str) -> None:
        self.net.log.append(f"stored {manifest_id}")


async def call(
    net: Net, request: JobRequest | None = None, *, credential: str | None = "lpg_k", **kw: object
):  # type: ignore[no-untyped-def]
    recorder = Recorder(net)
    transport = SdkRunnerTransport(net.url)
    return await transport.call(
        kw.pop("runner", net.runner()),  # type: ignore[arg-type]
        request or JobRequest(app=APP, path="/run"),
        credential,
        on_signed=recorder,
    )


def states(net: Net) -> list[str]:
    return [entry for entry in net.log if entry.startswith("intent")]


async def test_a_paid_call_records_the_intent_signs_then_sends(net: Net) -> None:
    reply = await call(net, JobRequest(app=APP, path="/run", payload={"x": 1}))
    assert net.log == [
        "signer info",
        "challenge m-1",
        "intent m-1",  # LivePaymentSession.manifest_id, before get_payment
        "sign m-1",
        "stored m-1",  # the evidence before the paid request (D42)
        "request pay-m-1",
    ]
    assert (reply.status_code, reply.content, reply.data) == (200, b'{"ok": true}', {"ok": True})
    assert (reply.manifest_ids, reply.payment_sent) == (("m-1",), True)
    assert net.bodies == [{"x": 1}, {"x": 1}]
    sent = net.signer_requests[0]
    assert (sent["type"], sent["app"], sent["ManifestID"]) == ("fixed", APP, "m-1")
    assert sent["maxPrice"] == {"price": pytest.approx(0.1012), "currency": "wei", "unit": "fixed"}


async def test_a_missing_payload_is_sent_as_an_empty_json_object(net: Net) -> None:
    await call(net, JobRequest(app=APP))
    assert net.bodies == [{}, {}]


async def test_an_unpaid_call_never_reaches_the_signer(net: Net) -> None:
    net.paid = False
    reply = await call(net, credential=None)
    assert net.log == ["request free"] and not reply.payment_sent and reply.manifest_ids == ()

    net.paid = True  # the runner wants payment, and the call has no credential
    with pytest.raises(RunnerCallError) as unpaid:
        await call(net, credential=None)
    assert (unpaid.value.kind, unpaid.value.status_code, unpaid.value.payment_sent) == ("http", 402, False)
    assert not any(entry.startswith("sign") for entry in net.log)


def _rate(amount: str, currency: str = "wei", unit: str = "fixed") -> NetworkRate:
    return NetworkRate(amount=Decimal(amount), currency=currency, unit=unit)


def _advertised(rate: NetworkRate | None) -> PriceInfo | None:
    if rate is None:
        return None
    return PriceInfo(price=rate.amount, currency=rate.currency, unit=rate.unit, price_usd=rate.price_usd)


@pytest.mark.parametrize(
    ("rate", "reason"),
    [
        # no rate means no maxPrice, and the signer then checks no ceiling at all (ISS-10)
        (None, "advertised no usable price"),
        # a price of 0 needs no ceiling, and a 0.0 ceiling is a signer 400 after the intent (#77 review)
        (_rate("0"), "advertised a price of 0"),
        # livepeer/node's signer takes only a wei ceiling (checkMaxPrice) ...
        (_rate("0.10", "usd", "seconds"), "which the signer takes no ceiling in"),
        # ... per second for a live payment, per request for a fixed one
        (_rate("0.10", unit="hour"), "unsupported runner price unit 'hour'"),
    ],
)
async def test_a_runner_the_signer_cannot_cap_is_never_signed_for(
    net: Net, rate: NetworkRate | None, reason: str
) -> None:
    """Its 402 is refused before the signer is asked, so the job fails over unpaid."""
    with pytest.raises(RunnerCallError) as refused:
        await call(net, runner=net.runner().model_copy(update={"price_info": _advertised(rate)}))
    assert (refused.value.kind, refused.value.payment_sent) == ("payment_refused", False)  # the next runner
    assert reason in str(refused.value)
    assert not any(
        entry.startswith(("intent ", "sign ")) for entry in net.log
    )  # "signer info" is not signing
    assert net.signer_requests == []


@pytest.mark.parametrize("rate", [_rate("0"), _rate("0.10", unit="hour")])
async def test_a_runner_the_signer_cannot_cap_still_serves_a_call_it_does_not_charge(
    net: Net, rate: NetworkRate
) -> None:
    """The price is checked only when the runner asks for payment (#77 review)."""
    net.paid = False
    reply = await call(net, runner=net.runner().model_copy(update={"price_info": _advertised(rate)}))
    assert (reply.status_code, reply.payment_sent) == (200, False)


@pytest.mark.parametrize(
    ("status", "kind", "unknown"),
    [
        (402, "payment", False),  # allowance: the caller's refusal
        (403, "payment", False),
        (400, "payment_refused", False),  # this orchestrator's params (D26)
        (481, "payment_refused", False),  # price above the ceiling
        (503, "payment", True),  # the outbox: the signer may have charged
    ],
)
async def test_a_signer_refusal_is_unpaid_only_when_the_signer_says_so(
    net: Net, status: int, kind: str, unknown: bool
) -> None:
    net.sign = [status]
    with pytest.raises(RunnerCallError) as refused:
        await call(net)
    error = refused.value
    assert (error.kind, error.status_code, error.payment_sent, error.manifest_ids) == (
        kind,
        status,
        False,
        (),
    )
    assert error.payment_unknown is unknown  # a refusal did not validate; a 503 may have charged
    assert states(net) == ["intent m-1"]
    assert not any(entry.startswith("request") for entry in net.log)  # the runner never got paid work


async def test_a_signer_error_logs_its_type_and_whether_the_attempt_was_paid(
    net: Net, caplog: pytest.LogCaptureFixture
) -> None:
    net.sign = [481]
    with (
        caplog.at_level(logging.WARNING, logger="livepeer_builder.adapters.runner_call"),
        pytest.raises(RunnerCallError),
    ):
        await call(net)
    [record] = [item for item in caplog.records if item.message == "signer error"]
    assert (record.error_type, record.paid, record.manifest_id) == ("LivepeerHTTPError", False, "m-1")


@pytest.mark.parametrize(("step", "kind"), [("malformed", "payment"), ("drop", "unreachable")])
async def test_a_lost_or_malformed_signer_reply_leaves_the_manifest_unknown(
    net: Net, step: str, kind: str
) -> None:
    net.sign = [step]
    with pytest.raises(RunnerCallError) as failed:
        await call(net)
    assert (failed.value.kind, failed.value.payment_sent, failed.value.manifest_ids) == (kind, False, ())
    assert failed.value.payment_unknown  # it may have charged, so the job pays nobody else
    assert states(net) == ["intent m-1"]  # asked, not validated: cost sync has no session to match


async def test_a_refresh_is_unpaid_and_asks_for_a_fresh_challenge(net: Net) -> None:
    net.sign = [480]
    reply = await call(net)
    assert reply.manifest_ids == ("m-2",) and reply.payment_sent
    assert net.log[1:] == [
        "challenge m-1",
        "intent m-1",
        "sign m-1",
        "challenge m-2",
        "intent m-2",
        "sign m-2",
        "stored m-2",
        "request pay-m-2",
    ]


@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        (503, b"no capacity available for runner", "refused"),
        (404, b"runner session not found", "http"),  # the runner stopped the session (gateway #83)
        (409, b"session already exists", "http"),
        (500, b"trace", "http"),
    ],
)
async def test_a_runner_refusal_after_signing_keeps_the_payment(
    net: Net, status: int, body: bytes, kind: str
) -> None:
    net.replies = [Reply(status=status, body=body, content_type="text/plain")]
    with pytest.raises(RunnerCallError) as refused:
        await call(net)
    error = refused.value
    assert (error.kind, error.status_code, error.body) == (kind, status, body.decode())
    assert (error.payment_sent, error.manifest_ids) == (True, ("m-1",))


@pytest.mark.parametrize(
    ("body", "content_type", "data"),
    [
        (b"\x89PNG", "image/png", None),
        (b'{"ok": 1}', "application/json; charset=utf-8", {"ok": 1}),
        (b'{"ok": 1}', "application/vnd.api+json", {"ok": 1}),
        (b"[1, 2]", "application/json", None),  # valid JSON, not an object: still the result
        (b"not json", "application/json", None),
        (NESTED, "application/json", None),  # past the decoder's depth: the paid result is still kept
    ],
)
async def test_a_delivered_reply_keeps_its_bytes_whatever_its_shape(
    net: Net, body: bytes, content_type: str, data: object
) -> None:
    net.replies = [Reply(body=body, content_type=content_type)]
    reply = await call(net)
    assert (reply.content, reply.data, reply.payment_sent) == (body, data, True)


async def test_unreachable_runner_or_signer_is_unpaid() -> None:
    closed = "http://127.0.0.1:9"
    transport = SdkRunnerTransport(None)
    target = Runner(
        url=closed, app=APP, mode="single-shot", orchestrator_url=closed,
        capacity=1, capacity_available=1,
    )  # fmt: skip
    with pytest.raises(RunnerCallError) as runner_down:
        await transport.call(target, JobRequest(app=APP), None)
    # a refused connection: nothing was written, so it is not_connected (D71 Q2), and a repeat may dispatch
    assert (runner_down.value.kind, runner_down.value.payment_sent) == ("not_connected", False)
    with pytest.raises(RunnerCallError) as signer_down:
        await SdkRunnerTransport(closed).call(target, JobRequest(app=APP), "lpg_k")
    # D58: the signer is not a runner; every runner shares it, so this is not a reason to fail over
    down = signer_down.value
    assert (down.kind, down.reason, down.payment_sent) == ("payment", "signer_unavailable", False)


async def test_payment_retries_are_bounded(net: Net) -> None:
    transport = SdkRunnerTransport(net.url, max_payment_challenge_retries=0)  # two requests at most
    net.sign = [480]
    with pytest.raises(RunnerCallError) as refreshing:
        await transport.call(net.runner(), JobRequest(app=APP), "lpg_k")
    assert (refreshing.value.kind, refreshing.value.payment_sent, refreshing.value.payment_unknown) == (
        "payment_refused",
        False,
        False,
    )

    net.challenge_paid = True  # the runner takes the payment and asks again
    with pytest.raises(RunnerCallError) as asking:
        await transport.call(net.runner(), JobRequest(app=APP), "lpg_k")
    error = asking.value
    assert (error.kind, error.status_code, error.payment_sent, error.manifest_ids) == (
        "http",
        402,
        True,
        ("m-2",),
    )


@pytest.mark.parametrize(("retries", "signatures"), [(0, 1), (1, 2), (3, 4)])
async def test_one_call_signs_one_payment_plus_the_retries(net: Net, retries: int, signatures: int) -> None:
    """#112 C1: a runner that answers 402 to every paid request is signed once plus
    ``max_payment_challenge_retries`` times (4 at the default of 3), and the last challenge is not."""
    net.challenge_paid = True
    transport = SdkRunnerTransport(net.url, max_payment_challenge_retries=retries)
    with pytest.raises(RunnerCallError) as asking:
        await transport.call(net.runner(), JobRequest(app=APP), "lpg_k")
    signed = [f"m-{n}" for n in range(1, signatures + 1)]
    assert [entry for entry in net.log if entry.startswith("sign ")] == [f"sign {m}" for m in signed]
    assert net.log[-1] == f"challenge m-{signatures + 1}"  # asked again, and not signed
    error = asking.value
    assert (error.kind, error.status_code, error.payment_sent, error.manifest_ids) == (
        "http",
        402,
        True,
        tuple(signed),
    )


@pytest.mark.parametrize(("retries", "unsigned"), [(0, 1), (3, 4)])
async def test_unsigned_refresh_passes_have_their_own_bound(net: Net, retries: int, unsigned: int) -> None:
    """#112 C1: a signer that answers 480 to every request sends the runner at most ``retries + 1``
    unsigned requests (the first included), and the call is refused unpaid."""
    net.sign = [480] * 10
    transport = SdkRunnerTransport(net.url, max_payment_challenge_retries=retries)
    with pytest.raises(RunnerCallError) as refreshing:
        await transport.call(net.runner(), JobRequest(app=APP), "lpg_k")
    assert [entry for entry in net.log if entry.startswith("challenge ")] == [
        f"challenge m-{n}" for n in range(1, unsigned + 1)
    ]
    assert len(net.bodies) == unsigned  # every runner request was unsigned
    error = refreshing.value
    assert (error.kind, error.payment_sent, error.payment_unknown) == ("payment_refused", False, False)


async def test_refreshes_do_not_use_up_the_signatures(net: Net) -> None:
    """#112 C1: the two bounds are separate. Three refreshes, then a runner that asks again after every
    payment: still four signatures at the default."""
    net.sign = [480, 480, 480]
    net.challenge_paid = True
    with pytest.raises(RunnerCallError) as asking:
        await call(net)
    assert [entry for entry in net.log if entry.startswith("sign ")] == [
        f"sign m-{n}" for n in range(1, 8)
    ]  # m-1..m-3 refused (480), then m-4..m-7 signed; m-8 is the challenge left unsigned
    assert asking.value.manifest_ids == ("m-4", "m-5", "m-6", "m-7")
    assert net.log[-1] == "challenge m-8"


OTHER_HOST = b'{"payment_params": "p", "manifest_id": "m-1", "payment_url": "https://elsewhere.example/pay"}'


@pytest.mark.parametrize(
    "body", [b"not json", b"[]", b'{"manifest_id": "m-1"}', b'{"payment_params": ""}', OTHER_HOST, NESTED]
)
async def test_an_invalid_payment_challenge_is_refused_before_signing(net: Net, body: bytes) -> None:
    net.challenge_body = body
    with pytest.raises(RunnerCallError) as invalid:
        await call(net)
    assert (invalid.value.kind, invalid.value.status_code, invalid.value.payment_sent) == ("http", 402, False)
    assert not any(entry.startswith("sign m") for entry in net.log)


async def test_a_redirect_is_a_runner_error_and_is_never_followed(net: Net) -> None:
    """Following it would replay the payment headers to another host and take its answer as the runner's."""
    net.replies = [Reply(status=302, body=b"", headers={"Location": f"{net.url}/app/elsewhere"})]
    with pytest.raises(RunnerCallError) as redirected:
        await call(net)
    assert (redirected.value.kind, redirected.value.status_code, redirected.value.payment_sent) == (
        "http",
        302,
        True,
    )
    assert net.log.count("request pay-m-1") == 1 and len(net.bodies) == 2  # nothing went to /elsewhere


# -- streams -----------------------------------------------------------------------------------------


async def test_a_stream_delivers_the_runner_s_bytes_and_closes(net: Net) -> None:
    net.replies = [Reply(content_type="text/event-stream", chunks=(b"data: a\n\n", b"", b"data: b\n\n"))]
    recorder = Recorder(net)
    stream = await SdkRunnerTransport(net.url).open(
        net.runner(), JobRequest(app=APP, path="/v1/chat"), "lpg_k", on_signed=recorder
    )
    assert (stream.status_code, stream.content_type) == (200, "text/event-stream")
    assert (stream.manifest_ids, stream.payment_sent) == (("m-1",), True)
    assert b"".join([chunk async for chunk in stream]) == b"data: a\n\ndata: b\n\n"
    await stream.aclose()


async def test_a_stream_cut_mid_way_is_a_runner_error_that_keeps_the_payment(net: Net) -> None:
    net.replies = [Reply(content_type="text/event-stream", chunks=(b"x",), drop_after_chunks=True)]
    stream = await SdkRunnerTransport(net.url).open(net.runner(), JobRequest(app=APP), "lpg_k")
    received: list[bytes] = []

    async def drain() -> None:
        async for chunk in stream:
            received.append(chunk)

    with pytest.raises(RunnerCallError) as cut:
        await drain()
    await stream.aclose()
    assert received == [b"x"] and "stream failed" in str(cut.value)
    assert (cut.value.payment_sent, cut.value.manifest_ids) == (True, ("m-1",))


async def test_noting_a_connection_returns_without_yielding() -> None:
    """The trace callback runs inside ``TCPConnector.connect``. Awaiting a finished future does not yield."""
    holder = PaidRequest.__new__(PaidRequest)
    holder.connected = False
    done = holder._note_connected()
    assert done.done()  # already finished: awaiting it does not give the loop a turn
    await done
    assert holder.connected is True


async def test_a_stream_whose_connect_never_finishes_is_not_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first-byte deadline cancels a connect that is still hanging, as a plain ``TimeoutError``.
    No connection exists, so the attempt is ``not_connected``: nothing was sent (D71 Q2). A connect
    that finished and then sent no headers stays ``timeout``."""
    transport = SdkRunnerTransport(None)
    target = Runner(
        url="http://192.0.2.1:9", app=APP, mode="single-shot", orchestrator_url="http://192.0.2.1:9",
        capacity=1, capacity_available=1,
    )  # fmt: skip

    async def hangs(self: PaidRequest, connect_timeout_s: float) -> object:
        await asyncio.sleep(5)
        raise AssertionError(connect_timeout_s)

    monkeypatch.setattr(PaidRequest, "open", hangs)
    with pytest.raises(RunnerCallError) as hanging:
        await transport.open(target, JobRequest(app=APP, first_byte_timeout_s=0.1), None)
    assert hanging.value.kind == "not_connected"
    assert "0.1s" in str(hanging.value)

    async def hangs_once_connected(self: PaidRequest, connect_timeout_s: float) -> object:
        self.connected = True
        await asyncio.sleep(5)
        raise AssertionError(connect_timeout_s)

    monkeypatch.setattr(PaidRequest, "open", hangs_once_connected)
    with pytest.raises(RunnerCallError) as answered:
        await transport.open(target, JobRequest(app=APP, first_byte_timeout_s=0.1), None)
    assert answered.value.kind == "timeout"


async def test_opening_is_bounded_by_first_byte_timeout_whether_or_not_it_paid(net: Net) -> None:
    net.replies = [Reply(hang_s=5)]  # the runner took the payment and never sent its headers
    transport = SdkRunnerTransport(net.url)
    with pytest.raises(RunnerCallError) as after:
        await transport.open(net.runner(), JobRequest(app=APP, first_byte_timeout_s=0.1), "lpg_k")
    assert (after.value.kind, after.value.payment_sent, after.value.manifest_ids) == (
        "timeout",
        True,
        ("m-1",),
    )
    assert "0.1s" in str(after.value)

    net.sign = [5.0]  # the signer never answers
    recorder = Recorder(net)
    with pytest.raises(RunnerCallError) as during:
        await transport.open(
            net.runner(),
            JobRequest(app=APP, first_byte_timeout_s=0.1),
            "lpg_k",
            on_signed=recorder,
        )
    assert (during.value.kind, during.value.payment_sent, during.value.payment_unknown) == (
        "timeout",
        False,
        True,
    )
    assert states(net) == ["intent m-2"]  # remembered before get_payment, then the deadline fired


async def test_metered_funding_runs_while_the_work_runs_and_is_not_a_new_session(
    net: Net, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(remote_signer, "PAYMENT_INTERVAL_S", 0.02)
    net.replies = [Reply(hang_s=0.15)]  # a buffered call: funding covers the wait for the reply
    reply = await call(net, runner=net.runner(unit="seconds"))
    await asyncio.sleep(0.05)  # a renewal already on the wire when funding stopped still lands
    renewals = net.log.count("renewal m-1")
    assert renewals >= 2 and reply.manifest_ids == ("m-1",)
    assert net.log.count("stored m-1") == 1 and net.log.count("intent m-1") == 1  # renewals are quiet
    await asyncio.sleep(0.1)
    assert net.log.count("renewal m-1") == renewals  # the funding stopped with the call

    net.replies = [Reply(content_type="text/event-stream", chunks=(b"a",))]
    stream = await SdkRunnerTransport(net.url).open(net.runner(unit="seconds"), JobRequest(app=APP), "lpg_k")
    await asyncio.sleep(0.1)
    assert net.log.count("renewal m-2") >= 2  # the open stream owns its funding
    await stream.aclose()
    await asyncio.sleep(0.05)
    stopped = net.log.count("renewal m-2")
    await asyncio.sleep(0.1)
    assert net.log.count("renewal m-2") == stopped

    net.renewal_status = 404  # the orchestrator released the session: funding stops on its own
    net.replies = [Reply(content_type="text/event-stream", chunks=(b"a",))]
    stream = await SdkRunnerTransport(net.url).open(net.runner(unit="seconds"), JobRequest(app=APP), "lpg_k")
    await asyncio.sleep(0.1)
    assert net.log.count("renewal m-3") == 1
    await stream.aclose()


# -- pure pieces -------------------------------------------------------------------------------------


def test_a_challenge_may_send_payments_to_the_runner_or_its_orchestrator_only() -> None:
    def challenge(payment_url: str) -> str:
        return json.dumps({"payment_params": "p", "manifest_id": "m-1", "payment_url": payment_url})

    paid = PaidRequest(
        "https://runner.example/apps/r1/run", method="POST", body=b"{}", app=APP, rate=None,
        signer_url=None, signer_headers=None, retries=0, events=PaymentEvents(),
        orchestrator_url="https://orch.example:8935",
    )  # fmt: skip
    assert (
        paid._challenge(challenge("https://orch.example:8935/apps/r1/session/m-1/payment")).manifest_id
        == "m-1"
    )
    assert paid._challenge(challenge("https://RUNNER.example:443/pay")).manifest_id == "m-1"
    assert paid._challenge(challenge("https://runner.example:/pay")).manifest_id == "m-1"
    for payment_url in (
        "https://runner.example:0/pay",
        "https://runner.example:00/pay",
        "https://runner.example:nope/pay",
    ):
        with pytest.raises(RunnerCallError, match="invalid payment challenge") as refused:
            paid._challenge(challenge(payment_url))
        assert (refused.value.kind, refused.value.status_code, refused.value.payment_sent) == (
            "http",
            402,
            False,
        )
    with pytest.raises(RunnerCallError, match="invalid payment challenge"):
        paid._challenge(challenge("https://10.0.0.5/pay"))


def test_price_unit_and_ceiling() -> None:
    rate = NetworkRate(amount=Decimal("2"), currency="WEI", unit="Seconds")
    assert payment_type(rate) == "live"
    assert max_price(rate) == {"price": pytest.approx(2.024), "currency": "wei", "unit": "seconds"}
    assert max_price(None) is None
    # The signer takes neither: an hour ceiling and a usd ceiling are each a 400 (checkMaxPrice).
    assert max_price(NetworkRate(amount=Decimal("2"), currency="wei", unit="hour")) is None
    assert max_price(NetworkRate(amount=Decimal("2"), currency="usd", unit="seconds")) is None
    with pytest.raises(RunnerCallError, match="unsupported runner price unit") as unsupported:
        payment_type(NetworkRate(amount=Decimal("1"), currency="usd", unit="request"))
    assert (unsupported.value.kind, unsupported.value.payment_sent) == (
        "payment_refused",
        False,
    )  # next runner


async def test_stopping_the_funding_never_swallows_the_caller_s_own_cancel() -> None:
    release = asyncio.Event()

    async def slow_to_stop() -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await release.wait()  # winds down slowly

    funding = asyncio.create_task(slow_to_stop())
    await asyncio.sleep(0)
    caller = asyncio.create_task(stop_funding(funding))
    await asyncio.sleep(0.01)
    caller.cancel()  # a disconnect or a deadline while the caller waits for the funding to stop
    with pytest.raises(asyncio.CancelledError):
        await caller
    release.set()
    await asyncio.wait([funding])


def test_the_live_runner_transport_pays_only_with_a_signer() -> None:
    """With no LPB_SIGNER_URL a credential is never used to pay, so paid jobs are not re-ordered (#77 review)."""
    assert SdkRunnerTransport("https://signer.example").pays
    assert not SdkRunnerTransport(None).pays
