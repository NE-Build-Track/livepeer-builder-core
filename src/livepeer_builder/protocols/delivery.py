"""Optional durable delivery records for worker engines that enable failed-job credits."""

from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Protocol, runtime_checkable
from uuid import UUID

from livepeer_builder.contracts import ActorAllocation, CostClass, Fees, Job, JobCost, Money, UsageRow
from livepeer_builder.contracts.delivery import CreditBatch, DeliveryMark
from livepeer_builder.protocols.persistence import CostRepo


@runtime_checkable
class DeliveryRepo(CostRepo, Protocol):
    async def begin_delivery(self, job: Job, streamed: bool, due: datetime, application: bool) -> None: ...
    async def mark_delivery(
        self, tenant_id: str, job_id: UUID, mark: DeliveryMark, now: datetime
    ) -> None: ...
    async def delivery_evidence(
        self, job: Job, version: int, rows: Sequence[tuple[UsageRow, CostClass]], due: datetime
    ) -> None: ...
    async def unobserved_streams(self) -> set[UUID]: ...
    async def credit_candidates(self, now: datetime, job_id: UUID | None) -> list[tuple[str, str, str]]: ...
    async def prepare_credit(
        self, owner: ActorAllocation, now: datetime, rejected_since: datetime | None
    ) -> CreditBatch | bool: ...
    # A store fences both the check and the acknowledgement of the external transfer under this lock.
    async def authorize_credit(self, batch: CreditBatch, check: Callable[[], Awaitable[None]]) -> None: ...
    def transfer_credit(
        self, batch: CreditBatch, now: Callable[[], datetime]
    ) -> AbstractAsyncContextManager[bool]: ...


@runtime_checkable
class ConditionalAllocationFund(Protocol):
    async def top_up_if_held(self, allocation_id: str, amount: Money, reference: str) -> None: ...


@runtime_checkable
class DeliveryCostSnapshot(Protocol):
    async def confirmed_billable(self, costs: Sequence[JobCost]) -> dict[UUID, Fees]: ...
