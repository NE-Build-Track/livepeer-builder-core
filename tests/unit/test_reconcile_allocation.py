"""#115 C9: reconciliation balances again after a revoke and a second allotment.

Reconciliation compared the provider's ``spent`` for the actor's current allocation with every charge of
every job the actor ever ran. Once the actor was revoked and allotted again, the jobs the first
allocation paid were still counted against the second, so it never balanced again. It now reconciles one
allocation at a time: only the attempts that allocation paid.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import update

from livepeer_builder import BuilderEngine, EngineSupply
from livepeer_builder.contracts import (
    ActorContext,
    AllotRequest,
    JobRequest,
    Money,
    Reconciliation,
    UsageRow,
)
from livepeer_builder.errors import NotFound
from livepeer_builder.http import create_app
from livepeer_builder.protocols import AllocationCostSnapshot
from livepeer_builder.store import SqlStore
from livepeer_builder.store import schema as t
from livepeer_builder.testing import (
    FakeAllocationManager,
    FakeUsageSource,
    FixedClock,
    ScriptedTransport,
    payment_session_of,
)
from tests.conftest import EngineFactory

APP = "example/echo"


def row(row_id: str, eth: str, allocation: str, manifest: str) -> UsageRow:
    return UsageRow(
        id=row_id, event_id=f"ev-{row_id}", status="applied", manifest_id=manifest, allocation_id=allocation,
        payment_session_id=payment_session_of(manifest), request_id=None, pipeline="live", computed_fee_eth=Decimal(eth),
        computed_fee_usd=None, currency="usd", created_at=FixedClock().now(),
    )  # fmt: skip


def allot(ref: str) -> AllotRequest:
    return AllotRequest(
        operation_ref=ref,
        tenant_id="default",
        actor_id="alice",
        amount=Money(amount=Decimal(1), currency="ETH"),
    )


async def two_allocations(
    engine: BuilderEngine,
    admin: ActorContext,
    alice: ActorContext,
    transport: ScriptedTransport,
    usage: FakeUsageSource,
    manager: FakeAllocationManager,
) -> tuple[str, str]:
    """Alice pays one job (0.2) on her first allocation, is revoked and allotted again, and pays one
    job (0.3) and one forged charge (0.1) on the second. The provider reports what each spent."""
    first = (await engine.payments.allot(admin, allot("allot-1"))).allocation_id
    transport.steps = [ScriptedTransport.ok(manifest_ids=("m-1",))]
    await engine.jobs.run(alice, JobRequest(app=APP))
    await engine.payments.revoke(admin, "default", "alice")
    second = (await engine.payments.allot(admin, allot("allot-2"))).allocation_id
    assert second != first
    transport.steps = [ScriptedTransport.ok(manifest_ids=("m-2",))]
    await engine.jobs.run(alice, JobRequest(app=APP))
    usage.rows = [row("1", "0.2", first, "m-1"), row("2", "0.3", second, "m-2"), row("3", "0.1", second, "x")]
    await engine.costs.sync_once()
    manager.allocations[first].spent = Decimal("0.2")  # Batteries still reports a revoked allocation's spend
    manager.allocations[second].spent = Decimal("0.4")
    return first, second


def counted(report: Reconciliation) -> tuple[Decimal, Decimal]:
    return report.by_class["delivered"].fee_eth, report.unattributed.fee_eth


async def test_reconciliation_balances_after_a_revoke_and_a_re_allot(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, transport: ScriptedTransport,
    usage: FakeUsageSource, manager: FakeAllocationManager,
) -> None:  # fmt: skip
    engine = await make_engine(default_currency="ETH")
    first, second = await two_allocations(engine, admin, alice, transport, usage, manager)

    report = await engine.costs.reconcile(admin, "default", "alice")  # the current allocation
    assert counted(report) == (Decimal("0.3"), Decimal("0.1"))  # not the 0.2 the first allocation paid
    assert report.provider_spent == Money(amount=Decimal("0.4"), currency="ETH") and report.balanced is True
    assert report.allocation_id == second and report.other_allocations == (first,)


async def test_an_earlier_allocation_reconciles_like_the_current_one(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, transport: ScriptedTransport,
    usage: FakeUsageSource, manager: FakeAllocationManager,
) -> None:  # fmt: skip
    engine = await make_engine(default_currency="ETH")
    first, second = await two_allocations(engine, admin, alice, transport, usage, manager)

    earlier = await engine.costs.reconcile(admin, "default", "alice", first)
    assert earlier.allocation_id == first and earlier.other_allocations == (second,)
    assert counted(earlier) == (Decimal("0.2"), Decimal("0"))
    assert earlier.provider_spent == Money(amount=Decimal("0.2"), currency="ETH") and earlier.balanced is True

    named = await engine.costs.reconcile(admin, "default", "alice", second)
    assert named == await engine.costs.reconcile(admin, "default", "alice")


async def test_an_allocation_that_never_paid_for_the_actor_is_not_found(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, transport: ScriptedTransport,
    usage: FakeUsageSource, manager: FakeAllocationManager,
) -> None:  # fmt: skip
    """Otherwise an auditor of one tenant could read what any allocation spent."""
    engine = await make_engine(default_currency="ETH")
    await two_allocations(engine, admin, alice, transport, usage, manager)
    other = await engine.payments.allot(admin, allot("allot-bob").model_copy(update={"actor_id": "bob"}))
    for unknown in (other.allocation_id, "alloc_none"):
        with pytest.raises(NotFound, match="never paid"):
            await engine.costs.reconcile(admin, "default", "alice", unknown)
    with pytest.raises(NotFound, match="no allocation pays"):
        await engine.costs.reconcile(admin, "default", "nobody")


async def test_an_actor_with_one_allocation_lists_no_other(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, transport: ScriptedTransport,
    usage: FakeUsageSource, manager: FakeAllocationManager,
) -> None:  # fmt: skip
    engine = await make_engine(default_currency="ETH")
    only = (await engine.payments.allot(admin, allot("allot-1"))).allocation_id
    assert (await engine.costs.reconcile(admin, "default", "alice")).other_allocations == ()
    transport.steps = [ScriptedTransport.ok(manifest_ids=("m-1",))]
    await engine.jobs.run(alice, JobRequest(app=APP))
    usage.rows = [row("1", "0.2", only, "m-1")]
    await engine.costs.sync_once()
    manager.allocations[only].spent = Decimal("0.2")
    report = await engine.costs.reconcile(admin, "default", "alice")
    assert report.other_allocations == () and report.balanced is True


async def test_a_shared_allocation_of_the_removed_mode_still_reconciles_when_it_is_named(
    make_engine: EngineFactory, store: SqlStore, admin: ActorContext, alice: ActorContext, bob: ActorContext,
    transport: ScriptedTransport, usage: FakeUsageSource, manager: FakeAllocationManager,
) -> None:  # fmt: skip
    """An engine in the removed ``per_application`` mode stored every actor's attempts under its one shared
    allocation. That allocation is no actor's, so it is never the current one, and it still reconciles
    when it is named, over every actor of the tenant: what was paid before the upgrade can still be
    accounted for (#162)."""
    engine = await make_engine(default_currency="ETH")
    for actor_id in ("alice", "bob"):
        mine = allot(f"allot-{actor_id}").model_copy(update={"actor_id": actor_id})
        await engine.payments.allot(admin, mine)
    transport.steps = [ScriptedTransport.ok(manifest_ids=("m-1",))]
    await engine.jobs.run(alice, JobRequest(app=APP))
    transport.steps = [ScriptedTransport.ok(manifest_ids=("m-2",))]
    await engine.jobs.run(bob, JobRequest(app=APP))
    one_eth = Money(amount=Decimal(1), currency="ETH")
    shared = (await manager.create_key_for_grant("default", "shared", one_eth, "shared")).allocation_id
    async with store.engine.begin() as conn:  # the attempts as the old engine stored them
        await conn.execute(update(t.attempts).values(allocation_id=shared))
    usage.rows = [row("1", "0.2", shared, "m-1"), row("2", "0.3", shared, "m-2")]
    await engine.costs.sync_once()
    manager.allocations[shared].spent = Decimal("0.5")

    with pytest.raises(NotFound, match="no allocation pays"):
        await engine.costs.reconcile(admin, "default", None)  # nothing is the tenant's allocation
    report = await engine.costs.reconcile(admin, "default", None, shared)
    assert (report.actor_id, report.allocation_id) == (None, shared)
    assert counted(report) == (Decimal("0.5"), Decimal("0")) and report.balanced is True
    alices = await engine.costs.reconcile(admin, "default", "alice")  # her own allocation paid nothing
    assert alices.other_allocations == (shared,) and counted(alices) == (Decimal("0"), Decimal("0"))


async def test_the_rest_route_takes_the_allocation_as_a_typed_query_id(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, transport: ScriptedTransport,
    usage: FakeUsageSource, manager: FakeAllocationManager,
) -> None:  # fmt: skip
    engine = await make_engine(default_currency="ETH")
    first, second = await two_allocations(engine, admin, alice, transport, usage, manager)
    key = await engine.keys.bootstrap_admin()
    app = create_app(engine, manage_lifecycle=False)
    headers = {"Authorization": f"Bearer {key.token}"}
    route = "/v1/costs/reconciliation"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        current = await client.get(
            route, params={"tenant_id": "default", "actor_id": "alice"}, headers=headers
        )
        earlier = await client.get(
            route,
            params={"tenant_id": "default", "actor_id": "alice", "allocation_id": first},
            headers=headers,
        )
        unknown = await client.get(
            route,
            params={"tenant_id": "default", "actor_id": "alice", "allocation_id": "nope"},
            headers=headers,
        )
        long = await client.get(
            route,
            params={"tenant_id": "default", "actor_id": "alice", "allocation_id": "x" * 201},
            headers=headers,
        )
    assert current.status_code == 200
    assert (current.json()["allocation_id"], current.json()["other_allocations"]) == (second, [first])
    assert earlier.status_code == 200 and earlier.json()["balanced"] is True
    assert (earlier.json()["allocation_id"], earlier.json()["other_allocations"]) == (first, [second])
    assert unknown.status_code == 404 and long.status_code == 422


async def test_an_empty_allocation_id_is_refused_not_read_as_the_current_allocation(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, transport: ScriptedTransport,
    usage: FakeUsageSource, manager: FakeAllocationManager,
) -> None:  # fmt: skip
    """``?allocation_id=`` named an allocation, the empty one, and got the current one reconciled with a
    200, while every other value that is not the actor's is refused. It is a 422 on the route, as its
    other parameter errors are, and not found for a caller of the engine."""
    engine = await make_engine(default_currency="ETH")
    await two_allocations(engine, admin, alice, transport, usage, manager)
    with pytest.raises(NotFound, match="never paid"):
        await engine.costs.reconcile(admin, "default", "alice", "")
    key = await engine.keys.bootstrap_admin()
    app = create_app(engine, manage_lifecycle=False)
    headers = {"Authorization": f"Bearer {key.token}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        empty = await client.get(
            "/v1/costs/reconciliation",
            params={"tenant_id": "default", "actor_id": "alice", "allocation_id": ""},
            headers=headers,
        )
    assert empty.status_code == 422, empty.text
    assert empty.json()["errors"][0]["loc"] == ["query", "allocation_id"]


async def test_without_an_actor_a_named_allocation_reconciles_over_the_tenant(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, bob: ActorContext,
    transport: ScriptedTransport, usage: FakeUsageSource, manager: FakeAllocationManager,
) -> None:  # fmt: skip
    """``per_actor`` with no ``actor_id``: no allocation is the current one, so one must be named. Any
    allocation that paid an attempt in the tenant reconciles, with no actor in the answer and every
    other such allocation listed."""
    engine = await make_engine(default_currency="ETH")
    first, second = await two_allocations(engine, admin, alice, transport, usage, manager)
    bobs = (
        await engine.payments.allot(admin, allot("allot-bob").model_copy(update={"actor_id": "bob"}))
    ).allocation_id
    transport.steps = [ScriptedTransport.ok(manifest_ids=("m-3",))]
    await engine.jobs.run(bob, JobRequest(app=APP))
    usage.rows.append(row("4", "0.7", bobs, "m-3"))
    await engine.costs.sync_once()
    manager.allocations[bobs].spent = Decimal("0.7")

    with pytest.raises(NotFound, match="no allocation pays"):
        await engine.costs.reconcile(admin, "default", None)
    report = await engine.costs.reconcile(admin, "default", None, bobs)
    assert (report.actor_id, report.allocation_id) == (None, bobs)
    assert report.other_allocations == tuple(sorted((first, second)))
    assert counted(report) == (Decimal("0.7"), Decimal("0")) and report.balanced is True
    earlier = await engine.costs.reconcile(admin, "default", None, first)
    assert earlier.actor_id is None and counted(earlier) == (Decimal("0.2"), Decimal("0"))
    assert earlier.balanced is True


# -- a supplied store whose cost snapshot cannot say which allocation paid an attempt ----------------------


class _NoAttemptAllocations:
    """A supplied store from before #115: everything the SQL store does, except that its cost snapshot
    lacks ``attempt_allocations``."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        if name == "attempt_allocations":
            raise AttributeError(name)
        if name == "cost_snapshot":
            return self._snapshot
        return getattr(self._inner, name)

    def _snapshot(self) -> Any:
        return _Opened(self._inner.cost_snapshot())


class _Opened:
    def __init__(self, opening: Any) -> None:
        self._opening = opening

    async def __aenter__(self) -> _NoAttemptAllocations:
        reads = await self._opening.__aenter__()
        assert isinstance(reads, AllocationCostSnapshot)  # the packaged snapshot has the read
        return _NoAttemptAllocations(reads)

    async def __aexit__(self, *exc: object) -> None:
        await self._opening.__aexit__(*exc)


async def test_a_store_that_cannot_say_which_allocation_paid_reconciles_as_before(
    make_engine: EngineFactory, store: SqlStore, admin: ActorContext, alice: ActorContext,
    transport: ScriptedTransport, usage: FakeUsageSource, manager: FakeAllocationManager,
) -> None:  # fmt: skip
    """The read is optional for a store's cost snapshot (``AllocationCostSnapshot``). Without it the engine
    still reconciles the current allocation, counting every attempt of the actor as it did before, lists
    no other allocation, and knows no earlier one to reconcile."""
    supplied = _NoAttemptAllocations(store)
    engine = await make_engine(default_currency="ETH", supply=EngineSupply(store=supplied))
    first, second = await two_allocations(engine, admin, alice, transport, usage, manager)

    report = await engine.costs.reconcile(admin, "default", "alice")
    assert report.allocation_id == second and report.other_allocations == ()
    assert counted(report) == (Decimal("0.5"), Decimal("0.1"))  # both allocations' jobs: the old behaviour
    assert report.balanced is False
    assert await engine.costs.reconcile(admin, "default", "alice", second) == report
    with pytest.raises(NotFound, match="never paid"):
        await engine.costs.reconcile(admin, "default", "alice", first)


async def test_the_overdue_costs_listed_are_the_reconciled_allocations_own(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, transport: ScriptedTransport,
    clock: FixedClock,
) -> None:  # fmt: skip
    """Q4's list follows the reconciled allocation, as the classes do: the waiting payment sessions of the
    attempts it paid, read in the same snapshot. It followed the actor, so a revoked allocation's overdue
    jobs showed on the new one's answer (Cursor, #231)."""
    engine = await make_engine(default_currency="ETH", cost_pending_alert_s=60)
    first = (await engine.payments.allot(admin, allot("allot-1"))).allocation_id
    transport.steps = [ScriptedTransport.ok(manifest_ids=("m-1",))]
    one = (await engine.jobs.run(alice, JobRequest(app=APP))).job
    await engine.payments.revoke(admin, "default", "alice")
    second = (await engine.payments.allot(admin, allot("allot-2"))).allocation_id
    transport.steps = [ScriptedTransport.ok(manifest_ids=("m-2",))]
    two = (await engine.jobs.run(alice, JobRequest(app=APP))).job
    clock.advance(61)
    await engine.costs.sync_once()  # no usage arrives: both costs stay pending, and overdue
    current = await engine.costs.reconcile(admin, "default", "alice")
    earlier = await engine.costs.reconcile(admin, "default", "alice", first)
    assert (current.allocation_id, earlier.allocation_id) == (second, first)
    assert ([p.job_id for p in current.pending_too_long], current.pending_too_long_count) == ([two.id], 1)
    assert ([p.job_id for p in earlier.pending_too_long], earlier.pending_too_long_count) == ([one.id], 1)


class WithoutPendingReads:
    """A supplied store's cost snapshot that cannot read the overdue pending costs."""

    def __init__(self, reads: Any) -> None:
        self._reads = reads

    def __getattr__(self, name: str) -> Any:
        if name == "pending_costs_for":
            raise AttributeError(name)
        return getattr(self._reads, name)


async def test_a_snapshot_that_cannot_read_the_overdue_costs_reports_them_unknown(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, transport: ScriptedTransport,
    store: SqlStore, monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """Null, as health is for a store that cannot count: a 0 and an empty list would say nothing is
    overdue, the condition the report exists to rule out (Cursor, #231)."""
    engine = await make_engine(default_currency="ETH", cost_pending_alert_s=60)
    await engine.payments.allot(admin, allot("allot-1"))
    read = await engine.costs.reconcile(admin, "default", "alice")
    assert (read.pending_too_long, read.pending_too_long_count) == ((), 0)  # read, and nothing overdue
    snapshot = store.cost_snapshot

    @asynccontextmanager
    async def without() -> AsyncIterator[Any]:
        async with snapshot() as reads:
            yield WithoutPendingReads(reads)

    monkeypatch.setattr(store, "cost_snapshot", without)
    unread = await engine.costs.reconcile(admin, "default", "alice")
    assert (unread.pending_too_long, unread.pending_too_long_count) == (None, None)
