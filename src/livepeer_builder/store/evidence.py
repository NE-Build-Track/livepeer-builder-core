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
from typing import Any, cast

from sqlalchemy import Select, and_, false, func, literal_column, or_, select, update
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


# The job's cost is open, written as the index of the open costs has it (``lpb_jobs_cost_open``). SQLAlchemy
# renders a Boolean column as ``cost_open = 1`` for SQLite, and SQLite uses a partial index only for a
# condition it can match with the index's own: with ``= 1`` it read every job (#317 review). So the column is
# named with no type, which is written as it stands.
COST_OPEN = cast("ColumnElement[bool]", literal_column("lpb_jobs.cost_open"))


def open_and_ended() -> ColumnElement[bool]:
    """Ended jobs whose cost is open, for a query that must not grow with the history. The state is compared
    in a form no index serves: with no statistics, SQLite otherwise reads every ended job through the index of
    the states, and never the few whose cost is open."""
    return and_(COST_OPEN, t.jobs.c.state.concat("").in_(ENDED))


def open_costs_ended_after(ended_after: datetime) -> Select[Any]:
    """When the first job whose cost is open ended, of those that ended after ``ended_after``."""
    return select(func.min(t.jobs.c.completed_at)).where(COST_OPEN, t.jobs.c.completed_at > ended_after)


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
                cost_open=or_(COST_OPEN, t.jobs.c.state.in_(ENDED)),
            )
        )


async def bump_evidence_on_new_rows(conn: AsyncConnection, rows: Sequence[UsageRow]) -> None:
    """A new applied row on a job's payment session adds to that job's fee."""
    sessions = sorted(
        {row.payment_session_id for row in rows if row.status == "applied" and row.payment_session_id}
    )
    for chunk in chunks(sessions):
        entry = t.payment_sessions.c
        found = await conn.execute(select(entry.job_id).where(entry.payment_session_id.in_(chunk)))
        await bump_evidence(conn, found.scalars())


async def reopen_missed(conn: AsyncConnection) -> None:
    """An open cost that stands from the job's current evidence, and counts fewer charges than are stored for
    the job's payment sessions, is worked out again.

    A charge can be stored before its payment has its id: the signer stores its event before it answers. The
    sync that stores the charge then finds no job to tell. If that job ends and its cost is worked out before
    the charge is committed, the cost is ``pending`` from evidence that looks current, and the charge is new
    to no later sync. So the stored charges are compared with the stored cost at every read, before the costs
    to work out are listed. Nothing has to have been written in between, so a process that stopped at any
    point loses nothing (#316 review). Only open costs are looked at, and a cost that is final is not open."""
    usage, entry = t.usage_rows.c, t.payment_sessions.c
    stored = (
        select(func.count())
        .select_from(
            t.usage_rows.join(t.payment_sessions, entry.payment_session_id == usage.payment_session_id)
        )
        .where(entry.job_id == t.jobs.c.id, usage.status == "applied")
        .scalar_subquery()
    )
    missed = (
        select(t.jobs.c.id)
        .join(t.cost_projections, t.cost_projections.c.job_id == t.jobs.c.id)
        .where(open_and_ended(), projection_stands())
        .where(t.cost_projections.c.row_count < stored)
    )
    await bump_evidence(conn, list((await conn.execute(missed)).scalars()))


def costs_to_work_out() -> ColumnElement[bool]:
    """Ended jobs whose cost is open and has no stored cost from their current evidence. A ``pending`` one
    from the current evidence stands like any other: whatever could change it raises the version.

    A running job is never projected: it may still pay, and a projection of it would be stale the
    moment it did (#33). Reads compute it live instead (``jobs_not_covered``)."""
    return and_(open_and_ended(), projection_out_of_date())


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
