"""Exercise credits from actual M4 attempts before and after the provider charge becomes visible."""

from decimal import Decimal

import pytest

from livepeer_builder.contracts import JobRequest
from livepeer_builder.contracts.delivery import DeliveryMark
from livepeer_builder.errors import InvalidRequest, JobFailed, RunnerCallError
from livepeer_builder.testing import runner
from tests.conftest import allot
from tests.unit.test_costs import APP, row
from tests.unit.test_delivery_credit import charged, rejection


@pytest.mark.parametrize("early", [True, False])
async def test_paid_failure_drives_credit_in_either_order(
    make_engine, alice, admin, transport, usage, manager, monkeypatch, early
):
    engine = await make_engine(delivery_credit_back=True)
    await allot(engine, alice)
    owner = await engine.store.get_actor(alice.tenant_id, alice.actor_id)
    allocation = owner.allocation_id
    charge = row("paid", "session", "0.3", usd="2", allocation=allocation, manifest="m")

    async def paid_failure(runner, request, credential, on_signed):
        await on_signed("m")
        if early:
            usage.rows = [charge]
            await engine.costs.sync_once()
            assert manager.allocations[allocation].granted == 5
        raise RunnerCallError(
            "http", "runner failed", payment_sent=True, manifest_ids=("m",), status_code=500
        )

    monkeypatch.setattr(transport, "call", paid_failure)
    with pytest.raises(JobFailed) as failed:
        await engine.jobs.run(alice, JobRequest(app=APP))
    if not early:
        assert manager.allocations[allocation].granted == 5
        usage.rows = [charge]
        await engine.costs.sync_once()
    assert manager.allocations[allocation].granted == 7
    await engine.costs.sync_once()
    assert manager.calls.count("top_up_allocation") == 1
    cost = await engine.costs.for_job(alice, failed.value.job.id)
    assert cost.fees.fee_usd == 2 and cost.billable.fee_usd == 0
    with pytest.raises(InvalidRequest, match="engine delivery confirmation"):
        await engine.delivery.mark(admin, failed.value.job.id, DeliveryMark(outcome="delivered"))


@pytest.mark.parametrize("last", ["delivered", "uncertain"])
async def test_only_definitive_failed_attempt_is_reimbursed(
    make_engine, alice, transport, usage, manager, clock, last
):
    engine = await make_engine(
        delivery_credit_back=True,
        runners=(
            runner(url="https://a.example", orchestrator_url="https://oa.example"),
            runner(url="https://b.example", orchestrator_url="https://ob.example"),
        ),
    )
    await allot(engine, alice)
    transport.steps = [
        RunnerCallError("refused", "full", payment_sent=True, manifest_ids=("failed",), status_code=503),
        transport.ok(manifest_ids=("last",))
        if last == "delivered"
        else RunnerCallError("timeout", "unknown", payment_sent=True, manifest_ids=("last",)),
    ]
    if last == "delivered":
        job = (await engine.jobs.run(alice, JobRequest(app=APP))).job
    else:
        with pytest.raises(JobFailed) as stopped:
            await engine.jobs.run(alice, JobRequest(app=APP))
        job = stopped.value.job
    allocation = job.attempts[0].allocation_id
    usage.rows = [
        row(key, f"s-{key}", "0.1", usd=fee, allocation=allocation, manifest=key)
        for key, fee in [("failed", "2"), ("last", "1"), ("unattributed", "4")]
    ]
    await engine.costs.sync_once()
    clock.advance(800)
    await engine.costs.sync_once()
    cost = await engine.costs.for_job(alice, job.id)
    assert [a.cost_class for a in cost.attempts] == ["failed_after_payment", last]
    assert cost.fees.fee_usd == 3 and cost.billable.fee_usd == (1 if last == "delivered" else 0)
    assert manager.allocations[allocation].granted == 7
    assert manager.calls.count("top_up_allocation") == 1


@pytest.mark.parametrize("keep", [True, False])
async def test_stored_async_result_decides_engine_delivery(
    make_engine, alice, transport, usage, manager, clock, keep
):
    engine = await make_engine(delivery_credit_back=True, async_result_max_bytes=64)
    await allot(engine, alice)
    transport.steps = [transport.ok(body=b"r" * (15 if keep else 100), manifest_ids=("m",))]
    job = await engine.jobs.submit(alice, JobRequest(app=APP, mode="async"))
    assert await engine.jobs.worker.run_once() == 1
    job = await engine.jobs.get(alice, job.id)
    allocation = job.attempts[0].allocation_id
    usage.rows = [row("a", "s", "1", usd="2", allocation=allocation, manifest="m")]
    clock.advance(700)
    await engine.costs.sync_once()
    cost = await engine.costs.for_job(alice, job.id)
    assert job.state == ("succeeded" if keep else "failed")
    assert cost.billable.fee_usd == (2 if keep else 0)
    assert manager.allocations[allocation].granted == (5 if keep else 7)


async def test_application_failure_precedes_usage_and_changes_billable(
    make_engine, alice, admin, transport, usage, manager
):
    engine = await make_engine(delivery_credit_back=True, delivery_confirmation="application")
    await allot(engine, alice)
    transport.steps = [transport.ok(manifest_ids=(key,)) for key in ("failed", "delivered")]
    failed, delivered = [(await engine.jobs.run(alice, JobRequest(app=APP))).job for _ in range(2)]
    await engine.delivery.mark(admin, failed.id, DeliveryMark(outcome="failed"))
    allocation = failed.attempts[0].allocation_id
    usage.rows = [
        row(key, f"s-{key}", ".1", usd=fee, allocation=allocation, manifest=key)
        for key, fee in [("failed", "2"), ("delivered", "1")]
    ]
    await engine.costs.sync_once()
    assert (await engine.costs.for_job(alice, delivered.id)).billable.fee_usd == 0
    await engine.delivery.mark(admin, delivered.id, DeliveryMark(outcome="delivered"))
    reads = {c.job_id: c for c in await engine.costs.recent(alice)}
    assert reads[failed.id].billable.fee_usd == 0 and reads[failed.id].fees.fee_usd == 2
    assert reads[delivered.id].billable.fee_usd == 1 and reads[delivered.id].fees.fee_usd == 1
    assert reads[failed.id].attempts[0].cost_class == "delivered"
    assert manager.allocations[allocation].granted == 7


async def test_unpaid_signer_can_retry_after_an_owed_timeout(
    make_engine, admin, alice, transport, usage, manager, clock
):
    engine = await make_engine(
        delivery_credit_back=True, delivery_confirmation="application", delivery_timeout_s=5
    )
    _, allocation = await charged(engine, alice, transport, usage)
    clock.advance(10)  # deadline expired between periodic passes
    transport.steps = [rejection(), transport.ok(manifest_ids=())]
    retried = await engine.jobs.run(alice, JobRequest(app=APP, max_attempts=1))
    assert [attempt.outcome for attempt in retried.job.attempts] == ["payment", "succeeded"]
    assert retried.job.attempts[0].runner_url == retried.job.attempts[1].runner_url
    assert manager.allocations[allocation].granted == Decimal("5.75")


async def test_already_applied_refusal_credits_before_the_next_runner(
    make_engine, alice, transport, usage, manager, monkeypatch
):
    engine = await make_engine(
        delivery_credit_back=True,
        runners=(
            runner(url="https://a.example", orchestrator_url="https://oa.example"),
            runner(url="https://b.example", orchestrator_url="https://ob.example"),
        ),
    )
    await allot(engine, alice)
    allocation = (await engine.store.get_actor(alice.tenant_id, alice.actor_id)).allocation_id
    balances = []

    async def call(runner, request, credential, on_signed):
        balances.append(manager.allocations[allocation].granted)
        if len(balances) == 1:
            await on_signed("a")
            usage.rows = [row("a", "sa", ".1", usd="2", allocation=allocation, manifest="a")]
            await engine.costs.sync_once()
            assert manager.allocations[allocation].granted == 5
            raise RunnerCallError("refused", "full", payment_sent=True, status_code=503, manifest_ids=("a",))
        await on_signed("b")
        return transport.ok(manifest_ids=("b",))

    monkeypatch.setattr(transport, "call", call)
    job = (await engine.jobs.run(alice, JobRequest(app=APP))).job
    assert balances == [5, 7]
    usage.rows.append(row("b", "sb", ".1", usd="1", allocation=allocation, manifest="b"))
    await engine.costs.sync_once()
    cost = await engine.costs.for_job(alice, job.id)
    assert (cost.fees.fee_usd, cost.billable.fee_usd, manager.allocations[allocation].granted) == (3, 1, 7)
