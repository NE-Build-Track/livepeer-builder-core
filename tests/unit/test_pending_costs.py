"""ISS-28, D71 Q4: health and reconciliation report the ended jobs whose cost has stayed pending past
``LPB_COST_PENDING_ALERT_S``.

A job that paid and whose usage has not arrived keeps a ``pending`` cost. That is normal for a while, so
health counts only those that ended longer ago than the threshold, with the oldest's age, as of the last
cost sync; reconciliation lists them, ``reporting`` / ``admin``. Neither changes the job's state or its
cost class. Usage that arrives and matches takes a job off the list.
"""

import logging
from uuid import UUID

import pytest
from sqlalchemy import delete

from livepeer_builder import BuilderEngine, EngineSupply
from livepeer_builder.contracts import ActorContext, JobRequest
from livepeer_builder.store import SqlStore
from livepeer_builder.store import schema as t
from livepeer_builder.testing import FixedClock, ScriptedStreamTransport, payment_session_of
from tests.conftest import EngineFactory, allot
from tests.unit.test_usage_set_aside import batteries, item

ALICE = ActorContext(actor_id="alice", permissions=frozenset({"jobs.run", "jobs.read", "costs.read"}))
OPERATOR = ActorContext(actor_id="operator", credential_kind="clearinghouse_admin")


async def test_costs_pending_too_long_are_counted_in_health_and_listed_in_reconciliation(
    make_engine: EngineFactory, transport: ScriptedStreamTransport, clock: FixedClock
) -> None:
    engine = await make_engine(supply=EngineSupply(usage_source=batteries([])), cost_pending_alert_s=3600)
    await allot(engine, ALICE)
    assert engine.health().costs_pending_too_long is None  # until the first sync
    transport.steps = [transport.ok(manifest_ids=("m-late",))]
    done = (await engine.jobs.run(ALICE, JobRequest(app="example/echo"))).job

    await engine.costs.sync_once()  # the job just ended: pending, and not for long yet
    assert (engine.health().costs_pending_too_long, engine.health().oldest_pending_cost_s) == (0, None)

    clock.advance(3601)
    await engine.costs.sync_once()
    health = engine.health()
    assert (health.costs_pending_too_long, health.oldest_pending_cost_s) == (1, 3601.0)
    job = await engine.jobs.get(ALICE, done.id)
    assert (job.state, (await engine.costs.for_job(ALICE, done.id)).status) == ("succeeded", "pending")

    reconciled = await engine.costs.reconcile(OPERATOR, "default", "alice")
    (listed,) = reconciled.pending_too_long
    assert (listed.job_id, listed.category, listed.recovery) == (done.id, "reporting", "admin")
    assert reconciled.pending_too_long_count == 1  # the store test pins the scope to the reconciled actor


async def test_usage_that_arrives_takes_a_job_off_the_count(
    make_engine: EngineFactory, transport: ScriptedStreamTransport, clock: FixedClock
) -> None:
    page: list[dict[str, object]] = []  # the usage feed's one page, read at each sync
    engine = await make_engine(supply=EngineSupply(usage_source=batteries(page)), cost_pending_alert_s=60)
    await allot(engine, ALICE)
    transport.steps = [transport.ok(manifest_ids=("m-1",))]
    done = (await engine.jobs.run(ALICE, JobRequest(app="example/echo"))).job
    clock.advance(61)
    await engine.costs.sync_once()
    assert engine.health().costs_pending_too_long == 1
    paid_by = (await engine.jobs.get(OPERATOR, done.id)).attempts[0].allocation_id
    page.append(
        item("u-1", manifest_id="m-1", payment_session_id=payment_session_of("m-1"), allocation_id=paid_by)
    )  # the usage arrives
    await engine.costs.sync_once()
    assert engine.health().costs_pending_too_long == 0
    assert (await engine.costs.for_job(ALICE, done.id)).status == "observed"


async def test_usage_retention_does_not_put_an_observed_cost_back_on_the_count(
    make_engine: EngineFactory, transport: ScriptedStreamTransport, clock: FixedClock, store: SqlStore
) -> None:
    """A release before ISS-35 deleted a kept job's usage rows. Its stored projection still stands for it,
    and classification reads that, so the cost stays ``observed``: the count and the reconciliation
    list agree with it (#231 review). This release's purge leaves such rows (R4)."""
    page: list[dict[str, object]] = []
    supply = EngineSupply(usage_source=batteries(page))
    engine = await make_engine(supply=supply, cost_pending_alert_s=60, retention_usage_days=1)
    await allot(engine, ALICE)
    transport.steps = [transport.ok(manifest_ids=("m-1",))]
    done = (await engine.jobs.run(ALICE, JobRequest(app="example/echo"))).job
    paid_by = (await engine.jobs.get(OPERATOR, done.id)).attempts[0].allocation_id
    page.append(
        item("u-1", manifest_id="m-1", payment_session_id=payment_session_of("m-1"), allocation_id=paid_by)
    )
    await engine.costs.sync_once()
    page.clear()  # the feed has moved on

    clock.advance(3 * 86400)
    report = await engine.purge()
    assert (report.jobs_deleted, report.usage_rows_deleted) == (0, 0)
    async with store.engine.begin() as conn:
        await conn.execute(delete(t.usage_rows))
    await engine.costs.sync_once()
    assert (await engine.costs.for_job(ALICE, done.id)).status == "observed"
    assert (engine.health().costs_pending_too_long, engine.health().oldest_pending_cost_s) == (0, None)
    reconciled = await engine.costs.reconcile(OPERATOR, "default", "alice")
    assert (reconciled.pending_too_long, reconciled.pending_too_long_count) == ((), 0)


async def test_a_count_the_sync_could_not_take_is_unknown_and_logged(
    make_engine: EngineFactory,
    transport: ScriptedStreamTransport,
    clock: FixedClock,
    store: SqlStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Usage intake and matching have committed when the count is read, so the sync stands if the count
    fails. Health then says the count is unknown, never an earlier count beside a fresh cost_sync_at (a
    stuck 0 reads as nothing overdue, the condition it exists to show), and the failure is logged."""
    engine = await make_engine(supply=EngineSupply(usage_source=batteries([])), cost_pending_alert_s=60)
    await allot(engine, ALICE)
    transport.steps = [transport.ok(manifest_ids=("m-late",))]
    await engine.jobs.run(ALICE, JobRequest(app="example/echo"))
    clock.advance(61)
    await engine.costs.sync_once()
    assert engine.health().costs_pending_too_long == 1

    async def fails(*args: object, **kwargs: object) -> None:
        raise TimeoutError("the scan took too long")

    monkeypatch.setattr(store, "pending_costs_ended_before", fails)
    with caplog.at_level(logging.WARNING, logger="livepeer_builder"):
        await engine.costs.sync_once()  # the sync itself succeeds
    health = engine.health()
    assert (health.costs_pending_too_long, health.oldest_pending_cost_s) == (None, None)
    assert [r for r in caplog.records if getattr(r, "event", "") == "costs.pending_count_failed"]


async def pending_with_one_session_matched(
    engine: BuilderEngine, transport: ScriptedStreamTransport, page: list[dict[str, object]]
) -> tuple[UUID, str]:
    """A job that paid two sessions and ended, synced once: m-1's usage arrived and m-2's has not, so
    its stored cost is ``pending``. Returns the job and the allocation that paid."""
    await allot(engine, ALICE)
    transport.steps = [transport.ok(manifest_ids=("m-1", "m-2"))]
    done = (await engine.jobs.run(ALICE, JobRequest(app="example/echo"))).job
    paid_by = (await engine.jobs.get(OPERATOR, done.id)).attempts[0].allocation_id
    assert paid_by is not None
    page.append(
        item("u-1", manifest_id="m-1", payment_session_id=payment_session_of("m-1"), allocation_id=paid_by)
    )
    await engine.costs.sync_once()
    return done.id, paid_by


async def evidence(store: SqlStore, job_id: UUID) -> tuple[int, str | None]:
    """The job's evidence version and the status of its stored projection."""
    found, stored = await store.job_for_projection(job_id), await store.get_projection(job_id)
    assert found is not None
    return found[1], None if stored is None else stored.status


async def test_a_pending_job_is_projected_again_when_its_evidence_changes(
    make_engine: EngineFactory, transport: ScriptedStreamTransport, store: SqlStore
) -> None:
    """A new applied row on a matched session, and a match, each bump the job's evidence version,
    and that is what puts the pending job back in the sync's projection."""
    page: list[dict[str, object]] = []
    engine = await make_engine(supply=EngineSupply(usage_source=batteries(page)))
    job_id, paid_by = await pending_with_one_session_matched(engine, transport, page)
    version, status = await evidence(store, job_id)
    assert status == "pending"

    page.append(
        item("u-2", manifest_id="m-1", payment_session_id=payment_session_of("m-1"), allocation_id=paid_by)
    )  # a new row
    assert (await engine.costs.sync_once()).jobs_updated == 1
    moved, status = await evidence(store, job_id)
    assert moved > version and status == "pending"  # m-2 is still waiting
    assert (await engine.costs.for_job(ALICE, job_id)).fees.fee_eth == 1  # both of m-1's rows

    page.append(
        item("u-3", manifest_id="m-2", payment_session_id=payment_session_of("m-2"), allocation_id=paid_by)
    )  # a match
    assert (await engine.costs.sync_once()).jobs_updated == 1
    matched, status = await evidence(store, job_id)
    assert matched > moved and status == "observed"


async def test_a_sync_with_no_new_evidence_projects_no_pending_job_again(
    make_engine: EngineFactory, transport: ScriptedStreamTransport, store: SqlStore
) -> None:
    """A pending projection computed from the job's current evidence stands, like any other."""
    page: list[dict[str, object]] = []
    engine = await make_engine(supply=EngineSupply(usage_source=batteries(page)))
    job_id, _ = await pending_with_one_session_matched(engine, transport, page)
    before = await evidence(store, job_id)
    assert before[1] == "pending"

    assert (await engine.costs.sync_once()).jobs_updated == 0
    assert await evidence(store, job_id) == before
