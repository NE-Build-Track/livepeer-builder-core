"""Capture uniquely attributed charges and freeze one exact, replayable credit per allocation.

The first statement of each critical transaction is a write. It acquires the same owner row on
PostgreSQL and the writer lock on SQLite. Batch membership and authorization commit before the remote
call. A crash after the call reuses its exact reference and amount, including after a grant balance
has changed. Late usage can still join the next batch regardless of its original event timestamp.
"""

from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal, localcontext
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from livepeer_builder.contracts import ActorAllocation, CostClass, Job, Money, UsageRow
from livepeer_builder.contracts.delivery import CreditBatch, DeliveryMark
from livepeer_builder.errors import InvalidRequest, NotFound, ProviderError
from livepeer_builder.store import schema as t
from livepeer_builder.store.delivery_queries import eligible, evidence_rows
from livepeer_builder.store.rows import insert_once

_requests, _windows = t.delivery_requests, t.delivery_windows
_charges, _accounts = t.delivery_charges, t.credit_accounts


class SqlDelivery:
    engine: AsyncEngine

    async def begin_delivery(self, job: Job, streamed: bool, due: datetime, application: bool) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                insert_once(conn, _requests).values(
                    job_id=str(job.id),
                    actor_id=job.actor_id,
                    tenant_id=job.tenant_id,
                    streamed=streamed,
                    application_confirmation=application,
                )
            )
            if not streamed:
                await _window(conn, str(job.id), "", due)

    async def mark_delivery(self, tenant_id: str, job_id: UUID, mark: DeliveryMark, now: datetime) -> None:
        key = str(job_id)
        async with self.engine.begin() as conn:
            scope = and_(_requests.c.job_id == key, _requests.c.tenant_id == tenant_id)
            if not (
                await conn.execute(update(_requests).where(scope).values(streamed=_requests.c.streamed))
            ).rowcount:
                raise NotFound("no tracked request for this tenant")
            streamed, application = (
                await conn.execute(
                    select(_requests.c.streamed, _requests.c.application_confirmation).where(scope)
                )
            ).one()
            if not application:
                raise InvalidRequest("this job uses engine delivery confirmation")
            if streamed != bool(mark.window):
                raise InvalidRequest(
                    "a streamed request needs a signed-ticket window; an immediate request omits it"
                )
            window = mark.window or ""
            # The tenant may have seen the signed event before its usage reaches cost sync.
            if streamed:
                created = await conn.execute(
                    insert_once(conn, _windows).values(
                        job_id=key, window=window, due_at=now, outcome=mark.outcome
                    )
                )
                if created.rowcount:
                    return
            row = and_(_windows.c.job_id == key, _windows.c.window == window)
            prior = (await conn.execute(select(_windows).where(row).with_for_update())).mappings().one()
            if prior["outcome"] == mark.outcome:
                return
            timed_out = prior["due_at"] <= now
            if prior["outcome"] is not None or (timed_out and mark.outcome == "delivered"):
                raise ProviderError(409, "delivery outcome is final")
            await conn.execute(update(_windows).where(row).values(outcome=mark.outcome))

    async def delivery_evidence(
        self, job: Job, version: int, rows: Sequence[tuple[UsageRow, CostClass]], due: datetime
    ) -> None:
        key = str(job.id)
        async with self.engine.begin() as conn:
            current_job = select(t.jobs.c.id).where(
                t.jobs.c.id == key, t.jobs.c.state == job.state, t.jobs.c.evidence_version == version
            )
            tracked = (
                await conn.execute(
                    update(_requests)
                    .where(_requests.c.job_id.in_(current_job))
                    .values(streamed=_requests.c.streamed)
                    .returning(_requests.c.streamed)
                )
            ).scalar()
            if tracked is None:  # old snapshot, or a job never enrolled by this tenant
                return
            for row, classification in rows:
                # event_id is the published signer ticket; a cached provider row ID is also a stable window.
                window = (row.event_id or row.id) if tracked else ""
                if tracked:
                    await _window(conn, key, window, due)
                values = dict(
                    job_id=key,
                    window=window,
                    allocation_id=row.allocation_id,
                    version=version,
                    cost_class=classification,
                    fee_usd=_amount(row.computed_fee_usd),
                    fee_eth=_amount(row.computed_fee_eth),
                )
                await conn.execute(insert_once(conn, _charges).values(usage_id=row.id, **values))
                await conn.execute(
                    update(_charges)
                    .where(
                        _charges.c.usage_id == row.id,
                        _charges.c.job_id == key,
                        _charges.c.batch.is_(None),
                        _charges.c.version <= version,
                    )
                    .values(**values)
                )

    async def unobserved_streams(self) -> set[UUID]:
        # The usage cursor may have committed just before the prior worker exited. Running jobs have
        # no stored projection; discover missing or stale evidence without needing another provider row.
        sessions, usage = t.payment_sessions, t.usage_rows
        query = (
            select(_requests.c.job_id)
            .join(t.jobs, t.jobs.c.id == _requests.c.job_id)
            .join(sessions, sessions.c.job_id == _requests.c.job_id)
            .join(usage, usage.c.payment_session_id == sessions.c.payment_session_id)
            .outerjoin(_charges, _charges.c.usage_id == usage.c.id)
            .where(
                t.jobs.c.state == "running",
                sessions.c.match_status == "matched",
                sessions.c.payment_state == "paid",
                usage.c.status == "applied",
                or_(_charges.c.cost_class.is_(None), _charges.c.version != t.jobs.c.evidence_version),
            )
            .distinct()
        )
        async with self.engine.connect() as conn:
            return {UUID(key) for key in (await conn.execute(query)).scalars()}

    async def credit_candidates(self, now: datetime, job_id: UUID | None) -> list[tuple[str, str, str]]:
        # A frozen batch is owed even after a lost reply or a grant shortfall. New work must still
        # match current evidence. Read only the candidate owners before locking a given allocation.
        query = (
            evidence_rows(_requests.c.tenant_id, _requests.c.actor_id, _charges.c.allocation_id)
            .outerjoin(_accounts, _accounts.c.allocation_id == _charges.c.allocation_id)
            .where(or_(eligible(now), _accounts.c.batch == _charges.c.batch))
        )
        if job_id is not None:
            query = query.where(_requests.c.job_id == str(job_id))
        async with self.engine.connect() as conn:
            return [
                (tenant, actor, allocation)
                for tenant, actor, allocation in await conn.execute(query.distinct())
            ]

    async def prepare_credit(
        self, owner: ActorAllocation, now: datetime, rejected_since: datetime | None
    ) -> CreditBatch | bool:
        async with self.engine.begin() as conn:
            allocation = owner.allocation_id
            await conn.execute(insert_once(conn, _accounts).values(allocation_id=allocation))
            account = await _lock_account(conn, allocation)
            if account["batch"]:
                return _batch(account)
            scope = and_(_requests.c.tenant_id == owner.tenant_id, _requests.c.actor_id == owner.actor_id)
            # Seal expired windows before claiming their money. A mark racing the deadline either
            # commits first, or reads the final failure, even when its caller observed an earlier clock.
            outstanding = evidence_rows(_charges.c.job_id, _charges.c.window).where(
                scope,
                _charges.c.allocation_id == allocation,
                eligible(now),
                or_(
                    and_(_requests.c.application_confirmation.is_(True), _windows.c.due_at <= now),
                    and_(
                        or_(_requests.c.streamed.is_(True), t.jobs.c.state == "failed"),
                        _charges.c.cost_class == "failed_after_payment",
                    ),
                ),
            )
            await conn.execute(
                update(_windows)
                .where(
                    tuple_(_windows.c.job_id, _windows.c.window).in_(outstanding),
                    _windows.c.outcome.is_(None),
                )
                .values(outcome="failed")
            )
            fee = _charges.c.fee_usd if owner.currency == "USD" else _charges.c.fee_eth
            fees_owed = evidence_rows(_charges.c.usage_id).where(
                scope,
                eligible(now),
                fee.is_not(None),
                _charges.c.allocation_id == allocation,
            )
            ref = str(uuid4())
            await conn.execute(update(_charges).where(_charges.c.usage_id.in_(fees_owed)).values(batch=ref))
            membership = and_(_charges.c.allocation_id == allocation, _charges.c.batch == ref)
            # SQLite SUM casts decimal strings to binary floats. Group identical fees once in SQL and
            # sum their exact multiplicities, with ample precision for the stored 64-character amounts.
            amounts = await conn.execute(select(fee, func.count()).where(membership).group_by(fee))
            with localcontext() as context:
                context.prec = 90
                total = sum((Decimal(value) * count for value, count in amounts), Decimal(0))
            if total <= 0:
                # Keep a correction with the next positive fees. No transfer consumes a non-positive sum.
                await conn.execute(update(_charges).where(membership).values(batch=None))
                return (
                    rejected_since is not None
                    and account["credited_at"] is not None
                    and account["credited_at"] >= rejected_since
                )
            await conn.execute(
                update(_accounts)
                .where(_accounts.c.allocation_id == allocation)
                .values(batch=ref, amount=str(total), currency=owner.currency, authorized=False)
            )
            return CreditBatch(
                reference=ref, allocation_id=allocation, amount=Money(amount=total, currency=owner.currency)
            )

    async def authorize_credit(self, batch: CreditBatch, check: Callable[[], Awaitable[None]]) -> None:
        async with self.engine.begin() as conn:
            account = await _lock_account(conn, batch.allocation_id)
            if account["batch"] == batch.reference and not account["authorized"]:
                await check()
                await conn.execute(
                    update(_accounts)
                    .where(_accounts.c.allocation_id == batch.allocation_id)
                    .values(authorized=True)
                )

    @asynccontextmanager
    async def transfer_credit(self, batch: CreditBatch, now: Callable[[], datetime]) -> AsyncIterator[bool]:
        async with self.engine.begin() as conn:
            account = await _lock_account(conn, batch.allocation_id)
            if account["batch"] != batch.reference:
                yield False  # another rejection already finished this batch
                return
            if not account["authorized"]:
                raise InvalidRequest("credit batch is awaiting sufficient grant funding")
            yield True
            await conn.execute(
                update(_accounts)
                .where(_accounts.c.allocation_id == batch.allocation_id)
                .values(
                    watermark=_accounts.c.watermark + 1,
                    credited_at=now(),
                    batch=None,
                    amount=None,
                    currency=None,
                    authorized=False,
                )
            )


def _amount(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


def _batch(account: Any) -> CreditBatch:
    return CreditBatch(
        reference=account["batch"],
        allocation_id=account["allocation_id"],
        amount=Money(amount=Decimal(account["amount"]), currency=account["currency"]),
    )


async def _lock_account(conn: AsyncConnection, allocation: str) -> Any:
    key = _accounts.c.allocation_id == allocation
    await conn.execute(update(_accounts).where(key).values(watermark=_accounts.c.watermark))
    return (await conn.execute(select(_accounts).where(key))).mappings().one()


async def _window(conn: AsyncConnection, job: str, window: str, due: datetime) -> None:
    await conn.execute(insert_once(conn, _windows).values(job_id=job, window=window, due_at=due))
