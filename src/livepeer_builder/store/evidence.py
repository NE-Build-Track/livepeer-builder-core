"""What a stored cost stands on: the evidence of its job, which has a version (#43 review), and the lock that
keeps a purge of the books and a sync apart.

Everything that can change an ended job's cost raises its ``evidence_version`` in the transaction that changes
it, and opens its cost again (``cost_open``): a charge, a late report of a payment, a decision that a payment
waits no longer, an operator's answer. Cost sync works out the open costs whose evidence is newer than what is
stored, and a cost that comes out final is closed by the transaction that stores it
(``store/projections.py``).
"""

from collections.abc import Iterable, Sequence
from datetime import datetime

from sqlalchemy import and_, false, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.elements import ColumnElement

from livepeer_builder.contracts import UsageRow
from livepeer_builder.store import schema as t
from livepeer_builder.store.rows import chunks

ENDED = ("succeeded", "failed", "uncertain")
BOOKS_LOCK = 0x4C50424B  # PostgreSQL's advisory lock for storing a page of usage and for the purge


async def lock_books(conn: AsyncConnection) -> None:
    """Take the books lock, first in the transaction: on PostgreSQL a transaction-level advisory lock, which
    the commit or the rollback releases. SQLite has one writer at a time: a write that changes no row makes
    this transaction that writer before it reads anything."""
    if conn.dialect.name == "postgresql":
        await conn.execute(select(func.pg_advisory_xact_lock(BOOKS_LOCK)))
    else:
        await conn.execute(update(t.cost_cursor).where(false()).values(id=t.cost_cursor.c.id))


def projection_current() -> ColumnElement[bool]:
    """The projection was computed from the job's current evidence."""
    return t.cost_projections.c.evidence_version >= t.jobs.c.evidence_version


def projection_stands() -> ColumnElement[bool]:
    """The stored projection stands for its job: computed after the job ended, from its current evidence.
    What cost classification reads in place of computing the job again (``services/costs.py``)."""
    return and_(t.cost_projections.c.updated_at >= t.jobs.c.completed_at, projection_current())


def projection_out_of_date() -> ColumnElement[bool]:
    """No projection, one stored before the job ended, or one computed from older evidence."""
    return or_(t.cost_projections.c.job_id.is_(None), ~projection_stands())


async def bump_evidence(conn: AsyncConnection, job_ids: Iterable[str]) -> None:
    """These jobs' evidence changed: their projections no longer stand for them (#43 review).

    Called in the transaction that changes the evidence. A version, not a flag: a sync that classified
    the job earlier stores the version it read, which is already behind, so no save can hide the change.
    Reads compute an out-of-date job live; the next sync stores it again."""
    for chunk in chunks(sorted(set(job_ids))):
        await conn.execute(
            update(t.jobs)
            .where(t.jobs.c.id.in_(chunk))
            .values(
                evidence_version=t.jobs.c.evidence_version + 1,
                # an ended job's cost is to be worked out again; a running one's is opened by its end
                cost_open=or_(t.jobs.c.cost_open, t.jobs.c.state.in_(ENDED)),
            )
        )


async def bump_evidence_on_new_rows(
    conn: AsyncConnection, rows: Sequence[UsageRow], told: Iterable[str] = ()
) -> set[str]:
    """A new applied row on a job's payment session adds to that job's fee. Returns the jobs that have such a
    session. Those in ``told`` have been told of these rows before, and are not told again."""
    owners: set[str] = set()
    sessions = sorted(
        {row.payment_session_id for row in rows if row.status == "applied" and row.payment_session_id}
    )
    for chunk in chunks(sessions):
        entry = t.payment_sessions.c
        found = await conn.execute(select(entry.job_id).where(entry.payment_session_id.in_(chunk)))
        owners.update(found.scalars())
    await bump_evidence(conn, owners - set(told))
    return owners


def costs_to_work_out() -> ColumnElement[bool]:
    """Ended jobs whose cost is open and has no stored cost from their current evidence. A ``pending`` one
    from the current evidence stands like any other: whatever could change it raises the version.

    A running job is never projected: it may still pay, and a projection of it would be stale the
    moment it did (#33). Reads compute it live instead (``jobs_not_covered``)."""
    return and_(t.jobs.c.cost_open, t.jobs.c.state.in_(ENDED), projection_out_of_date())


def in_window(
    tenant_id: str, actor_id: str | None, start: datetime, end: datetime
) -> list[ColumnElement[bool]]:
    """Jobs of one tenant (and actor, when given) created in [start, end)."""
    clauses = [
        t.jobs.c.tenant_id == tenant_id,
        t.jobs.c.created_at >= start,
        t.jobs.c.created_at < end,
    ]
    if actor_id is not None:
        clauses.append(t.jobs.c.actor_id == actor_id)
    return clauses


def jobs_not_covered() -> ColumnElement[bool]:
    """Jobs a cost read must compute: still running, or ended with no projection since they ended."""
    return or_(t.jobs.c.state.not_in(ENDED), projection_out_of_date())
