"""ISS-46: the events feed (``engine.events``, ``GET /v1/events``; D75, docs/contracts/events.md).

The log itself, its order and its retention are in ``tests/store/test_event_log.py`` and
``test_event_feed_reads.py``; these are what a reader is answered.
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest

from livepeer_builder import BuilderEngine, EngineSupply
from livepeer_builder.contracts import (
    ActorContext,
    AllotRequest,
    EventPage,
    Job,
    JobCost,
    JobRequest,
    Money,
    SessionRequest,
)
from livepeer_builder.contracts.paging import job_cursor
from livepeer_builder.errors import (
    AccessDenied,
    CursorExpired,
    InvalidRequest,
    JobFailed,
    NotImplementedInMilestone,
    RunnerCallError,
)
from livepeer_builder.http import create_app
from livepeer_builder.store import SqlStore
from livepeer_builder.testing import (
    FakeUsageSource,
    FixedClock,
    MemorySecretStore,
    ScriptedReservation,
    ScriptedReservations,
    ScriptedTransport,
    paid,
)
from tests.conftest import EngineFactory, allot
from tests.unit.rest_client import ActorFromHeader, as_actor
from tests.unit.test_cost_reports import charge
from tests.unit.test_sessions import persistent

READS = frozenset({"discover", "jobs.run", "jobs.read", "costs.read", "events.read"})
ALICE = ActorContext(actor_id="alice", permissions=READS)
BOB = ActorContext(actor_id="bob", permissions=READS)
AUDITOR = ActorContext(actor_id="audit", credential_kind="auditor")
TENANT_ADMIN = ActorContext(actor_id="boss", credential_kind="tenant_admin")
OPERATOR = ActorContext(actor_id="operator", credential_kind="clearinghouse_admin")
REQUEST = JobRequest(app="example/echo")


@pytest.fixture
async def engine(make_engine: EngineFactory, transport: ScriptedTransport) -> BuilderEngine:
    transport.steps = [ScriptedTransport.ok() for _ in range(8)]
    made = await make_engine(supply=EngineSupply(authenticators=(ActorFromHeader(),)))
    await allot(made, ALICE, BOB)
    return made


@pytest.fixture
async def client(engine: BuilderEngine) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(engine, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as found:
        yield found


def ids(page: EventPage) -> list[str]:
    return [event.id for event in page.events]


async def ran(engine: BuilderEngine, actor: ActorContext) -> Job:
    return (await engine.jobs.run(actor, REQUEST)).job


async def test_one_job_is_created_then_finished(engine: BuilderEngine) -> None:
    assert (await engine.events.after(ALICE, 0)).next_cursor == 0
    job = await ran(engine, ALICE)
    page = await engine.events.after(ALICE, 0)
    assert ids(page) == [f"job:{job.id}:created", f"job:{job.id}:finished"]
    assert [event.type for event in page.events] == ["job.created", "job.finished"]
    assert Job.model_validate(page.events[1].payload) == await engine.jobs.get(ALICE, job.id)
    assert page.next_cursor == page.events[1].sequence == 2 and page.epoch

    quiet = await engine.events.after(ALICE, page.next_cursor, epoch=page.epoch)
    assert (quiet.events, quiet.next_cursor, quiet.epoch) == ((), 2, page.epoch)
    await engine.jobs.report_usage(ALICE, job.id, {"tokens": 3})
    (usage,) = (await engine.events.after(ALICE, quiet.next_cursor)).events
    assert (usage.type, usage.id) == ("usage.reported", f"job:{job.id}:usage")


async def test_an_actor_reads_its_own_and_an_auditor_or_admin_its_tenants(engine: BuilderEngine) -> None:
    globex = ALICE.model_copy(update={"tenant_id": "globex"})
    await allot(engine, globex)
    mine, bobs, theirs = (
        await ran(engine, ALICE),
        await ran(engine, BOB),
        await ran(engine, globex),
    )

    async def seen(reader: ActorContext) -> set[Any]:
        return {event.job_id for event in (await engine.events.after(reader, 0)).events}

    assert await seen(ALICE) == {mine.id}
    assert await seen(BOB) == {bobs.id}
    assert await seen(globex) == {theirs.id}
    for reader in (AUDITOR, TENANT_ADMIN, OPERATOR):  # an operator's too: its own tenant, as jobs.list (D83)
        assert await seen(reader) == {mine.id, bobs.id}


async def test_a_quiet_reader_learns_nothing_of_the_others(engine: BuilderEngine) -> None:
    await ran(engine, ALICE)
    page = await engine.events.after(BOB, 0)
    assert (page.events, page.next_cursor) == ((), 0)


async def test_no_cursor_tells_a_reader_how_far_the_log_is(
    engine: BuilderEngine, client: httpx.AsyncClient
) -> None:
    """A search for the first cursor that is refused finds the reader's own last event, whatever the others
    do meanwhile (#295 review)."""
    for _ in range(2):  # 1 to 4
        await ran(engine, BOB)
    await ran(engine, ALICE)  # 5 and 6

    async def first_refused(reader: ActorContext) -> int:
        for cursor in range(20):
            answer = await client.get("/v1/events", params={"after": cursor}, headers=as_actor(reader))
            if answer.status_code == 410:
                assert answer.json()["resume_after"] == cursor - 1
                return cursor
        raise AssertionError("none was refused")

    nobody = ALICE.model_copy(update={"actor_id": "carol"})
    before = [await first_refused(reader) for reader in (nobody, BOB, ALICE)]
    assert before == [1, 5, 7]
    globex = ALICE.model_copy(update={"tenant_id": "globex"})
    await allot(engine, globex)
    await ran(engine, globex)
    assert [await first_refused(reader) for reader in (nobody, BOB, ALICE)] == before


async def test_a_page_is_limited_and_the_next_goes_on(engine: BuilderEngine) -> None:
    for _ in range(3):
        await ran(engine, ALICE)
    cursor, read, pages = 0, [], 0
    while (page := await engine.events.after(ALICE, cursor, limit=4)).events:
        read += [event.sequence for event in page.events]
        cursor, pages = page.next_cursor, pages + 1
    assert (read, pages) == ([1, 2, 3, 4, 5, 6], 2)


async def test_the_permission_comes_first(
    engine: BuilderEngine, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before any lookup: the store is not read at all for a caller without ``events.read``."""

    async def read(*_: object, **__: object) -> None:
        raise AssertionError("the store was read before the permission was checked")

    monkeypatch.setattr(engine.events._store, "events_after", read)  # type: ignore[attr-defined]
    without = ALICE.model_copy(update={"permissions": READS - {"events.read"}})
    for cursor in (0, -1, 99):  # whatever else is wrong with the request
        with pytest.raises(AccessDenied):
            await engine.events.after(without, cursor)
    answer = await client.get("/v1/events", headers=as_actor(without))
    assert (answer.status_code, answer.json()["code"]) == (403, "access_denied")


async def test_a_cursor_or_a_limit_out_of_range_is_refused(
    engine: BuilderEngine, client: httpx.AsyncClient
) -> None:
    for cursor, limit in ((-1, 10), (0, 0), (0, 1001)):
        with pytest.raises(InvalidRequest):
            await engine.events.after(ALICE, cursor, limit)
        query = {"after": cursor, "limit": limit}
        assert (await client.get("/v1/events", params=query, headers=as_actor(ALICE))).status_code == 422


async def test_rest_serves_the_page_and_the_410(
    engine: BuilderEngine, client: httpx.AsyncClient, clock: FixedClock
) -> None:
    job = await ran(engine, ALICE)
    answer = await client.get("/v1/events", params={"limit": 1}, headers=as_actor(ALICE))
    body = answer.json()
    assert answer.status_code == 200 and EventPage.model_validate(body)
    assert [event["id"] for event in body["events"]] == [f"job:{job.id}:created"]

    async def refused(**query: Any) -> dict[str, Any]:
        gone = await client.get("/v1/events", params=query, headers=as_actor(ALICE))
        assert gone.status_code == 410
        assert gone.headers["content-type"] == "application/problem+json"
        problem: dict[str, Any] = gone.json()
        assert (problem["code"], problem["recovery"]) == ("cursor_expired", "fix_request")
        assert problem["epoch"] == body["epoch"]
        return problem

    for past_the_end in (3, 2**70):  # only a restored log is behind its readers, however large the number
        assert (await refused(after=past_the_end))["resume_after"] == 2
    assert (await refused(after=1, epoch="another"))["resume_after"] == 2


async def test_a_cursor_behind_the_floor_is_refused_and_resume_after_is_not(
    make_engine: EngineFactory, transport: ScriptedTransport, clock: FixedClock
) -> None:
    transport.steps = [ScriptedTransport.ok() for _ in range(3)]
    engine = await make_engine(retention_events_days=1)
    await allot(engine, ALICE, BOB)
    await ran(engine, ALICE)  # 1 and 2
    await ran(engine, BOB)  # 3 and 4
    clock.advance(timedelta(days=2).total_seconds())
    late = await ran(engine, BOB)  # 5 and 6
    assert (await engine.purge()).events_deleted == 4

    with pytest.raises(CursorExpired) as alices:  # every event of hers is gone: the floor, not her own head
        await engine.events.after(ALICE, 2)
    assert (alices.value.floor, alices.value.resume_after) == (4, 4)
    quiet = await engine.events.after(ALICE, alices.value.resume_after, epoch=alices.value.epoch)
    assert (quiet.events, quiet.next_cursor) == ((), 4)

    with pytest.raises(CursorExpired) as bobs:  # his newest: the resync covers what is at or below it
        await engine.events.after(BOB, 0)
    assert (bobs.value.floor, bobs.value.resume_after) == (4, 6)
    assert {event.job_id for event in (await engine.events.after(BOB, 4)).events} == {late.id}


async def test_the_resync_the_contract_describes_rebuilds_what_the_store_holds(
    engine: BuilderEngine, clock: FixedClock
) -> None:
    """A reader that was behind ends with every job and its cost, whatever happened while it rebuilt."""
    for _ in range(3):
        await ran(engine, ALICE)
        clock.advance(60)
    with pytest.raises(CursorExpired) as expired:
        await engine.events.after(ALICE, 0, epoch="from before the restore")
    resume, epoch = expired.value.resume_after, expired.value.epoch
    jobs: dict[UUID, Any] = {}
    costs: dict[UUID, Any] = {}
    cursor = None
    while page := await engine.jobs.list_jobs(ALICE, limit=2, cursor=cursor):
        jobs |= {job.id: job.model_dump(mode="json") for job in page}
        cursor = job_cursor(page[-1].id)
    reported = next(iter(jobs))
    await ran(engine, ALICE)  # both happen while it rebuilds
    await engine.jobs.report_usage(ALICE, reported, {"tokens": 3})
    for job_id in jobs:
        costs[job_id] = (await engine.costs.for_job(ALICE, job_id)).model_dump(mode="json")
    for event in (await engine.events.after(ALICE, resume, epoch=epoch)).events:
        (costs if event.type.startswith("cost.") else jobs)[event.job_id] = event.payload
    held = await engine.jobs.list_jobs(ALICE)
    assert len(held) == 4
    assert jobs == {job.id: job.model_dump(mode="json") for job in held}
    assert jobs[reported]["usage"]["quantities"] == {"tokens": 3}


async def test_a_session_jobs_manifests_are_hidden_from_its_actor(make_engine: EngineFactory) -> None:
    """As ``GET /v1/jobs`` hides them (D70 point 6): the raw name is a handle on a session that runs."""
    transport = ScriptedReservations(reservations=[ScriptedReservation()])
    engine = await make_engine(
        (persistent(),), supply=EngineSupply(transport=transport, secret_store=MemorySecretStore())
    )
    await allot(engine, ALICE)
    session = await engine.sessions.open(ALICE, SessionRequest(app="example/live"))
    await engine.sessions.close(ALICE, session.id)
    hers = (await engine.events.after(ALICE, 0)).events[-1]
    admins = (await engine.events.after(AUDITOR, 0)).events[-1]
    assert (hers.type, hers.id) == ("job.finished", admins.id)
    assert "manifest-1" not in str(hers) and "manifest-1" in str(admins)
    assert Job.model_validate(hers.payload) == await engine.jobs.get(ALICE, session.job_id)
    assert Job.model_validate(admins.payload) == await engine.jobs.get(AUDITOR, session.job_id)


async def test_a_failed_session_jobs_words_are_hidden_too(make_engine: EngineFactory) -> None:
    refusal = RunnerCallError(
        "http", "manifest m-1 refused", payment_sent=True, payments=paid("m-1"), status_code=500, body="m-1"
    )
    engine = await make_engine(
        (persistent(),),
        supply=EngineSupply(
            transport=ScriptedReservations(reservations=[refusal]), secret_store=MemorySecretStore()
        ),
    )
    await allot(engine, ALICE)
    with pytest.raises(JobFailed) as failed:
        await engine.sessions.open(ALICE, SessionRequest(app="example/live"))
    hers = (await engine.events.after(ALICE, 0)).events[-1]
    admins = (await engine.events.after(AUDITOR, 0)).events[-1]
    assert "m-1 refused" not in str(hers) and "m-1 refused" in str(admins)
    assert Job.model_validate(hers.payload) == await engine.jobs.get(ALICE, failed.value.job.id)


async def test_a_synced_cost_is_an_event_and_a_changed_one_a_correction(
    make_engine: EngineFactory, transport: ScriptedTransport, usage: FakeUsageSource
) -> None:
    transport.steps = [ScriptedTransport.ok(manifest_ids=("m-ok",))]
    engine = await make_engine(default_currency="ETH")
    in_eth = AllotRequest(
        operation_ref="allot",
        tenant_id="default",
        actor_id="alice",
        amount=Money(amount=Decimal(5), currency="ETH"),
    )
    await engine.payments.allot(OPERATOR, in_eth)
    job = await ran(engine, ALICE)
    allocation = job.attempts[0].allocation_id
    assert allocation is not None
    said = []
    for row, fee in (("r1", "0.1"), ("r2", "0.2")):
        usage.rows.append(charge(row, "m-ok", fee, allocation))
        await engine.costs.sync_now(OPERATOR)
        event = (await engine.events.after(ALICE, 0)).events[-1]
        assert JobCost.model_validate(event.payload) == await engine.costs.for_job(ALICE, job.id)
        said.append((event.type, event.id, event.payload["fees"]["fee_eth"]))
    assert said == [
        ("cost.observed", f"cost:{job.id}:r1", "0.1"),
        ("cost.corrected", f"cost:{job.id}:r2", "0.3"),
    ]


async def test_events_only_retention_runs_the_loop(
    make_engine: EngineFactory, transport: ScriptedTransport, clock: FixedClock
) -> None:
    transport.steps = [ScriptedTransport.ok()]
    engine = await make_engine(retention_events_days=1, retention_results_days=None)
    await allot(engine, ALICE)
    await ran(engine, ALICE)
    clock.advance(timedelta(days=2).total_seconds())
    await engine.start()
    for _ in range(500):
        found = await engine.store.events_after("default", None, 0, 10)
        if found.floor == 2:
            break
        await asyncio.sleep(0.01)
    assert (found.floor, found.events) == (2, ())


class StoreWithoutALog:
    """A supplied store that keeps every engine record and no event log."""

    def __init__(self, inner: Any) -> None:
        for name in dir(inner):
            if not name.startswith("_") and name not in ("events_after", "purge_events", "new_epoch"):
                setattr(self, name, getattr(inner, name))


async def test_a_store_that_keeps_no_log_leaves_the_feed_unbuilt(
    make_engine: EngineFactory, store: SqlStore
) -> None:
    engine = await make_engine(supply=EngineSupply(store=StoreWithoutALog(store)))  # type: ignore[arg-type]
    with pytest.raises(AccessDenied):
        await engine.events.after(ActorContext(actor_id="nobody"), 0)
    with pytest.raises(
        NotImplementedInMilestone, match="this engine does not offer the events feed: it runs no jobs"
    ):
        await engine.events.after(ALICE, 0)
