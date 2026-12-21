"""ISS-06 evidence: migrations over retained records, schema drift, restart, backup/restore, retention."""

import asyncio
import os
import sqlite3
from datetime import timedelta
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import insert, inspect, text

from livepeer_builder import BuilderEngine, EngineSettings, EngineSupply
from livepeer_builder.contracts import OperationRecord, SignedSession
from livepeer_builder.errors import InvalidRequest, UnsupportedForBackend
from livepeer_builder.store import (
    SqlStore,
    backup,
    create_engine,
    current_revision,
    head_revision,
    purge,
    restore,
    upgrade,
    verify,
)
from livepeer_builder.store import schema as t
from livepeer_builder.store.migrate import downgrade
from livepeer_builder.testing import FixedClock
from tests.store.conftest import as_before_0014, make_attempt, make_job


async def test_upgrade_preserves_records_written_at_each_revision(
    database_url: str, clock: FixedClock
) -> None:
    engine = create_engine(database_url)
    await upgrade(engine, "0001")
    job = make_job(clock)
    async with engine.begin() as conn:  # a record written by revision 0001's schema
        await conn.execute(insert(as_before_0014(t.jobs)).values(
            id=str(job.id), application_id="default", actor_id="alice", operation_ref="r", mode="immediate",
            app="a/b", state="succeeded", created_at=clock.now(), completed_at=clock.now(),
        ))  # fmt: skip
    await upgrade(engine)
    assert await current_revision(engine) == head_revision()
    store = SqlStore(engine)
    loaded = await store.get_job(job.id)
    assert loaded is not None and loaded.operation_ref == "r"
    await downgrade(engine, "0001")  # the job row survives; 0001 has no session log
    async with engine.connect() as conn:
        kept = await conn.execute(
            text("SELECT operation_ref FROM lpb_jobs WHERE id = :id"), {"id": str(job.id)}
        )
    assert kept.scalar_one() == "r"
    await upgrade(engine)
    await engine.dispose()


async def test_session_log_drops_auth_ids_and_projections_keep_attempts(
    database_url: str, clock: FixedClock
) -> None:
    engine = create_engine(database_url)
    await upgrade(engine, "0002")
    job = make_job(clock)
    now = clock.now()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO lpb_jobs "
                "(id, application_id, actor_id, mode, app, state, created_at, completed_at) "
                "VALUES (:id, 'default', 'alice', 'immediate', 'a/b', 'succeeded', :now, :now)"
            ),
            {"id": str(job.id), "now": now},
        )
        await conn.execute(
            text(
                "INSERT INTO lpb_attempts "
                "(job_id, number, payment_sent, outcome, started_at, ended_at) "
                "VALUES (:id, 1, :paid, 'succeeded', :now, :now)"
            ),
            {"id": str(job.id), "paid": True, "now": now},
        )
        await conn.execute(
            text(
                "INSERT INTO lpb_attempt_auth_ids (auth_id, job_id, attempt_number) VALUES ('auth-1', :id, 1)"
            ),
            {"id": str(job.id)},
        )
        await conn.execute(
            text(
                "INSERT INTO lpb_cost_projections "
                "(job_id, status, fee_eth, row_count, updated_at) "
                "VALUES (:id, 'pending', '0', 0, :now)"
            ),
            {"id": str(job.id), "now": now},
        )

    await upgrade(engine, "0003")  # the session-log revision already on releases/m2

    async with engine.connect() as conn:
        tables = await conn.run_sync(lambda sync: set(inspect(sync).get_table_names()))
        columns = await conn.run_sync(
            lambda sync: {column["name"] for column in inspect(sync).get_columns("lpb_cost_projections")}
        )
    assert "lpb_attempt_auth_ids" not in tables
    assert "attempts" not in columns

    await upgrade(engine)

    async with engine.connect() as conn:
        stored = await conn.execute(
            text("SELECT attempts FROM lpb_cost_projections WHERE job_id = :id"),
            {"id": str(job.id)},
        )
    assert stored.scalar_one() in ("[]", [])
    await engine.dispose()


async def test_projection_attempts_survive_a_lab_0003_database(database_url: str) -> None:
    engine = create_engine(database_url)
    await upgrade(engine, "0003")
    async with engine.begin() as conn:  # the lab's 0003 added the attempt list and kept auth ids
        await conn.execute(
            text("ALTER TABLE lpb_cost_projections ADD COLUMN attempts JSON NOT NULL DEFAULT '[]'")
        )
        await conn.execute(
            text(
                "CREATE TABLE lpb_attempt_auth_ids ("
                "auth_id VARCHAR(200) NOT NULL, job_id VARCHAR(36) NOT NULL, attempt_number INTEGER NOT NULL, "
                "PRIMARY KEY (auth_id, job_id, attempt_number), "
                "FOREIGN KEY (job_id, attempt_number) REFERENCES lpb_attempts (job_id, number) ON DELETE CASCADE)"
            )
        )
    await upgrade(engine)
    assert await current_revision(engine) == head_revision()
    async with engine.connect() as conn:
        tables = await conn.run_sync(lambda sync: set(inspect(sync).get_table_names()))
    assert "lpb_attempt_auth_ids" not in tables
    await engine.dispose()


async def test_migrations_match_the_schema(database_url: str) -> None:
    engine = create_engine(database_url)
    await upgrade(engine)
    async with engine.connect() as conn:
        diffs = await conn.run_sync(
            lambda sync: compare_metadata(
                MigrationContext.configure(sync, opts={"compare_type": True}), t.metadata
            )
        )
    await engine.dispose()
    relevant = [d for d in diffs if "lpb_alembic_version" not in str(d)]
    assert relevant == [], f"schema.py and the migrations disagree; add a migration: {relevant}"


async def test_records_survive_restart_and_interrupted_jobs_resolve(
    database_url: str, clock: FixedClock
) -> None:
    first = await SqlStore.connect(database_url)
    running = make_job(clock, state="running")
    await first.create_job(running, None)
    await first.start_attempt(
        make_attempt(running.id, clock).model_copy(update={"outcome": "in_flight", "ended_at": None})
    )
    await first.close()  # the process dies mid-call

    settings = EngineSettings(
        database_url=database_url, log_json=False, discovery_url="http://127.0.0.1:9/discovery"
    )
    engine = await BuilderEngine.create(settings, supply=EngineSupply(clock=clock))
    await engine.start()
    recovered = await engine.store.get_job(running.id)
    await engine.stop()
    assert recovered is not None and recovered.state == "uncertain"


async def test_sqlite_backup_and_restore(tmp_path: Path, clock: FixedClock) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'live.db'}"
    store = await SqlStore.connect(url)
    kept = make_job(clock)
    await store.create_job(kept, None)
    await store.close()

    copy = await backup(url, tmp_path / "backups" / "b1.db")
    assert verify(copy) == head_revision()

    store = await SqlStore.connect(url)
    await store.create_job(make_job(clock), None)  # written after the backup
    await store.close()

    await restore(url, copy)
    store = await SqlStore.connect(url)
    jobs = await store.list_jobs("default", "alice")
    await store.close()
    assert [job.id for job in jobs] == [kept.id]


async def test_backup_guards(tmp_path: Path) -> None:
    with pytest.raises(UnsupportedForBackend, match="pg_dump"):
        await backup("postgresql+asyncpg://u:p@db/x", tmp_path / "x.db")
    not_ours = tmp_path / "other.db"
    not_ours.write_bytes(b"")
    with pytest.raises(InvalidRequest):
        verify(not_ours)


async def test_retention_keeps_uncertain_and_recent_jobs(database_url: str, clock: FixedClock) -> None:
    store = await SqlStore.connect(database_url)
    old, recent, unresolved = make_job(clock), make_job(clock), make_job(clock, state="uncertain")
    for job in (old, unresolved):
        await store.create_job(job, None)
        await store.start_attempt(make_attempt(job.id, clock))
        await store.finish_attempt(make_attempt(job.id, clock, manifest_ids=(f"m-{job.id}",)))
    clock.advance(timedelta(days=40).total_seconds())
    await store.create_job(
        recent.model_copy(update={"created_at": clock.now(), "completed_at": clock.now()}), None
    )
    report = await purge(store.engine, clock.now(), jobs_days=30, usage_days=None)
    remaining = {job.id for job in await store.list_jobs("default", "alice")}
    await store.close()
    assert report.jobs_deleted == 1
    assert remaining == {recent.id, unresolved.id}


# -- payment intent before signing (D54) ----------------------------------------------------------------


async def test_the_payment_intent_migration_keeps_every_old_session_paid(
    database_url: str, clock: FixedClock
) -> None:
    """Rows written before 0006 are signatures the signer confirmed: they read as ``paid``."""
    engine = create_engine(database_url)
    await upgrade(engine, "0005")
    job = make_job(clock)
    store = SqlStore(engine)
    async with engine.begin() as conn:  # a job written by revision 0005's schema
        await conn.execute(insert(as_before_0014(t.jobs)).values(
            id=str(job.id), application_id="default", actor_id="alice", mode="immediate", app="a/b",
            capability="cap", state="succeeded", created_at=clock.now(), completed_at=clock.now(),
        ))  # fmt: skip
    await store.start_attempt(make_attempt(job.id, clock, manifest_ids=("old",)))
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO lpb_payment_sessions (job_id, attempt_number, seq, manifest_id, match_status) "
                "VALUES (:id, 1, 0, 'old', 'unmatched')"
            ),
            {"id": str(job.id)},
        )
    await upgrade(engine)
    loaded = await store.get_job(job.id)
    assert loaded is not None and loaded.attempts[0].payment_sent
    assert loaded.attempts[0].sessions[0].payment_state == "paid"
    await store.close()


async def test_a_crash_while_signing_leaves_the_cost_uncertain(database_url: str, clock: FixedClock) -> None:
    """What the database holds when the engine dies during ``get_payment``: the intent, written first.
    After a real restart the job is ``uncertain`` and so is its cost, never ``none`` (#61): with no id, no charge can be told
    to be the job's (D88)."""
    store = await SqlStore.connect(database_url)
    job = make_job(clock, state="running")
    attempt = make_attempt(job.id, clock, allocation_id="alloc").model_copy(
        update={
            "outcome": "in_flight",
            "ended_at": None,
            "payment_sent": False,
            "sessions": (SignedSession(manifest_id="maybe-paid", payment_state="unknown"),),
        }
    )
    await store.create_job(job, None)
    await store.start_attempt(attempt)
    await store.record_payment_evidence(attempt)
    await store.close()
    engine = await BuilderEngine.create(
        EngineSettings(
            database_url=database_url, log_json=False, discovery_url="http://127.0.0.1:9/discovery"
        ),
        supply=EngineSupply(clock=clock),
    )
    await engine.start()
    try:
        recovered = await engine.store.get_job(job.id)
        assert recovered is not None and recovered.state == "uncertain"
        assert [s.payment_state for s in recovered.attempts[0].sessions] == ["unknown"]
        assert not recovered.attempts[0].payment_sent
        cost = await engine.costs.refresh_projection(job.id)
        assert cost is not None and cost.status == "observed"
        assert [a.cost_class for a in cost.attempts] == ["uncertain"]
    finally:
        await engine.stop()


async def test_the_retry_migration_keeps_references_and_downgrades(
    database_url: str, clock: FixedClock
) -> None:
    """0009 (D57): a reference written before it still holds; a downgrade gives a superseded job's up,
    since the old index allows one job per reference."""
    engine = create_engine(database_url)
    await upgrade(engine, "0008")
    old = make_job(clock, ref="order-1", state="failed")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO lpb_jobs (id, application_id, actor_id, operation_ref, request_fingerprint, "
                "mode, app, state, created_at) VALUES (:id, 'default', 'alice', 'order-1', 'fp', 'immediate', "
                "'a/b', 'failed', :at)"
            ),
            {"id": str(old.id), "at": clock.now()},
        )
    await upgrade(engine)
    store = SqlStore(engine)
    found = await store.job_by_operation_ref("default", "alice", "order-1")
    assert found is not None and found[0].id == old.id
    retry = make_job(clock, ref="order-1", state="running")
    await store.create_job(retry, "fp", retry_of=old.id)
    await downgrade(engine, "0008")
    async with engine.connect() as conn:
        refs = dict((await conn.execute(text("SELECT id, operation_ref FROM lpb_jobs"))).all())
    assert refs == {str(old.id): None, str(retry.id): "order-1"}
    await store.close()


async def test_a_purged_job_frees_its_reference(database_url: str, clock: FixedClock) -> None:
    """D57: a reference lives as long as its job. Once retention purges it, the reference dispatches
    again, and a retry whose failed job was purged meanwhile is written as a new job."""
    store = await SqlStore.connect(database_url)
    done, failed = make_job(clock, ref="order-1"), make_job(clock, ref="order-2", state="failed")
    await store.create_job(done, "fp")
    await store.create_job(failed, "fp")
    clock.advance(timedelta(days=40).total_seconds())
    await purge(store.engine, clock.now(), jobs_days=30, usage_days=None)
    assert await store.job_by_operation_ref("default", "alice", "order-1") is None
    again = make_job(clock, ref="order-1")
    await store.create_job(again, "fp")
    retry = make_job(clock, ref="order-2", state="running")
    await store.create_job(retry, "fp", retry_of=failed.id)  # it looked before the purge
    holders = [await store.job_by_operation_ref("default", "alice", ref) for ref in ("order-1", "order-2")]
    await store.close()
    assert [found[0].id for found in holders if found] == [again.id, retry.id]


async def test_the_operation_ledger_outlives_retention_and_downgrades(
    database_url: str, clock: FixedClock
) -> None:
    """0010 (D57, ISS-11): ledger rows are kept (no purge in M3), so a reference never applies twice; a
    downgrade drops the table."""
    engine = create_engine(database_url)
    await upgrade(engine)
    store = SqlStore(engine)
    record = OperationRecord(
        tenant_id="default", actor_id="operator", operation_ref="op-1", command="top_up",
        fingerprint="f", state="started", started_at=clock.now(),
    )  # fmt: skip
    await store.begin_operation(record)
    clock.advance(timedelta(days=400).total_seconds())
    await purge(engine, clock.now(), jobs_days=1, usage_days=1)
    assert await store.get_operation("default", "operator", "op-1") == record
    await downgrade(engine, "0009")
    async with engine.connect() as conn:
        tables = await conn.run_sync(lambda sync: inspect(sync).get_table_names())
    assert "lpb_operations" not in tables
    await store.close()


async def test_a_restore_that_stops_before_the_new_epoch_leaves_the_live_database_as_it_was(
    tmp_path: Path, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review of #106: the backup was installed, then given its new epoch. A stop between the two left the
    backup live under the old epoch, and the event feed's readers would skip new events instead of
    resyncing. The epoch is now set on a staging copy, which is installed in one step."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'live.db'}"
    store = await SqlStore.connect(url)
    await store.create_job(make_job(clock), None)
    await store.close()
    copy = await backup(url, tmp_path / "backups" / "b1.db")
    store = await SqlStore.connect(url)
    later = make_job(clock)
    await store.create_job(later, None)  # written after the backup
    await store.close()
    before = await asyncio.to_thread(lambda: sorted(p.name for p in tmp_path.iterdir()))

    def stopped(path: Path) -> None:
        raise KeyboardInterrupt("stopped before the epoch changed")

    monkeypatch.setattr(import_module("livepeer_builder.store.backup"), "_new_epoch", stopped)
    with pytest.raises(KeyboardInterrupt):
        await restore(url, copy)
    monkeypatch.undo()
    # Whatever the staging copy is named: nothing is left beside the database (review of #332).
    after = await asyncio.to_thread(lambda: sorted(p.name for p in tmp_path.iterdir()))
    assert after == before

    store = await SqlStore.connect(url)
    jobs = await store.list_jobs("default", "alice")
    await store.close()
    assert later.id in {job.id for job in jobs}  # still the live database, not the backup


async def test_a_restore_stages_its_copy_where_only_the_owner_can_read_it(
    tmp_path: Path, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review of #332: SQLite made the staging copy with the process's umask, 0644 under 022, beside a 0600
    database in a folder others can list: other local users could read the whole snapshot while it existed,
    and after a hard stop. It is staged in a folder of its own that only the owner can enter, and every
    connection is closed, so the copy can be removed on any platform."""
    data = tmp_path / "data"
    data.mkdir()
    data.chmod(0o755)  # a data folder others can enter, as a deployment's often is
    url = f"sqlite+aiosqlite:///{data / 'live.db'}"
    store = await SqlStore.connect(url)
    await store.create_job(make_job(clock), None)
    await store.close()
    copy = await backup(url, tmp_path / "backups" / "b1.db")
    before = await asyncio.to_thread(lambda: sorted(p.name for p in data.iterdir()))
    backup_module = import_module("livepeer_builder.store.backup")
    seen: list[int] = []
    opened: list[Tracked] = []
    epoch, connect = backup_module._new_epoch, sqlite3.connect

    def watched_epoch(path: Path) -> None:
        seen.append(path.parent.stat().st_mode & 0o777)
        epoch(path)

    def tracked(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = connect(*args, factory=Tracked, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(backup_module, "_new_epoch", watched_epoch)
    monkeypatch.setattr(backup_module.sqlite3, "connect", tracked)
    posix = os.name == "posix"  # Windows reports no POSIX mode bits for a folder, only its ACL
    old = os.umask(0o022) if posix else None
    try:
        await restore(url, copy)
    finally:
        if old is not None:
            os.umask(old)
    monkeypatch.undo()
    assert len(seen) == 1
    if posix:
        assert seen == [0o700]
    assert opened and all(connection.was_closed for connection in opened)
    after = await asyncio.to_thread(lambda: sorted(p.name for p in data.iterdir()))
    assert after == before  # nothing of the staging copy is left beside the database


class Tracked(sqlite3.Connection):
    was_closed = False

    def close(self) -> None:
        self.was_closed = True
        super().close()


async def test_a_database_whose_name_is_as_long_as_a_name_may_be_is_restored(
    tmp_path: Path, clock: FixedClock
) -> None:
    """Review of #332: the staging folder was named after the database, plus a prefix and a suffix. A name of
    240 bytes, which SQLite takes with room for ``-journal``, made a folder name of 258, over the
    filesystem's 255, and the restore failed."""
    url = f"sqlite+aiosqlite:///{tmp_path / ('d' * 237 + '.db')}"
    store = await SqlStore.connect(url)
    kept = make_job(clock)
    await store.create_job(kept, None)
    await store.close()
    copy = await backup(url, tmp_path / "b.db")
    await restore(url, copy)
    store = await SqlStore.connect(url)
    jobs = await store.list_jobs("default", "alice")
    await store.close()
    assert [job.id for job in jobs] == [kept.id]
