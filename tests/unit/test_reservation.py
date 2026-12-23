"""ISS-27, slice 2: the engine reserves a persistent runner itself (``adapters/reservation.py``, D70).

The SDK's ``reserve_session`` runs its own discovery and pays inside its cursor, so it cannot keep D54
(the manifest stored before signing), D52 and D55 (failover and its cap) or D43 (the engine's own
discovery). The engine reserves through its own paid call instead, against a real aiohttp server: the
paid ``POST`` to the runner's reserve route answers the session's id, the address of its app and the
address that stops it. The engine checks the three and their origin, and keeps the payment loop the
paid call started running for the reservation. The loop's end says how the session ended: a renewal
404 is ``released``, any other 4xx but 408 and 429 ``funding_stopped`` (Q8). ``stop`` ends the funding
and posts to the stop address once, as the SDK's ``stop_runner_session`` does; it never raises.
"""

import asyncio
import contextlib
import json
import logging
import socket
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlsplit

import pytest
from livepeer_gateway import remote_signer

from livepeer_builder import EngineSupply
from livepeer_builder.adapters import reservation
from livepeer_builder.adapters.reply_body import ReplyBody
from livepeer_builder.adapters.reservation import SdkReservation, _reserved, _Unusable
from livepeer_builder.adapters.runner_call import PaymentEvents
from livepeer_builder.adapters.sdk import SdkRunnerTransport
from livepeer_builder.config import EngineSettings
from livepeer_builder.contracts import ActorContext, Runner, SessionRequest
from livepeer_builder.errors import JobFailed, RunnerCallError
from livepeer_builder.protocols import ReservationTransport
from livepeer_builder.runtime.payment_defaults import SelfHosted
from livepeer_builder.testing import MemorySecretStore
from tests.conftest import EngineFactory, allot
from tests.unit.livepeer_net import Net, Reply, signed, start
from tests.unit.test_runner_call import Recorder
from tests.unit.test_sessions import ADMIN, ALICE


@pytest.fixture
async def net(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Net]:
    monkeypatch.setattr(remote_signer, "PAYMENT_INTERVAL_S", 0.02)
    async for value in start():
        yield value


async def renewals(net: Net, manifest: str = "m-1", at_least: int = 1) -> int:
    for _ in range(200):
        if net.log.count(f"renewal {manifest}") >= at_least:
            break
        await asyncio.sleep(0.01)
    return net.log.count(f"renewal {manifest}")


def test_the_sdk_transport_reserves() -> None:
    assert isinstance(SdkRunnerTransport("http://signer"), ReservationTransport)


async def test_a_paid_reserve_holds_the_session_and_keeps_it_funded_until_stopped(net: Net) -> None:
    net.replies = [net.reserved("s-1")]
    reservation = await SdkRunnerTransport(net.url).reserve(net.persistent(), "lpg_k", Recorder(net))
    assert (reservation.session_id, signed(reservation), reservation.payment_sent) == (
        "s-1",
        ("m-1",),
        True,
    )
    assert net.log[:4] == [
        "signer info",
        "challenge m-1",
        "intent m-1",
        "sign m-1",
    ]  # D54: stored, then signed
    assert await renewals(net, at_least=2) >= 2  # the reservation is funded after the answer

    await reservation.stop()
    await reservation.stop()  # once is enough
    counted = net.log.count("renewal m-1")
    await asyncio.sleep(0.08)
    assert net.log.count("renewal m-1") == counted  # the funding stopped
    assert net.log.count("stop s-1") == 1
    assert await reservation.ended() is None  # the engine's own close: no funding end to report


async def test_a_renewal_404_is_released_by_the_orchestrator(net: Net) -> None:
    net.replies = [net.reserved()]
    reservation = await SdkRunnerTransport(net.url).reserve(net.persistent(), "lpg_k", Recorder(net))
    net.renewal_status = 404
    assert await asyncio.wait_for(reservation.ended(), 2) == "released"


@pytest.mark.parametrize("status", [403, 409])
async def test_another_4xx_renewal_stops_the_funding(net: Net, status: int) -> None:
    net.replies = [net.reserved()]
    reservation = await SdkRunnerTransport(net.url).reserve(net.persistent(), "lpg_k", Recorder(net))
    net.renewal_status = status
    assert await asyncio.wait_for(reservation.ended(), 2) == "funding_stopped"


async def test_a_stop_keeps_the_control_url_s_query_and_drops_its_fragment(net: Net) -> None:
    """``/stop`` ends the control URL's path, as the SDK's ``_join_endpoint`` builds it: a query stays a
    query (an orchestrator's token or cache-buster), and a fragment is no part of a request."""
    net.replies = [net.reserved("s-1", control_url=f"{net.url}/session/s-1/control?t=1#x")]
    reservation = await SdkRunnerTransport(net.url).reserve(net.persistent(), "lpg_k", Recorder(net))
    await reservation.stop()
    assert net.stops == ["/session/s-1/control/stop?t=1"]


async def test_a_stop_is_sent_as_the_control_url_wrote_it(net: Net) -> None:
    """The stop address is sent as built (#113, C3): an encoded dot segment in the control URL is not
    decoded and resolved on the way, so it cannot turn into another route of the orchestrator."""
    control = f"{net.url}/session/s-1/x/%2e%2e/control"
    net.replies = [net.reserved("s-1", control_url=control)]
    reservation = await SdkRunnerTransport(net.url).reserve(net.persistent(), "lpg_k", Recorder(net))
    await reservation.stop()
    assert "stop s-1" not in net.log  # /session/s-1/control/stop would have taken it


async def test_a_caller_cancelled_while_the_funding_is_stopped_stays_cancelled() -> None:
    """``ended()`` answers ``None`` when the engine's own stop cancelled the funding. A cancel of the
    caller that lands in the same turn is the caller's own: it is not swallowed into that ``None``."""
    funding: asyncio.Task[bool] = asyncio.create_task(asyncio.sleep(3600, result=True))
    reservation = SdkReservation("s-1", "http://app", "http://stop", PaymentEvents(), funding)
    waiting = asyncio.create_task(reservation.ended())
    await asyncio.sleep(0)  # it waits on the funding
    funding.cancel()  # the engine's stop, then the caller's cancel, in the same turn
    waiting.cancel()
    await asyncio.wait([waiting, funding])
    assert waiting.cancelled()

    alone = asyncio.create_task(asyncio.sleep(3600, result=True))
    stopped = SdkReservation("s-2", "http://app", "http://stop", PaymentEvents(), alone)
    caller = asyncio.create_task(stopped.ended())
    await asyncio.sleep(0)
    alone.cancel()
    assert await caller is None  # the engine's own stop alone is still no funding end


async def test_a_free_runner_is_reserved_unpaid_and_has_no_funding_to_end(net: Net) -> None:
    net.paid = False
    net.replies = [net.reserved("s-free")]
    reservation = await SdkRunnerTransport(None).reserve(net.persistent(price="0"), None)
    assert (reservation.session_id, reservation.payment_sent, signed(reservation)) == (
        "s-free",
        False,
        (),
    )
    assert await asyncio.wait_for(reservation.ended(), 1) is None
    await reservation.stop()
    assert net.log.count("stop s-free") == 1


async def test_an_answer_over_the_reserve_limit_is_refused_for_its_size(net: Net) -> None:
    """A reserve answer is three addresses. One past 64 KiB is refused as too large, not read as one
    with no session_id, and its funding is stopped: its stop address went with the body."""
    body = json.loads(net.reserved("s-1").body) | {"padding": "x" * (64 * 1024)}
    net.replies = [Reply(body=json.dumps(body).encode())]
    with pytest.raises(RunnerCallError) as failed:
        await SdkRunnerTransport(net.url).reserve(net.persistent(), "lpg_k", Recorder(net))
    assert (failed.value.kind, failed.value.payment_sent) == ("http", True)
    assert "larger than" in str(failed.value) and "missing" not in str(failed.value)
    counted = net.log.count("renewal m-1")
    await asyncio.sleep(0.08)
    assert net.log.count("renewal m-1") == counted  # nothing is funded


@pytest.mark.parametrize("reader", [ALICE, ADMIN])
async def test_a_malformed_reserve_is_stopped_before_the_caller_receives_the_error(
    net: Net,
    make_engine: EngineFactory,
    reader: ActorContext,
) -> None:
    runner = net.persistent()
    net.replies = [net.reserved("s-1", app_url="")]
    engine = await make_engine(
        (runner,),
        supply=EngineSupply(transport=SdkRunnerTransport(net.url), secret_store=MemorySecretStore()),
    )
    await allot(engine, reader)
    assert engine.sessions is not None
    with pytest.raises(JobFailed) as failed:
        await engine.sessions.open(reader, SessionRequest(app=runner.app))

    assert net.log.count("stop s-1") == 1
    cause = failed.value.__cause__
    assert isinstance(cause, RunnerCallError)
    assert failed.value.__context__ is None and cause.__context__ is None and cause.__cause__ is None
    control = f"{net.url}/session/s-1/control"
    failure = failed.value.job.failure
    assert failure is not None and control not in failed.value.job.model_dump_json()
    assert control not in str(cause) and cause.__context__ is None
    if reader.credential_kind == "actor":
        assert failure.body is None and "missing app_url" not in failure.message
    else:
        assert "missing app_url" in failure.message


@pytest.mark.parametrize("missing", ["session_id", "app_url", "control_url"])
async def test_an_answer_without_its_three_addresses_is_a_paid_failure(net: Net, missing: str) -> None:
    body = json.loads(net.reserved("s-1").body) | {missing: "  "}
    net.replies = [Reply(body=json.dumps(body).encode())]
    with pytest.raises(RunnerCallError) as failed:
        await SdkRunnerTransport(net.url).reserve(net.persistent(), "lpg_k", Recorder(net))
    assert (failed.value.kind, failed.value.payment_sent) == ("http", True)
    assert f"missing {missing}" in str(failed.value)
    if missing != "control_url":
        assert net.log.count("stop s-1") == 1  # what it reserved is stopped: it would be paid for nothing
    counted = net.log.count("renewal m-1")
    await asyncio.sleep(0.08)
    assert net.log.count("renewal m-1") == counted  # nothing is funded


@pytest.mark.parametrize("field", ["app_url", "control_url"])
async def test_an_address_on_another_origin_is_refused_and_never_called(net: Net, field: str) -> None:
    net.replies = [net.reserved("s-1", **{field: "https://elsewhere.example/session/s-1/x"})]
    with pytest.raises(RunnerCallError) as failed:
        await SdkRunnerTransport(net.url).reserve(net.persistent(), "lpg_k", Recorder(net))
    assert failed.value.payment_sent and "origin" in str(failed.value)
    assert net.log.count("stop s-1") == (1 if field == "app_url" else 0)


# --- the trusted-origin-suffix exception (ISS #366) ---------------------------------------------------


def _reserved_for(app_url: str, control_url: str, runner: Runner) -> tuple[str, str, str]:
    return _reserved(
        ReplyBody(json.dumps({"session_id": "s-1", "app_url": app_url, "control_url": control_url}).encode()),
        runner,
        ("livepeer.vip",),
    )


def _livepeer_runner() -> Runner:
    return Runner(
        url="https://api.node.livepeer.vip/apps/r-1/session",
        app="daydream/music",
        mode="persistent",
        orchestrator_url="https://api.node.livepeer.vip",
    )


def test_an_address_under_a_trusted_zone_is_accepted() -> None:
    """The runner's own origin is under ``livepeer.vip``, so its app/control may name any host under the
    same zone, at any depth (ISS #366)."""
    session_id, app_url, control_url = _reserved_for(
        "https://r-1.livepeer.vip/session/s-1/app",
        "https://r-1.livepeer.vip/session/s-1/control",
        _livepeer_runner(),
    )
    assert (session_id, app_url, control_url) == (
        "s-1",
        "https://r-1.livepeer.vip/session/s-1/app",
        "https://r-1.livepeer.vip/session/s-1/control",
    )


def test_a_deeply_nested_subdomain_of_a_trusted_zone_is_accepted() -> None:
    _session_id, app_url, _control_url = _reserved_for(
        "https://a.b.c.livepeer.vip/session/s-1/app",
        "https://a.b.c.livepeer.vip/session/s-1/control",
        _livepeer_runner(),
    )
    assert app_url == "https://a.b.c.livepeer.vip/session/s-1/app"


@pytest.mark.parametrize(
    "host",
    ["https://evilivepeer.vip/session/s-1/app", "https://livepeer.vip.evil.example/session/s-1/app"],
)
def test_a_host_that_merely_looks_like_a_trusted_zone_is_refused(host: str) -> None:
    """The suffix is matched at label boundaries: ``evilivepeer.vip`` is not under ``livepeer.vip``, and
    ``livepeer.vip.evil.example`` is under ``evil.example``."""
    with pytest.raises(_Unusable, match="another origin"):
        _reserved_for(host, "https://r-1.livepeer.vip/session/s-1/control", _livepeer_runner())


def test_a_trusted_suffix_does_not_widen_an_unrelated_runner() -> None:
    """The exception applies only when the runner's own origin is already under a trusted zone: an
    unrelated runner still cannot steer the engine to another host, even with the suffix set."""
    runner = Runner(
        url="https://api.example.com/apps/r-1/session",
        app="other/app",
        mode="persistent",
        orchestrator_url="https://api.example.com",
    )
    with pytest.raises(_Unusable, match="another origin"):
        _reserved(
            ReplyBody(
                json.dumps(
                    {
                        "session_id": "s-1",
                        "app_url": "https://r-1.livepeer.vip/session/s-1/app",
                        "control_url": "https://r-1.livepeer.vip/session/s-1/control",
                    }
                ).encode()
            ),
            runner,
            ("livepeer.vip",),
        )


class Answered:
    """A paid request the runner answered 200 with ``body``: ``reserve`` reads it as any other. Real hosts
    under a zone cannot be called from a test, and an ``https`` one least of all."""

    status = 200

    def __init__(self, **body: str) -> None:
        self.content, self._body = self, json.dumps({"session_id": "s-1"} | body).encode()

    def client_session(self, timeout: object) -> contextlib.nullcontext[None]:
        return contextlib.nullcontext()

    async def answer(self, session: object) -> tuple["Answered", None]:
        return self, None

    async def iter_any(self) -> AsyncIterator[bytes]:
        yield self._body

    def release(self) -> None: ...


@pytest.fixture
def stopped(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The control addresses the engine sent a stop to."""
    sent: list[str] = []

    async def post_stop(control_url: str) -> None:
        sent.append(control_url)

    monkeypatch.setattr(reservation, "post_stop", post_stop)
    return sent


API = "https://api.node.livepeer.vip"
APP = "https://proxy-1.node.livepeer.vip"
CONTROL = f"{API}/session/s-1/control"


async def reserved(
    runner: Runner, app_url: str, control_url: str, trusted: tuple[str, ...] = ("livepeer.vip",)
) -> SdkReservation:
    paid: Any = Answered(app_url=app_url, control_url=control_url)
    return await reservation.reserve(paid, runner, PaymentEvents(), 5.0, trusted)


async def test_a_vip_runner_is_reserved_only_with_its_zone_trusted(stopped: list[str]) -> None:
    """VIP's own shape (control-center ``tunnel/ingress.go``): the runner and its control address are on
    the node's ``api`` host, and each app has a host of its own beside it (#366)."""
    held = await reserved(_livepeer_runner(), APP, CONTROL)
    assert (held.session_id, held.control_url, stopped) == ("s-1", CONTROL, [])
    with pytest.raises(RunnerCallError, match="names app_url on another origin"):
        await reserved(_livepeer_runner(), APP, CONTROL, trusted=())
    assert stopped == [CONTROL]  # on the runner's own origin: what it reserved is stopped


def _outside_runner() -> Runner:
    """Paired with an orchestrator in the zone, as a discovery source may (``is_kept``)."""
    return Runner(
        url="https://runner.example.org/apps/r-1/session",
        app="other/app",
        mode="persistent",
        orchestrator_url="https://orch.livepeer.vip",
    )


async def test_an_orchestrator_in_a_trusted_zone_does_not_widen_an_outside_runner(
    stopped: list[str],
) -> None:
    """The runner answers, so only its own address earns the zone; the orchestrator's exact origin stays
    allowed."""
    outside = _outside_runner()
    own = "https://runner.example.org/session/s-1/app"
    sibling = "https://sibling.livepeer.vip/session/s-1"
    for app_url, control_url in ((own, sibling), (sibling, sibling)):
        with pytest.raises(RunnerCallError, match="another origin"):
            await reserved(outside, app_url, control_url)
    assert stopped == []
    exact = "https://orch.livepeer.vip/session/s-1/control"
    assert (await reserved(outside, own, exact)).control_url == exact


@pytest.mark.parametrize("field", ["app_url", "control_url"])
async def test_an_https_runner_cannot_name_a_cleartext_address_in_its_zone(
    stopped: list[str], field: str
) -> None:
    cleartext = "http://proxy-1.node.livepeer.vip/session/s-1"
    addresses = {"app_url": APP, "control_url": CONTROL} | {field: cleartext}
    with pytest.raises(RunnerCallError, match=f"names {field} on another origin"):
        await reserved(_livepeer_runner(), **addresses)
    assert stopped == ([CONTROL] if field == "app_url" else [])  # never the cleartext address


@pytest.mark.parametrize(
    ("runner", "control_url"),
    [
        (_outside_runner(), "https://sibling.livepeer.vip/session/s-1"),
        (_livepeer_runner(), "http://proxy-1.node.livepeer.vip/session/s-1"),
    ],
)
async def test_an_unusable_answer_sends_no_stop_to_an_address_it_may_not_name(
    stopped: list[str], runner: Runner, control_url: str
) -> None:
    with pytest.raises(RunnerCallError, match="missing app_url"):
        await reserved(runner, "", control_url)
    assert stopped == []


@pytest.mark.parametrize("trusted", ["livepeer.vip", ""])
async def test_the_setting_reaches_the_reserve(
    net: Net, monkeypatch: pytest.MonkeyPatch, trusted: str
) -> None:
    """From ``LPB_SESSION_TRUSTED_ORIGIN_SUFFIXES`` through the engine's own transport to a real reserve:
    every host of the zone resolves to the test's server."""
    lookup = socket.getaddrinfo

    def resolve(host: Any, *args: Any, **kwargs: Any) -> Any:
        return lookup("127.0.0.1" if str(host).endswith(".livepeer.vip") else host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    settings = EngineSettings.from_env({"LPB_SESSION_TRUSTED_ORIGIN_SUFFIXES": trusted})
    transport = SelfHosted(settings, lambda part, close: None).transport()
    assert isinstance(transport, SdkRunnerTransport)
    port = urlsplit(net.url).port
    api, proxy = (f"http://{name}.node.livepeer.vip:{port}" for name in ("api", "proxy-1"))
    runner = net.persistent(price="0").model_copy(
        update={"url": f"{api}/app/session", "orchestrator_url": api}
    )
    net.paid = False
    net.replies = [net.reserved("s-1", app_url=proxy, control_url=f"{api}/session/s-1/control")]
    if trusted:
        await (await transport.reserve(runner, None)).stop()
    else:
        with pytest.raises(RunnerCallError, match="names app_url on another origin"):
            await transport.reserve(runner, None)
    assert net.log.count("stop s-1") == 1


async def test_a_refusal_after_signing_is_the_paid_calls_own(net: Net) -> None:
    """503 at capacity comes after the signer signed (node ``registry.go``): a paid refusal, which the job
    path fails over from (D52)."""
    net.replies = [Reply(status=503, body=b"runner at capacity")]
    with pytest.raises(RunnerCallError) as failed:
        await SdkRunnerTransport(net.url).reserve(net.persistent(), "lpg_k", Recorder(net))
    assert (failed.value.kind, failed.value.payment_sent, failed.value.status_code) == ("refused", True, 503)


async def test_a_stop_the_orchestrator_refuses_is_logged_and_not_raised(net: Net) -> None:
    net.replies = [net.reserved()]
    reservation = await SdkRunnerTransport(net.url).reserve(net.persistent(), "lpg_k", Recorder(net))
    net.stop_status = 500
    await reservation.stop()  # best effort: the session lapses when its credit runs out
    assert net.log.count("stop s-1") == 1


async def test_a_second_ending_waits_for_the_first_ones_stop(net: Net) -> None:
    """Every ending awaits the one stop: the second returns once the session is stopped, and the
    orchestrator is asked once (ported from John's 893b235c)."""
    net.replies = [net.reserved("s-1")]
    reservation = await SdkRunnerTransport(net.url).reserve(net.persistent(), "lpg_k", Recorder(net))
    first = asyncio.ensure_future(reservation.stop())
    await asyncio.sleep(0)
    await reservation.stop()
    assert net.log.count("stop s-1") == 1
    await first
    assert net.log.count("stop s-1") == 1


async def test_a_caller_cancelled_while_it_stops_still_stops_the_funding_and_the_session(net: Net) -> None:
    """The engine's drain or a deadline may cancel the caller mid-stop. The SDK's loop never stops by
    itself while the signer skips cycles, so a stop cut short would leave it paying: it runs to its end."""
    net.replies = [net.reserved("s-1")]
    reservation = await SdkRunnerTransport(net.url).reserve(net.persistent(), "lpg_k", Recorder(net))
    assert await renewals(net, at_least=1) >= 1
    stopping = asyncio.ensure_future(reservation.stop())
    await asyncio.sleep(0)
    stopping.cancel()
    await asyncio.gather(stopping, return_exceptions=True)
    for _ in range(100):
        if net.log.count("stop s-1"):
            break
        await asyncio.sleep(0.01)
    counted = net.log.count("renewal m-1")
    await asyncio.sleep(0.08)
    assert (net.log.count("stop s-1"), net.log.count("renewal m-1")) == (1, counted)


async def test_a_stop_answered_404_is_a_session_already_released(
    net: Net, caplog: pytest.LogCaptureFixture
) -> None:
    net.replies = [net.reserved("s-1")]
    reservation = await SdkRunnerTransport(net.url).reserve(net.persistent(), "lpg_k", Recorder(net))
    net.stop_status = 404
    with caplog.at_level(logging.INFO, logger="livepeer_builder"):
        await reservation.stop()
    assert net.log.count("stop s-1") == 1
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


async def test_the_reservation_keeps_the_keepalive_path_its_runner_declares(net: Net) -> None:
    net.replies = [net.reserved("s-1")]
    declaring = net.persistent().model_copy(update={"metadata": '{"keepalive": "/healthz"}'})
    reservation = await SdkRunnerTransport(net.url).reserve(declaring, "lpg_k", Recorder(net))
    assert reservation.keepalive == "/healthz"
    net.replies = [net.reserved("s-2")]
    silent = await SdkRunnerTransport(net.url).reserve(net.persistent(), "lpg_k", Recorder(net))
    assert silent.keepalive is None  # declared nowhere: no keepalive unless the caller names a path


async def test_metadata_nested_past_what_the_decoder_reads_declares_no_keepalive(net: Net) -> None:
    """Runner metadata is discovery text with no length cap. Read before the paid call, metadata the
    decoder cannot read is no declaration, and the reserve goes on: it never fails after funding started,
    with no handle left to stop it (Cursor, #224)."""
    net.replies = [net.reserved("s-1")]
    nested = net.persistent().model_copy(update={"metadata": "[" * 10_000 + "]" * 10_000})
    reservation = await SdkRunnerTransport(net.url).reserve(nested, "lpg_k", Recorder(net))
    assert reservation.keepalive is None
    await reservation.stop()


async def test_a_kept_alive_session_ends_when_the_node_says_it_is_gone(net: Net) -> None:
    net.replies = [net.reserved("s-1")]
    reservation = await SdkRunnerTransport(net.url).reserve(net.persistent(), "lpg_k", Recorder(net))
    assert isinstance(reservation, SdkReservation)
    reservation.keepalive_interval_s = 0.02
    keeping = asyncio.ensure_future(reservation.kept_alive("/healthz", lambda: False))
    for _ in range(100):
        if net.log.count("app s-1 GET /healthz") >= 2:
            break
        await asyncio.sleep(0.01)
    assert not keeping.done() and net.log.count("app s-1 GET /healthz") >= 2
    net.gone.add("s-1")
    await asyncio.wait_for(keeping, 1)
