"""A job's stored cost (``lpb_cost_projections``), and what is said of it in the event log (ISS-46, D75).

Cost sync computes a job's cost again whenever its evidence changes, and often to the same answer. A cost
event is a change in what a **final** cost says, not a write: its content is the job's fees and each
attempt's class and fees. The status is not content. ``classify`` always calls a final cost ``observed``;
``observed`` or ``corrected`` is the label this write gives it.

``revision`` counts the times a final cost was said. A new one is compared with the last cost event and not
with the stored row, which a payment found late may have put back to ``pending``. Every write is
conditional on the revision it read, so of two saves at once one wins, and an event is written only by the
one that does.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import and_, literal, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from livepeer_builder.contracts import AttemptCost, CostStatus, Fees, JobCost
from livepeer_builder.store import cost_reads, events
from livepeer_builder.store import schema as t
from livepeer_builder.store.rows import insert_once, projection

FINAL = ("observed", "corrected")


@dataclass(frozen=True)
class _Said:
    """What a final cost was last said to be."""

    status: CostStatus
    fees: Fees
    attempts: tuple[AttemptCost, ...]

    def is_still(self, cost: JobCost) -> bool:
        """Amounts are compared as numbers (``1.50`` is ``1.5``). A missing USD price equals no amount."""
        return (self.fees, self.attempts) == (cost.fees, cost.attempts)


class SqlProjections:
    """The projection half of ``CostRepo`` for ``SqlStore``."""

    engine: AsyncEngine  # a transaction of several statements
    single: AsyncEngine  # one statement, or reads (``store/connections.py``)

    async def get_projection(self, job_id: UUID) -> JobCost | None:
        async with self.single.connect() as conn:
            return await cost_reads.get_projection(conn, job_id)

    async def save_projection(self, cost: JobCost, *, evidence_version: int) -> JobCost:
        """Store the cost computed from ``evidence_version``, label it, and write its event when a final cost
        says something new. Returns the cost now stored.

        Never replaces one computed from newer evidence (a slower concurrent sync). When another save changed
        the row since this one looked, newer evidence looks again and older does not. Neither does the same
        evidence: two saves at one version can still differ, by usage stored between their reads, and that
        usage moved the version on, so the next sync computes the job again. Writing the loser's here could
        put the older fees back."""
        while True:
            stored, newest = await self._save(cost, evidence_version)
            if stored is not None:
                return stored
            if newest is None or newest["evidence_version"] >= evidence_version:
                return cost if newest is None else projection(newest)  # None: the job was purged meanwhile

    async def _save(
        self, cost: JobCost, evidence_version: int
    ) -> tuple[JobCost | None, Mapping[Any, Any] | None]:
        """One try: the cost as it was stored, or None with the row that is there instead."""
        table = t.cost_projections
        query = select(table).where(table.c.job_id == str(cost.job_id))
        async with self.engine.begin() as conn:
            row = (await conn.execute(query)).mappings().first()
            if _goes_back(cost, evidence_version, row):
                return projection(row), None
            revision, label, is_news = await _judge(conn, cost, row)
            kept = cost.model_copy(update={"status": label})
            values = _values(kept) | {"evidence_version": evidence_version, "revision": revision}
            write: Any = _first_row(conn, cost.job_id, values)
            if row is not None:
                as_read = (table.c.revision == row["revision"], table.c.evidence_version <= evidence_version)
                write = update(table).where(table.c.job_id == str(cost.job_id), *as_read).values(values)
            if not (await conn.execute(write)).rowcount:
                return None, (await conn.execute(query)).mappings().first()
            if kept.status != "pending":
                mine = and_(t.jobs.c.id == str(cost.job_id), t.jobs.c.evidence_version == evidence_version)
                await conn.execute(update(t.jobs).where(mine).values(cost_open=False))
            if is_news and cost.updated_at is not None:
                await events.cost_said(conn, kept, revision, cost.updated_at)
            return kept, None


def _goes_back(cost: JobCost, evidence_version: int, row: Mapping[Any, Any] | None) -> bool:
    """A ``pending`` cost over a final one from the same evidence. A final cost had every charge it needed, so
    the pending one was worked out before a charge was committed that the other read. Its save came second,
    and would leave a closed job with a cost that waits: nothing looks at a closed job again (#316 review)."""
    if row is None or cost.status in FINAL:
        return False
    return row["status"] in FINAL and row["evidence_version"] == evidence_version


def _first_row(conn: AsyncConnection, job_id: UUID, values: Mapping[str, Any]) -> Any:
    """The insert of a job's first projection, which stores nothing when the job is gone (#303). Retention can
    purge it after cost sync read it, and a plain insert then fails on the foreign key and ends the sync. The
    job is looked for by the insert itself, so no purge comes between the two; on PostgreSQL the row lock
    (the one the foreign key takes) waits for a purge that is deleting the job now."""
    table = t.cost_projections
    row = {"job_id": str(job_id), **values}
    job = select(*(literal(value, table.c[name].type) for name, value in row.items()))
    job = job.select_from(t.jobs).where(t.jobs.c.id == str(job_id)).with_for_update(read=True, key_share=True)
    return insert_once(conn, table).from_select(list(row), job)


async def _judge(
    conn: AsyncConnection, cost: JobCost, row: Mapping[Any, Any] | None
) -> tuple[int, CostStatus, bool]:
    """The revision and the label ``cost`` is stored with, and whether an event says so."""
    read = 0 if row is None else int(row["revision"])
    if cost.status not in FINAL:
        return read, cost.status, False  # never "corrected": a pending cost is looked at until it is final
    if read == 0:
        return 1, "observed", True
    said = await _last_said(conn, cost.job_id, read, row)
    if said is not None and said.is_still(cost):
        return read, said.status, False
    return read + 1, "corrected", True


async def _last_said(
    conn: AsyncConnection, job_id: UUID, revision: int, row: Mapping[Any, Any] | None
) -> _Said | None:
    """By the last cost event; without it (retention deleted the event), by the
    stored row if that is final. None when neither can tell: the new cost then counts as a change, which
    may repeat a figure and never loses one."""
    event = events.cost_event_id(job_id, revision)
    payload = (
        await conn.execute(select(t.events.c.payload).where(t.events.c.id == event))
    ).scalar_one_or_none()
    if payload is not None:
        attempts = tuple(AttemptCost.model_validate(attempt) for attempt in payload["attempts"])
        return _Said(payload["status"], Fees.model_validate(payload["fees"]), attempts)
    if row is not None and row["status"] in FINAL:
        stored = projection(row)
        return _Said(stored.status, stored.fees, stored.attempts)
    return None


def _values(cost: JobCost) -> dict[str, Any]:
    return {
        "status": cost.status,
        "fee_eth": str(cost.fees.fee_eth),
        "fee_usd": _text(cost.fees.fee_usd),
        "row_count": cost.fees.row_count,
        "attempts": [attempt.model_dump(mode="json") for attempt in cost.attempts],
        "first_observed_at": cost.first_observed_at,
        "updated_at": cost.updated_at,
    }


def _text(amount: Decimal | None) -> str | None:
    return None if amount is None else str(amount)
