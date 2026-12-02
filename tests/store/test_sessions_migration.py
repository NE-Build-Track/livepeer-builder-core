"""ISS-27, D70: migration 0020 and ``lpb_sessions``, the packaged store's ``SessionRepo``. SQLite and
PostgreSQL.

The store keeps a session and the reference to its stop address, never the address (P2), and lists the
live ones for a restart. The downgrade leaves every job readable by the release at 0019, whose
``ExecutionMode`` is a closed set without ``session``: a session job reads ``immediate``, and one still
running is resolved ``uncertain``, ``interrupted``, with a payment assumed.
"""

import json
from typing import Any

import sqlalchemy as sa
from sqlalchemy import text

from livepeer_builder.contracts import SecretRef, Session
from livepeer_builder.contracts.sessions import proxy_path
from livepeer_builder.store import SqlStore, create_engine, current_revision, head_revision, upgrade
from livepeer_builder.store.migrate import downgrade
from livepeer_builder.testing import FixedClock
from tests.store.conftest import make_job


def session_of(job_id: Any, clock: FixedClock, *, actor: str = "alice", state: str = "open") -> Session:
    return Session(
        id=job_id, job_id=job_id, tenant_id="default", actor_id=actor, app="a/b", state=state,  # type: ignore[arg-type]
        proxy_path=proxy_path(job_id), created_at=clock.now(), opened_at=clock.now(), closed_at=None,
    )  # fmt: skip


async def stored(store: SqlStore, sql: str, job_id: str) -> Any:
    async with store.engine.connect() as conn:
        return (await conn.execute(text(sql), {"id": job_id})).scalar_one()


async def test_the_store_keeps_a_session_and_the_reference_to_its_address(
    database_url: str, clock: FixedClock
) -> None:
    engine = create_engine(database_url)
    try:
        await upgrade(engine)
        store = SqlStore(engine)
        mine, theirs = (make_job(clock, state="running").model_copy(update={"mode": "session"}) for _ in "ab")
        theirs = theirs.model_copy(update={"actor_id": "bob"})
        for job in (mine, theirs):
            await store.create_job(job, None)
            await store.create_session(session_of(job.id, clock, actor=job.actor_id, state="opening"))
        ref = SecretRef(ref="session:one")
        opened = session_of(mine.id, clock)
        await store.save_session(opened, ref)
        assert await store.get_session(mine.id) == opened
        assert await stored(
            store, "SELECT control_secret_ref FROM lpb_sessions WHERE id = :id", str(mine.id)
        ) == ("session:one")
        assert [s.id for s in await store.list_sessions("default", "alice")] == [mine.id]
        assert {s.id for s in await store.list_sessions("default", None)} == {mine.id, theirs.id}
        assert {(s.id, r) for s, r in await store.live_sessions()} == {(mine.id, ref), (theirs.id, None)}

        ended = opened.model_copy(update={"state": "closed", "ending": "closed", "closed_at": clock.now()})
        await store.save_session(ended, None)  # its address forgotten with it
        assert [s.id for s, _ in await store.live_sessions()] == [theirs.id]
        assert (
            await stored(store, "SELECT control_secret_ref FROM lpb_sessions WHERE id = :id", str(mine.id))
            is None
        )
    finally:
        await engine.dispose()


async def test_the_downgrade_reads_a_session_job_as_immediate_and_resolves_a_running_one(
    database_url: str, clock: FixedClock
) -> None:
    engine = create_engine(database_url)
    try:
        await upgrade(engine)
        assert await current_revision(engine) == head_revision() == "0020"
        store = SqlStore(engine)
        running = make_job(clock, state="running").model_copy(update={"mode": "session"})
        ended = make_job(clock, state="succeeded").model_copy(update={"mode": "session"})
        for job in (running, ended):
            await store.create_job(job, None)
            await store.create_session(session_of(job.id, clock))

        await downgrade(engine, "0019")
        async with engine.connect() as conn:
            tables = await conn.run_sync(lambda sync: sa.inspect(sync).get_table_names())
        assert "lpb_sessions" not in tables
        for job in (running, ended):
            assert await stored(store, "SELECT mode FROM lpb_jobs WHERE id = :id", str(job.id)) == "immediate"
        failure = await stored(store, "SELECT failure FROM lpb_jobs WHERE id = :id", str(running.id))
        failure = failure if isinstance(failure, dict) else json.loads(failure)
        assert (failure["kind"], failure["payment_sent"]) == ("interrupted", True)

        await upgrade(engine)
        resolved, kept = await store.get_job(running.id), await store.get_job(ended.id)
        assert resolved is not None and kept is not None
        assert (resolved.mode, resolved.state, resolved.recovery) == ("immediate", "uncertain", "check")
        assert (kept.mode, kept.state) == ("immediate", "succeeded")
        assert await store.get_session(running.id) is None  # the sessions went with the table
    finally:
        await engine.dispose()
