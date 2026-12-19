"""Configurable retention (docs/contracts/persistence.md#retention).

- Completed jobs (``succeeded``/``failed``) older than ``retention_jobs_days`` are deleted with their
  attempts, payment sessions, cost projections and, for a session job, its ``lpb_sessions`` row.
  ``uncertain`` jobs are kept until an operator resolves them, because they may hold charges that still
  need reconciling.
- Cached usage rows older than ``retention_usage_days`` are deleted, except those a kept job's cost needs
  (ISS-35, D79): a row whose payment session one of its attempts has. A charge may be stored before the id
  it waits for, but only by seconds, and a row is at least a day old before it goes. Batteries remains the
  authoritative ledger; the engine copy is a cache for attribution.
Both default to keeping everything. The event log has a retention of its own (``store/event_log.py``).

Each chunk's transaction also records what it removed from the books (``store/purged.py``): reconciliation
still balances after it. It takes the books lock first, as the write of a page of usage does
(``store/evidence.py``).

- The stored result of an async job (ISS-26) goes once its ``expires_at`` has passed: its bytes only, and
  the job keeps its record and its ``ResultRef``. ``LPB_RETENTION_RESULTS_DAYS`` set that time when the
  job ended, so this needs no setting of its own, and it runs on every purge. A job the job purge takes
  goes with its stored result and any request left beside it, deleted by table as its attempts are.
  ``queued`` and ``running`` jobs are never taken: only ``succeeded`` and ``failed`` ones are.
"""

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Column, Table, delete, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncEngine

from livepeer_builder.contracts import PurgeReport
from livepeer_builder.store import purged
from livepeer_builder.store import schema as t
from livepeer_builder.store.charges import attributed
from livepeer_builder.store.evidence import lock_books
from livepeer_builder.store.rows import CHUNK, chunks

# A job's own rows, deleted by table before the job: on SQLite, ON DELETE CASCADE needs a pragma.
_JOB_ROWS = (t.payment_sessions, t.attempts, t.cost_projections, t.job_results, t.job_requests, t.sessions)
_COUNTED = (
    t.usage_rows.c.id,
    t.usage_rows.c.payment_session_id,
    t.usage_rows.c.status,
    t.usage_rows.c.allocation_id,
    t.usage_rows.c.computed_fee_eth,
    t.usage_rows.c.computed_fee_usd,
)


async def purge(
    engine: AsyncEngine, now: datetime, jobs_days: int | None, usage_days: int | None
) -> PurgeReport:
    """Every step deletes in chunks of 500, each chunk its own transaction: on SQLite a writer waits
    for one chunk at most, never for the whole purge. A purge cut off part way leaves every job it did not
    reach whole, and the next purge goes on from there."""
    past_due = t.job_results.c.expires_at.is_not(None) & (t.job_results.c.expires_at <= now)
    results_deleted = await _delete_in_chunks(engine, t.job_results, t.job_results.c.job_id, past_due)
    jobs_deleted = usage_deleted = 0
    if jobs_days is not None:
        jobs_deleted = await _purge_jobs(engine, now - timedelta(days=jobs_days))
    if usage_days is not None:
        usage_deleted = await _purge_usage(engine, now - timedelta(days=usage_days))
    return PurgeReport(
        jobs_deleted=jobs_deleted, usage_rows_deleted=usage_deleted, results_deleted=results_deleted
    )


async def _purge_jobs(engine: AsyncEngine, cutoff: datetime) -> int:
    expired = select(t.jobs.c.id).where(
        t.jobs.c.state.in_(("succeeded", "failed")), t.jobs.c.completed_at < cutoff
    )
    async with engine.connect() as conn:  # read apart: each chunk's transaction starts with a write
        ids = list((await conn.execute(expired)).scalars())
    deleted = 0
    for chunk in chunks(ids):
        async with engine.begin() as conn:  # a job goes with its rows, or stays with them
            await lock_books(conn)
            # its attempts before their log entries, as every evidence writer locks them (D54)
            mine = select(t.attempts.c.number).where(t.attempts.c.job_id.in_(chunk))
            await conn.execute(mine.order_by(t.attempts.c.job_id, t.attempts.c.number).with_for_update())
            # read before they go: the allocations that paid for a job that is deleted here
            entry, attempt = t.payment_sessions.c, t.attempts.c
            signed = exists().where(
                entry.job_id == attempt.job_id,
                entry.attempt_number == attempt.number,
                entry.payment_state != "unpaid",
            )
            paid = select(attempt.allocation_id).where(
                attempt.job_id.in_(chunk),
                attempt.allocation_id.is_not(None),
                or_(attempt.payment_sent, signed),
            )
            payers = sorted(set((await conn.execute(paid)).scalars()))
            gone: Sequence[Any] = ()
            for table in _JOB_ROWS:
                rows = delete(table).where(table.c.job_id.in_(chunk))
                if table is t.payment_sessions:  # what the delete took is what the books are told of
                    gone = (await conn.execute(rows.returning(table))).mappings().all()
                else:
                    await conn.execute(rows)
            deleted += (await conn.execute(delete(t.jobs).where(t.jobs.c.id.in_(chunk)))).rowcount
            await purged.jobs_deleted(conn, gone, payers)
    return deleted


async def _delete_in_chunks(engine: AsyncEngine, table: Table, key: Column[Any], where: Any) -> int:
    """Delete the rows of ``table`` that match ``where``, 500 to a transaction. The database picks each
    chunk (``key IN (SELECT key ... LIMIT 500)``), so the process never holds the whole set of keys: the
    usage cache can be millions of rows."""
    batch = select(key).where(where).limit(CHUNK)
    deleted = 0
    while True:
        async with engine.begin() as conn:
            count = (await conn.execute(delete(table).where(key.in_(batch)))).rowcount
        deleted += count
        if count < CHUNK:
            return deleted


async def _purge_usage(engine: AsyncEngine, cutoff: datetime) -> int:
    """Deletes a row once no kept job's cost needs it (``charges.attributed``). In the order of their ids,
    each chunk after the last, so the rows that stay are passed over once and not once a chunk."""
    usage = t.usage_rows.c
    deleted, after = 0, ""
    while True:
        batch = select(usage.id).where(usage.created_at < cutoff, usage.id > after, ~attributed())
        batch = batch.order_by(usage.id).limit(CHUNK)
        async with engine.begin() as conn:
            await lock_books(conn)  # no page of usage is stored between what is read and what is deleted
            taken = delete(t.usage_rows).where(usage.id.in_(batch)).returning(*_COUNTED)
            rows = (await conn.execute(taken)).mappings().all()
            await purged.usage_deleted(conn, rows)
        deleted += len(rows)
        if len(rows) < CHUNK:
            return deleted
        after = max(row["id"] for row in rows)  # in PostgreSQL's order too, no later than the chunk's last
