"""A tenant's delivery decisions and the single credit attempted on an unpaid signer balance rejection."""

import asyncio
import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from uuid import UUID
from weakref import WeakValueDictionary

from livepeer_builder.contracts import ActorContext, Job, JobCost, Operation, ResourceRef, UsageRow
from livepeer_builder.contracts.common import MAX_AMOUNT
from livepeer_builder.contracts.delivery import DeliveryMark
from livepeer_builder.errors import InvalidRequest
from livepeer_builder.protocols import AccessPolicy, Clock
from livepeer_builder.protocols.delivery import DeliveryRepo
from livepeer_builder.services.allocation_funding import AllocationFunding

_LOG = logging.getLogger(__name__)


class DeliveryCredits:
    def __init__(
        self,
        records: DeliveryRepo,
        funding: AllocationFunding,
        clock: Clock,
        policy: AccessPolicy,
        timeout_s: int,
    ) -> None:
        self._records, self._funding = records, funding
        self._clock, self._policy = clock, policy
        self._timeout = timedelta(seconds=timeout_s)
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def begin(self, job: Job, *, streamed: bool) -> None:
        await self._records.begin_delivery(job, streamed, self._clock.now() + self._timeout)

    async def mark(self, caller: ActorContext, job_id: UUID, mark: DeliveryMark) -> None:
        self._policy.check(
            caller, Operation.ADMIN_ALLOCATIONS, ResourceRef(kind="job", tenant_id=caller.tenant_id)
        )
        await self._records.mark_delivery(caller.tenant_id, job_id, mark, self._clock.now())

    async def observe(self, job: Job, cost: JobCost, rows: Sequence[UsageRow], version: int) -> None:
        # Reuse M4's classification and session matcher. A cost class alone never identifies a charge.
        reportable = {
            a.attempt_number for a in cost.attempts if a.cost_class != "pending" or job.state == "running"
        }
        owned = {
            (a.allocation_id, s.payment_session_id, s.manifest_id)
            for a in job.attempts
            if a.number in reportable
            for s in a.sessions
            if s.match == "matched" and s.payment_state == "paid"
        }
        matched = [
            r
            for r in rows
            if r.status == "applied"
            and r.allocation_id
            and r.payment_session_id
            and (r.allocation_id, r.payment_session_id, r.manifest_id) in owned
        ]
        if matched:
            await self._records.delivery_evidence(job.id, version, matched, self._clock.now() + self._timeout)

    async def reconcile(self, job: Job, allocation_id: str, rejected_since: datetime) -> bool:
        """Permit one retry of an unpaid attempt after recovering its owner's credit."""
        try:
            async with self._locks.setdefault(allocation_id, asyncio.Lock()):
                return await self._reconcile(job, allocation_id, rejected_since)
        except Exception as error:
            _LOG.error(
                "could not credit failed deliveries",
                extra={
                    "event": "delivery.credit_failed",
                    "tenant_id": job.tenant_id,
                    "actor_id": job.actor_id,
                    "allocation_id": allocation_id,
                    "job_id": str(job.id),
                    "reason": type(error).__name__,
                },
            )
            return False

    async def _reconcile(self, job: Job, allocation_id: str, rejected_since: datetime) -> bool:
        owner = await self._funding.owner(job.tenant_id, job.actor_id, allocation_id)
        if owner is None:
            return False
        batch = await self._records.prepare_credit(owner, self._clock.now(), rejected_since)
        if isinstance(batch, bool):
            return batch

        async def check_funding() -> None:
            grant = await self._funding.grant(owner)
            if (
                grant.tenant_id != owner.grant_id
                or grant.status != "active"
                or grant.unallocated.currency != batch.amount.currency
                or grant.unallocated.amount < batch.amount.amount
                or batch.amount.amount > MAX_AMOUNT
            ):
                _LOG.error(
                    "grant cannot cover failed deliveries",
                    extra={
                        "event": "delivery.grant_shortfall",
                        "grant_id": owner.grant_id,
                        "allocation_id": allocation_id,
                        "owed": str(batch.amount.amount),
                        "available": str(grant.unallocated.amount),
                    },
                )
                raise InvalidRequest("the grant cannot cover the entire credit batch")

        await self._records.authorize_credit(batch, check_funding)
        async with self._records.transfer_credit(batch, self._clock.now) as send:
            if send:
                await self._funding.top_up(owner, batch)
        return await self._funding.owner(job.tenant_id, job.actor_id, allocation_id) is not None
