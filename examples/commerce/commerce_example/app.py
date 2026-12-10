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
        self.changes = EngineChanges(engine, self.ledger)

    async def place_order(self, actor: ActorContext, order_id: str) -> UUID:
        """One job whose ``operation_ref`` names the order. A retry reads that job and does not pay again."""
        request = JobRequest(app=APP, operation_ref=f"order:{order_id}")
        try:
            job = (await self._engine.jobs.run(actor, request)).job
        except OperationExists as existing:
            if existing.job is None:
                raise
            job = existing.job
        self.ledger.order_job(order_id, actor.actor_id, str(job.id))
        await self._write_invoice(actor, order_id, job.id)
        return job.id

    async def apply_changes(self, actor: ActorContext) -> int:
        """Refresh invoices for jobs not applied yet. Applying the same jobs again changes nothing."""
        fresh = await self.changes.pull(actor)
        for job in fresh:
            found = self.ledger.order_for_job(str(job.id))
            if found is None:
                continue
            order_id, _actor_id = found
            await self._write_invoice(actor, order_id, job.id)
        return len(fresh)

    def invoice(self, actor_id: str, order_id: str) -> InvoiceLine | None:
        return self.ledger.invoice(order_id, actor_id)

    async def _write_invoice(self, actor: ActorContext, order_id: str, job_id: UUID) -> None:
        cost = await self._engine.costs.for_job(actor, job_id)
        self.ledger.write_invoice(_line(order_id, actor.actor_id, cost))


def _line(order_id: str, actor_id: str, cost: JobCost) -> InvoiceLine:
    pending = cost.status in {"pending", "none"}
    attempt = cost.attempts[0].cost_class if cost.attempts else "pending"
    return InvoiceLine(
        order_id=order_id,
        actor_id=actor_id,
        retail=RETAIL,
        network=None if pending else cost.fees.fee_usd,
        cost_class="pending" if pending else attempt,
        pending=pending,
    )


def invoice_routes(shop: Shop):
    """``extend`` adds the invoice read. Authentication is the engine's, the same as its own routes."""

    def extend(app: FastAPI, engine: EngineApi) -> None:
        router = APIRouter()
        Actor = Annotated[ActorContext, Depends(actor_dependency(engine))]

        @router.get("/v1/corp/invoice/{order_id}")
        async def invoice(order_id: str, actor: Actor) -> dict[str, str | bool | None]:
            line = shop.invoice(actor.actor_id, order_id)
            if line is None:
                raise HTTPException(status_code=404)
            return line.as_json()

        app.include_router(router)

    return extend
