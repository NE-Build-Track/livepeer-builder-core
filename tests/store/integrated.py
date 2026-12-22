"""One database with a row in every table and a job in every state and mode, made by a running engine: what the
restore tests carry over, and what those of a second migration will. ``everything`` reads it all back, table by
table.

A table added later has no row here until this file gives it one, and ``test_integrated_database.py`` then
fails and says so: a record no such test holds is one nobody would miss."""

import contextlib
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from livepeer_builder import BuilderEngine, EngineSupply
from livepeer_builder.contracts import (
    ActorContext,
    JobRequest,
    Money,
    SeenActor,
    SessionRequest,
    SetAsideUsage,
    TopUpRequest,
)
from livepeer_builder.errors import JobFailed, RunnerCallError
from livepeer_builder.runtime.cost_settlement import settle
from livepeer_builder.store import SqlStore, payment_answers
from livepeer_builder.testing import (
    FakeAllocationManager,
    FixedClock,
    ScriptedReservation,
    ScriptedReservations,
    ScriptedTransport,
    StreamScript,
    make_engine,
    paid,
    payment_session_of,
    runner,
)
from tests.conftest import allot
from tests.store.books import ADMIN, Books, Ledger
from tests.store.conftest import make_attempt, make_job
from tests.store.test_async_restart import ALICE, SECRET_KEY

APP, LIVE = "example/echo", "example/live"
BOB = ActorContext(actor_id="bob", permissions=ALICE.permissions)
RUNNERS = (
    runner(app=APP),
    runner(app=APP, url="https://runner-2.example", orchestrator_url="https://orch-2.example"),
    runner(app=LIVE, url="https://live.example/apps/live/session").model_copy(update={"mode": "persistent"}),
)


@dataclass
class World:
    """What is outside the database: the provider, its ledger, the runners and the time."""

    clock: FixedClock = field(default_factory=FixedClock)
    ledger: Ledger = field(default_factory=lambda: Ledger(page_size=3))
    manager: FakeAllocationManager = field(default_factory=FakeAllocationManager)
    transport: ScriptedReservations = field(default_factory=ScriptedReservations)

    def engine(self, store: SqlStore, secret_key: str = SECRET_KEY) -> Any:
        if "default" not in self.manager.held:
            self.manager.add_grant("default")
        supply = EngineSupply(
            store=store, clock=self.clock, transport=self.transport, usage_source=self.ledger,
            allocation_manager=self.manager, grants_manager=self.manager,
        )  # fmt: skip
        return make_engine(runners=RUNNERS, supply=supply, secret_key=secret_key, async_poll_s=0.01)

    def charge(self, number: int, manifest: str, eth: str = "1") -> None:
        allocation = next(iter(self.manager.allocations))  # alice's, the first allotted
        self.ledger.charge(
            f"u{number:02}",
            manifest,
            payment_session_of(manifest),
            eth,
            self.clock.now(),
            allocation=allocation,
        )
        self.manager.allocations[allocation].spent += self.ledger.rows[-1].computed_fee_eth or 0


async def fill(store: SqlStore, world: World) -> None:
    async with world.engine(store) as engine:
        await _access(engine, store, world)
        books = Books(store, world.clock, world.ledger)
        await _purged(engine, books, world)
        await _jobs(engine, store, world)
        await _costs(engine, books, world)
        await _answered(store, world)


async def _answered(store: SqlStore, world: World) -> None:
    """An operator wrote off one payment whose charge never came."""
    async with store.engine.connect() as conn:
        waiting = [each for each in await payment_answers.open_payments(conn) if each.open_for == "charge"]
    last = waiting[-1]
    await settle(
        store, None, world.clock, by="operator", reason="set aside at the provider", job_id=last.job_id,
        attempt_number=last.attempt_number, seq=last.seq,
    )  # fmt: skip


async def _access(engine: BuilderEngine, store: SqlStore, world: World) -> None:
    await allot(engine, ALICE, BOB)
    amount = Money.model_validate({"amount": "1", "currency": "USD"})
    await engine.payments.top_up(ADMIN, "default", "alice", TopUpRequest(amount=amount, operation_ref="top"))
    await engine.payments.rotate_payment_key(ADMIN, "default", "alice", "rotate-alice")
    await engine.payments.revoke(ADMIN, "default", "bob")
    assert engine.keys is not None
    kept, revoked, rotated = [
        (await engine.keys.issue(ADMIN, kind="actor", actor_id=actor, operation_ref=f"key-{actor}")).key
        for actor in ("alice", "bob", "carol")
    ]
    del kept
    await engine.keys.revoke(ADMIN, revoked.key_id)
    await engine.keys.rotate(ADMIN, rotated.key_id, operation_ref="rotate-carol")
    await engine.keys.issue(ADMIN, kind="tenant_admin", actor_id="dana", operation_ref="key-dana")
    now = world.clock.now()
    await store.save_sighting(
        SeenActor(tenant_id="default", actor_id="erin", name="Erin", first_seen_at=now, last_seen_at=now)
    )


async def _run(engine: BuilderEngine, **request: Any) -> None:
    with contextlib.suppress(JobFailed):
        await engine.jobs.run(ALICE, JobRequest(app=APP, **request))


async def _purged(engine: BuilderEngine, books: Books, world: World) -> None:
    """A job of long ago, and its usage rows, which retention has taken."""
    world.transport.steps = [ScriptedTransport.ok(manifest_ids=("old",))]
    await _run(engine)
    world.charge(1, "old")
    await books.sync()
    books.days(60)
    assert await books.purge(jobs=30, usage=30) == (1, 1)


async def _jobs(engine: BuilderEngine, store: SqlStore, world: World) -> None:
    transport = world.transport
    refused = RunnerCallError(
        "refused", "HTTP 503", payment_sent=True, payments=paid("over"), status_code=503
    )
    lost = RunnerCallError("timeout", "no answer", payment_sent=True, payments=paid("lost"))
    wrong = RunnerCallError("http", "HTTP 422", payment_sent=False, payments=paid(), status_code=422)
    for step, ref in (
        ([ScriptedTransport.ok(manifest_ids=("done",))], "order-1"),
        ([refused, ScriptedTransport.ok(manifest_ids=("next",))], "order-2"),
        ([lost], "order-3"),
        ([wrong], "order-4"),
        ([ScriptedTransport.ok(manifest_ids=("twice",))], None),
        ([ScriptedTransport.ok(manifest_ids=("twice",))], None),  # another session under its manifest
        ([ScriptedTransport.ok(manifest_ids=("unseen",))], None),
    ):
        world.clock.advance(1)
        transport.steps = list(step)
        await _run(engine, operation_ref=ref)
    first = (await engine.jobs.list_jobs(ALICE))[-1]
    await engine.jobs.report_usage(ALICE, first.id, {"tokens": 7})

    assert engine.jobs.streaming is not None
    transport.opens = [StreamScript(events=[b"one", b"two"], manifest_ids=("stream",))]
    async with await engine.jobs.streaming.stream(ALICE, JobRequest(app=APP)) as stream:
        async for _ in stream:
            pass

    queued = JobRequest(app=APP, mode="async")
    transport.steps = [ScriptedTransport.ok(manifest_ids=("async",))]
    await engine.jobs.submit(ALICE, queued)
    await engine.jobs.worker.run_once()
    cancelled = await engine.jobs.submit(ALICE, queued)
    await engine.jobs.cancel(ALICE, cancelled.id)
    world.clock.advance(1)
    await engine.jobs.submit(ALICE, queued.model_copy(update={"payload": {"still": "waiting"}}))

    transport.reservations = [ScriptedReservation(manifest_ids=("session",))]
    closed = await engine.sessions.open(ALICE, SessionRequest(app=LIVE))
    await engine.sessions.close(ALICE, closed.id)

    running = make_job(world.clock, state="running")  # as a process that died left it
    await store.create_job(running, None)
    allocation = next(iter(world.manager.allocations))
    open_attempt = make_attempt(running.id, world.clock, 1, ("cut",), allocation).model_copy(
        update={"outcome": "in_flight", "ended_at": None, "status_code": None, "payment_sent": False}
    )
    await store.start_attempt(open_attempt)
    asked = {"payment_state": "unknown", "payment_session_id": None, "match": "unmatched"}
    unknown = [
        each.model_copy(update=asked | {"answered": None, "unanswered": None})
        for each in open_attempt.sessions
    ]
    await store.record_payment_evidence(open_attempt.model_copy(update={"sessions": tuple(unknown)}))


async def _costs(engine: BuilderEngine, books: Books, world: World) -> None:
    for number, manifest in enumerate(
        ("done", "over", "next", "lost", "twice", "stream", "async", "session"), 2
    ):
        world.charge(number, manifest, "0.5")
    world.charge(20, "nobody", "0.25")
    await books.sync()
    world.charge(21, "done", "0.125")  # its cost is corrected
    await books.sync()
    aside = SetAsideUsage(id="odd", reason="unknown_status", raw='{"id": "odd", "status": "mystery"}')
    await books.store.set_aside_usage([aside])


async def everything(engine: AsyncEngine) -> dict[str, list[dict[str, Any]]]:
    """Every row of every ``lpb_`` table as the database has it now, whatever revision it is at."""
    postgres = engine.dialect.name == "postgresql"
    names = (
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
        if postgres
        else "SELECT name FROM sqlite_master WHERE type = 'table'"
    )
    async with engine.connect() as conn:
        tables = [name for name in (await conn.execute(text(names))).scalars() if name.startswith("lpb_")]
        found = {
            name: [dict(row) for row in (await conn.execute(text(f"SELECT * FROM {name}"))).mappings()]  # noqa: S608
            for name in sorted(tables)
            if name != "lpb_alembic_version"
        }
    return {name: sorted(rows, key=lambda row: repr(sorted(row.items()))) for name, rows in found.items()}
