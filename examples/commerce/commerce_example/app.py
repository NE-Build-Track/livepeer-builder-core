"""Orders become jobs. Invoices keep the retail price beside the network cost, from the events feed."""

from collections.abc import Iterable
from decimal import Decimal
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, HTTPException

from commerce_example.changes import EngineChanges
from commerce_example.ledger import InvoiceLine, Ledger, Taken
from livepeer_builder import (
    ActorContext,
    CursorExpired,
    EngineApi,
    EngineEvent,
    JobCost,
    JobRequest,
    OperationExists,
)
from livepeer_builder.http import actor_dependency

RETAIL = Decimal("1.50")
APP = "example/echo"
ORDER = "order:"  # an order's job names it in its operation_ref
FINAL = ("observed", "corrected")
# The credentials whose feed holds every actor's events of their tenant, as the engine scopes the feed.
TENANT_READERS = ("tenant_admin", "auditor")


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
        """One job whose ``operation_ref`` names the order. A retry reads that job and does not pay again.
        The line starts pending: its cost comes from the feed."""
        request = JobRequest(app=APP, operation_ref=ORDER + order_id)
        try:
            job = (await self._engine.jobs.run(actor, request)).job
        except OperationExists as existing:
            if existing.job is None:
                raise
            job = existing.job
        self.ledger.record_order(str(job.id), _opened(actor.tenant_id, actor.actor_id, order_id))
        return job.id

    async def apply_changes(self, reader: ActorContext) -> int:
        """Read a tenant's events after its cursor, as its one reader, and count the invoice lines they wrote.

        ``reader`` is the fixture's own credential for the tenant, a tenant admin's or an auditor's: its feed
        holds every actor's events. One reader for each tenant is the only writer of a line's cost, so readers
        never write over each other's lines (review of #342). A page is saved with the cursor in one transaction:
        one that fails is read again on the next call, and one that was saved is not read again. A 410, or an
        epoch that changed, is answered with the resync of docs/contracts/events.md."""
        if reader.credential_kind not in TENANT_READERS:
            raise ValueError(
                "the tenant's feed is read whole: give the fixture a tenant admin's or an auditor's key"
            )
        written = 0
        while True:
            read_at = self.ledger.cursor(reader.tenant_id)
            cursor, epoch = read_at
            try:
                page = await self.changes.after(reader, cursor, epoch)
            except CursorExpired as expired:
                written += await self._resync(reader, expired, read_at) or 0
                continue
            saved = self.ledger.apply(
                reader.tenant_id, _costs(page.events), page.next_cursor, page.epoch, read_at=read_at
            )
            if saved is None:  # another call moved the reader on meanwhile: read again from there
                continue
            written += saved
            if not page.events:
                return written

    def invoice(self, actor: ActorContext, order_id: str) -> InvoiceLine | None:
        return self.ledger.invoice(actor.tenant_id, actor.actor_id, order_id)

    async def _resync(
        self, reader: ActorContext, expired: CursorExpired, read_at: tuple[int, str | None]
    ) -> int | None:
        """Every order's line rebuilt from what the engine holds now, final lines too, since a correction may be
        among the events the reader missed. The fixture reads a cost (``costs.for_job``) here and nowhere else."""
        found = await self.changes.resync(reader, expired, lambda job: _order(job.operation_ref) is not None)
        read = [
            (_line(job.tenant_id, job.actor_id, order_id, cost), cost.status in FINAL)
            for job, cost in found.costs
            if (order_id := _order(job.operation_ref)) is not None
        ]
        return self.ledger.rebuild(
            reader.tenant_id, read, _costs(found.events), found.resume_after, found.epoch, read_at=read_at
        )


def _order(operation_ref: str | None) -> str | None:
    if operation_ref is None or not operation_ref.startswith(ORDER):
        return None
    return operation_ref.removeprefix(ORDER)


def _costs(events: Iterable[EngineEvent]) -> list[Taken]:
    """The costs a page's events carry, each with the event's place in the feed. A cost event carries the whole
    cost. A job event writes nothing: the line opened with the order, and a cost event names its order itself,
    so a crash between the job and the order's record loses nothing."""
    taken: list[Taken] = []
    for event in events:
        order_id = _order(event.operation_ref)
        if order_id is None or not event.type.startswith("cost."):
            continue
        cost = JobCost.model_validate(event.payload)
        taken.append((_line(event.tenant_id, event.actor_id, order_id, cost), event.sequence))
    return taken


def _opened(tenant_id: str, actor_id: str, order_id: str) -> InvoiceLine:
    return InvoiceLine(
        tenant_id=tenant_id,
        order_id=order_id,
        actor_id=actor_id,
        retail=RETAIL,
        network=None,
        cost_class="pending",
        pending=True,
    )


def _line(tenant_id: str, actor_id: str, order_id: str, cost: JobCost) -> InvoiceLine:
    """The network figure is ``billable``, the delivered attempts' fees (D52). A final cost the engine has
    not priced in USD stays pending, never an empty final figure. A correction replaces the figure and the
    class, and the line says it was corrected; the retail price stays."""
    network = cost.billable.fee_usd
    pending = cost.status not in FINAL or network is None
    return InvoiceLine(
        tenant_id=tenant_id,
        order_id=order_id,
        actor_id=actor_id,
        retail=RETAIL,
        network=None if pending else network,
        cost_class="pending" if pending else _cost_class(cost),
        pending=pending,
        corrected=cost.status == "corrected",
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
