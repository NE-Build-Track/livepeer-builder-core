"""ISS-27, D70: migration 0020 (``lpb_sessions``, the packaged store's ``SessionRepo``) and 0021
(``relay``). SQLite and PostgreSQL.

The store keeps a session and the reference to its stop address, never the address (P2), and lists the
live ones for a restart. The downgrade leaves every job readable by the release at 0019, whose
``ExecutionMode`` is a closed set without ``session``: a session job reads ``immediate``, and one still
running is resolved ``uncertain``, ``interrupted``, with a payment assumed.

0022 (``released``, ISS-28) arrives after 0021 on this branch; the relay tests stop at 0021, the last
revision this ticket owns.
"""

import json
from typing import Any

import sqlalchemy as sa
from sqlalchemy import text

from livepeer_builder.contracts import SecretRef, Session
from livepeer_builder.contracts.sessions import proxy_path
from livepeer_builder.store import SqlStore, create_engine, current_revision, head_revision, upgrade
from livepeer_builder.store import schema as t
from livepeer_builder.store.migrate import downgrade
from livepeer_builder.testing import FixedClock
from tests.store.conftest import before_the_event_log, make_job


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
        assert await current_revision(engine) == head_revision() == "0024"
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


async def test_a_database_stamped_0020_gains_the_relay_column_from_0021(
    database_url: str, clock: FixedClock
) -> None:
    """A database the release at 0020 already ran never runs 0020 again, so ``relay`` arrives by 0021
    and the row it stored before reads ``verbatim``, the server default (Cursor, #227)."""
    engine = create_engine(database_url)
    try:
        await upgrade(engine, "0020")
        assert await current_revision(engine) == "0020"
        store = SqlStore(engine)
        job = make_job(clock, state="running").model_copy(update={"mode": "session"})
        with before_the_event_log():
            await store.create_job(job, None)
        session = session_of(job.id, clock, state="opening")
        # the row the release at 0020 stores: through its schema, which has no ``relay`` yet
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda sync_conn: sync_conn.execute(
                    t.sessions.insert().values(
                        **{
                            "id": str(session.id),
                            "job_id": str(session.job_id),
                            "tenant_id": session.tenant_id,
                            "actor_id": session.actor_id,
                            "app": session.app,
                            "state": session.state,
                            "max_duration_s": session.max_duration_s,
                            "idle_timeout_s": session.idle_timeout_s,
                            "created_at": session.created_at,
                            "opened_at": session.opened_at,
                            "closed_at": session.closed_at,
                        }
                    )
                )
            )
        await upgrade(engine, "0021")  # 0021: the column arrives on that row
        assert await current_revision(engine) == "0021"  # 0022 arrives later on this branch
        assert await stored(store, "SELECT relay FROM lpb_sessions WHERE id = :id", str(job.id)) == "verbatim"
        kept = await store.get_session(job.id)  # and the store reads what the column holds
        assert kept is not None and kept.relay == "verbatim"
        relayed = session.model_copy(update={"relay": "frames"})  # and writes what it chose
        await store.save_session(relayed, None)
        again = await store.get_session(job.id)
        assert again is not None and again.relay == "frames"
    finally:
        await engine.dispose()
