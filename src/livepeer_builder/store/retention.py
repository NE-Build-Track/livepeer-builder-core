"""Configurable retention (docs/contracts/persistence.md#retention).

- Completed jobs (``succeeded``/``failed``) older than ``retention_jobs_days`` are deleted with their
  attempts, payment sessions, cost projections and, for a session job, its ``lpb_sessions`` row.
  ``uncertain`` jobs are kept until an operator resolves them, because they may hold charges that still
  need reconciling.
- Cached usage rows older than ``retention_usage_days`` are deleted. Batteries remains the
  authoritative ledger; the engine copy is a cache for attribution.
Both default to keeping everything. The event log has a retention of its own (``store/event_log.py``).

- The stored result of an async job (ISS-26) goes once its ``expires_at`` has passed: its bytes only, and
  the job keeps its record and its ``ResultRef``. ``LPB_RETENTION_RESULTS_DAYS`` set that time when the
  job ended, so this needs no setting of its own, and it runs on every purge. A job the job purge takes
  goes with its stored result and any request left beside it, deleted by table as its attempts are.
  ``queued`` and ``running`` jobs are never taken: only ``succeeded`` and ``failed`` ones are.
"""

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Column, Table, delete, select
from sqlalchemy.ext.asyncio import AsyncEngine

from livepeer_builder.contracts import PurgeReport
from livepeer_builder.store import schema as t
from livepeer_builder.store.rows import CHUNK, chunks

# A job's own rows, deleted by table before the job: on SQLite, ON DELETE CASCADE needs a pragma.
_JOB_ROWS = (t.payment_sessions, t.attempts, t.cost_projections, t.job_results, t.job_requests, t.sessions)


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
            for table in _JOB_ROWS:
                await conn.execute(delete(table).where(table.c.job_id.in_(chunk)))
            deleted += (await conn.execute(delete(t.jobs).where(t.jobs.c.id.in_(chunk)))).rowcount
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
    return await _delete_in_chunks(
        engine, t.usage_rows, t.usage_rows.c.id, t.usage_rows.c.created_at < cutoff
    )
