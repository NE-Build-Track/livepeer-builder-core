"""Tenant decisions enter through the work API. Only a signer's unpaid 402 can move grant funds."""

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
async def test_failed_or_timed_out_request_retries_only_on_an_unpaid_402(
    make_engine: EngineFactory,
    alice: ActorContext,
    admin: ActorContext,
    transport: ScriptedStreamTransport,
    usage: FakeUsageSource,
    manager: FakeAllocationManager,
    clock: FixedClock,
    explicit: bool,
) -> None:
    engine = await make_engine(delivery_credit_back=True, delivery_timeout_s=10)
    job, allocation = await charged(engine, alice, transport, usage)
    marks = engine.delivery
    if explicit:
        await marks.mark(admin, job.id, DeliveryMark(outcome="failed"))
        await marks.mark(admin, job.id, DeliveryMark(outcome="failed"))
    else:
        clock.advance(11)
    assert "read_grant" not in manager.calls and "top_up_allocation" not in manager.calls

    transport.steps = [
        RunnerCallError("payment", "denied", payment_sent=False, status_code=403, reason="not_authorized")
    ]
    with pytest.raises(JobFailed):
        await engine.jobs.run(alice, JobRequest(app=APP))
    assert "top_up_allocation" not in manager.calls
    transport.steps = [rejection(), transport.ok(manifest_ids=("manifest-B",))]
    retried = await engine.jobs.run(alice, JobRequest(app=APP, max_attempts=1))
    assert [a.outcome for a in retried.job.attempts] == ["payment", "succeeded"]
    assert retried.job.attempts[0].runner_url == retried.job.attempts[1].runner_url
    assert manager.allocations[allocation].granted == Decimal("5.75")
    assert manager.calls.count("top_up_allocation") == 1
    if not explicit:
        clock.advance(-5)  # a caller that read its clock before expiry cannot reverse the committed timeout
    with pytest.raises(ProviderError, match="final"):
        await marks.mark(admin, job.id, DeliveryMark(outcome="delivered"))

    clock.advance(10)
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
        delivery_credit_back=True, supply=EngineSupply(authenticators=(HeaderAuthenticator(),))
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
    engine = await make_engine(delivery_credit_back=True)
    job, allocation = await charged(engine, alice, transport, usage, amount="1.5")
    await engine.delivery.mark(admin, job.id, DeliveryMark(outcome="failed"))
    manager._held["default"].unallocated = Decimal("1")
    transport.steps = [rejection()]
    with pytest.raises(JobFailed):
        await engine.jobs.run(alice, JobRequest(app=APP))
    assert manager.allocations[allocation].granted == 5
    assert any(getattr(rec, "event", "") == "delivery.grant_shortfall" for rec in caplog.records)
    manager._held["default"].unallocated = Decimal("2")
    transport.steps = [rejection(), transport.ok(manifest_ids=())]
    await engine.jobs.run(alice, JobRequest(app=APP))
    assert manager.allocations[allocation].granted == Decimal("6.5")


async def test_lost_fund_response_reuses_amount_and_key_after_grant_is_empty(
    make_engine, alice, admin, transport, usage, manager, monkeypatch, clock
):
    engine = await make_engine(delivery_credit_back=True)
    job, allocation = await charged(engine, alice, transport, usage)
    manager._held["default"].unallocated = Decimal(".75")
    await engine.delivery.mark(admin, job.id, DeliveryMark(outcome="failed"))
    send = manager.top_up_allocation
    refs = []

    async def lose_first(target, amount, key):
        refs.append(key)
        await send(target, amount, key)
        if len(refs) == 1:
            raise TimeoutError

    monkeypatch.setattr(manager, "top_up_allocation", lose_first)
    transport.steps = [rejection(), rejection(), transport.ok(manifest_ids=())]
    with pytest.raises(JobFailed):
        await engine.jobs.run(alice, JobRequest(app=APP))
    assert manager._held["default"].unallocated == 0
    await engine.jobs.run(alice, JobRequest(app=APP))
    assert len(refs) == 2 and refs[0] == refs[1]
    assert manager.allocations[allocation].granted == Decimal("5.75")
    # A row for this old request arrived behind the already committed watermark.
    usage.rows += [row("late", "session-A", "0.01", usd=".25", allocation=allocation, manifest="manifest-A")]
    await engine.costs.sync_once()
    manager._held["default"].unallocated = Decimal(".25")
    clock.advance(1)
    transport.steps = [rejection(), transport.ok(manifest_ids=())]
    await engine.jobs.run(alice, JobRequest(app=APP))
    assert manager.allocations[allocation].granted == 6
    assert refs[-1] != refs[0]


async def test_stream_windows_share_a_request_but_confirm_independently(
    make_engine, alice, admin, transport, usage, manager
):
    engine = await make_engine(delivery_credit_back=True)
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
    transport.steps = [rejection(), transport.ok(manifest_ids=())]
    await engine.jobs.run(alice, JobRequest(app=APP))
    assert manager.allocations[allocation].granted == Decimal("5.25")
    assert manager.calls.count("top_up_allocation") == 1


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
    engine = await make_engine(delivery_credit_back=True, delivery_timeout_s=5)
    await allot(engine, alice)
    transport.opens = [StreamScript(events=[b"part", 30.0], manifest_ids=("open-stream",))]
    stream = await engine.jobs.streaming.stream(alice, JobRequest(app=APP))
    try:
        allocation = (await engine.jobs.get(alice, stream.job.id)).attempts[0].allocation_id
        usage.rows = [row("open", "session", "1", usd=".314", manifest="open-stream", allocation=allocation)]
        await engine.costs.sync_once()
        clock.advance(6)
        transport.steps = [rejection(), transport.ok(manifest_ids=())]
        await engine.jobs.run(alice, JobRequest(app=APP))
        assert manager.allocations[allocation].granted == Decimal("5.314")
        assert (await engine.jobs.get(alice, stream.job.id)).state == "running"
    finally:
        await stream.aclose()
