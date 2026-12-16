"""The event log in SQL (ISS-46, D75): one row in ``lpb_events`` for each change to a job, its usage or its
final cost, written by the transaction that makes the change. So an event is there exactly when its change
is: a change that fails leaves none, and none is lost.

**Sequence order is commit order.** A reader moves a cursor past what it read, so an event must never become
visible after a later one. An identity column does not promise that on PostgreSQL: 11 can commit before 10.
Here the number comes from one counter row (``lpb_event_log``), taken last in the transaction. Its lock is
held until the commit, so the next writer waits and its numbers are higher. Taking it last also means a
transaction that holds it asks for no other lock, so two of them cannot wait for each other. **Call these
functions after every other write of the transaction.**

**An id is written once.** It names the change (``job:{id}:finished``), and one that is in the log already
is left as it was.

A payload is a snapshot: the ``Job`` or the ``JobCost`` as stored by this transaction, so a consumer
replaces what it holds and never adds to it. It is kept as stored, a session job's raw manifests included
(D70 point 6): who may see those is decided when it is read.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncConnection

from livepeer_builder.contracts import EventType, Job, JobCost
from livepeer_builder.store import schema as t
from livepeer_builder.store.rows import chunks, load_jobs

SCHEMA_VERSION = 1  # of every payload; a breaking change to one increments it (docs/contracts/events.md)


def cost_event_id(job_id: UUID | str, revision: int) -> str:
    return f"cost:{job_id}:r{revision}"


async def jobs_created(conn: AsyncConnection, job_ids: Sequence[str]) -> None:
    await _append(
        conn, [_of_job("job.created", "created", j, j.created_at) for j in await _jobs(conn, job_ids)]
    )


async def jobs_finished(conn: AsyncConnection, job_ids: Sequence[str]) -> None:
    ended = [(job, job.completed_at) for job in await _jobs(conn, job_ids)]
    await _append(conn, [_of_job("job.finished", "finished", job, at) for job, at in ended if at is not None])


async def usage_reported(conn: AsyncConnection, job_id: str) -> None:
    reported = [(job, job.usage.reported_at) for job in await _jobs(conn, [job_id]) if job.usage is not None]
    await _append(conn, [_of_job("usage.reported", "usage", job, at) for job, at in reported])


async def cost_said(conn: AsyncConnection, cost: JobCost, revision: int, at: datetime) -> None:
    """A final cost, said for the first time (``r1``) or changed since it was last said."""
    columns = (t.jobs.c.tenant_id, t.jobs.c.actor_id, t.jobs.c.operation_ref)
    job = (await conn.execute(select(*columns).where(t.jobs.c.id == str(cost.job_id)))).mappings().one()
    kind: EventType = "cost.observed" if revision == 1 else "cost.corrected"
    event = {"id": cost_event_id(cost.job_id, revision), "type": kind, "occurred_at": at}
    event |= {"job_id": str(cost.job_id), "payload": cost.model_dump(mode="json"), **job}
    await _append(conn, [event])


async def _jobs(conn: AsyncConnection, job_ids: Sequence[str]) -> list[Job]:
    """As this transaction has them now, in the order given."""
    found: dict[str, Any] = {}
    for chunk in chunks(list(job_ids)):
        rows = (await conn.execute(select(t.jobs).where(t.jobs.c.id.in_(chunk)))).mappings()
        found.update((row["id"], row) for row in rows)
    return await load_jobs(conn, [found[job_id] for job_id in job_ids])


def _of_job(kind: EventType, change: str, job: Job, at: datetime) -> dict[str, Any]:
    return {
        "id": f"job:{job.id}:{change}",
        "type": kind,
        "occurred_at": at,
        "tenant_id": job.tenant_id,
        "actor_id": job.actor_id,
        "job_id": str(job.id),
        "operation_ref": job.operation_ref,
        "payload": job.model_dump(mode="json"),
    }


async def _append(conn: AsyncConnection, new: Sequence[dict[str, Any]]) -> None:
    if not new:
        return
    counter = t.event_log.c.next_sequence
    take = update(t.event_log).values(next_sequence=counter + len(new)).returning(counter)
    after = (await conn.execute(take)).scalar_one_or_none()  # one statement: an in-memory database is shared
    if after is None:
        raise RuntimeError("lpb_event_log has no counter row: the database was not migrated by `lpb migrate`")
    build = postgresql.insert if conn.dialect.name == "postgresql" else sqlite.insert
    once = build(t.events).on_conflict_do_nothing(index_elements=[t.events.c.id])
    for sequence, event in enumerate(new, start=after - len(new)):
        await conn.execute(once.values(sequence=sequence, schema_version=SCHEMA_VERSION, **event))
