"""Which charges are a job's, and whether more of them are still to come (ISS-49, D88).

**A charge is a job's when one of its payment sessions has the charge's ``payment_session_id``.** The engine
stores that id when the payment is signed, and it is unique, so there is nothing to match and nothing to
guess. Whose a charge is is worked out when it is read and never stored on the charge: one that is stored
before its id is known has an owner as soon as the id is there.

``waiting`` is the rule of ``services/cost_classes.py`` (``waits``) as one SQL condition over every payment
session, for the questions that ask about all of them at once. ``tests/store/test_charges.py`` holds the two
together.
"""

from datetime import datetime, timedelta

from sqlalchemy import and_, case, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.elements import ColumnElement

from livepeer_builder.store import schema as t
from livepeer_builder.store.evidence import ENDED, bump_evidence

# How long after a job ended a charge that may never have been made is waited for.
WAIT = timedelta(minutes=5)


def attributed() -> ColumnElement[bool]:
    """The usage row is in a kept job's cost: one of its payment sessions has the row's id."""
    return exists().where(t.payment_sessions.c.payment_session_id == t.usage_rows.c.payment_session_id)


def arrived() -> ColumnElement[int]:
    """How many charges of the payment session are stored."""
    usage = t.usage_rows.c
    mine = and_(
        usage.payment_session_id == t.payment_sessions.c.payment_session_id, usage.status == "applied"
    )
    return select(func.count()).select_from(t.usage_rows).where(mine).scalar_subquery()


def waiting() -> ColumnElement[bool]:
    """The payment session has a charge to come, or may have: its job's cost is not final."""
    entry = t.payment_sessions.c
    least = func.coalesce(entry.answered, 1)  # unknown counts: an id means that one signing was answered
    recorded = and_(
        entry.payment_session_id.is_not(None),
        or_(entry.unanswered.is_(None), arrived() < least + entry.unanswered),
        or_(arrived() < least, entry.settled.is_(None)),
    )
    before_ids = case(
        (
            entry.payment_session_id.is_(None),
            and_(entry.payment_state == "paid", entry.match_status != "ambiguous"),
        ),
        else_=arrived() == 0,
    )
    return and_(
        entry.payment_state != "unpaid",
        or_(entry.settled.is_(None), entry.settled != "written_off"),
        or_(and_(entry.recorded, recorded), and_(~entry.recorded, before_ids)),
    )


async def settle_waited(conn: AsyncConnection, read_began: datetime) -> list[str]:
    """After a successful read of usage that began at ``read_began``: the payment sessions whose every known
    charge is stored, and whose job ended long enough before, wait no longer for one that may never have been
    made. The decision is stored, and the job's evidence changes with it. Returns the jobs."""
    entry, job = t.payment_sessions.c, t.jobs.c
    due = exists().where(
        job.id == entry.job_id, job.cost_open, job.state.in_(ENDED), job.completed_at <= read_began - WAIT
    )
    settle = (
        update(t.payment_sessions)
        .where(
            due,
            entry.recorded,
            entry.settled.is_(None),
            entry.payment_session_id.is_not(None),
            arrived() >= func.coalesce(entry.answered, 1),
            or_(entry.unanswered.is_(None), arrived() < func.coalesce(entry.answered, 1) + entry.unanswered),
        )
        .values(settled="waited")
        .returning(entry.job_id)
    )
    jobs = sorted(set((await conn.execute(settle)).scalars()))
    await bump_evidence(conn, jobs)
    return jobs
