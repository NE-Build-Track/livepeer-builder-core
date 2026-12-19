"""The payment sessions of each attempt in SQL (``lpb_payment_sessions``), and what a job's end says of them.

One row for each payment session, in its place in the call (``seq``): two sessions of one call may share a
manifest, and each has its own charges (ISS-49). A row is written before the signer is asked (D54), and again
at each later report. What is known is never taken back: ``paid`` is final, the provider's id stays once it
is there, and the counts of signings never go down.

**A job's end and what it paid are one write.** ``close_payments`` stores the final counts in the transaction
that ends the job and opens its cost. So a job that has ended always says what charges to expect, and a
restart forgets no cost that is still to come.
"""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import and_, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from livepeer_builder.contracts import Attempt, SignedSession
from livepeer_builder.store import schema as t

_COUNTS = ("answered", "unanswered")


async def append_sessions(conn: AsyncConnection, attempt: Attempt) -> None:
    """Add the attempt's sessions not stored yet, and move the stored ones on."""
    table = t.payment_sessions
    mine = and_(table.c.job_id == str(attempt.job_id), table.c.attempt_number == attempt.number)
    stored = {row["seq"]: row for row in (await conn.execute(select(table).where(mine))).mappings()}
    for seq, session in enumerate(attempt.sessions):
        known = stored.get(seq)
        if known is None:
            key = {"job_id": str(attempt.job_id), "attempt_number": attempt.number, "seq": seq}
            await conn.execute(insert(table).values(**key, **_values(session)))
            continue
        news = _news(known, session)
        if news:  # nothing new: no write (#64 review)
            await conn.execute(update(table).where(mine, table.c.seq == seq).values(news))


def _values(session: SignedSession) -> dict[str, Any]:
    return {
        "manifest_id": session.manifest_id,
        "payment_session_id": session.payment_session_id,
        "match_status": "matched" if session.payment_session_id else session.match,
        "payment_state": session.payment_state,
        "answered": session.answered,
        "unanswered": session.unanswered,
        "recorded": session.recorded,
        "settled": session.settled,
    }


def _news(stored: Any, session: SignedSession) -> dict[str, Any]:
    """What the report adds to the stored row."""
    news: dict[str, Any] = {}
    if stored["payment_state"] not in (session.payment_state, "paid"):
        news["payment_state"] = session.payment_state  # ``paid`` is final (D54)
    if stored["payment_session_id"] is None and session.payment_session_id is not None:
        news |= {"payment_session_id": session.payment_session_id, "match_status": "matched"}
    if not stored["manifest_id"] and session.manifest_id:  # its place was kept before anything named it
        news["manifest_id"] = session.manifest_id
    for name in _COUNTS:
        count = getattr(session, name)
        if count is not None and (stored[name] is None or stored[name] < count):
            news[name] = count
    return news


async def lock_attempts(conn: AsyncConnection, job_id: UUID) -> None:
    """Before the job's own row: every writer of evidence locks an attempt, then its sessions, then the job
    (D54). SQLite has one writer at a time, and its transaction starts with the write that ends the job."""
    if conn.dialect.name != "postgresql":
        return
    mine = select(t.attempts.c.number).where(t.attempts.c.job_id == str(job_id))
    await conn.execute(mine.order_by(t.attempts.c.number).with_for_update())


async def close_payments(conn: AsyncConnection, attempts: Sequence[Attempt]) -> None:
    """In the transaction that ends the job: store what its attempts paid, with the final counts."""
    for attempt in attempts:
        if attempt.sessions:
            await append_sessions(conn, attempt)
