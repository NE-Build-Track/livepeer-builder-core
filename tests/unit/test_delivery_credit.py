"""Tenant decisions enter through the work API. An embedded worker settles failed execution and downstream delivery."""

from decimal import Decimal

import httpx
import pytest

from livepeer_builder import BuilderEngine, EngineSupply
from livepeer_builder.contracts import ActorContext, JobRequest
from livepeer_builder.contracts.delivery import DeliveryMark
from livepeer_builder.contracts.payments import AllocationTopUpRequest
from livepeer_builder.errors import (
    AccessDenied,
    InvalidRequest,
    JobFailed,
    NotFound,
    ProviderError,
    RunnerCallError,
)
from livepeer_builder.http import create_app
from livepeer_builder.testing import (
    FakeAllocationManager,
    FakeUsageSource,
    FixedClock,
    ScriptedStreamTransport,
    StreamScript,
)
from tests.conftest import EngineFactory, allot
from tests.unit.test_assembly import HeaderAuthenticator
from tests.unit.test_costs import APP, row
from tests.unit.test_payments import allot_request, usd


def rejection() -> RunnerCallError:
    return RunnerCallError(
        "payment", "balance exhausted", payment_sent=False, status_code=402, reason="allowance_exhausted"
    )


async def charged(engine, alice, transport, usage, *, amount="0.75"):
    await allot(engine, alice)
    transport.steps = [transport.ok(manifest_ids=("manifest-A",))]
    job = (await engine.jobs.run(alice, JobRequest(app=APP))).job
    allocation = job.attempts[0].allocation_id
    usage.rows = [
        row("charge-A", "session-A", "0.010", usd=amount, allocation=allocation, manifest="manifest-A")
    ]
    await engine.costs.sync_once()
    return job, allocation


@pytest.mark.parametrize("explicit", [True, False])
async def test_failed_or_timed_out_delivery_credits_with_spendable_balance(
    make_engine: EngineFactory,
    alice: ActorContext,
    admin: ActorContext,
    transport: ScriptedStreamTransport,
    usage: FakeUsageSource,
    manager: FakeAllocationManager,
    clock: FixedClock,
    explicit: bool,
) -> None:
    engine = await make_engine(
        delivery_credit_back=True, delivery_confirmation="application", delivery_timeout_s=10
    )
    job, allocation = await charged(engine, alice, transport, usage)
    assert "read_grant" not in manager.calls and "top_up_allocation" not in manager.calls
    if explicit:
        await engine.delivery.mark(admin, job.id, DeliveryMark(outcome="failed"))
        await engine.delivery.mark(admin, job.id, DeliveryMark(outcome="failed"))
    else:
        clock.advance(11)
        await engine.costs.sync_once()
        clock.advance(-5)  # a stale caller clock cannot reverse an already committed timeout
    assert manager.allocations[allocation].granted == Decimal("5.75")
    assert manager.calls.count("top_up_allocation") == 1
    with pytest.raises(ProviderError, match="final"):
        await engine.delivery.mark(admin, job.id, DeliveryMark(outcome="delivered"))
    clock.advance(20)
    transport.steps = [rejection()]
    with pytest.raises(JobFailed):
        await engine.jobs.run(alice, JobRequest(app=APP))
    assert manager.calls.count("top_up_allocation") == 1


async def test_confirmation_is_tenant_scoped_and_delivered_never_enters_a_batch(
    make_engine,
    alice,
    admin,
    transport,
    usage,
    manager,
    clock,
) -> None:
    engine = await make_engine(
        delivery_credit_back=True,
        delivery_confirmation="application",
        supply=EngineSupply(authenticators=(HeaderAuthenticator(),)),
    )
    job, _ = await charged(engine, alice, transport, usage)
    delivery = engine.delivery
    with pytest.raises(AccessDenied):
        await delivery.mark(alice, job.id, DeliveryMark(outcome="failed"))
    stranger = ActorContext(actor_id="operator", credential_kind="tenant_admin", tenant_id="elsewhere")
    with pytest.raises(NotFound):
        await delivery.mark(stranger, job.id, DeliveryMark(outcome="failed"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(engine, manage_lifecycle=False)), base_url="http://test"
    ) as client:
        url = f"/v1/jobs/{job.id}/delivery"
        assert (await client.put(url, json={"outcome": "delivered"})).status_code == 401
        issued = await engine.keys.issue(
            admin, kind="tenant_admin", actor_id="application", operation_ref="test-confirm-delivery"
        )
        confirmed = await client.put(
            url, json={"outcome": "delivered"}, headers={"Authorization": f"Bearer {issued.token}"}
        )
        assert confirmed.status_code == 204
        assert url.replace(str(job.id), "{job_id}") in (await client.get("/openapi.json")).json()["paths"]
    with pytest.raises(InvalidRequest, match="streamed"):
        await delivery.mark(admin, job.id, DeliveryMark(outcome="failed", window="not-a-stream"))
    await delivery.mark(admin, job.id, DeliveryMark(outcome="delivered"))
    clock.advance(400)
    transport.steps = [rejection()]
    with pytest.raises(JobFailed):
        await engine.jobs.run(alice, JobRequest(app=APP))
    assert not any(c in manager.calls for c in ["top_up_allocation", "read_grant"])


async def test_short_grant_keeps_the_full_batch_and_alerts(
    make_engine, alice, admin, transport, usage, manager, caplog
):
    engine = await make_engine(delivery_credit_back=True, delivery_confirmation="application")
    job, allocation = await charged(engine, alice, transport, usage, amount="1.5")
    manager._held["default"].unallocated = Decimal("1")
    await engine.delivery.mark(admin, job.id, DeliveryMark(outcome="failed"))
    assert manager.allocations[allocation].granted == 5
    assert any(getattr(rec, "event", "") == "delivery.grant_shortfall" for rec in caplog.records)
    manager._held["default"].unallocated = Decimal("2")
    restarted = await make_engine(delivery_credit_back=True)
    await restarted.costs.sync_once()
    assert manager.allocations[allocation].granted == Decimal("6.5")


async def test_lost_fund_response_reuses_amount_and_key_after_grant_is_empty(
    make_engine, alice, admin, transport, usage, manager, monkeypatch, clock
):
    engine = await make_engine(delivery_credit_back=True, delivery_confirmation="application")
    job, allocation = await charged(engine, alice, transport, usage)
    manager._held["default"].unallocated = Decimal(".75")
    send = manager.top_up_allocation
    refs = []

    async def lose_first(target, amount, key):
        refs.append(key)
        await send(target, amount, key)
        if len(refs) == 1:
            raise TimeoutError

    monkeypatch.setattr(manager, "top_up_allocation", lose_first)
    await engine.delivery.mark(admin, job.id, DeliveryMark(outcome="failed"))
    assert manager._held["default"].unallocated == 0
    restarted = await make_engine(delivery_credit_back=True)
    await restarted.costs.sync_once()
    assert len(refs) == 2 and refs[0] == refs[1]
    assert manager.allocations[allocation].granted == Decimal("5.75")
    # A row for this old request arrived behind the already committed watermark.
    usage.rows += [row("late", "session-A", "0.01", usd=".25", allocation=allocation, manifest="manifest-A")]
    manager._held["default"].unallocated = Decimal(".25")
    clock.advance(1)
    await restarted.costs.sync_once()
    assert manager.allocations[allocation].granted == 6
    assert refs[-1] != refs[0]


async def test_stream_windows_share_a_request_but_confirm_independently(
    make_engine, alice, admin, transport, usage, manager
):
    engine = await make_engine(delivery_credit_back=True, delivery_confirmation="application")
    await allot(engine, alice)
    transport.opens = [StreamScript(events=[b"result"], manifest_ids=("stream-manifest",))]
    stream = await engine.jobs.streaming.stream(alice, JobRequest(app=APP))
    async with stream:
        assert b"".join([chunk async for chunk in stream]) == b"result"
    job = await engine.jobs.get(alice, stream.job.id)
    allocation = job.attempts[0].allocation_id
    # One mark arrives before usage; both tickets intentionally have the same upstream request ID.
    await engine.delivery.mark(admin, job.id, DeliveryMark(window="ev-one", outcome="delivered"))
    usage.rows = [
        row(
            key, "stream-session", "0.01", usd=fee, manifest="stream-manifest", allocation=allocation
        ).model_copy(update={"request_id": "same-request"})
        for key, fee in [("one", ".50"), ("two", ".25")]
    ]
    await engine.costs.sync_once()
    await engine.delivery.mark(admin, job.id, DeliveryMark(window="ev-two", outcome="failed"))
    assert manager.allocations[allocation].granted == Decimal("5.25")
    assert manager.calls.count("top_up_allocation") == 1
    cost = await engine.costs.for_job(alice, job.id)
    assert cost.fees.fee_usd == Decimal(".75") and cost.billable.fee_usd == Decimal(".50")
    assert cost.billable.row_count == 1 and cost.attempts[0].cost_class == "delivered"
    assert (await engine.costs.recent(alice))[0] == cost


async def test_conditional_fund_survives_replacement_and_replay(make_engine, manager, admin):
    engine: BuilderEngine = await make_engine()
    initial = await engine.payments.allot(admin, allot_request())
    first = AllocationTopUpRequest(
        amount=usd("1"), operation_ref="credit-a", expected_allocation_id=initial.allocation_id
    )
    receipt = await engine.payments.top_up(admin, "default", "alice", first)
    await engine.payments.revoke(admin, "default", "alice")
    replacement = await engine.payments.allot(
        admin, allot_request().model_copy(update={"operation_ref": "replace"})
    )
    assert await engine.payments.top_up(admin, "default", "alice", first) == receipt
    with pytest.raises(InvalidRequest, match="expected allocation"):
        await engine.payments.top_up(
            admin, "default", "alice", first.model_copy(update={"operation_ref": "credit-b"})
        )
    assert manager.allocations[replacement.allocation_id].granted == 5


async def test_unmarked_window_times_out_while_the_stream_is_still_open(
    make_engine, alice, transport, usage, manager, clock
):
    engine = await make_engine(
        delivery_credit_back=True, delivery_confirmation="application", delivery_timeout_s=5
    )
    await allot(engine, alice)
    transport.opens = [StreamScript(events=[b"part", 30.0], manifest_ids=("open-stream",))]
    stream = await engine.jobs.streaming.stream(alice, JobRequest(app=APP))
    try:
        allocation = (await engine.jobs.get(alice, stream.job.id)).attempts[0].allocation_id
        usage.rows = [row("open", "session", "1", usd=".314", manifest="open-stream", allocation=allocation)]
        await engine.costs.sync_once()
        clock.advance(6)
        await engine.costs.sync_once()
        assert manager.allocations[allocation].granted == Decimal("5.314")
        assert (await engine.jobs.get(alice, stream.job.id)).state == "running"
    finally:
        await stream.aclose()


@pytest.mark.parametrize("status", [400, 502])
async def test_mixed_terminal_stream_respects_confirmed_window_and_holds_uncertain_cost(
    make_engine, alice, admin, transport, usage, manager, status
):
    engine = await make_engine(delivery_credit_back=True, delivery_confirmation="application")
    await allot(engine, alice)
    transport.opens = [StreamScript(events=[b"partial"], manifest_ids=("stream",), status_code=status)]
    stream = await engine.jobs.streaming.stream(alice, JobRequest(app=APP, return_http_errors=True))
    await engine.delivery.mark(admin, stream.job.id, DeliveryMark(window="ev-one", outcome="delivered"))
    await engine.delivery.mark(admin, stream.job.id, DeliveryMark(window="ev-two", outcome="failed"))
    async with stream:
        assert b"".join([chunk async for chunk in stream]) == b"partial"
    assert stream.job.state == ("failed" if status == 400 else "uncertain")
    allocation = stream.job.attempts[0].allocation_id
    usage.rows = [
        row(key, "s", ".1", usd=fee, manifest="stream", allocation=allocation)
        for key, fee in [("one", "1"), ("two", "2")]
    ]
    await engine.costs.sync_once()
    cost = await engine.costs.for_job(alice, stream.job.id)
    assert cost.fees.fee_usd == 3 and cost.billable.fee_usd == (1 if status == 400 else 0)
    assert manager.allocations[allocation].granted == (7 if status == 400 else 5)
    assert (await engine.costs.recent(alice))[0] == cost
