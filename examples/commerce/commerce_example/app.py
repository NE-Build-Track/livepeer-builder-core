"""Orders become jobs. Invoices keep the retail price beside the network cost."""

from decimal import Decimal
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, HTTPException

from commerce_example.changes import EngineChanges
from commerce_example.ledger import InvoiceLine, Ledger
from livepeer_builder import ActorContext, EngineApi, JobCost, JobRequest, OperationExists
from livepeer_builder.http import actor_dependency

RETAIL = Decimal("1.50")
APP = "example/echo"


class Shop:
    """The commerce context. It holds an ``EngineApi`` and its own ledger, and writes no engine table."""

    def __init__(
        self,
        engine: EngineApi,
        ledger_path: Path,
    ) -> None:
        self._engine = engine
        self.ledger = Ledger(ledger_path)
        self.changes = EngineChanges(engine)

    async def place_order(self, actor: ActorContext, order_id: str) -> UUID:
        """One job whose ``operation_ref`` names the order. A retry reads that job and does not pay again."""
        request = JobRequest(app=APP, operation_ref=f"order:{order_id}")
        try:
            job = (await self._engine.jobs.run(actor, request)).job
        except OperationExists as existing:
            if existing.job is None:
                raise
            job = existing.job
        self.ledger.order_job(actor.tenant_id, actor.actor_id, order_id, str(job.id))
        await self._write_invoice(actor, actor.tenant_id, actor.actor_id, order_id, job.id)
        return job.id

    async def apply_changes(self, actor: ActorContext) -> int:
        """Refresh the invoice of every order whose line is not final yet, and count them. A settled line
        is never read again, so applying the same jobs twice changes nothing. A job whose refresh fails
        stays unsettled and is read again on the next poll."""
        applied = 0
        for job in await self.changes.pull(actor):
            found = self.ledger.unsettled_order(str(job.id))
            if found is None:
                continue
            await self._write_invoice(actor, *found, job.id)
            applied += 1
        return applied

    def invoice(self, actor: ActorContext, order_id: str) -> InvoiceLine | None:
        return self.ledger.invoice(actor.tenant_id, actor.actor_id, order_id)

    async def _write_invoice(
        self, actor: ActorContext, tenant_id: str, owner: str, order_id: str, job_id: UUID
    ) -> None:
        cost = await self._engine.costs.for_job(actor, job_id)
        self.ledger.write_invoice(_line(tenant_id, owner, order_id, cost))


def _line(tenant_id: str, actor_id: str, order_id: str, cost: JobCost) -> InvoiceLine:
    """The network figure is ``billable``, the delivered attempts' fees (D52). A final cost the engine has
    not priced in USD stays pending, never an empty final figure."""
    network = cost.billable.fee_usd
    pending = cost.status in {"pending", "none"} or network is None
    return InvoiceLine(
        tenant_id=tenant_id,
        order_id=order_id,
        actor_id=actor_id,
        retail=RETAIL,
        network=None if pending else network,
        cost_class="pending" if pending else _cost_class(cost),
        pending=pending,
    )


def _cost_class(cost: JobCost) -> str:
    """``delivered`` when any attempt delivered (a failover's last one), else the latest attempt's class."""
    if any(attempt.cost_class == "delivered" for attempt in cost.attempts):
        return "delivered"
    latest = max(cost.attempts, key=lambda attempt: attempt.attempt_number, default=None)
    return "pending" if latest is None else latest.cost_class


def invoice_routes(shop: Shop):
    """``extend`` adds the invoice read. Authentication is the engine's, the same as its own routes."""

    def extend(app: FastAPI, engine: EngineApi) -> None:
        router = APIRouter()
        Actor = Annotated[ActorContext, Depends(actor_dependency(engine))]

        @router.get("/v1/corp/invoice/{order_id}")
        async def invoice(order_id: str, actor: Actor) -> dict[str, str | bool | None]:
            line = shop.invoice(actor, order_id)
            if line is None:
                raise HTTPException(status_code=404)
            return line.as_json()

        app.include_router(router)

    return extend
