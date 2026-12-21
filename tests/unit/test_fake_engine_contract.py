"""FakeEngine and the real engine honor the same actor-API contract (livepeer_builder.api.ActorApi).

Each test runs against ``FakeEngine``, against a real engine from ``make_engine``, scripted to the same
outcome, and against that engine over REST (``tests/unit/rest_client.py``, ISS-29): when a case passes on
all three, application unit tests written against the fake mean the same thing against the engine, and
REST answers as the facade does. The cases REST has no form of run on the first two (``facade_side``).
"""

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncIterable, AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest

from livepeer_builder import (
    ActorApi,
    ActorContext,
    EngineSupply,
    Job,
    JobFailed,
    JobRequest,
    JobStreamApi,
    Money,
    OperationConflict,
    OperationExists,
    OperationInProgress,
)
from livepeer_builder.contracts import AllotRequest, AttemptOutcome, FailureKind, Fees, PaymentReason
from livepeer_builder.errors import AccessDenied, InvalidRequest, NotFound, RunnerCallError
from livepeer_builder.protocols import Authenticator
from livepeer_builder.testing import (
    Fails,
    FakeEngine,
    Reply,
    ScriptedStreamTransport,
    ScriptedTransport,
    StreamScript,
    make_engine,
    runner,
)
from livepeer_builder.utils import utc
from tests.unit.rest_client import ActorFromHeader, over_rest

APP, OTHER, NONE = "example/echo", "example/other", "example/nobody"  # no runner serves NONE
ALICE = ActorContext(
    actor_id="alice", permissions=frozenset({"discover", "jobs.run", "jobs.read", "costs.read"})
)
ADMIN = ActorContext(actor_id="operator", credential_kind="clearinghouse_admin")
BOB = ALICE.model_copy(update={"actor_id": "bob"})
RUNNERS = (runner(APP, url="https://orch.example/r1"), runner(OTHER, url="https://orch.example/r2"))

Side = Callable[..., AbstractAsyncContextManager[ActorApi]]
# A runner error as the engine's transport raises it (attempt outcome, paid), and as FakeEngine scripts it.
RunnerError = tuple[AttemptOutcome, bool]
FAILURE_KINDS: dict[str, FailureKind] = {
    "timeout": "timeout",
    "unreachable": "unreachable",
    "refused": "refused",
}


@asynccontextmanager
async def fake(
    *,
    fails: bool = False,
    chunks: tuple[bytes, ...] | None = None,
    data: dict[str, Any] | None = None,
    fails_mid_stream: bool = False,
    paid: bool = False,
    status: int = 500,  # the runner's own status when it fails: a 4xx is runner_rejected
    error: RunnerError | None = None,
    payment: PaymentReason | None = None,
    content_type: str | None = None,
    not_stored: bytes | None = None,
) -> AsyncIterator[ActorApi]:
    cut = Fails(message="cut", status_code=None)  # a runner error after the first byte, no status of its own
    script: tuple[bytes | Fails, ...] = (*(chunks or ()), *((cut,) if fails_mid_stream else ()))
    rejected: FailureKind = "runner_rejected" if status < 500 else "runner_error"
    failed = Fails(kind=rejected, status_code=status, payment_sent=paid, body="trace" if paid else None)
    if error is not None:
        failed = Fails(kind=FAILURE_KINDS[error[0]], status_code=None, payment_sent=error[1])
    if payment is not None:  # a payment failure as the engine reports it (D58)
        kind: FailureKind = "payment_unknown" if payment == "signer_unknown" else "payment"
        failed = Fails(kind=kind, reason=payment, status_code=None)
    reply: Reply | Fails = failed if fails or error or payment else Reply(chunks=script, data=data)
    if isinstance(reply, Reply) and data is not None:  # as the real side: the content is the data's JSON
        reply = Reply(content=json.dumps(data).encode(), chunks=script, data=data)
    if content_type is not None:  # the type the runner sent, which a header may not be able to hold
        reply = Reply(content_type=content_type)
    if not_stored is not None:  # an async job's answer, paid for, that the engine did not keep (ISS-26)
        reply = Fails(kind="result_not_stored", body=not_stored.decode())
    replies = {(APP, ""): reply, (NONE, ""): Fails(kind="no_offering", status_code=None)}
    yield FakeEngine(replies=replies, runners=RUNNERS, streaming=chunks is not None)


@asynccontextmanager
async def real(
    *,
    fails: bool = False,
    chunks: tuple[bytes, ...] | None = None,
    data: dict[str, Any] | None = None,
    fails_mid_stream: bool = False,
    paid: bool = False,
    status: int = 500,  # the runner's own status when it fails: a 4xx is runner_rejected
    error: RunnerError | None = None,
    payment: PaymentReason | None = None,
    content_type: str | None = None,
    not_stored: bytes | None = None,
    authenticators: tuple[Authenticator, ...] = (),
) -> AsyncIterator[ActorApi]:
    transport: ScriptedTransport
    settings: dict[str, Any] = {}
    if not_stored is not None:  # one byte more than the engine stores
        settings["async_result_max_bytes"] = len(not_stored) - 1
        transport = ScriptedTransport([ScriptedTransport.ok(not_stored)])
    elif content_type is not None:
        typed = ScriptedTransport.ok().model_copy(update={"content_type": content_type})
        transport = ScriptedTransport([typed, typed])
    elif payment is not None:  # what the Live Runner transport raises for each reason (D58)
        unknown = payment == "signer_unknown"
        reason = None if unknown else payment
        refusal = RunnerCallError("payment", "m", payment_sent=False, payment_unknown=unknown, reason=reason)
        transport = ScriptedTransport([refusal] * 2)
    elif error is not None:
        transport = ScriptedTransport(
            [RunnerCallError(error[0], "boom", payment_sent=error[1])] * 2
        )  # a repeat
    elif chunks is not None:
        broken = [RunnerCallError("http", "cut", payment_sent=True)] if fails_mid_stream else []
        transport = ScriptedStreamTransport(opens=[StreamScript(events=[*chunks, *broken])])
    elif fails:
        error = RunnerCallError(
            "http", "boom", payment_sent=paid, status_code=status, body="trace" if paid else None
        )
        transport = ScriptedTransport([error])
    elif data is not None:  # the SDK parsed the body: data is set and content is its JSON
        body = json.dumps(data).encode()
        transport = ScriptedTransport([ScriptedTransport.ok(body).model_copy(update={"data": data})])
    else:
        transport = ScriptedTransport([ScriptedTransport.ok(), ScriptedTransport.ok()])
    supply = EngineSupply(transport=transport, authenticators=authenticators)
    async with make_engine(runners=RUNNERS, supply=supply, **settings) as engine:
        amount = Money(amount=Decimal("5"), currency="USD")
        request = AllotRequest(
            operation_ref="allot:default:alice",
            tenant_id="default",
            actor_id="alice",
            amount=amount,
        )
        await engine.payments.allot(ADMIN, request)
        yield engine


@asynccontextmanager
async def rest(**case: Any) -> AsyncIterator[ActorApi]:
    """The real engine of ``case``, as REST serves it (ISS-29): its third side."""
    async with real(**case, authenticators=(ActorFromHeader(),)) as engine, over_rest(engine) as served:
        yield served  # type: ignore[misc]


async def collect(stream: AsyncIterable[bytes], into: list[bytes]) -> None:
    async for chunk in stream:
        into.append(chunk)


@pytest.fixture(params=[fake, real, rest], ids=["fake", "real", "rest"])
def side(request: pytest.FixtureRequest) -> Side:
    return request.param  # type: ignore[no-any-return]


@pytest.fixture(params=[fake, real], ids=["fake", "real"])
def facade_side(request: pytest.FixtureRequest) -> Side:
    """The facade's two sides alone, for a case REST has no form of: a synchronous member, the lifecycle,
    a stream's chunk boundaries or its in-process controls (``complete``, the settle window). httpx's ASGI
    transport hands a streamed body over whole, and no stream over TCP promises its chunk boundaries."""
    return request.param  # type: ignore[no-any-return]


async def test_run_returns_a_succeeded_result(side: Side) -> None:
    async with side() as engine:
        result = await engine.jobs.run(ALICE, JobRequest(app=APP))
    assert result.job.state == "succeeded" and result.status_code == 200


async def test_a_failed_run_raises_job_failed(side: Side) -> None:
    async with side(fails=True) as engine:
        with pytest.raises(JobFailed) as failed:
            await engine.jobs.run(ALICE, JobRequest(app=APP))
    assert failed.value.job.state == "failed" and failed.value.job.failure is not None


async def test_get_and_list_return_the_job(side: Side) -> None:
    async with side() as engine:
        job = (await engine.jobs.run(ALICE, JobRequest(app=APP))).job
        assert (await engine.jobs.get(ALICE, job.id)).id == job.id
        assert [listed.id for listed in await engine.jobs.list_jobs(ALICE)] == [job.id]
        with pytest.raises(NotFound):
            await engine.jobs.get(ALICE, uuid4())


async def test_a_missing_permission_is_access_denied_before_any_lookup(side: Side) -> None:
    def without(permission: str) -> ActorContext:
        return ALICE.model_copy(update={"permissions": ALICE.permissions - {permission}})

    async with side() as engine:
        job = (await engine.jobs.run(ALICE, JobRequest(app=APP))).job
        for job_id in (job.id, uuid4()):  # D44: the same answer whether or not the job exists
            with pytest.raises(AccessDenied):
                await engine.jobs.get(without("jobs.read"), job_id)
            with pytest.raises(AccessDenied):
                await engine.jobs.report_usage(without("jobs.run"), job_id, {"tokens": 1})
            with pytest.raises(AccessDenied):
                await engine.costs.for_job(without("costs.read"), job_id)
        with pytest.raises(AccessDenied):
            await engine.jobs.list_jobs(without("jobs.read"))


async def test_cost_reads_and_discovery_need_their_permission_too(side: Side) -> None:
    """Summary, allowance and runners answer AccessDenied without the permission, on both sides, before
    anything is looked up (#48 review). Offerings are public (#5): no actor to check. ``runners`` is
    synchronous, so the REST side asks the engine in process: the access sweep covers GET /v1/runners
    (``tests/unit/test_http_routes.py``)."""
    no_costs = ALICE.model_copy(update={"permissions": ALICE.permissions - {"costs.read"}})
    no_discover = ALICE.model_copy(update={"permissions": ALICE.permissions - {"discover"}})
    async with side() as engine:
        with pytest.raises(AccessDenied):
            await engine.costs.summary(
                no_costs, datetime(2026, 1, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC)
            )
        with pytest.raises(AccessDenied):
            await engine.payments.allowance(no_costs)
        with pytest.raises(AccessDenied):
            engine.discovery.runners(no_discover, APP)


async def test_a_summary_with_no_start_that_ends_in_the_first_30_days_of_year_1_is_refused(
    side: Side,
) -> None:
    """Its start, 30 days before ``end``, is a time no datetime holds: the subtraction raised
    ``OverflowError`` (#158). An ``end`` with no offset is read the same way."""
    async with side() as engine:
        for end in (datetime(1, 1, 15, tzinfo=UTC), datetime(1, 1, 30, 23, 59, 59), datetime.min):
            with pytest.raises(InvalidRequest, match="end: must be 0001-01-31T00:00:00Z or later"):
                await engine.costs.summary(ALICE, None, end)
        first = await engine.costs.summary(ALICE, None, datetime(1, 1, 31, tzinfo=UTC))
        stated = await engine.costs.summary(
            ALICE, datetime.min.replace(tzinfo=UTC), datetime(1, 1, 15, tzinfo=UTC)
        )
    assert (first.start, first.end) == (datetime.min.replace(tzinfo=UTC), datetime(1, 1, 31, tzinfo=UTC))
    assert stated.end == datetime(1, 1, 15, tzinfo=UTC)


async def test_a_default_summary_window_is_judged_by_the_instant_of_end_whatever_its_offset(
    side: Side,
) -> None:
    """Review of #187: the window was measured in ``end``'s own offset. ``0001-01-31T00:00+01:00`` passed,
    and its start, ``0001-01-01T00:00+01:00``, is before year 1 in UTC: an ``OverflowError`` where the
    window is normalized. ``0001-01-30T20:00-05:00`` is ``0001-01-31T01:00Z`` and was refused."""
    ahead, behind = timezone(timedelta(hours=1)), timezone(timedelta(hours=-5))
    year_0 = "end: must be 0001-01-31T00:00:00Z or later"
    if side is rest:  # REST reads the query first: an instant in year 0 is refused there, in its own words
        year_0 = "must be a time from year 1 to year 9999 in UTC"
    async with side() as engine:
        with pytest.raises(InvalidRequest, match="end: must be 0001-01-31T00:00:00Z or later"):
            await engine.costs.summary(ALICE, None, datetime(1, 1, 31, tzinfo=ahead))
        with pytest.raises(InvalidRequest, match=year_0):
            await engine.costs.summary(ALICE, None, datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=14))))
        late_enough = await engine.costs.summary(ALICE, None, datetime(1, 1, 30, 20, tzinfo=behind))
        first = await engine.costs.summary(ALICE, None, datetime(1, 1, 31, 1, tzinfo=ahead))
    assert (late_enough.start, late_enough.end) == (
        datetime(1, 1, 1, 1, tzinfo=UTC),
        datetime(1, 1, 31, 1, tzinfo=UTC),
    )
    assert (first.start, first.end) == (datetime.min.replace(tzinfo=UTC), datetime(1, 1, 31, tzinfo=UTC))


class NewYork2026(tzinfo):
    """New York's wall clock in 2026, with no time zone database: summer time from 8 March to 1 November."""

    def utcoffset(self, dt: datetime | None) -> timedelta:
        assert dt is not None
        summer = datetime(2026, 3, 8, 2) <= dt.replace(tzinfo=None) < datetime(2026, 11, 1, 2)
        return timedelta(hours=-4 if summer else -5)

    def dst(self, dt: datetime | None) -> timedelta:
        return self.utcoffset(dt) + timedelta(hours=5)

    def tzname(self, dt: datetime | None) -> str:
        return "New York"


async def test_a_default_summary_window_is_thirty_days_of_time_across_a_clock_change(side: Side) -> None:
    """The start was taken 30 days back on ``end``'s own wall clock (John, #187 review). Noon on 1 April
    2026 in New York is 16:00 UTC, and 30 days of wall time before it is noon on 2 March, in winter time:
    17:00 UTC. The same instant given in UTC started at 16:00, so the first window left an hour of jobs
    out. The window is 30 days of time, whichever zone names its end."""
    new_york = datetime(2026, 4, 1, 12, tzinfo=NewYork2026())
    same_instant = new_york.astimezone(UTC)
    autumn = datetime(2026, 11, 20, 12, tzinfo=NewYork2026())  # the clock went back on 1 November
    async with side() as engine:
        local = await engine.costs.summary(ALICE, None, new_york)
        utc = await engine.costs.summary(ALICE, None, same_instant)
        back = await engine.costs.summary(ALICE, None, autumn)
    assert same_instant == datetime(2026, 4, 1, 16, tzinfo=UTC)
    assert local.start == utc.start == datetime(2026, 3, 2, 16, tzinfo=UTC)
    assert local.end - local.start == utc.end - utc.start == timedelta(days=30)
    assert back.end - back.start == timedelta(days=30)
    assert back.start == datetime(2026, 10, 21, 17, tzinfo=UTC)  # 17:00 UTC is noon in winter time


class NoOffset(tzinfo):
    """A ``tzinfo`` that names no offset: Python reads a datetime that carries it as naive."""

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, dt: datetime | None) -> str | None:
        return None


async def test_a_default_summary_window_reads_an_end_whose_tzinfo_names_no_offset_as_naive(
    side: Side,
) -> None:
    """Such an ``end`` is naive to Python, whatever ``tzinfo`` it carries. Judged by ``tzinfo is None``
    it was measured from an aware first instant, and the subtraction raised ``TypeError``, for an input
    the summary took before #158 (John, #187 review)."""
    async with side() as engine:
        late = await engine.costs.summary(ALICE, None, datetime(2026, 11, 23, 12, tzinfo=NoOffset()))
        with pytest.raises(InvalidRequest, match="end: must be 0001-01-31T00:00:00Z or later"):
            await engine.costs.summary(ALICE, None, datetime(1, 1, 15, tzinfo=NoOffset()))
    assert late.end - late.start == timedelta(days=30)


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="changing the process timezone requires Unix tzset")
@pytest.mark.parametrize("given", ["end alone", "start and end"])
async def test_a_window_whose_tzinfo_names_no_offset_is_utc_on_a_host_in_another_zone(
    side: Side, monkeypatch: pytest.MonkeyPatch, given: str
) -> None:
    """A datetime whose ``tzinfo`` names no offset is naive to Python, and a time with no offset is UTC
    to the facade. Told apart by ``tzinfo is None``, such a bound was read in the host's own zone: five hours
    behind UTC, a window meant to end an hour before a job reached four hours past it, and the job's cost
    was in the summary (John, #187 review). Both bounds are checked, by a job on each side of each."""
    monkeypatch.setenv("TZ", "EST5")  # five hours behind UTC, all year
    time.tzset()
    try:
        async with side() as engine:
            ran = await engine.jobs.run(ALICE, JobRequest(app=APP))
            created = utc(ran.job.created_at)

            def wall(instant: datetime) -> datetime:
                """``instant``'s UTC wall time, carried by a ``tzinfo`` that names no offset."""
                return instant.replace(tzinfo=NoOffset())

            early = None if given == "end alone" else wall(created - timedelta(hours=2))
            ends_before = await engine.costs.summary(ALICE, early, wall(created - timedelta(hours=1)))
            ends_after = await engine.costs.summary(ALICE, early, wall(created + timedelta(hours=1)))
            starts_after = await engine.costs.summary(
                ALICE, wall(created + timedelta(minutes=1)), wall(created + timedelta(hours=1))
            )
    finally:
        monkeypatch.undo()
        time.tzset()
    assert ends_before.jobs_pending == 0, "a window that ended before the job holds it"
    assert ends_after.jobs_pending == 1
    assert starts_after.jobs_pending == 0, "a window that started after the job holds it"
    if given == "end alone":
        assert utc(ends_after.end) - utc(ends_after.start) == timedelta(days=30)


def test_a_time_with_no_offset_is_utc_whatever_tzinfo_it_carries() -> None:
    noon = datetime(2026, 11, 23, 12)
    assert utc(noon) == utc(noon.replace(tzinfo=NoOffset())) == datetime(2026, 11, 23, 12, tzinfo=UTC)
    assert utc(noon.replace(tzinfo=timezone(timedelta(hours=-5)))) == datetime(2026, 11, 23, 17, tzinfo=UTC)


async def test_the_summary_counts_the_jobs_run_by_class_and_by_app(side: Side) -> None:
    """Before any usage arrives a paid job is pending on both sides, and ``by_app`` names each app it
    ran with the same fees (D60). The window and the scope are the engine's."""
    window = (datetime(2000, 1, 1, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC))
    nothing_yet = Fees(fee_eth=Decimal(0), fee_usd=Decimal(0), row_count=0)
    async with side() as engine:
        await engine.jobs.run(ALICE, JobRequest(app=APP))
        await engine.jobs.run(ALICE, JobRequest(app=OTHER))
        summary = await engine.costs.summary(ALICE, *window)
        everyone = await engine.costs.summary(ADMIN, *window, actor_id="alice")
        none_for_bob = await engine.costs.summary(BOB, *window)
        before = await engine.costs.summary(ALICE, window[0], datetime(2001, 1, 1, tzinfo=UTC))
    assert (
        summary.by_app == everyone.by_app == {APP: {"pending": nothing_yet}, OTHER: {"pending": nothing_yet}}
    )
    assert (summary.jobs_with_cost, summary.jobs_pending) == (0, 2)
    assert summary.by_class["pending"] == nothing_yet
    assert (none_for_bob.by_app, none_for_bob.jobs_pending) == ({}, 0)
    assert (before.by_app, before.jobs_pending) == ({}, 0)


async def test_the_summary_reads_a_window_with_no_offset_as_utc(side: Side) -> None:
    """The facade takes a ``start`` or ``end`` with no offset, and the store reads it as UTC. The fake must
    not answer that query with a ``TypeError``. REST refuses such a time (T25), so its side sends UTC's."""
    async with side() as engine:
        await engine.jobs.run(ALICE, JobRequest(app=APP))
        summary = await engine.costs.summary(ALICE, datetime(2000, 1, 1), datetime(2100, 1, 1))
        before = await engine.costs.summary(ALICE, datetime(2000, 1, 1), datetime(2001, 1, 1))
    assert (summary.jobs_pending, before.jobs_pending) == (1, 0)


async def test_an_auditor_reads_every_actor_and_runs_nothing(side: Side) -> None:
    auditor = ActorContext(actor_id="dashboard", credential_kind="auditor")
    async with side() as engine:
        job = (await engine.jobs.run(ALICE, JobRequest(app=APP))).job
        assert [listed.id for listed in await engine.jobs.list_jobs(auditor)] == [job.id]
        assert (await engine.jobs.get(auditor, job.id)).id == job.id
        with pytest.raises(AccessDenied):
            await engine.jobs.run(auditor, JobRequest(app=APP))


async def test_another_actors_job_is_not_found(side: Side) -> None:
    async with side() as engine:
        job = (await engine.jobs.run(ALICE, JobRequest(app=APP))).job
        with pytest.raises(NotFound):
            await engine.jobs.get(BOB, job.id)
        with pytest.raises(NotFound):
            await engine.jobs.report_usage(BOB, job.id, {"tokens": 1})
        with pytest.raises(NotFound):
            await engine.costs.for_job(BOB, job.id)
        assert await engine.jobs.list_jobs(BOB) == []


async def test_a_usage_report_needs_jobs_run_only_and_an_admin_lists_every_actor(side: Side) -> None:
    async with side() as engine:
        job = (await engine.jobs.run(ALICE, JobRequest(app=APP))).job
        runner_only = ALICE.model_copy(update={"permissions": frozenset({"jobs.run"})})
        await engine.jobs.report_usage(runner_only, job.id, {"tokens": 1})
        assert [listed.id for listed in await engine.jobs.list_jobs(ADMIN)] == [job.id]


async def test_usage_is_stored_once_and_a_repeat_is_answered_by_its_quantities(side: Side) -> None:
    """#115 C20, as docs/contracts/engine.md has it: the usage is on the job, the same quantities again get
    the stored usage back, and any other report is refused with the stored usage left as it is."""
    async with side() as engine:
        job = (await engine.jobs.run(ALICE, JobRequest(app=APP))).job
        with pytest.raises(InvalidRequest, match="at least one non-negative quantity"):
            await engine.jobs.report_usage(ALICE, job.id, {})
        reported = await engine.jobs.report_usage(ALICE, job.id, {"tokens": 3})
        assert reported.usage is not None
        assert (reported.usage.quantities, reported.usage.source) == ({"tokens": 3}, "app_reported")
        assert (await engine.jobs.get(ALICE, job.id)).usage == reported.usage
        assert await engine.jobs.report_usage(ALICE, job.id, {"tokens": 3}) == reported
        for other in ({"tokens": 9}, {}, {"tokens": 3, "seconds": 0}):
            with pytest.raises(InvalidRequest, match="usage was already reported"):
                await engine.jobs.report_usage(ALICE, job.id, other)
        assert (await engine.jobs.get(ALICE, job.id)).usage == reported.usage


async def test_cost_of_an_unknown_job_is_not_found(side: Side) -> None:
    async with side() as engine:
        with pytest.raises(NotFound):
            await engine.costs.for_job(ALICE, uuid4())


async def test_candidates_are_filtered_by_app(facade_side: Side) -> None:
    async with facade_side() as engine:
        assert [r.url for r in engine.discovery.candidates(APP)] == ["https://orch.example/r1"]


async def test_streaming_is_absent_without_a_streaming_transport(facade_side: Side) -> None:
    async with facade_side() as engine:
        assert engine.jobs.streaming is None


async def test_streaming_yields_the_chunks(facade_side: Side) -> None:
    async with facade_side(chunks=(b"a", b"b")) as engine:
        streaming = engine.jobs.streaming
        assert streaming is not None
        stream = await streaming.stream(ALICE, JobRequest(app=APP))
        received = [chunk async for chunk in stream]
        await stream.aclose()
    assert received == [b"a", b"b"] and stream.status_code == 200


async def test_health_is_ready_after_a_discovery_snapshot(facade_side: Side) -> None:
    async with facade_side() as engine:
        assert engine.health().ready


async def test_a_second_start_on_a_running_engine_is_refused(facade_side: Side) -> None:
    """#113 C27: an application that starts its engine twice hears of it from the fake too."""
    async with facade_side() as engine:
        await engine.start()
        # The refusal names the way out for whoever serves an engine they started (review of #140).
        with pytest.raises(RuntimeError, match=r"engine is already started.*manage_lifecycle=False"):
            await engine.start()
        assert engine.health().ready  # the running engine carries on
        await engine.stop()
        with pytest.raises(RuntimeError, match="engine is stopped"):
            await engine.start()


async def test_run_returns_the_parsed_body_as_data(side: Side) -> None:
    async with side(data={"answer": 42}) as engine:
        result = await engine.jobs.run(ALICE, JobRequest(app=APP))
    assert result.data == {"answer": 42}


async def test_a_run_records_the_attempt_on_the_runner_it_used(side: Side) -> None:
    async with side() as engine:
        attempt = (await engine.jobs.run(ALICE, JobRequest(app=APP))).job.attempts[-1]
    assert (attempt.runner_url, attempt.orchestrator_url) == (
        "https://orch.example/r1",
        "https://orch.example",
    )
    assert attempt.outcome == "succeeded" and attempt.payment_sent and attempt.status_code == 200


async def test_a_succeeded_run_records_a_result_of_the_body(side: Side) -> None:
    async with side() as engine:
        result = await engine.jobs.run(ALICE, JobRequest(app=APP))
        stored = await engine.jobs.get(ALICE, result.job.id)
    for job in (result.job, stored):
        assert job.result is not None
        assert (job.result.size_bytes, job.result.sha256) == (
            len(result.content),
            hashlib.sha256(result.content).hexdigest(),
        )


async def test_a_failure_mid_stream_raises_job_failed_after_the_earlier_chunks(facade_side: Side) -> None:
    async with facade_side(chunks=(b"a",), fails_mid_stream=True) as engine:
        streaming = engine.jobs.streaming
        assert streaming is not None
        stream = await streaming.stream(ALICE, JobRequest(app=APP))
        received: list[bytes] = []
        with pytest.raises(JobFailed) as failed:
            await collect(stream, received)
        await stream.aclose()
    assert received == [b"a"]
    job = failed.value.job  # paid before it broke, so the cost is uncertain until usage settles it
    assert job.state == "uncertain" and job.failure is not None and job.failure.payment_sent
    assert (job.failure.kind, job.failure.status_code) == ("runner_error", None)
    assert (job.attempts[-1].outcome, job.attempts[-1].status_code) == ("http", 200)  # the stream's status
    assert (job.category, job.recovery) == ("execution", "check")


@pytest.mark.parametrize("path", ["run", "../run", "a//b"])
async def test_a_path_with_no_leading_slash_is_an_invalid_request_after_the_permission_check(
    facade_side: Side, path: str
) -> None:
    """#113, C3: the engine refuses every such path with one answer, before anything is written."""
    request = JobRequest(app=APP, path=path, operation_ref="op-1")
    no_run = ALICE.model_copy(update={"permissions": ALICE.permissions - {"jobs.run"}})
    async with facade_side(chunks=(b"a",)) as engine:
        streaming = engine.jobs.streaming
        assert streaming is not None
        with pytest.raises(InvalidRequest, match="path must start with '/'"):
            await engine.jobs.run(ALICE, request)
        with pytest.raises(InvalidRequest, match="path must start with '/'"):
            await streaming.stream(ALICE, request)
        with pytest.raises(AccessDenied):
            await engine.jobs.run(no_run, request)
        assert await engine.jobs.list_jobs(ALICE) == []  # no job, so the reference is still free


async def test_a_repeated_operation_ref_raises_operation_exists_or_conflict(side: Side) -> None:
    async with side() as engine:
        first = (await engine.jobs.run(ALICE, JobRequest(app=APP, operation_ref="op-1"))).job
        with pytest.raises(OperationExists) as exists:
            await engine.jobs.run(ALICE, JobRequest(app=APP, operation_ref="op-1"))
        with pytest.raises(OperationConflict) as conflict:
            await engine.jobs.run(ALICE, JobRequest(app=APP, path="/other", operation_ref="op-1"))
    assert exists.value.job.id == first.id and conflict.value.job.id == first.id


@pytest.mark.parametrize(
    ("error", "again"),
    [
        (("refused", False), "dispatched"),  # every runner refused before the app ran (D57)
        (("unreachable", False), "exists"),  # may have run (Q2)
        (("timeout", False), "exists"),
        (("timeout", True), "exists"),  # uncertain
    ],
)
async def test_a_repeat_after_a_failure_dispatches_again_only_if_it_never_reached_a_runner(
    side: Side, error: RunnerError, again: str
) -> None:
    async with side(error=error) as engine:
        with pytest.raises(JobFailed) as first:
            await engine.jobs.run(ALICE, JobRequest(app=APP, operation_ref="op-1"))
        with pytest.raises((JobFailed, OperationExists)) as repeat:
            await engine.jobs.run(ALICE, JobRequest(app=APP, operation_ref="op-1"))
    if again == "dispatched":  # scripted to fail the same way, so the new job fails too
        assert type(repeat.value) is JobFailed and repeat.value.job.id != first.value.job.id
    else:
        assert type(repeat.value) is OperationExists and repeat.value.job.id == first.value.job.id


async def test_a_repeat_after_a_failure_before_dispatch_dispatches_again(side: Side) -> None:
    async with side() as engine:
        with pytest.raises(JobFailed) as first:
            await engine.jobs.run(ALICE, JobRequest(app=NONE, operation_ref="op-1"))
        with pytest.raises(JobFailed) as repeat:
            await engine.jobs.run(ALICE, JobRequest(app=NONE, operation_ref="op-1"))
    assert repeat.value.job.id != first.value.job.id


async def test_a_repeat_while_a_stream_is_open_is_in_progress(facade_side: Side) -> None:
    async with facade_side(chunks=(b"a",)) as engine:
        assert engine.jobs.streaming is not None
        stream = await engine.jobs.streaming.stream(ALICE, JobRequest(app=APP, operation_ref="op-1"))
        with pytest.raises(OperationInProgress) as running:
            await engine.jobs.streaming.stream(ALICE, JobRequest(app=APP, operation_ref="op-1"))
        assert running.value.job.id == stream.job.id and running.value.job.state == "running"
        assert [chunk async for chunk in stream] == [b"a"]
        with pytest.raises(OperationExists) as ran:
            await engine.jobs.streaming.stream(ALICE, JobRequest(app=APP, operation_ref="op-1"))
    assert type(ran.value) is OperationExists and ran.value.job.state == "succeeded"


async def test_a_paid_runner_error_fails_the_job_with_the_runner_s_words(side: Side) -> None:
    async with side(fails=True, paid=True) as engine:
        with pytest.raises(JobFailed) as failed:
            await engine.jobs.run(ALICE, JobRequest(app=APP))
    job = failed.value.job  # paid, so no failover: the job fails on this runner
    assert job.state == "failed" and job.failure is not None
    assert (job.failure.payment_sent, job.failure.body, job.failure.status_code) == (True, "trace", 500)
    assert job.attempts[-1].payment_sent and job.attempts[-1].outcome == "http"


async def test_reading_a_stream_to_the_end_succeeds_with_a_result_of_the_bytes_read(
    facade_side: Side,
) -> None:
    async with facade_side(chunks=(b"a", b"bc")) as engine:
        streaming = engine.jobs.streaming
        assert streaming is not None
        async with await streaming.stream(ALICE, JobRequest(app=APP)) as stream:
            received = [chunk async for chunk in stream]
        job = await engine.jobs.get(ALICE, stream.job.id)
    assert received == [b"a", b"bc"] and stream.finished and stream.job.state == "succeeded"
    assert job.state == "succeeded" and job.result is not None
    assert (job.result.size_bytes, job.result.sha256) == (3, hashlib.sha256(b"abc").hexdigest())
    assert (job.attempts[-1].outcome, job.attempts[-1].status_code) == ("succeeded", 200)


async def test_complete_succeeds_with_the_bytes_read_so_far(facade_side: Side) -> None:
    async with facade_side(chunks=(b"a", b"bc")) as engine:
        streaming = engine.jobs.streaming
        assert streaming is not None
        async with await streaming.stream(ALICE, JobRequest(app=APP)) as stream:
            chunks = aiter(stream)
            assert await anext(chunks) == b"a"
            await stream.complete()  # the caller has what it needs (D38)
        job = await engine.jobs.get(ALICE, stream.job.id)
    assert job.state == "succeeded" and job.result is not None and job.result.size_bytes == 1


async def test_closing_a_paid_stream_early_abandons_it(facade_side: Side) -> None:
    async with facade_side(chunks=(b"a", b"bc")) as engine:
        streaming = engine.jobs.streaming
        assert streaming is not None
        stream = await streaming.stream(ALICE, JobRequest(app=APP))
        chunks = aiter(stream)
        assert await anext(chunks) == b"a"
        await stream.aclose()
        await stream.complete()  # too late: the stream already ended
        job = await engine.jobs.get(ALICE, stream.job.id)
    assert stream.finished and job.state == "uncertain" and job.result is None  # paid, so not "failed"
    assert job.failure is not None and (job.failure.kind, job.failure.payment_sent) == ("abandoned", True)
    assert job.attempts[-1].outcome == "abandoned"
    assert (job.category, job.recovery) == ("execution", "check")


async def test_usage_can_be_reported_for_a_finished_stream(side: Side) -> None:
    async with side(chunks=(b"a",)) as engine:
        streaming = engine.jobs.streaming
        assert streaming is not None
        async with await streaming.stream(ALICE, JobRequest(app=APP)) as stream:
            _ = [chunk async for chunk in stream]
        await engine.jobs.report_usage(ALICE, stream.job.id, {"prompt_tokens": 1})


@pytest.mark.parametrize(
    ("error", "state"),
    [
        (("timeout", True), "uncertain"),  # paid, and the runner may have run: the cost is not known
        (("unreachable", True), "uncertain"),
        (("unreachable", False), "failed"),  # nothing paid; with one runner there is nowhere to fail over
        (("refused", False), "failed"),
    ],
)
async def test_a_runner_error_records_its_kind_and_settles_the_job(
    side: Side, error: RunnerError, state: str
) -> None:
    async with side(error=error) as engine:
        with pytest.raises(JobFailed) as failed:
            await engine.jobs.run(ALICE, JobRequest(app=APP))
    job = failed.value.job
    assert job.state == state and job.failure is not None and job.failure.kind == error[0]
    assert (job.attempts[-1].outcome, job.attempts[-1].payment_sent) == error


async def test_no_offering_fails_without_an_attempt(side: Side) -> None:
    async with side() as engine:
        with pytest.raises(JobFailed) as failed:
            await engine.jobs.run(ALICE, JobRequest(app=NONE))
    job = failed.value.job
    assert job.state == "failed" and job.failure is not None and job.failure.kind == "no_offering"
    assert job.attempts == ()


async def test_a_cancelled_stream_lets_the_runner_finish_within_the_settle_window(facade_side: Side) -> None:
    # A cancel (a task timeout, a server shutting the request down) is not the caller choosing to stop:
    # the engine waits LPB_STREAM_SETTLE_S for the runner, and a runner that finishes in time succeeds
    # (D38, D40). The scripted runner here has nothing left to wait for, so it finishes.
    async with facade_side(chunks=(b"a", b"bc")) as engine:
        streaming = engine.jobs.streaming
        assert streaming is not None
        read_one = asyncio.Event()
        opened: list[JobStreamApi] = []

        async def reader() -> None:
            async with await streaming.stream(ALICE, JobRequest(app=APP)) as stream:
                opened.append(stream)
                chunks = aiter(stream)  # held: a dropped iterator is the caller stopping (D40)
                assert await anext(chunks) == b"a"
                read_one.set()
                await asyncio.Event().wait()  # until cancelled

        task = asyncio.create_task(reader())
        await read_one.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        job = await ended(engine, opened[0].job.id)
    assert job.state == "succeeded" and job.result is not None and job.result.size_bytes == 3


async def ended(engine: ActorApi, job_id: UUID, within_s: float = 5.0) -> Job:
    """The job once its stream's ending is written (the engine writes it in a shielded task)."""
    async with asyncio.timeout(within_s):
        # The facade exposes no event for "ending written", so this polls under a deadline.
        while (job := await engine.jobs.get(ALICE, job_id)).state == "running":  # noqa: ASYNC110
            await asyncio.sleep(0.02)
    return job


async def test_a_disconnected_client_lets_the_runner_finish_within_the_settle_window(
    facade_side: Side,
) -> None:
    # An HTTP layer whose client went away calls disconnected(): the runner gets LPB_STREAM_SETTLE_S,
    # and one that finishes in time succeeds with everything it sent (D38, D40).
    async with facade_side(chunks=(b"a", b"bc")) as engine:
        streaming = engine.jobs.streaming
        assert streaming is not None
        stream = await streaming.stream(ALICE, JobRequest(app=APP))
        chunks = aiter(stream)
        assert await anext(chunks) == b"a"
        await stream.disconnected()
        await ended(engine, stream.job.id)
        await stream.aclose()  # too late: the stream already ended, so the success stands
        job = await engine.jobs.get(ALICE, stream.job.id)
    assert job.state == "succeeded" and job.result is not None and job.result.size_bytes == 3


async def test_a_runner_failure_inside_the_settle_window_ends_the_stream_uncertain(facade_side: Side) -> None:
    async with facade_side(chunks=(b"a",), fails_mid_stream=True) as engine:
        streaming = engine.jobs.streaming
        assert streaming is not None
        stream = await streaming.stream(ALICE, JobRequest(app=APP))
        chunks = aiter(stream)
        assert await anext(chunks) == b"a"
        await stream.disconnected()  # the runner's next event, inside the window, is its failure
        job = await ended(engine, stream.job.id)
    assert job.state == "uncertain" and job.failure is not None  # paid before it broke
    assert (job.failure.kind, job.failure.payment_sent, job.attempts[-1].outcome) == (
        "runner_error",
        True,
        "http",
    )


async def test_a_paid_job_costs_pending_until_its_usage_arrives(side: Side) -> None:
    # Missing evidence is never zero (ISS-17): a paid job with no usage yet reads pending, never none.
    async with side() as engine:
        job = (await engine.jobs.run(ALICE, JobRequest(app=APP))).job
        cost = await engine.costs.for_job(ALICE, job.id)
    assert cost.job_id == job.id and cost.status == "pending"
    assert [attempt.cost_class for attempt in cost.attempts] == ["pending"]


async def test_a_running_stream_costs_pending(facade_side: Side) -> None:
    """The facade's alone: httpx's ASGI transport has read the stream to its end before REST's answer
    starts, so over REST the job has ended, and a paid job with no usage costs pending too (Cursor, #235)."""
    async with facade_side(chunks=(b"a", b"bc")) as engine:
        streaming = engine.jobs.streaming
        assert streaming is not None
        stream = await streaming.stream(ALICE, JobRequest(app=APP))
        cost = await engine.costs.for_job(ALICE, stream.job.id)  # still running: it may still pay
        await stream.aclose()
    assert cost.status == "pending"


@pytest.mark.parametrize(
    ("reason", "kind", "state"),
    [
        ("not_authorized", "payment", "failed"),
        ("allowance_exhausted", "payment", "failed"),
        ("signer_unavailable", "payment", "failed"),
        ("signer_unknown", "payment_unknown", "uncertain"),  # the signer may have charged
    ],
)
async def test_a_payment_failure_carries_its_reason(side: Side, reason: str, kind: str, state: str) -> None:
    async with side(payment=reason) as engine:
        with pytest.raises(JobFailed) as failed:
            await engine.jobs.run(ALICE, JobRequest(app=APP))
    job = failed.value.job
    assert job.failure is not None and (job.state, job.failure.kind, job.failure.reason) == (
        state,
        kind,
        reason,
    )
    assert len(job.attempts) == 1 and not job.attempts[0].payment_sent  # the signer is every runner's


@pytest.mark.parametrize(
    ("case", "app", "expected"),
    [
        ({}, NONE, ("capacity", "retry")),  # no_offering
        ({"error": ("refused", False)}, APP, ("capacity", "retry")),
        ({"error": ("unreachable", False)}, APP, ("execution", "check")),
        ({"error": ("unreachable", True)}, APP, ("execution", "check")),
        ({"error": ("timeout", False)}, APP, ("execution", "check")),
        ({"error": ("timeout", True)}, APP, ("execution", "check")),
        ({"fails": True, "paid": True, "status": 422}, APP, ("validation", "fix_request")),  # a runner 4xx
        ({"fails": True}, APP, ("execution", "final")),  # a runner 5xx
        ({"fails": True, "paid": True}, APP, ("execution", "final")),
        ({"payment": "not_authorized"}, APP, ("payment", "admin")),
        ({"payment": "allowance_exhausted"}, APP, ("payment", "admin")),
        ({"payment": "signer_unavailable"}, APP, ("payment", "retry")),
        ({"payment": "signer_unknown"}, APP, ("payment", "check")),
    ],
)
async def test_a_failed_job_reads_the_same_category_and_recovery_on_every_side(
    side: Side, case: dict[str, Any], app: str, expected: tuple[str, str]
) -> None:
    """ISS-28: ``category`` and ``recovery`` are computed from the job's record, so the fake builds the
    record the engine does for each failure it can be scripted to."""
    async with side(**case) as engine:
        with pytest.raises(JobFailed) as failed:
            await engine.jobs.run(ALICE, JobRequest(app=app))
        job = await engine.jobs.get(ALICE, failed.value.job.id)
    assert (job.category, job.recovery) == expected


async def test_an_actor_no_allocation_pays_for_has_no_allowance_on_every_side(side: Side) -> None:
    """Review of #106: the fake answered ``NotProvisioned`` (402) where the engine answers ``NotFound``
    (404), so a consumer tested against the fake handled the wrong failure."""
    async with side() as engine:
        with pytest.raises(NotFound):
            await engine.payments.allowance(BOB)


async def test_stated_bounds_outside_the_years_utc_holds_are_invalid_requests(facade_side: Side) -> None:
    """Review of #106: a stated ``start``, or an ``end`` that is in year 10000 in UTC, skipped the window's
    check and overflowed where the window is normalized. REST refuses them while reading the query."""
    year_0 = datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=14)))  # 0000-12-31T10:00Z
    year_10000 = datetime(9999, 12, 31, 23, tzinfo=timezone(timedelta(hours=-5)))  # 10000-01-01T04:00Z
    async with facade_side() as engine:
        with pytest.raises(InvalidRequest, match="start: must be a time from year 1 to year 9999 in UTC"):
            await engine.costs.summary(ALICE, year_0, datetime(1, 2, 1, tzinfo=UTC))
        with pytest.raises(InvalidRequest, match="end: must be a time from year 1 to year 9999 in UTC"):
            await engine.costs.summary(ALICE, None, year_10000)
        with pytest.raises(InvalidRequest, match="end: must be a time from year 1 to year 9999 in UTC"):
            await engine.costs.summary(ALICE, datetime(2026, 1, 1, tzinfo=UTC), year_10000)
        with pytest.raises(InvalidRequest, match="end: must be 0001-01-31T00:00:00Z or later"):  # kept
            await engine.costs.summary(ALICE, None, datetime(1, 1, 15, tzinfo=UTC))
