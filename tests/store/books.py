"""The books of one allocation set: a provider's ledger that also says what each allocation spent, the cost
service over a real store, and jobs written straight into it. Shared by the retention, replay and restore
tests, so they all ask the same question: does the engine still account for what the provider reports?"""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select

from livepeer_builder.contracts import ActorContext, Allowance, Money, Reconciliation, SignedSession, UsageRow
from livepeer_builder.services.costs import CostService, CostSyncWorker
from livepeer_builder.services.policy import DefaultPolicy
from livepeer_builder.store import SqlStore, purge
from livepeer_builder.store import schema as t
from livepeer_builder.testing import FakeUsageSource, FixedClock
from tests.store.conftest import make_attempt, make_job

ADMIN = ActorContext(actor_id="operator", credential_kind="clearinghouse_admin")
ALLOCATION = "alloc"


class Ledger(FakeUsageSource):
    """The provider: its usage rows, oldest first, and what each allocation spent, which is their sum."""

    async def allocation_for(self, tenant_id: str, actor_id: str) -> str | None:
        return ALLOCATION

    async def read_allowance(self, allocation_id: str) -> Allowance:
        charged = [r for r in self.rows if r.allocation_id == allocation_id and r.status == "applied"]
        spent = sum((r.computed_fee_eth or Decimal(0) for r in charged), Decimal(0))
        return Allowance(
            allocation_id=allocation_id,
            status="active",
            granted=None,
            spent=Money(amount=spent, currency="ETH"),
            available=None,
        )

    def charge(
        self,
        row_id: str,
        manifest: str | None,
        session: str | None,
        eth: str,
        at: datetime,
        *,
        usd: str | None = "1",
        status: str = "applied",
        allocation: str = ALLOCATION,
    ) -> UsageRow:
        row = UsageRow(
            id=row_id, event_id=None, status=status, manifest_id=manifest, allocation_id=allocation,  # type: ignore[arg-type]
            payment_session_id=session, request_id=None, pipeline=None, computed_fee_eth=Decimal(eth),
            computed_fee_usd=None if usd is None else Decimal(usd), currency="usd", created_at=at,
        )  # fmt: skip
        self.rows.append(row)
        return row


class Books:
    """One engine's records over a ``Ledger``, and the questions the tests ask of them."""

    alice = ActorContext(actor_id="alice", permissions=frozenset({"costs.read"}))

    def __init__(self, store: SqlStore, clock: FixedClock, ledger: Ledger) -> None:
        self.store, self.clock, self.ledger = store, clock, ledger
        self.costs = CostService(store, DefaultPolicy(), clock, CostSyncWorker(ledger, store), ledger)

    async def job(
        self,
        *sessions: str,
        state: str = "succeeded",
        payment: str = "paid",
        allocation: str = ALLOCATION,
        **fields: Any,
    ) -> UUID:
        """A job that ended now, with one attempt that paid these payment sessions, each signed once unless
        ``fields`` say otherwise. Every one names the manifest ``m``: it tells nothing apart."""
        job = make_job(self.clock, state=state)
        named = fields.pop("named", ...)  # the id, when it is not the session's name
        signed = {"paid": (1, 0), "unknown": (0, 1), "unpaid": (0, 0)}[payment]
        told = {
            "payment_state": payment, "match": "matched" if payment == "paid" else "unmatched",
            "answered": signed[0], "unanswered": signed[1],
        }  # fmt: skip
        paid = tuple(
            SignedSession(
                manifest_id="m",
                payment_session_id=(name if payment == "paid" else None) if named is ... else named,
                **(told | fields),
            )
            for name in sessions
        )
        attempt = make_attempt(job.id, self.clock, allocation_id=allocation).model_copy(
            update={"sessions": paid, "payment_sent": payment == "paid"}
        )
        await self.store.create_job(job, None)
        await self.store.start_attempt(attempt)
        await self.store.finish_attempt(attempt)
        return job.id

    async def sync_rows(self) -> None:
        """Store the ledger's rows, and work out nothing."""
        await CostSyncWorker(self.ledger, self.store).sync_once()

    async def sync(self) -> None:
        await self.costs.sync_once()

    async def purge(self, *, jobs: int | None = None, usage: int | None = None) -> tuple[int, int]:
        report = await purge(self.store.engine, self.clock.now(), jobs_days=jobs, usage_days=usage)
        return report.jobs_deleted, report.usage_rows_deleted

    async def reconcile(self, allocation: str = ALLOCATION) -> Reconciliation:
        return await self.costs.reconcile(ADMIN, "default", "alice", allocation)

    async def fee(self, job_id: UUID) -> Decimal:
        cost = await self.store.get_projection(job_id)
        assert cost is not None
        return cost.fees.fee_eth

    async def match(self, job_id: UUID) -> list[tuple[str, str | None]]:
        job = await self.store.get_job(job_id)
        assert job is not None
        return [(s.match, s.payment_session_id) for a in job.attempts for s in a.sessions]

    async def cached(self) -> Sequence[str]:
        async with self.store.engine.connect() as conn:
            return (await conn.execute(select(t.usage_rows.c.id).order_by(t.usage_rows.c.id))).scalars().all()

    def days(self, days: float) -> None:
        self.clock.advance(timedelta(days=days).total_seconds())


@asynccontextmanager
async def open_books(database_url: str, clock: FixedClock, page_size: int = 100) -> AsyncIterator[Books]:
    store = await SqlStore.connect(database_url)
    try:
        yield Books(store, clock, Ledger(page_size=page_size))
    finally:
        await store.close()
