"""Two worker processes share one database, one batch, and one provider transfer."""

import asyncio
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select, text

from livepeer_builder.contracts import ActorAllocation, SecretRef
from livepeer_builder.contracts.delivery import DeliveryMark
from livepeer_builder.services.allocation_funding import AllocationFunding
from livepeer_builder.services.delivery import DeliveryCredits
from livepeer_builder.services.policy import DefaultPolicy
from livepeer_builder.store import SqlStore, create_engine, upgrade
from livepeer_builder.store import schema as t
from livepeer_builder.store.migrate import downgrade
from livepeer_builder.testing import FakeAllocationManager
from tests.store.conftest import make_job
from tests.unit.test_costs import row


async def test_two_workers_finish_a_persisted_batch_once(database_url, clock, monkeypatch):
    first = await SqlStore.connect(database_url)
    second = await SqlStore.connect(database_url, migrate=False)
    job = make_job(clock)
    manager = FakeAllocationManager()
    manager.add_grant("default")
    now = clock.now()
    try:
        await first.create_job(job, None)
        owner = ActorAllocation(
            tenant_id=job.tenant_id,
            actor_id=job.actor_id,
            grant_id=job.tenant_id,
            allocation_id="original",
            api_key_id="test",
            secret_ref=SecretRef(ref="test"),
            currency="USD",
            status="active",
            created_at=now,
            updated_at=now,
        )
        await first.save_actor(owner)
        await first.begin_delivery(job, False, now + timedelta(minutes=5), True)
        await first.mark_delivery(job.tenant_id, job.id, DeliveryMark(outcome="failed"), now)
        await first.delivery_evidence(
            job,
            0,
            [
                (
                    row(
                        "x", "session", "0.1", usd="0.123456789012345678", allocation="original", manifest="m"
                    ),
                    "delivered",
                )
            ],
            now,
        )
        entered = asyncio.Event()
        release = asyncio.Event()
        applied = []

        async def fund(target, amount, reference):
            applied.append((target, amount.amount, reference))
            entered.set()
            await release.wait()

        monkeypatch.setattr(manager, "top_up_allocation", fund)
        workers = [
            DeliveryCredits(db, AllocationFunding(db, manager), clock, DefaultPolicy(), 300)
            for db in (first, second)
        ]
        task = asyncio.create_task(workers[0].recover(job.id))
        await asyncio.wait_for(entered.wait(), 5)
        other = asyncio.create_task(workers[1].reconcile(job, "original", now))
        await asyncio.sleep(0)
        release.set()
        assert await asyncio.gather(task, other) == [None, True]
        assert len(applied) == 1 and applied[0][:2] == ("original", Decimal("0.123456789012345678"))
        async with first.engine.connect() as conn:
            account = (await conn.execute(select(t.credit_accounts))).mappings().one()
            assert account["watermark"] == 1 and account["batch"] is None
            assert (await conn.execute(select(t.delivery_charges.c.batch))).scalar_one() == applied[0][2]
        assert not await workers[0].reconcile(job, "replacement", now)
    finally:
        await first.close()
        await second.close()


async def test_existing_confirmations_survive_the_column_rename(database_url):
    engine = create_engine(database_url)
    try:
        await upgrade(engine, "0018")
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO lpb_delivery_requests (job_id, tenant_id, actor_id, streamed, application_confirmation) "
                    "VALUES (:job, 'tenant', 'actor', false, :marked)"
                ),
                [{"job": "app", "marked": True}, {"job": "engine", "marked": False}],
            )
        await upgrade(engine)
        async with engine.connect() as conn:
            modes = await conn.execute(
                select(t.delivery_requests.c.job_id, t.delivery_requests.c.requires_delivery_mark)
            )
            assert {job: marked for job, marked in modes} == {"app": True, "engine": False}
        await downgrade(engine, "0018")
        async with engine.connect() as conn:
            modes = await conn.execute(
                text("SELECT job_id, application_confirmation FROM lpb_delivery_requests")
            )
            assert {job: bool(marked) for job, marked in modes} == {"app": True, "engine": False}
    finally:
        await engine.dispose()
