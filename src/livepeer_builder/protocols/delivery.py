"""Optional durable delivery records for worker engines that enable failed-job credits."""

from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Protocol, runtime_checkable
from uuid import UUID

from livepeer_builder.contracts import ActorAllocation, Job, Money, UsageRow
from livepeer_builder.contracts.delivery import CreditBatch, DeliveryMark


@runtime_checkable
class DeliveryRepo(Protocol):
    async def begin_delivery(self, job: Job, streamed: bool, due: datetime) -> None: ...
    async def mark_delivery(
        self, tenant_id: str, job_id: UUID, mark: DeliveryMark, now: datetime
    ) -> None: ...
    async def delivery_evidence(
        self, job_id: UUID, version: int, rows: Sequence[UsageRow], due: datetime
    ) -> None: ...
    async def prepare_credit(
        self, owner: ActorAllocation, now: datetime, rejected_since: datetime
    ) -> CreditBatch | bool: ...
    # A store fences both the check and the acknowledgement of the external transfer under this lock.
    async def authorize_credit(self, batch: CreditBatch, check: Callable[[], Awaitable[None]]) -> None: ...
    def transfer_credit(
        self, batch: CreditBatch, now: Callable[[], datetime]
    ) -> AbstractAsyncContextManager[bool]: ...


@runtime_checkable
class ConditionalAllocationFund(Protocol):
    async def top_up_if_held(self, allocation_id: str, amount: Money, reference: str) -> None: ...
