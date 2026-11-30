"""Select unpaid credits from current execution evidence and the final decision for its delivery window."""

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.elements import ColumnElement

from livepeer_builder.contracts import Fees, JobCost, add_fees
from livepeer_builder.store import schema as t
from livepeer_builder.store.rows import chunks

requests, windows, charges = (
    t.delivery_requests,
    t.delivery_windows,
    t.delivery_charges,
)


def evidence_rows(*columns: Any) -> Any:
    return (
        select(*columns)
        .select_from(charges)
        .join(requests, requests.c.job_id == charges.c.job_id)
        .join(windows, and_(windows.c.job_id == charges.c.job_id, windows.c.window == charges.c.window))
        .join(t.jobs, t.jobs.c.id == charges.c.job_id)
    )


def eligible(now: datetime) -> ColumnElement[bool]:
    # A failed failover attempt is owed even when another delivered this request. A streamed window
    # expressly acknowledged by the tenant keeps its own delivery decision across the attempt's end.
    execution_failed = and_(
        charges.c.cost_class == "failed_after_payment",
        or_(requests.c.streamed.is_(False), windows.c.outcome.is_distinct_from("delivered")),
    )
    application_failed = or_(
        windows.c.outcome == "failed",
        and_(
            requests.c.application_confirmation.is_(True),
            windows.c.outcome.is_(None),
            windows.c.due_at <= now,
        ),
    )
    known_charge = or_(
        charges.c.cost_class == "delivered",
        and_(charges.c.cost_class == "pending", requests.c.streamed.is_(True), t.jobs.c.state == "running"),
    )
    return and_(
        charges.c.batch.is_(None),
        charges.c.version == t.jobs.c.evidence_version,
        or_(execution_failed, and_(known_charge, application_failed)),
    )


async def confirmed_billable(conn: AsyncConnection, costs: Sequence[JobCost]) -> dict[UUID, Fees]:
    """An application-owned handoff is billable once confirmed. Read marks and matched usage in the
    caller's cost snapshot so a new mark is reflected even if its wholesale projection is older."""
    classes = {str(cost.job_id): {a.attempt_number: a.cost_class for a in cost.attempts} for cost in costs}
    parts: dict[UUID, list[Fees]] = {}
    sessions, attempts, usage = t.payment_sessions.c, t.attempts.c, t.usage_rows.c
    for batch in chunks(list(classes)):
        owned = select(requests.c.job_id).where(
            requests.c.job_id.in_(batch), requests.c.application_confirmation.is_(True)
        )
        enrolled = list((await conn.execute(owned)).scalars())
        if not enrolled:
            continue
        parts.update((UUID(key), []) for key in enrolled)
        window = case(
            (requests.c.streamed, func.coalesce(func.nullif(usage.event_id, ""), usage.id)), else_=""
        )
        fees = (
            select(
                requests.c.job_id,
                requests.c.streamed,
                attempts.number,
                usage.computed_fee_eth,
                usage.computed_fee_usd,
            )
            .select_from(requests)
            .join(t.attempts, attempts.job_id == requests.c.job_id)
            .join(
                t.payment_sessions,
                and_(sessions.job_id == attempts.job_id, sessions.attempt_number == attempts.number),
            )
            .join(
                t.usage_rows,
                and_(
                    usage.allocation_id == attempts.allocation_id,
                    usage.manifest_id == sessions.manifest_id,
                    usage.payment_session_id == sessions.payment_session_id,
                ),
            )
            .join(windows, and_(windows.c.job_id == requests.c.job_id, windows.c.window == window))
            .where(
                requests.c.job_id.in_(enrolled),
                sessions.match_status == "matched",
                sessions.payment_state == "paid",
                usage.status == "applied",
                windows.c.outcome == "delivered",
            )
        )
        for key, streamed, number, eth, usd in await conn.execute(fees):
            classification = classes[key].get(number)
            if classification == "delivered" or (streamed and classification == "failed_after_payment"):
                parts[UUID(key)].append(
                    Fees(
                        fee_eth=Decimal(eth or 0), fee_usd=None if usd is None else Decimal(usd), row_count=1
                    )
                )
    return {key: add_fees(fees) for key, fees in parts.items()}
