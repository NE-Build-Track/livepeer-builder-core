"""Bind grant and funding calls to the actor's rejected allocation, through M4 payment ports."""

from livepeer_builder.contracts import ActorAllocation, TenantGrant
from livepeer_builder.contracts.delivery import CreditBatch
from livepeer_builder.errors import ProviderUnavailable
from livepeer_builder.protocols import ActorRepo, AllocationManager, AllocationsByActor, ReadyBeforeCommands
from livepeer_builder.protocols.delivery import ConditionalAllocationFund


async def manager_for_command(
    manager: AllocationManager, tenant_id: str, actor_id: str, operation_ref: str | None = None
) -> AllocationManager:
    """Confirm the provider and scope an actor-addressed manager before beginning a command."""
    if isinstance(manager, ReadyBeforeCommands):
        await manager.ready_for_commands()
    if isinstance(manager, AllocationsByActor):
        return manager.for_actor(tenant_id, actor_id, operation_ref)
    return manager


class AllocationFunding:
    def __init__(self, actors: ActorRepo, manager: AllocationManager) -> None:
        self._actors = actors
        self._manager = manager

    async def owner(self, tenant: str, actor: str, allocation: str) -> ActorAllocation | None:
        owner = await self._actors.get_actor(tenant, actor)
        if owner and owner.allocation_id == allocation and owner.status in ("active", "exhausted"):
            return owner
        return None

    async def grant(self, owner: ActorAllocation) -> TenantGrant:
        return await self._manager.read_grant(owner.grant_id)

    async def fund(self, owner: ActorAllocation, batch: CreditBatch) -> None:
        manager = await manager_for_command(self._manager, owner.tenant_id, owner.actor_id)
        if isinstance(manager, ConditionalAllocationFund):
            await manager.top_up_if_held(batch.allocation_id, batch.amount, batch.reference)
        elif isinstance(self._manager, AllocationsByActor):
            raise ProviderUnavailable("actor-addressed credit requires a conditional allocation fund")
        else:
            await manager.top_up_allocation(batch.allocation_id, batch.amount, batch.reference)
