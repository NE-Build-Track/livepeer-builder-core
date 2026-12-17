"""Resolve the session log against synced Batteries usage rows.

A key is (allocation_id, manifest_id). One Batteries payment session and one log entry match.
Anything else is ambiguous: the entries keep no payment_session_id, and the rows stay unattributed.
Every sync checks unmatched keys again, and ambiguous ones for a day after their attempt, since a refusal
(D54) can leave one entry.

**A purge never makes a match (ISS-35, D79).** Counting one session and one entry proves something only
while nothing was taken away. A key that lost a ledger row or a log entry to retention
(``lpb_purged_keys``) is ambiguous from then on, and so is one that was ambiguous when its day ended: what
an earlier release purged left no record, and by then no refusal is still to come. The usage purge leaves
the rows a key may still be matched with (``in_use``), so no purge stops a match a refusal allows.

**The books lock.** Cost sync's two writes (storing a page, matching) and each chunk of a purge take one
lock first (``lock_books``), so none of them commits between another's reads and its writes. Without it a
purge could record a key between a sync's reads of it and its match, and the match would stand on a key
whose row the purge had counted. Each of them then locks rows in the order the evidence writers do (D54):
an attempt before its log entries, and a job last. The proof that this cannot deadlock is in the plan's
decision log (``docs/exec-plans/active/iss-35-replay.md``, 16 December 2026).
"""

from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import and_, case, false, func, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.elements import ColumnElement

from livepeer_builder.contracts import UsageRow
from livepeer_builder.store import schema as t
from livepeer_builder.store.purged import attributed, key_was_purged
from livepeer_builder.store.rows import chunks

ENDED = ("succeeded", "failed", "uncertain")  # a job in one of these states can no longer pay
AMBIGUOUS_WINDOW = timedelta(days=1)  # how long after its attempt an ambiguous key may still become a match
BOOKS_LOCK = 0x4C50424B  # PostgreSQL's advisory lock for cost sync's writes and the purge (``lock_books``)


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
                cost_open=or_(
                    t.jobs.c.cost_open, t.jobs.c.state.in_(ENDED)
                ),  # to be worked out again (ISS-49)
            )
        )


async def bump_evidence_on_new_rows(conn: AsyncConnection, rows: Sequence[UsageRow]) -> None:
    """A new applied row on a session that is already matched adds to that job's fee."""
    sessions = sorted(
        {row.payment_session_id for row in rows if row.status == "applied" and row.payment_session_id}
    )
    for chunk in chunks(sessions):
        found = await conn.execute(
            select(t.payment_sessions.c.job_id).where(
                t.payment_sessions.c.match_status == "matched",
                t.payment_sessions.c.payment_session_id.in_(chunk),
            )
        )
        await bump_evidence(conn, found.scalars())


async def unsettle_matches(conn: AsyncConnection, rows: Sequence[UsageRow]) -> None:
    """A new row of another provider session on a key that is matched already: the match no longer holds. Its
    entry waits to be matched again, from the transaction that stores the row, so a sync that dies before
    it matches leaves that to the next one, to which the row is not new (ISS-35)."""
    sessions: dict[tuple[str, str], set[str]] = {}
    for row in rows:
        if row.status == "applied" and row.allocation_id and row.manifest_id and row.payment_session_id:
            sessions.setdefault((row.allocation_id, row.manifest_id), set()).add(row.payment_session_id)
    entry, attempt = t.payment_sessions.c, t.attempts.c
    for chunk in chunks(sorted({manifest_id for _, manifest_id in sessions})):
        on_attempt = and_(attempt.job_id == entry.job_id, attempt.number == entry.attempt_number)
        query = (
            select(
                entry.job_id, entry.attempt_number, entry.seq, entry.manifest_id, entry.payment_session_id,
                attempt.allocation_id,
            )
            .join(t.attempts, on_attempt)
            .where(entry.match_status == "matched", entry.manifest_id.in_(chunk))
        )  # fmt: skip
        for found in (await conn.execute(query)).mappings().all():
            new = sessions.get((found["allocation_id"], found["manifest_id"]), set())
            if new <= {found["payment_session_id"]}:
                continue
            mine = (entry.job_id == found["job_id"], entry.attempt_number == found["attempt_number"])
            again = update(t.payment_sessions).where(*mine, entry.seq == found["seq"])
            await conn.execute(again.values(match_status="unmatched", payment_session_id=None))
            await bump_evidence(conn, [found["job_id"]])


def jobs_needing_projection(job_ids: Sequence[str]) -> ColumnElement[bool]:
    """Ended jobs whose projection should be recomputed, including observed rows stored with no attempts.

    A running job is never projected: it may still pay, and a projection of it would be stale the
    moment it did (#33). Reads compute it live instead (``jobs_not_covered``). A ``pending`` projection
    from the job's current evidence stands like any other: a new row or a match bumps the version."""
    touched = t.jobs.c.id.in_(job_ids) if job_ids else false()
    missing_attempts = and_(
        t.cost_projections.c.status.in_(("observed", "corrected")),
        func.json_array_length(t.cost_projections.c.attempts) == 0,
    )
    return and_(
        t.jobs.c.state.in_(ENDED),
        or_(touched, projection_out_of_date(), missing_attempts),
    )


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


def _past_its_day(now: datetime) -> ColumnElement[bool]:
    """The attempt ended more than the window before ``now``: at exactly a day it is still inside. One a crash
    left open ended with its job, and one that has not ended is inside."""
    ended = func.coalesce(t.attempts.c.ended_at, t.jobs.c.completed_at)
    return func.coalesce(ended < now - AMBIGUOUS_WINDOW, false())


def settled(now: datetime | None) -> ColumnElement[bool]:
    """The entry is ambiguous for good: its day is over."""
    if now is None:
        return false()
    return and_(t.payment_sessions.c.match_status == "ambiguous", _past_its_day(now))


def in_use(now: datetime) -> ColumnElement[bool]:
    """A kept job's cost needs the usage row, or may yet: it is matched with it (R4), or it is a row matching
    counts and its key has an entry that waits to be matched, or one that is ambiguous and inside its day,
    which a refusal can still make a match (D54). Cost sync stores a page before it matches it, and a purge
    can run between the two. No key keeps a row for ever: the next sync matches a waiting entry with such a
    row, and once the day is over an ambiguous key's rows go like any other."""
    entry, attempt, usage = t.payment_sessions.c, t.attempts.c, t.usage_rows.c
    open_to_a_match = or_(
        entry.match_status == "unmatched", and_(entry.match_status == "ambiguous", ~_past_its_day(now))
    )
    on_the_key = (
        select(entry.job_id)
        .select_from(t.payment_sessions)
        .join(t.attempts, and_(attempt.job_id == entry.job_id, attempt.number == entry.attempt_number))
        .join(t.jobs, t.jobs.c.id == attempt.job_id)
        .where(
            entry.manifest_id == usage.manifest_id,
            attempt.allocation_id == usage.allocation_id,
            entry.payment_state != "unpaid",
            open_to_a_match,
        )
    )
    counts = and_(usage.status == "applied", usage.payment_session_id.is_not(None))  # as ``_match_key`` reads
    return or_(attributed(), and_(counts, on_the_key.exists()))


async def keys_were_purged(conn: AsyncConnection, keys: Sequence[tuple[str, str]]) -> None:
    """A purge took a ledger row or a log entry of each of these (allocation, manifest) keys: every entry that
    is left on one is ambiguous. One that was matched is too. A key loses something while it has a match
    only when no cost sync looked at it between, and a sync would have found more than one of either.

    In the order every evidence writer locks rows (D54): the entries' attempts first, all of them and sorted,
    then the entries, then their jobs, sorted. A writer holding an attempt this waits for never waits for this
    in turn (see the module's docstring)."""
    entry, attempt = t.payment_sessions.c, t.attempts.c
    on_attempt = and_(attempt.job_id == entry.job_id, attempt.number == entry.attempt_number)
    left = and_(entry.match_status != "ambiguous", entry.payment_state != "unpaid")
    manifests: dict[str, list[str]] = {}
    for allocation_id, manifest_id in keys:
        manifests.setdefault(allocation_id, []).append(manifest_id)
    found: set[tuple[str, int, int]] = set()
    for allocation_id, mine in sorted(manifests.items()):
        for chunk in chunks(sorted(mine)):
            query = (
                select(entry.job_id, entry.attempt_number, entry.seq)
                .join(t.attempts, on_attempt)
                .where(attempt.allocation_id == allocation_id, entry.manifest_id.in_(chunk), left)
            )
            found.update((job_id, number, seq) for job_id, number, seq in await conn.execute(query))
    attempts = sorted({(job_id, number) for job_id, number, _ in found})
    for some in chunks(attempts):
        held = tuple_(attempt.job_id, attempt.number).in_(some)
        await conn.execute(
            select(attempt.number).where(held).order_by(attempt.job_id, attempt.number).with_for_update()
        )
    given_up: list[str] = []
    for entries in chunks(sorted(found)):
        these = tuple_(entry.job_id, entry.attempt_number, entry.seq).in_(entries)
        write = (
            update(t.payment_sessions)
            .where(these, left)
            .values(match_status="ambiguous", payment_session_id=None)
        )
        given_up += (await conn.execute(write.returning(entry.job_id))).scalars()
    await bump_evidence(conn, given_up)


async def match_payment_sessions(
    conn: AsyncConnection, rows: Sequence[UsageRow], now: datetime | None = None
) -> set[UUID]:
    """Returns every job whose match changed, or that received a new row on a matched session. Without
    ``now`` an ambiguous key is looked at again whatever its age."""
    keys = {
        (row.allocation_id, row.manifest_id)
        for row in rows
        if row.status == "applied" and row.allocation_id and row.manifest_id
    }
    pending = await conn.execute(
        select(t.attempts.c.allocation_id, t.payment_sessions.c.manifest_id)
        .join(
            t.attempts,
            and_(
                t.attempts.c.job_id == t.payment_sessions.c.job_id,
                t.attempts.c.number == t.payment_sessions.c.attempt_number,
            ),
        )
        .join(t.jobs, t.jobs.c.id == t.attempts.c.job_id)
        .where(
            # ambiguous too: a refusal can leave one entry for its key, and no new usage may come (D54)
            t.payment_sessions.c.match_status.in_(("unmatched", "ambiguous")),
            t.payment_sessions.c.payment_state != "unpaid",  # a refused manifest is never matched (D54)
            t.attempts.c.allocation_id.is_not(None),
            ~settled(now),
        )
        .distinct()
    )
    keys.update((allocation, manifest) for allocation, manifest in pending if allocation and manifest)
    changed: set[UUID] = set()
    for allocation_id, manifest_id in sorted(keys):  # one lock order for every sync
        changed.update(await _match_key(conn, allocation_id, manifest_id, now))
    touched = [row.payment_session_id for row in rows if row.status == "applied" and row.payment_session_id]
    for chunk in chunks(touched):
        found = await conn.execute(
            select(t.payment_sessions.c.job_id).where(
                t.payment_sessions.c.match_status == "matched",
                t.payment_sessions.c.payment_session_id.in_(chunk),
            )
        )
        changed.update(UUID(value) for value in found.scalars())
    return changed


async def _match_key(
    conn: AsyncConnection, allocation_id: str, manifest_id: str, now: datetime | None
) -> set[UUID]:
    """An empty Batteries set leaves the log entries as they are. An ``unpaid`` manifest takes no part,
    and a unique match confirms an ``unknown`` one as ``paid``: usage proves the signer charged (D54)."""
    found = await conn.execute(
        select(t.usage_rows.c.payment_session_id)
        .where(
            t.usage_rows.c.status == "applied",
            t.usage_rows.c.allocation_id == allocation_id,
            t.usage_rows.c.manifest_id == manifest_id,
            t.usage_rows.c.payment_session_id.is_not(None),
        )
        .distinct()
    )
    session_ids = list(found.scalars())
    entries = (
        (
            await conn.execute(
                select(
                    t.payment_sessions.c.job_id,
                    t.payment_sessions.c.attempt_number,
                    t.payment_sessions.c.seq,
                    t.payment_sessions.c.match_status,
                    t.payment_sessions.c.payment_session_id,
                    t.payment_sessions.c.payment_state,
                    settled(now).label("settled"),
                )
                .join(
                    t.attempts,
                    and_(
                        t.attempts.c.job_id == t.payment_sessions.c.job_id,
                        t.attempts.c.number == t.payment_sessions.c.attempt_number,
                    ),
                )
                .join(t.jobs, t.jobs.c.id == t.attempts.c.job_id)
                .where(
                    t.attempts.c.allocation_id == allocation_id,
                    t.payment_sessions.c.manifest_id == manifest_id,
                    t.payment_sessions.c.payment_state != "unpaid",
                )
            )
        )
        .mappings()
        .all()
    )
    # Last of the three reads: one that saw what a purge left also sees the record the purge made of it.
    purged = bool(entries) and await key_was_purged(conn, allocation_id, manifest_id)
    if not session_ids and not purged:
        return set()
    whole = not purged and not any(entry["settled"] for entry in entries)
    if whole and len(session_ids) == 1 and len(entries) == 1:
        status, session_id = "matched", session_ids[0]
    else:
        status, session_id = "ambiguous", None
    changed: set[UUID] = set()
    for entry in entries:
        confirms = status == "matched" and entry["payment_state"] == "unknown"
        if entry["match_status"] == status and entry["payment_session_id"] == session_id and not confirms:
            continue
        attempt = and_(t.attempts.c.job_id == entry["job_id"], t.attempts.c.number == entry["attempt_number"])
        # Attempt before session, as every evidence writer locks them (D54): on PostgreSQL a refusal or a
        # confirmation cannot commit between this read and the write below.
        await conn.execute(select(t.attempts.c.number).where(attempt).with_for_update())
        state = t.payment_sessions.c.payment_state
        written = await conn.execute(
            update(t.payment_sessions)
            .where(
                t.payment_sessions.c.job_id == entry["job_id"],
                t.payment_sessions.c.attempt_number == entry["attempt_number"],
                t.payment_sessions.c.seq == entry["seq"],
                state != "unpaid",  # refused since the read: never matched, never billed
            )
            # only a row still ``unknown`` is confirmed; a ``paid`` one written since the read is kept
            .values(
                match_status=status,
                payment_session_id=session_id,
                payment_state=case((state == "unknown", "paid"), else_=state) if confirms else state,
            )
        )
        if written.rowcount == 0:
            continue
        if confirms:  # usage proves the signer charged: the attempt was paid
            await conn.execute(update(t.attempts).where(attempt).values(payment_sent=True))
        changed.add(UUID(entry["job_id"]))
    return changed
