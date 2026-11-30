"""Settle each matched charge when execution or the tenant's final handoff proves its fee is owed."""

import asyncio
import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from uuid import UUID
from weakref import WeakValueDictionary

from livepeer_builder.contracts import ActorContext, CostClass, Job, JobCost, Operation, ResourceRef, UsageRow
from livepeer_builder.contracts.common import MAX_AMOUNT
from livepeer_builder.contracts.delivery import DeliveryMark
from livepeer_builder.errors import InvalidRequest
from livepeer_builder.protocols import AccessPolicy, Clock
from livepeer_builder.protocols.delivery import DeliveryRepo
from livepeer_builder.services.allocation_funding import AllocationFunding
from livepeer_builder.services.cost_classes import classify, credit_class, matched_sessions

_LOG = logging.getLogger(__name__)


class DeliveryCredits:
    def __init__(
        self,
        records: DeliveryRepo,
        funding: AllocationFunding,
        clock: Clock,
        policy: AccessPolicy,
        timeout_s: int,
        *,
        application_confirmation: bool = False,
    ) -> None:
        self._records, self._funding = records, funding
        self._clock, self._policy = clock, policy
        self._timeout = timedelta(seconds=timeout_s)
        self._application = application_confirmation
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def begin(self, job: Job, *, streamed: bool) -> None:
        await self._records.begin_delivery(
            job, streamed, self._clock.now() + self._timeout, self._application
        )

    async def mark(self, caller: ActorContext, job_id: UUID, mark: DeliveryMark) -> None:
        self._policy.check(
            caller, Operation.ADMIN_ALLOCATIONS, ResourceRef(kind="job", tenant_id=caller.tenant_id)
        )
        await self._records.mark_delivery(caller.tenant_id, job_id, mark, self._clock.now())
        if mark.outcome == "failed":
            await self.recover(job_id)

    async def execution_changed(self, job_id: UUID) -> None:
        """Usage can already be present when a paid attempt fails or an async result is committed."""
        try:
            found = await self._records.job_for_projection(job_id)
            if found is not None:
                job, version = found
                sessions = sorted(matched_sessions(job))
                if sessions:
                    rows = await self._records.usage_for_payment_sessions(sessions)
                    await self.observe(job, classify(job, rows), rows, version)
                    await self.recover(job_id)
        except Exception:
            # Execution has already committed. Normal cost sync retries from the durable job and usage.
            _LOG.exception(
                "could not observe delivery",
                extra={"event": "delivery.observe_failed", "job_id": str(job_id)},
            )

    async def observe(self, job: Job, cost: JobCost, rows: Sequence[UsageRow], version: int) -> None:
        # Reuse M4's classification and session matcher. A cost class alone never identifies a charge.
        classes = {a.attempt_number: a.cost_class for a in cost.attempts}
        owned = {}
        applied = [r for r in rows if r.status == "applied" and r.allocation_id and r.payment_session_id]
        for attempt in job.attempts:
            if attempt.number in classes:
                classification = credit_class(job, attempt, classes[attempt.number], applied)
                if classification == "pending" and any(s.match == "ambiguous" for s in attempt.sessions):
                    classification = "uncertain"
                for session in attempt.sessions:
                    if session.match == "matched" and session.payment_state == "paid":
                        owned[attempt.allocation_id, session.payment_session_id, session.manifest_id] = (
                            classification
                        )
        matched: list[tuple[UsageRow, CostClass]] = []
        for row in applied:
            key = (row.allocation_id, row.payment_session_id, row.manifest_id)
            if key in owned:
                matched.append((row, owned[key]))
        if matched:
            await self._records.delivery_evidence(job, version, matched, self._clock.now() + self._timeout)

    async def unobserved_streams(self) -> set[UUID]:
        return await self._records.unobserved_streams()

    async def recover(self, job_id: UUID | None = None) -> None:
        try:
            for tenant, actor, allocation in await self._records.credit_candidates(self._clock.now(), job_id):
                await self._settle(tenant, actor, allocation, None)
        except Exception:
            _LOG.exception(
                "could not find outstanding delivery credits", extra={"event": "delivery.scan_failed"}
            )

    async def reconcile(self, job: Job, allocation_id: str, rejected_since: datetime) -> bool:
        """Permit one retry of an unpaid attempt after recovering its owner's credit."""
        return await self._settle(job.tenant_id, job.actor_id, allocation_id, rejected_since)

    async def _settle(
        self, tenant: str, actor: str, allocation_id: str, rejected_since: datetime | None
    ) -> bool:
        try:
            async with self._locks.setdefault(allocation_id, asyncio.Lock()):
                return await self._reconcile(tenant, actor, allocation_id, rejected_since)
        except Exception as error:
            _LOG.error(
                "could not credit failed deliveries",
                extra={
                    "event": "delivery.credit_failed",
                    "tenant_id": tenant,
                    "actor_id": actor,
                    "allocation_id": allocation_id,
                    "reason": type(error).__name__,
                },
            )
            return False

    async def _reconcile(
        self, tenant: str, actor: str, allocation_id: str, rejected_since: datetime | None
    ) -> bool:
        owner = await self._funding.owner(tenant, actor, allocation_id)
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
        return await self._funding.owner(tenant, actor, allocation_id) is not None
