"""The retention purge holds SQLite's write lock for one chunk of 500 jobs at a time, and it deletes a
session job's ``lpb_sessions`` row itself.

One transaction for every expired job held the lock longer than ``busy_timeout`` (5 s), so a job's final
save could fail. Each chunk is now its own transaction, and so is each chunk of the expired-results and
usage deletes, which the database picks so the process never holds the whole set of ids. The tests
hook the purge's statements, so they rest on no timing: at the start of the second chunk, another
connection writes, or the purge is cut off.

The chunk tests are SQLite only: the write lock is SQLite's. PostgreSQL locks the rows a transaction deletes, not the database.
"""

import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import event, func, insert, select
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from livepeer_builder.store import SqlStore, purge
from livepeer_builder.store import schema as t
from livepeer_builder.testing import FixedClock
from tests.store.conftest import make_job
from tests.store.test_sessions_migration import session_of

JOBS = 1200
CHILDREN = (t.attempts, t.payment_sessions)
USAGE_READS_AND_DELETES = ("DELETE FROM lpb_usage_rows", "SELECT lpb_usage_rows.id")


async def seeded(path: Path, clock: FixedClock) -> SqlStore:
    """``JOBS`` succeeded jobs, each with an attempt and a session-log entry, written in one transaction."""
    store = await SqlStore.connect(f"sqlite+aiosqlite:///{path}")
    now = clock.now()
    ids = [str(uuid4()) for _ in range(JOBS)]
    async with store.engine.begin() as conn:
        await conn.execute(insert(t.jobs), [
            {"id": job_id, "tenant_id": "default", "actor_id": "alice", "mode": "immediate", "app": "a/b",
             "state": "succeeded", "created_at": now, "completed_at": now}
            for job_id in ids
        ])  # fmt: skip
        await conn.execute(insert(t.attempts), [
            {"job_id": job_id, "number": 1, "payment_sent": True, "outcome": "succeeded", "started_at": now}
            for job_id in ids
        ])  # fmt: skip
        await conn.execute(insert(t.payment_sessions), [
            {"job_id": job_id, "attempt_number": 1, "seq": 0, "manifest_id": f"m-{job_id}",
             "match_status": "unmatched"}
            for job_id in ids
        ])  # fmt: skip
    return store


def at_the_second_chunk(engine: AsyncEngine, then: Any) -> None:
    """Call ``then()`` as the purge's second chunk starts: before its first write, which takes the books lock
    (``store/matching.py``), reaches the database."""
    seen: list[str] = []

    def hook(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        if statement.startswith("UPDATE lpb_cost_cursor"):
            seen.append(statement)
            if len(seen) == 2:
                then()

    event.listen(engine.sync_engine, "before_cursor_execute", hook)


async def count(store: SqlStore, table: Any) -> int:
    async with store.engine.connect() as conn:
        return int((await conn.execute(select(func.count()).select_from(table))).scalar_one())


async def orphans(store: SqlStore) -> int:
    """Child rows whose job is gone."""
    found = 0
    async with store.engine.connect() as conn:
        for table in CHILDREN:
            gone = table.c.job_id.not_in(select(t.jobs.c.id))
            found += int(
                (await conn.execute(select(func.count()).select_from(table).where(gone))).scalar_one()
            )
    return found


async def test_another_connection_writes_between_two_chunks(tmp_path: Path, clock: FixedClock) -> None:
    store = await seeded(tmp_path / "engine.db", clock)
    outside: list[str] = []

    def write() -> None:  # a writer that waits for nobody: it fails at once if a lock is held
        with sqlite3.connect(tmp_path / "engine.db", timeout=0) as conn:
            try:
                conn.execute("UPDATE lpb_jobs SET evidence_version = evidence_version WHERE id = 'none'")
                conn.commit()
                outside.append("written")
            except sqlite3.OperationalError as exc:
                outside.append(str(exc))

    at_the_second_chunk(store.engine, write)
    try:
        report = await purge(store.engine, clock.now() + timedelta(days=31), jobs_days=30, usage_days=None)
    finally:
        await store.close()
    assert outside == ["written"]
    assert report.jobs_deleted == JOBS


async def test_a_purge_cut_off_after_its_first_chunk_leaves_no_job_without_its_rows(
    tmp_path: Path, clock: FixedClock
) -> None:
    store = await seeded(tmp_path / "engine.db", clock)

    def stop() -> None:
        raise RuntimeError("the engine stopped")

    at_the_second_chunk(store.engine, stop)
    try:
        with pytest.raises(RuntimeError, match="the engine stopped"):
            await purge(store.engine, clock.now() + timedelta(days=31), jobs_days=30, usage_days=None)
        assert await count(store, t.jobs) == JOBS - 500  # the first chunk was committed
        assert [await count(store, table) for table in CHILDREN] == [JOBS - 500] * len(CHILDREN)
        assert await orphans(store) == 0
    finally:
        await store.close()


async def test_the_usage_purge_deletes_in_chunks(tmp_path: Path, clock: FixedClock) -> None:
    store = await SqlStore.connect(f"sqlite+aiosqlite:///{tmp_path / 'engine.db'}")
    old = clock.now()
    async with store.engine.begin() as conn:
        await conn.execute(insert(t.usage_rows), [
            {"id": f"u{n}", "status": "applied", "allocation_id": "a", "created_at": old, "synced_at": old}
            for n in range(JOBS)
        ])  # fmt: skip
    statements: list[str] = []
    event.listen(
        store.engine.sync_engine,
        "before_cursor_execute",
        lambda _c, _k, statement, *_: (
            statements.append(statement) if statement.startswith(USAGE_READS_AND_DELETES) else None
        ),
    )
    try:
        report = await purge(store.engine, old + timedelta(days=8), jobs_days=None, usage_days=7)
        assert report.usage_rows_deleted == JOBS and await count(store, t.usage_rows) == 0
    finally:
        await store.close()
    assert len(statements) == 3  # 500, 500 and 200
    assert all(
        statement.startswith("DELETE FROM lpb_usage_rows") for statement in statements
    )  # no id list read


async def test_the_expired_results_are_deleted_in_chunks(tmp_path: Path, clock: FixedClock) -> None:
    store = await seeded(tmp_path / "engine.db", clock)
    async with store.engine.begin() as conn:
        job_ids = list((await conn.execute(select(t.jobs.c.id))).scalars())
        await conn.execute(insert(t.job_results), [
            {"job_id": job_id, "content": b"x", "content_type": "text/plain", "size_bytes": 1,
             "sha256": "0" * 64, "expires_at": clock.now()}
            for job_id in job_ids
        ])  # fmt: skip
    deletes: list[str] = []
    event.listen(
        store.engine.sync_engine,
        "before_cursor_execute",
        lambda _c, _k, statement, *_: (
            deletes.append(statement) if statement.startswith("DELETE FROM lpb_job_results") else None
        ),
    )
    try:
        report = await purge(store.engine, clock.now(), jobs_days=None, usage_days=None)
        assert report.results_deleted == JOBS and await count(store, t.job_results) == 0
    finally:
        await store.close()
    assert len(deletes) == 3  # 500, 500 and 200, each its own transaction


async def test_purging_a_session_job_leaves_no_session_row(database_url: str, clock: FixedClock) -> None:
    """The purge deletes ``lpb_sessions`` by table, as it does a job's other rows. ``ON DELETE CASCADE``
    on SQLite depends on the ``foreign_keys`` pragma, which an engine made without ``create_engine`` lacks."""
    store = await SqlStore.connect(database_url)
    job = make_job(clock).model_copy(update={"mode": "session"})
    await store.create_job(job, None)
    await store.create_session(session_of(job.id, clock, state="closed"))
    await store.close()

    plain = create_async_engine(database_url)  # no pragmas: on SQLite, foreign keys are not enforced
    try:
        report = await purge(plain, clock.now() + timedelta(days=31), jobs_days=30, usage_days=None)
        async with plain.connect() as conn:
            left = (await conn.execute(select(func.count()).select_from(t.sessions))).scalar_one()
    finally:
        await plain.dispose()
    assert (report.jobs_deleted, left) == (1, 0)
