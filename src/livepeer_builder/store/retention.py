"""Configurable retention (docs/contracts/persistence.md#retention).

- Completed jobs (``succeeded``/``failed``) older than ``retention_jobs_days`` are deleted with their
  attempts, payment sessions, cost projections and, for a session job, its ``lpb_sessions`` row.
  ``uncertain`` jobs are kept until an operator resolves them, because they may hold charges that still
  need reconciling.
- Cached usage rows older than ``retention_usage_days`` are deleted. Batteries remains the
  authoritative ledger; the engine copy is a cache for attribution.
Both default to keeping everything.

- The stored result of an async job (ISS-26) goes once its ``expires_at`` has passed: its bytes only, and
  the job keeps its record and its ``ResultRef``. ``LPB_RETENTION_RESULTS_DAYS`` set that time when the
  job ended, so this needs no setting of its own, and it runs on every purge. A job the job purge takes
  goes with its stored result and any request left beside it, deleted by table as its attempts are.
  ``queued`` and ``running`` jobs are never taken: only ``succeeded`` and ``failed`` ones are.
"""

from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine

from livepeer_builder.contracts import PurgeReport
from livepeer_builder.store import schema as t
from livepeer_builder.store.rows import chunks

# A job's own rows, deleted by table before the job: on SQLite, ON DELETE CASCADE needs a pragma (A16).
_JOB_ROWS = (t.payment_sessions, t.attempts, t.cost_projections, t.job_results, t.job_requests, t.sessions)


async def purge(
    engine: AsyncEngine, now: datetime, jobs_days: int | None, usage_days: int | None
) -> PurgeReport:
    """Each step commits on its own, and the job and usage deletes once per chunk of 500 (A3): on SQLite
    a writer waits for one chunk at most, never for the whole purge. A purge cut off part way leaves
    every job it did not reach whole, and the next purge goes on from there."""
    past_due = t.job_results.c.expires_at.is_not(None) & (t.job_results.c.expires_at <= now)
    async with engine.begin() as conn:
        results_deleted = (await conn.execute(delete(t.job_results).where(past_due))).rowcount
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


async def _purge_usage(engine: AsyncEngine, cutoff: datetime) -> int:
    async with engine.connect() as conn:
        ids = list(
            (
                await conn.execute(select(t.usage_rows.c.id).where(t.usage_rows.c.created_at < cutoff))
            ).scalars()
        )
    deleted = 0
    for chunk in chunks(ids):
        async with engine.begin() as conn:
            deleted += (await conn.execute(delete(t.usage_rows).where(t.usage_rows.c.id.in_(chunk)))).rowcount
    return deleted
