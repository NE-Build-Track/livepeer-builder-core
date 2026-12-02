"""ISS-28, D71 Q4: health and reconciliation report the ended jobs whose cost has stayed pending past
``LPB_COST_PENDING_ALERT_S``.

A job that paid and whose usage has not arrived keeps a ``pending`` cost. That is normal for a while, so
health counts only those that ended longer ago than the threshold, with the oldest's age, as of the last
cost sync; reconciliation lists them, ``reporting`` / ``admin``. Neither changes the job's state or its
cost class. Usage that arrives and matches takes a job off the list.
"""

from livepeer_builder import EngineSupply
from livepeer_builder.contracts import ActorContext, JobRequest
from livepeer_builder.testing import FixedClock, ScriptedStreamTransport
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
    page.append(item("u-1", manifest_id="m-1", allocation_id=paid_by))  # the usage arrives
    await engine.costs.sync_once()
    assert engine.health().costs_pending_too_long == 0
    assert (await engine.costs.for_job(ALICE, done.id)).status == "observed"
