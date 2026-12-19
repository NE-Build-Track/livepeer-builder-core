"""What the engine learns of a payment from the signer: the charge's id, and how often it signed (ISS-49).

The engine's call path, its recorder, its store and the SDK's signer client are real; only the network is
local (tests/unit/livepeer_net.py), and it answers as livepeer/node does: ``state`` is Base64 JSON that names
the payment session (``AuthID``), and the next signing sends it back.
"""

import asyncio
import base64
import json
import logging
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from livepeer_gateway import remote_signer
from sqlalchemy import select

from livepeer_builder import EngineSupply
from livepeer_builder.adapters import signer_state
from livepeer_builder.adapters.sdk import SdkRunnerTransport
from livepeer_builder.contracts import ActorContext, AllotRequest, Job, JobRequest, Money, PaymentReport
from livepeer_builder.errors import JobFailed, RunnerCallError
from livepeer_builder.runtime import BuilderEngine
from livepeer_builder.store import SqlStore
from livepeer_builder.store import schema as t
from livepeer_builder.testing import (
    FixedClock,
    ScriptedReservation,
    ScriptedReservations,
    ScriptedTransport,
    StreamScript,
    paid,
    payment_session_of,
    runner,
)
from tests.conftest import EngineFactory, allot
from tests.unit.livepeer_net import Net, Reply, start
from tests.unit.test_signing_intent import paid_engine, settled

APP = "example/echo"
REQUEST = JobRequest(app=APP)


@pytest.fixture
async def net() -> AsyncIterator[Net]:
    async for value in start():
        value.auth_id = "ps-{}".format
        yield value


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[SqlStore]:
    opened = await SqlStore.connect(f"sqlite+aiosqlite:///{tmp_path / 'engine.db'}")
    yield opened
    await opened.close()


@pytest.fixture
def fast_renewals(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote_signer, "PAYMENT_INTERVAL_S", 0.03)


def counts(payments: tuple[PaymentReport, ...]) -> list[tuple[str | None, int, int]]:
    return [(p.payment_session_id, p.answered, p.unanswered) for p in payments]


def recorded(job: Job) -> list[list[tuple[str | None, str, int | None, int | None]]]:
    return [
        [(s.payment_session_id, s.payment_state, s.answered, s.unanswered) for s in attempt.sessions]
        for attempt in job.attempts
    ]


STOP = 403  # the signer refuses for good, so the SDK's payment loop ends there and the counts are exact


def metered(net: Net, seconds: float = 0.6) -> Any:
    net.replies = [Reply(hang_s=seconds)]
    return net.runner(unit="seconds")


async def asked(net: Net, entry: str) -> None:
    for _ in range(500):
        if entry in net.log:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{entry!r} never came: {net.log}")


async def is_open(store: SqlStore, job: Job) -> bool:
    async with store.engine.connect() as conn:
        found = await conn.execute(select(t.jobs.c.cost_open).where(t.jobs.c.id == str(job.id)))
        return bool(found.scalar_one())


# -- the id -------------------------------------------------------------------------------------------


def encoded(record: object) -> str:
    return base64.b64encode(json.dumps(record).encode()).decode()


def test_the_payment_session_is_read_from_the_signers_state() -> None:
    state = {"state": encoded({"StateID": "s", "SequenceNumber": 3, "AuthID": "ps-1"}), "sig": "c2ln"}
    assert signer_state.payment_session_id(state) == "ps-1"


@pytest.mark.parametrize(
    "state",
    [
        None,
        "ps-1",
        {},
        {"state": None},
        {"state": {"AuthID": "ps-1"}},
        {"state": "not Base64!"},
        {"state": base64.b64encode(b"\xff\xfe").decode()},
        {"state": base64.b64encode(b"not JSON").decode()},
        {"state": base64.b64encode(b"[" * 50_000).decode()},
        {"state": encoded(["AuthID"])},
        {"state": encoded({"StateID": "s"})},
        {"state": encoded({"AuthID": ""})},
        {"state": encoded({"AuthID": 7})},
        {"state": encoded({"AuthID": "x" * 201})},
        {"state": encoded({"AuthID": "ps\x00"})},
    ],
)
def test_a_state_that_names_no_payment_session_reads_as_none(state: object) -> None:
    assert signer_state.payment_session_id(state) is None


def test_an_sdk_that_keeps_no_state_is_refused_before_anything_is_paid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Moved:
        def __init__(self, *_: object, **__: object) -> None: ...

    monkeypatch.setattr(signer_state, "LivePaymentSession", Moved)
    with pytest.raises(RuntimeError, match="_state"):
        SdkRunnerTransport("https://signer.example")
    SdkRunnerTransport(None)  # one that pays nobody needs no state


async def test_the_id_is_stored_before_the_paid_request_and_the_counts_once_paying_is_over(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, net: Net, store: SqlStore
) -> None:
    engine, _ = await paid_engine(make_engine, admin, net)
    net.replies = [Reply(hang_s=0.3)]
    running = asyncio.create_task(engine.jobs.run(alice, REQUEST))
    await asked(net, "request pay-m-1")
    [job] = await store.jobs_in_state("running")  # what a crash right now would leave
    assert recorded(job) == [[("ps-m-1", "paid", None, None)]]  # unknown, and not 0
    assert not await is_open(store, job)
    done = (await running).job
    stored = await store.get_job(done.id)
    assert stored is not None and recorded(stored) == recorded(done) == [[("ps-m-1", "paid", 1, 0)]]
    assert await is_open(store, done)


async def test_the_signers_state_is_neither_stored_nor_logged(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, net: Net, store: SqlStore,
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:  # fmt: skip
    """While an approval is cached at the signer, its state works as a credential."""
    engine, _ = await paid_engine(make_engine, admin, net)
    with caplog.at_level(logging.DEBUG):
        await engine.jobs.run(alice, REQUEST)
    state = encoded({"AuthID": "ps-m-1", "SequenceNumber": 0})
    assert state not in "".join(str(record.__dict__) for record in caplog.records)
    kept = b"".join(file.read_bytes() for file in tmp_path.iterdir())  # noqa: ASYNC240
    assert b"ps-m-1" in kept and state.encode() not in kept


async def test_a_payment_that_names_no_session_runs_the_job_and_is_told_to_the_operator(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, net: Net,
    caplog: pytest.LogCaptureFixture,
) -> None:  # fmt: skip
    engine, _ = await paid_engine(make_engine, admin, net)
    assert engine.health().payments_without_id == 0
    net.auth_id = lambda _: None
    result = await engine.jobs.run(alice, REQUEST)
    assert result.job.state == "succeeded" and recorded(result.job) == [[(None, "paid", 1, 0)]]
    assert engine.health().payments_without_id == 1
    [told] = [r for r in caplog.records if getattr(r, "event", "") == "jobs.payment_without_id"]
    assert told.levelno == logging.ERROR


# -- the counts ---------------------------------------------------------------------------------------


async def test_a_long_call_counts_its_renewals_on_one_payment_session(net: Net, fast_renewals: None) -> None:
    net.sign = ["ok", "ok", "ok", "ok", STOP]
    reply = await SdkRunnerTransport(net.url).call(metered(net), REQUEST, "lpg_k")
    assert counts(reply.payments) == [("ps-m-1", 4, 0)]


@pytest.mark.parametrize("lost", [503, 500, "drop", "malformed"])
async def test_a_renewal_with_no_usable_answer_is_counted_as_a_charge_there_may_be(
    net: Net, fast_renewals: None, lost: int | str
) -> None:
    """A 503 too: the signer may have stored its accounting event before it failed (#302)."""
    net.sign = ["ok", "ok", lost, "ok", STOP]
    reply = await SdkRunnerTransport(net.url).call(metered(net), REQUEST, "lpg_k")
    assert counts(reply.payments) == [("ps-m-1", 3, 1)]


async def test_the_signers_own_sequence_number_would_miss_a_charge(net: Net, fast_renewals: None) -> None:
    """After a lost answer the SDK signs from the state it had, so the number repeats: why the engine counts."""
    net.sign = ["ok", "ok", "ok", "drop", "ok", STOP]
    reply = await SdkRunnerTransport(net.url).call(metered(net), REQUEST, "lpg_k")
    sent = [request["state"] for request in net.signer_requests if request.get("state")]
    numbers = [json.loads(base64.b64decode(state["state"]))["SequenceNumber"] + 1 for state in sent]
    assert [0, *numbers][:5] == [0, 1, 2, 3, 3]  # five signings, the last of them numbered 3
    assert counts(reply.payments) == [("ps-m-1", 4, 1)]


@pytest.mark.parametrize("refused", [400, 402, 403, 481, 482])
async def test_a_renewal_the_signer_did_not_sign_is_not_counted(
    net: Net, fast_renewals: None, refused: int
) -> None:
    net.sign = ["ok", "ok", refused, STOP]
    reply = await SdkRunnerTransport(net.url).call(metered(net), REQUEST, "lpg_k")
    assert counts(reply.payments) == [("ps-m-1", 2, 0)]


async def test_a_call_that_ends_while_the_signer_is_asked_counts_that_signing(
    net: Net, fast_renewals: None
) -> None:
    net.sign = ["ok", 30.0]  # the first renewal hangs, and the runner's answer ends the call meanwhile
    reply = await SdkRunnerTransport(net.url).call(metered(net, 0.3), REQUEST, "lpg_k")
    assert counts(reply.payments) == [("ps-m-1", 1, 1)]


async def test_each_challenge_is_a_payment_session_of_its_own(net: Net) -> None:
    net.challenge_paid = True
    with pytest.raises(RunnerCallError) as asking:
        await SdkRunnerTransport(net.url, max_payment_challenge_retries=1).call(
            net.runner(), REQUEST, "lpg_k"
        )
    assert counts(asking.value.payments) == [("ps-m-1", 1, 0), ("ps-m-2", 1, 0)]
    assert [payment.seq for payment in asking.value.payments] == [0, 1]


async def test_two_sessions_of_one_attempt_under_one_manifest_are_both_kept(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, net: Net, store: SqlStore
) -> None:
    """An orchestrator may name its session again: each payment has its own charges all the same."""
    engine, _ = await paid_engine(make_engine, admin, net, retries=1)
    net.challenge_paid = True
    net.challenge_body = json.dumps(
        {"payment_params": "p", "manifest_id": "m-same", "payment_url": f"{net.url}/pay/m-same"}
    ).encode()
    ids = iter(["ps-1", "ps-2"])
    net.auth_id = lambda _: next(ids)
    with pytest.raises(JobFailed) as failed:
        await engine.jobs.run(alice, REQUEST)
    stored = await store.get_job(failed.value.job.id)
    assert stored is not None
    assert recorded(stored) == [[("ps-1", "paid", 1, 0), ("ps-2", "paid", 1, 0)]]
    assert [s.manifest_id for s in stored.attempts[0].sessions] == ["m-same", "m-same"]


# -- how a job ends -----------------------------------------------------------------------------------


async def test_a_lost_first_answer_leaves_no_id_and_one_charge_there_may_be(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, net: Net, store: SqlStore
) -> None:
    engine, _ = await paid_engine(make_engine, admin, net)
    net.sign = ["drop"]
    with pytest.raises(JobFailed) as failed:
        await engine.jobs.run(alice, REQUEST)
    job = failed.value.job
    stored = await store.get_job(job.id)
    assert stored is not None and stored.state == "uncertain"
    assert recorded(stored) == [[(None, "unknown", 0, 1)]]
    assert await is_open(store, job)


async def test_a_job_the_signer_refused_keeps_the_session_unpaid(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, net: Net, store: SqlStore
) -> None:
    engine, _ = await paid_engine(make_engine, admin, net)
    net.sign = [403]
    with pytest.raises(JobFailed) as failed:
        await engine.jobs.run(alice, REQUEST)
    stored = await store.get_job(failed.value.job.id)
    assert stored is not None and recorded(stored) == [[(None, "unpaid", 0, 0)]]


@pytest.fixture
async def other() -> AsyncIterator[Net]:
    """A second orchestrator: a paid job fails over to no runner of the one it paid (D52)."""
    async for value in start():
        yield value


async def two_orchestrators(
    make_engine: EngineFactory, admin: ActorContext, net: Net, other: Net
) -> BuilderEngine:
    """``net`` signs for both, and its runner refuses the work after it was paid."""
    ids = iter(["ps-a", "ps-b"])
    net.auth_id = lambda _: next(ids)
    net.replies = [Reply(status=503, body=b"busy")]
    supply = EngineSupply(transport=SdkRunnerTransport(net.url))
    engine = await make_engine(runners=(net.runner(), other.runner()), supply=supply)
    amount = Money(amount=Decimal(5), currency="USD")
    await engine.payments.allot(
        admin, AllotRequest(operation_ref="a", tenant_id="default", actor_id="alice", amount=amount)
    )
    return engine


async def test_a_job_that_failed_over_has_the_counts_of_every_attempt(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, net: Net, other: Net,
    store: SqlStore,
) -> None:  # fmt: skip
    engine = await two_orchestrators(make_engine, admin, net, other)
    done = (await engine.jobs.run(alice, REQUEST)).job
    stored = await store.get_job(done.id)
    assert stored is not None
    assert recorded(stored) == [[("ps-a", "paid", 1, 0)], [("ps-b", "paid", 1, 0)]]


async def test_a_crash_after_a_failover_keeps_the_counts_of_the_attempt_that_ended(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, net: Net, other: Net,
    store: SqlStore,
) -> None:  # fmt: skip
    engine = await two_orchestrators(make_engine, admin, net, other)
    other.replies = [Reply(hang_s=0.3)]
    running = asyncio.create_task(engine.jobs.run(alice, REQUEST))
    await asked(other, "request pay-m-1")
    [job] = await store.jobs_in_state("running")
    assert recorded(job) == [[("ps-a", "paid", 1, 0)], [("ps-b", "paid", None, None)]]
    await running


async def test_a_cancelled_call_keeps_its_id_and_its_counts(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, net: Net, store: SqlStore
) -> None:
    engine, _ = await paid_engine(make_engine, admin, net)
    net.replies = [Reply(hang_s=30.0)]
    running = asyncio.create_task(engine.jobs.run(alice, REQUEST))
    await asked(net, "request pay-m-1")
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    job = await settled(store)
    assert recorded(job) == [[("ps-m-1", "paid", 1, 0)]]
    assert await is_open(store, job)


async def test_a_stream_counts_until_it_is_closed(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, net: Net, store: SqlStore
) -> None:
    engine, _ = await paid_engine(make_engine, admin, net)
    net.replies = [Reply(chunks=(b"a", b"b"))]
    streaming = engine.jobs.streaming
    assert streaming is not None
    async with await streaming.stream(alice, REQUEST) as stream:
        [job] = await store.jobs_in_state("running")
        assert recorded(job) == [[("ps-m-1", "paid", None, None)]]  # it may sign again until it ends
        assert [chunk async for chunk in stream]
    stored = await store.get_job(job.id)
    assert stored is not None and stored.state == "succeeded"
    assert recorded(stored) == [[("ps-m-1", "paid", 1, 0)]]


async def test_a_reservation_goes_on_counting_until_it_is_stopped(net: Net, fast_renewals: None) -> None:
    net.replies = [net.reserved()]
    held = await SdkRunnerTransport(net.url).reserve(net.persistent(), "lpg_k")
    assert counts(held.payments) == [("ps-m-1", 1, 0)]
    await asyncio.sleep(0.2)
    await held.stop()
    signings = net.log.count("sign m-1")
    assert signings >= 3
    [payment] = held.payments
    # Every signing the signer saw is counted. One more may be: a request that was on its way when the
    # reservation was stopped is a charge there may be, whether or not it had reached the signer (seen in CI).
    assert payment.answered is not None and payment.unanswered is not None
    assert payment.answered <= signings <= payment.answered + payment.unanswered <= signings + 1


async def test_a_job_whose_counts_cannot_be_written_has_not_ended(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, net: Net, store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """So no delivered job is ever left with unknown counts."""
    from livepeer_builder.store import job_queue

    engine, _ = await paid_engine(make_engine, admin, net)

    async def broken(*_: object) -> None:
        raise ConnectionError("database unavailable")

    with monkeypatch.context() as patched:
        patched.setattr(job_queue, "close_payments", broken)
        with pytest.raises(ConnectionError):
            await engine.jobs.run(alice, REQUEST)
        [job] = await store.jobs_in_state("running")
    assert await store.jobs_in_state("succeeded") == []
    assert await engine.jobs.recover_interrupted() == 1
    resolved = await store.get_job(job.id)
    assert resolved is not None and resolved.state == "uncertain" and await is_open(store, job)
    assert recorded(resolved) == [[("ps-m-1", "paid", 1, 0)]]  # stored as the attempt ended


# -- the fakes ----------------------------------------------------------------------------------------


async def test_a_scripted_reply_names_the_sessions_its_callback_was_told_of() -> None:
    """A builder's test derives its usage rows from either: a manifest used again is another session."""
    told: list[PaymentReport] = []

    async def on_signed(payment: PaymentReport) -> None:
        told.append(payment)

    transport = ScriptedReservations(
        steps=[ScriptedTransport.ok(), ScriptedTransport.ok()],
        opens=[StreamScript()],
        reservations=[ScriptedReservation()],
    )
    somewhere = runner()
    replies = [await transport.call(somewhere, REQUEST, "k", on_signed) for _ in range(2)]
    stream = await transport.open(somewhere, REQUEST, "k", on_signed)
    held = await transport.reserve(somewhere, "k", on_signed)
    assert [*replies[0].payments, *replies[1].payments, *stream.payments, *held.payments] == told
    assert [p.payment_session_id for p in told] == [payment_session_of("manifest-1", n) for n in (1, 2, 3, 4)]


async def test_one_error_scripted_for_several_calls_gives_each_its_own_session() -> None:
    told: list[PaymentReport] = []

    async def on_signed(payment: PaymentReport) -> None:
        told.append(payment)

    refused = RunnerCallError("refused", "full", payment_sent=True, payments=paid("m"), status_code=503)
    transport = ScriptedReservations(steps=[refused] * 3, opens=[refused], reservations=[refused])
    somewhere, raised = runner(), []
    for call in (
        *(lambda: transport.call(somewhere, REQUEST, "k", on_signed) for _ in range(3)),
        lambda: transport.open(somewhere, REQUEST, "k", on_signed),
        lambda: transport.reserve(somewhere, "k", on_signed),
    ):
        with pytest.raises(RunnerCallError) as failed:
            await call()
        raised.append(failed.value)
    assert [error.payments[0] for error in raised] == told
    assert [p.payment_session_id for p in told] == [payment_session_of("m", n) for n in range(1, 6)]
    assert refused.payments == paid("m") and all(error is not refused for error in raised)
    assert (raised[0].kind, raised[0].status_code, str(raised[0])) == ("refused", 503, "full")


def scripted(*payments: PaymentReport) -> Any:
    return ScriptedTransport.ok().model_copy(update={"payments": payments, "payment_sent": True})


async def test_a_session_keeps_its_place_when_the_one_before_it_names_nothing(
    make_engine: EngineFactory, alice: ActorContext, transport: Any
) -> None:
    """A transport of a builder's own may say so: one signing with no manifest and no id, and then a session.
    The second was recorded in the first's place, and once more when the call ended and it was reported again:
    two sessions with one id, which the store refuses after the job was paid for (#315 review)."""
    transport.steps[:] = [
        scripted(
            PaymentReport(manifest_id="", answered=1, unanswered=0, seq=0),
            PaymentReport(manifest_id="m", payment_session_id="ps-2", answered=1, unanswered=0, seq=1),
        )
    ]
    engine = await make_engine()
    await allot(engine, alice)
    job = (await engine.jobs.run(alice, REQUEST)).job
    assert recorded(job) == [[(None, "paid", 1, 0), ("ps-2", "paid", 1, 0)]]
    assert [session.manifest_id for session in job.attempts[0].sessions] == ["", "m"]
    assert engine.health().payments_without_id == 1  # the signing that named no session


async def test_a_scripted_refusal_before_a_signed_session_is_not_told_as_signed(
    make_engine: EngineFactory, alice: ActorContext, transport: Any
) -> None:
    """As a real transport: ``on_signed`` is for what the signer signed. The refused session is in the result,
    ``unpaid``, and is not counted as a payment that names no session (#315 review)."""
    transport.steps[:] = [
        scripted(
            PaymentReport(manifest_id="refused", answered=0, unanswered=0, seq=0),
            PaymentReport(manifest_id="m", payment_session_id="ps-2", answered=1, unanswered=0, seq=1),
        )
    ]
    engine = await make_engine()
    await allot(engine, alice)
    job = (await engine.jobs.run(alice, REQUEST)).job
    assert recorded(job) == [[(None, "unpaid", 0, 0), ("ps-2", "paid", 1, 0)]]
    assert engine.health().payments_without_id == 0
    # as it is stored too: the refusal's place was kept before its report named its manifest
    stored = await engine.store.get_job(job.id)
    assert stored is not None and recorded(stored) == recorded(job)
    assert [session.manifest_id for session in stored.attempts[0].sessions] == ["refused", "m"]
    assert stored.attempts[0].sessions == job.attempts[0].sessions


async def test_a_lone_signing_that_names_nothing_is_kept_with_its_count(
    make_engine: EngineFactory, alice: ActorContext, transport: Any
) -> None:
    """The signer answered, so there is a charge, and nothing says which. With no session kept the attempt
    looked paid for with nothing to be uncertain about (#315 review)."""
    transport.steps[:] = [scripted(PaymentReport(manifest_id="", answered=1, unanswered=0, seq=0))]
    engine = await make_engine()
    await allot(engine, alice)
    job = (await engine.jobs.run(alice, REQUEST)).job
    assert recorded(job) == [[(None, "paid", 1, 0)]]
    assert engine.health().payments_without_id == 1
    stored = await engine.store.get_job(job.id)
    assert stored is not None and stored.attempts[0].sessions == job.attempts[0].sessions


def test_a_report_that_gives_no_counts_says_paid_and_leaves_the_counts_unknown(clock: FixedClock) -> None:
    """Found by John in review of #315. Left-out counts read as 0 and 0, "signed nothing": at the end of the
    call a paid session became ``unpaid``, and a job that succeeded was ``delivered`` at no fee."""
    from uuid import uuid4

    from livepeer_builder.services.evidence import with_payments
    from tests.store.conftest import make_attempt

    said = PaymentReport(manifest_id="m", payment_session_id="ps-1")
    assert (said.answered, said.unanswered, said.payment_state) == (None, None, "paid")
    reply = scripted(said)  # ``payment_sent``, and ``on_signed`` was never called
    for final in (False, True):
        attempt = with_payments(make_attempt(uuid4(), clock), reply, final=final)
        [session] = attempt.sessions
        assert (session.payment_session_id, session.payment_state) == ("ps-1", "paid")
        assert (session.answered, session.unanswered) == (None, None)  # unknown, and never 0
        assert attempt.payment_sent
    # counts that were said before stay, and a refusal has to be said
    counted = with_payments(make_attempt(uuid4(), clock), scripted(*paid("m", answered=3)), final=True)
    assert with_payments(counted, reply, final=True).sessions[0].answered == 3
    refused = PaymentReport(manifest_id="m", answered=0, unanswered=0)
    assert (refused.payment_state, PaymentReport(manifest_id="m", unanswered=1).payment_state) == (
        "unpaid",
        "unknown",
    )


def test_a_refusal_takes_both_counts_and_half_of_them_keeps_the_payment_unknown(clock: FixedClock) -> None:
    """Review of #315. A transport remembers a session, loses the signer's answer, and reports ``answered=0``
    because it does not count requests with no answer. That read as a refusal, and took an intent that may
    have been charged out of the job's cost."""
    from uuid import uuid4

    from livepeer_builder.errors import RunnerCallError
    from livepeer_builder.services.evidence import _with_session, with_payments
    from tests.store.conftest import make_attempt

    for half in ({"answered": 0}, {"unanswered": 0}):
        assert PaymentReport(manifest_id="m", **half).payment_state == "unknown"
    assert PaymentReport(manifest_id="m", answered=2).payment_state == "paid"
    # either half, on an intent that was stored before signing: it stays unknown at the end of the call,
    # and the count that was left out stays left out
    for half, kept in (({"answered": 0}, (0, None)), ({"unanswered": 0}, (None, 0))):
        lost = PaymentReport(manifest_id="m", **half)
        remembered = _with_session(make_attempt(uuid4(), clock), lost, "unknown")
        error = RunnerCallError(
            "timeout", "no answer", payment_sent=False, payments=(lost,), payment_unknown=True
        )
        [session] = with_payments(remembered, error, final=True).sessions
        assert (session.payment_state, session.answered, session.unanswered) == ("unknown", *kept)


def test_a_refusal_is_not_taken_back_by_a_report_that_gives_no_counts(clock: FixedClock) -> None:
    """Found by John in review of #315 (#320). The signer refused the session, and it was stored ``unpaid``.
    A transport that does not count lists it at the end of the call, and a report with no counts reads as
    ``paid``: the cost then waited for a charge that never comes."""
    from uuid import uuid4

    from livepeer_builder.services.evidence import _with_session, with_payments
    from tests.store.conftest import make_attempt

    listed = PaymentReport(manifest_id="m")
    refused = _with_session(_with_session(make_attempt(uuid4(), clock), listed, "unknown"), listed, "unpaid")
    for sent in (False, True):
        reply = scripted(listed).model_copy(update={"payment_sent": sent})
        [session] = with_payments(refused, reply, final=True).sessions
        assert (session.payment_state, session.answered, session.unanswered) == ("unpaid", None, None)
    # an intent whose answer never came is not a refusal: a call that lists it paid it, as before
    waiting = _with_session(make_attempt(uuid4(), clock), listed, "unknown")
    assert with_payments(waiting, scripted(listed), final=True).sessions[0].payment_state == "paid"
    # and a report that counts says what it says
    counted = scripted(*paid("m"))
    assert with_payments(refused, counted, final=True).sessions[0].payment_state == "paid"


async def test_a_paid_call_whose_report_names_nothing_is_not_delivered_at_no_cost(
    make_engine: EngineFactory, alice: ActorContext, transport: Any
) -> None:
    """Found by John in review of #316. A transport of a builder's own pays, and reports a session with no
    manifest, no id and no counts. The contract reads that as paid, and the recorder dropped it: a paid
    attempt with no session, which a job that succeeded turned into a delivery at no cost."""
    transport.steps[:] = [scripted(PaymentReport(manifest_id=""))]
    engine = await make_engine()
    await allot(engine, alice)
    job = (await engine.jobs.run(alice, REQUEST)).job
    assert job.state == "succeeded" and recorded(job) == [[(None, "paid", None, None)]]
    stored = await engine.store.get_job(job.id)
    assert stored is not None and stored.attempts[0].sessions == job.attempts[0].sessions
    cost = await engine.costs.for_job(alice, job.id)
    assert [each.cost_class for each in cost.attempts] == ["uncertain"]  # a charge that nothing can find
    assert cost.billable.fee_eth == 0 and engine.health().payments_without_id == 1


def test_a_report_that_names_nothing_on_a_call_that_did_not_pay_is_nothing(clock: FixedClock) -> None:
    from uuid import uuid4

    from livepeer_builder.services.evidence import with_payments
    from tests.store.conftest import make_attempt

    unpaid = scripted(PaymentReport(manifest_id="")).model_copy(update={"payment_sent": False})
    for final in (False, True):
        attempt = with_payments(make_attempt(uuid4(), clock), unpaid, final=final)
        assert attempt.sessions == () and not attempt.payment_sent


def test_a_renewal_that_ends_while_a_paid_call_is_closed_is_counted_once(clock: FixedClock) -> None:
    """Found by John in review of #316. The error of a paid 503 is made while a renewal is on its way: one
    answered, and one that may be a charge. Closed, the call reports two answered. Each counter's greatest
    value gave two and one: a signing counted twice, and a cost that waited five minutes with both its
    charges stored."""
    from uuid import uuid4

    from livepeer_builder.services.cost_classes import waits
    from livepeer_builder.services.evidence import with_payments
    from tests.store.conftest import make_attempt

    def said(answered: int | None, unanswered: int | None) -> Any:
        report = PaymentReport(
            manifest_id="m", payment_session_id="ps-1", answered=answered, unanswered=unanswered
        )
        return scripted(report)

    def counts_after(*reports: Any) -> tuple[int | None, int | None]:
        attempt = make_attempt(uuid4(), clock)
        for report in reports:
            attempt = with_payments(attempt, report, final=True)
        [session] = attempt.sessions
        return session.answered, session.unanswered

    assert counts_after(said(1, 1), said(2, 0)) == (2, 0)
    assert counts_after(said(2, 0), said(1, 1)) == (2, 0)  # whichever is read first
    assert counts_after(said(1, 0), said(1, 1)) == (1, 1)  # one more signing, with no answer
    assert counts_after(said(1, 1), said(1, 1), said(3, 0)) == (3, 0)
    assert counts_after(said(2, None), said(1, 1)) == (2, 1)  # a count that is not said: each as before
    attempt = with_payments(
        with_payments(make_attempt(uuid4(), clock), said(1, 1), final=True), said(2, 0), final=True
    )
    [session] = attempt.sessions
    assert not waits(session, 2) and waits(session, 1)  # final as soon as both charges are in
