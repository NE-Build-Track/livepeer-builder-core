"""A real engine for the commerce fixture's tests, with a shop on a file of its own.

The engine writes cost events as it does in production: a usage row for the job's payment session, then a
cost sync. ``World.charge`` does both.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from commerce_example import Shop
from embedded_example import SECRET, SignedSsoHeaderAuthenticator

from livepeer_builder import (
    ActorContext,
    AllotRequest,
    BuilderEngine,
    EngineSupply,
    Money,
    Operation,
    UsageRow,
)
from livepeer_builder.testing import (
    FakeAllocationManager,
    FakeUsageSource,
    FixedClock,
    ScriptedTransport,
    make_engine,
)

PERMISSIONS = frozenset(
    {Operation.JOBS_RUN, Operation.JOBS_READ, Operation.COSTS_READ, Operation.DISCOVER, Operation.EVENTS_READ}
)
BUYER = ActorContext(actor_id="alice", tenant_id="acme", permissions=PERMISSIONS)
OTHER = ActorContext(actor_id="bob", tenant_id="acme", permissions=PERMISSIONS)
ELSEWHERE = ActorContext(actor_id="alice", tenant_id="globex", permissions=PERMISSIONS)
OPERATOR = ActorContext(actor_id="ops", credential_kind="clearinghouse_admin")
READS = frozenset({Operation.JOBS_READ, Operation.COSTS_READ, Operation.EVENTS_READ})


def reader(tenant_id: str) -> ActorContext:
    """The fixture's own credential for a tenant: an auditor's, whose feed holds every actor's events."""
    return ActorContext(
        actor_id="invoicing", tenant_id=tenant_id, credential_kind="auditor", permissions=READS
    )


READER = reader("acme")


@dataclass
class World:
    shop: Shop
    engine: BuilderEngine
    transport: ScriptedTransport
    usage: FakeUsageSource
    clock: FixedClock
    path: Path

    async def charge(self, actor: ActorContext, job_id: UUID, usd: str) -> None:
        """A charge of ``usd`` for the job's payment session, and a cost sync: the engine writes its cost
        event, ``cost.observed`` the first time and ``cost.corrected`` after."""
        job = await self.engine.jobs.get(actor, job_id)
        attempt = job.attempts[-1]
        session = attempt.sessions[0]
        row = f"u{len(self.usage.rows) + 1}"
        self.usage.rows.append(
            UsageRow(
                id=row,
                event_id=f"ev-{row}",
                status="applied",
                manifest_id=session.manifest_id,
                allocation_id=attempt.allocation_id,
                payment_session_id=session.payment_session_id,
                request_id=None,
                pipeline="live",
                computed_fee_eth=Decimal("0.001"),
                computed_fee_usd=Decimal(usd),
                currency="usd",
                created_at=self.clock.now(),
            )
        )
        await self.engine.costs.sync_now(OPERATOR)

    def restart(self) -> Shop:
        """A new process on the same file: a new ``Shop``, and the old one's connection closed."""
        self.shop.ledger.close()
        self.shop = Shop(self.engine, self.path)
        return self.shop


def spy(monkeypatch: pytest.MonkeyPatch, target: object, name: str) -> list[tuple[Any, ...]]:
    """The arguments of every call of ``target.name``, which still runs."""
    calls: list[tuple[Any, ...]] = []
    real = getattr(target, name)

    async def spied(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        return await real(*args, **kwargs)

    monkeypatch.setattr(target, name, spied)
    return calls


@pytest.fixture
async def make_world(tmp_path: Path) -> AsyncIterator[Callable[..., Awaitable[World]]]:
    """``await make_world(**settings)``: the settings are ``EngineSettings`` fields, such as retention."""
    async with AsyncExitStack() as stack:

        async def made(**settings: Any) -> World:
            transport, usage, clock = ScriptedTransport(), FakeUsageSource(), FixedClock()
            transport.steps = [ScriptedTransport.ok() for _ in range(20)]
            manager = FakeAllocationManager()
            for tenant_id in ("acme", "globex"):
                manager.add_grant(tenant_id)
            supply = EngineSupply(
                transport=transport,
                allocation_manager=manager,
                grants_manager=manager,
                usage_source=usage,
                clock=clock,
                authenticators=(SignedSsoHeaderAuthenticator(SECRET),),
                api_keys=None,
            )
            engine = await stack.enter_async_context(make_engine(supply=supply, **settings))
            for actor in (BUYER, OTHER, ELSEWHERE):
                await engine.payments.allot(
                    OPERATOR,
                    AllotRequest(
                        operation_ref=f"allot:{actor.tenant_id}:{actor.actor_id}",
                        tenant_id=actor.tenant_id,
                        actor_id=actor.actor_id,
                        amount=Money(amount=Decimal(5), currency="USD"),
                    ),
                )
            path = tmp_path / "commerce.db"
            world = World(Shop(engine, path), engine, transport, usage, clock, path)
            stack.callback(lambda: world.shop.ledger.close())
            return world

        yield made


@pytest.fixture
async def world(make_world: Callable[..., Awaitable[World]]) -> World:
    return await make_world()
