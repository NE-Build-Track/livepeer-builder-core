"""ISS-46: an application that follows docs/contracts/events.md, step by step, through a 410 (#295 review).

``Follower`` does what the page says and nothing else, so a step that loses a record there loses it here.
"""

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from livepeer_builder import BuilderEngine, EngineSupply
from livepeer_builder.contracts import ActorContext, AllotRequest, EngineEvent, Money
from livepeer_builder.contracts.paging import job_cursor
from livepeer_builder.errors import AccessDenied, CursorExpired
from livepeer_builder.store import SqlStore
from livepeer_builder.store.backup import backup, restore
from livepeer_builder.testing import FakeUsageSource, FixedClock, ScriptedTransport
from tests.conftest import EngineFactory
from tests.unit.test_cost_reports import charge
from tests.unit.test_events_feed import ALICE, AUDITOR, BOB, OPERATOR, ran


class Follower:
    """One reader's copy of its jobs and their costs."""

    def __init__(self, reader: ActorContext) -> None:
        self.reader = reader
        self.cursor = 0
        self.epoch: str | None = None
        self.seen: set[str] = set()
        self.jobs: dict[UUID, Any] = {}
        self.costs: dict[UUID, Any] = {}
        self.resyncs = 0

    async def follow(self, engine: BuilderEngine) -> None:
        while True:
            try:
                page = await engine.events.after(self.reader, self.cursor, 2, self.epoch)
            except CursorExpired as expired:
                await self._resync(engine, expired)
                continue
            for event in page.events:
                self._apply(event)
            self.cursor, self.epoch = page.next_cursor, page.epoch
            if not page.events:
                return

    async def _resync(self, engine: BuilderEngine, expired: CursorExpired) -> None:
        self.resyncs += 1
        self.seen.clear()  # step 1
        listed: set[UUID] = set()  # step 2
        before = None
        while jobs := await engine.jobs.list_jobs(self.reader, limit=2, cursor=before):
            for job in jobs:
                listed.add(job.id)
                self.jobs[job.id] = job.model_dump(mode="json")
                self.costs[job.id] = (await engine.costs.for_job(self.reader, job.id)).model_dump(mode="json")
            before = job_cursor(jobs[-1].id)
        cursor = expired.floor  # step 3
        while cursor < expired.resume_after:
            page = await engine.events.after(self.reader, cursor, 2, expired.epoch)
            for event in page.events:
                if event.sequence <= expired.resume_after and event.job_id not in listed:
                    self._apply(event)
            cursor = page.next_cursor
        self.cursor, self.epoch = expired.resume_after, expired.epoch  # step 4

    def _apply(self, event: EngineEvent) -> None:
        if event.id in self.seen:
            return
        self.seen.add(event.id)
        (self.costs if event.type.startswith("cost.") else self.jobs)[event.job_id] = event.payload


async def allot_eth(engine: BuilderEngine, *actors: ActorContext) -> None:
    for actor in actors:
        request = AllotRequest(
            operation_ref=f"allot-{actor.actor_id}",
            tenant_id="default",
            actor_id=actor.actor_id,
            amount=Money(amount=Decimal(5), currency="ETH"),
        )
        await engine.payments.allot(OPERATOR, request)


async def test_a_cost_written_again_after_a_restore_is_applied(
    make_engine: EngineFactory, transport: ScriptedTransport, usage: FakeUsageSource, tmp_path: Path
) -> None:
    """The restored log gives the cost the id it had before, and the reader has seen that id."""
    url, saved = f"sqlite+aiosqlite:///{tmp_path / 'live.db'}", tmp_path / "saved.db"

    async def opened() -> BuilderEngine:
        return await make_engine(
            default_currency="ETH", supply=EngineSupply(store=await SqlStore.connect(url))
        )

    transport.steps = [ScriptedTransport.ok(manifest_ids=("m-1",))]
    engine = await opened()
    await allot_eth(engine, ALICE)
    job = await ran(engine, ALICE)
    allocation = job.attempts[0].allocation_id
    assert allocation is not None
    await backup(url, saved)
    usage.rows.append(charge("r1", "m-1", "0.1", allocation))
    await engine.costs.sync_now(OPERATOR)
    follower = Follower(ALICE)
    await follower.follow(engine)
    assert f"cost:{job.id}:r1" in follower.seen
    await engine.store.close()

    await restore(url, saved)
    engine = await opened()
    await follower.follow(engine)
    assert (follower.resyncs, follower.costs[job.id]["status"]) == (1, "pending")
    await engine.costs.sync_now(OPERATOR)
    await follower.follow(engine)
    assert follower.costs[job.id] == (await engine.costs.for_job(ALICE, job.id)).model_dump(mode="json")
    assert (follower.resyncs, follower.costs[job.id]["fees"]["fee_eth"]) == (1, "0.1")


async def test_a_job_deleted_before_its_events_is_rebuilt_from_them(
    make_engine: EngineFactory, transport: ScriptedTransport, usage: FakeUsageSource, clock: FixedClock
) -> None:
    """Jobs are kept a day and events a week. Another actor's old events raise the floor past this reader's
    cursor, and the jobs list no longer has its job: only the events do."""
    transport.steps = [ScriptedTransport.ok(manifest_ids=(f"m-{n}",)) for n in range(3)]
    engine = await make_engine(default_currency="ETH", retention_jobs_days=1, retention_events_days=7)
    await allot_eth(engine, ALICE, BOB)
    await ran(engine, BOB)  # 1 and 2
    clock.advance(timedelta(days=6).total_seconds())
    gone = await ran(engine, ALICE)  # 3 and 4, and its cost is 5
    allocation = gone.attempts[0].allocation_id
    assert allocation is not None
    usage.rows.append(charge("r1", "m-1", "0.1", allocation))
    await engine.costs.sync_now(OPERATOR)
    clock.advance(timedelta(days=2).total_seconds())
    held = await ran(engine, ALICE)  # 6 and 7
    report = await engine.purge()
    assert (report.jobs_deleted, report.events_deleted) == (2, 2)
    assert [job.id for job in await engine.jobs.list_jobs(ALICE)] == [held.id]

    follower = Follower(ALICE)
    await follower.follow(engine)
    assert (follower.resyncs, follower.cursor) == (1, 7)
    assert follower.jobs == {job.id: job.model_dump(mode="json") for job in (gone, held)}
    assert follower.costs[gone.id]["fees"]["fee_eth"] == "0.1"


@pytest.mark.parametrize(
    ("jobs_days", "events_days", "jobs_left", "events_left"),
    [(None, None, 2, 4), (1, None, 1, 2), (1, 7, 1, 4), (7, 1, 2, 2), (None, 1, 2, 2)],
)
async def test_events_are_kept_as_long_as_jobs_unless_they_have_their_own_days(
    make_engine: EngineFactory, transport: ScriptedTransport, clock: FixedClock,
    jobs_days: int | None, events_days: int | None, jobs_left: int, events_left: int,
) -> None:  # fmt: skip
    """One job is two days old and one is new; each wrote two events."""
    transport.steps = [ScriptedTransport.ok() for _ in range(2)]
    engine = await make_engine(
        default_currency="ETH", retention_jobs_days=jobs_days, retention_events_days=events_days
    )
    await allot_eth(engine, ALICE)
    await ran(engine, ALICE)
    clock.advance(timedelta(days=2).total_seconds())
    await ran(engine, ALICE)
    report = await engine.purge()
    assert (report.jobs_deleted, report.events_deleted) == (2 - jobs_left, 4 - events_left)
    assert len(await engine.jobs.list_jobs(ALICE)) == jobs_left
    assert len((await engine.store.events_after("default", None, 0, 10)).events) == events_left


@pytest.mark.parametrize("missing", ["jobs.read", "costs.read"])
async def test_a_resync_takes_the_permissions_the_contract_names(
    make_engine: EngineFactory, transport: ScriptedTransport, missing: str
) -> None:
    """A reader with events.read alone follows the feed until its first 410, and cannot recover from it."""
    transport.steps = [ScriptedTransport.ok()]
    engine = await make_engine(default_currency="ETH")
    await allot_eth(engine, ALICE)
    job = await ran(engine, ALICE)
    needed = frozenset({"events.read", "jobs.read", "costs.read"})
    for reader in (
        ALICE.model_copy(update={"permissions": needed}),
        AUDITOR,
    ):
        whole = Follower(reader)
        whole.epoch = "from before the restore"
        await whole.follow(engine)
        assert (whole.resyncs, set(whole.jobs)) == (1, {job.id})
    follower = Follower(ALICE.model_copy(update={"permissions": needed - {missing}}))
    await follower.follow(engine)
    follower.epoch = "from before the restore"
    with pytest.raises(AccessDenied):
        await follower.follow(engine)
