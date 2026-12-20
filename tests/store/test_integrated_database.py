"""ISS-35: every kind of record the engine keeps, through every upgrade and through a backup and a restore.

The database is the one ``integrated.py`` has an engine make: actors with stored payment keys, access keys,
jobs in every state and mode, sessions, costs, the cursor, the ledger of admin commands, the event log and
what retention removed. Upgrades run on SQLite and PostgreSQL. ``lpb backup`` and ``lpb restore`` are SQLite's;
PostgreSQL has its own tools (docs/RELIABILITY.md#backup-and-restore).
"""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import delete

from livepeer_builder import generate_secret_key
from livepeer_builder.contracts import Job, JobCost, JobRequest, UsagePage
from livepeer_builder.errors import CursorExpired, EngineError
from livepeer_builder.runtime.cost_verification import verify_books
from livepeer_builder.store import SqlStore, backup, restore, upgrade, verify
from livepeer_builder.store import schema as t
from livepeer_builder.store.migrate import alembic_config, downgrade
from livepeer_builder.testing import ScriptedTransport
from tests.store.books import ADMIN, Books
from tests.store.integrated import APP, World, everything, fill
from tests.store.test_async_restart import ALICE

RENAMED = {"application_id": "tenant_id"}  # 0014
# 0014 also rewrites these words; tests/store/test_domain_language_names.py shows how
REWORDED = {("lpb_access_keys", "kind"), ("lpb_operations", "command"), ("lpb_operations", "result")}


@pytest.fixture
async def world() -> World:
    return World()


async def filled(url: str, world: World) -> SqlStore:
    store = await SqlStore.connect(url)
    await fill(store, world)
    return store


async def test_the_database_has_every_kind_of_record(database_url: str, world: World) -> None:
    """What the other tests here rest on."""
    store = await filled(database_url, world)
    rows = await everything(store.engine)
    empty = [name for name, found in rows.items() if not found]
    assert empty == [], "give each new table a row in tests/store/integrated.py"

    def values(table: str, column: str) -> set[Any]:
        return {row[column] for row in rows[table]}

    assert values("lpb_jobs", "state") == {"queued", "running", "succeeded", "failed", "uncertain"}
    assert values("lpb_jobs", "mode") == {"immediate", "async", "session"}
    assert values("lpb_payment_sessions", "match_status") == {"matched", "unmatched"}
    assert values("lpb_payment_sessions", "payment_state") >= {"paid", "unknown"}
    assert values("lpb_cost_projections", "status") == {"none", "pending", "observed", "corrected"}
    assert {row["revoked_at"] is None for row in rows["lpb_access_keys"]} == {True, False}
    assert values("lpb_actors", "status") == {"active", "revoked"}
    await store.close()


def revisions() -> list[str]:
    """Every released revision before the head, the newest first."""
    found = ScriptDirectory.from_config(alembic_config()).walk_revisions()
    return [script.revision for script in found][1:]


async def test_every_record_survives_the_upgrade_from_each_older_revision(
    database_url: str, world: World
) -> None:
    """The database is stepped back to each revision in turn, which leaves what that release could hold, and
    upgraded from there. Every column the two have in common still says what it said, but for the sync cursor,
    which 0025 clears, and the evidence of a job whose cost 0027 has worked out again."""
    store = await filled(database_url, world)
    for revision in revisions():
        if revision < "0014":  # 0014 refuses to step back a key of a kind 0013 does not have
            async with store.engine.begin() as conn:
                await conn.execute(delete(t.access_keys).where(t.access_keys.c.kind == "tenant_admin"))
        # the filled database has purge records, and 0027 refuses to step such a one back: here nothing
        # works costs out at the older revision, which is only what the upgrade starts from
        await downgrade(store.engine, revision, despite_purge=True)
        before = await everything(store.engine)
        await upgrade(store.engine)
        after = await everything(store.engine)
        for table, rows in before.items():
            if not rows:
                continue
            if table == "lpb_purged_keys":  # 0027 keeps the payment sessions, by their ids
                sessions = {row["payment_session_id"] for row in rows} - {None}
                assert {row["id"] for row in after["lpb_purged_sessions"]} == sessions
                continue
            now = after[table]
            if (
                table == "lpb_cost_cursor" and revision < "0025"
            ):  # cleared: the ledger is read again once (#298)
                assert [row["resume_cursor"] for row in now] == [None]
                rows = [row | {"resume_cursor": None} for row in rows]
            assert len(now) == len(rows), (revision, table)
            shared = [
                (old, RENAMED.get(old, old))
                for old in rows[0]
                if RENAMED.get(old, old) in now[0]
                and not (revision < "0014" and (table, old) in REWORDED)
                and old != "evidence_version"
            ]
            was = sorted(repr([row[old] for old, _ in shared]) for row in rows)
            assert was == sorted(repr([row[new] for _, new in shared]) for row in now), (revision, table)
        assert len(await store.list_jobs("default", None, limit=100)) == len(before["lpb_jobs"])
    await store.close()


# -- backup and restore ------------------------------------------------------------------------------------


@pytest.fixture
async def restored(tmp_path: Path, world: World) -> AsyncIterator[tuple[SqlStore, SqlStore, dict[str, Any]]]:
    """The live engine's store, the store of a backup taken in the middle of one of its syncs and restored
    over another database, and what the live one held at that moment."""
    live_url, other_url = (f"sqlite+aiosqlite:///{tmp_path / name}" for name in ("live.db", "other.db"))
    live = await filled(live_url, world)
    for number, manifest in enumerate(("unseen", "done", "cut", "async"), start=30):
        world.charge(number, manifest, "0.75")
    copy, held = tmp_path / "backups" / "during.db", {}
    read = world.ledger.page
    pages = 0

    async def page(cursor: str | None, limit: int = 1000) -> UsagePage:
        nonlocal pages
        pages += 1
        if pages == 2:  # the sync has stored its first page and moved its cursor, and worked out no cost yet
            await backup(live_url, copy)
            held.update(await everything(live.engine))
        return await read(cursor, limit)

    world.ledger.page = page  # type: ignore[method-assign]
    await Books(live, world.clock, world.ledger).sync()
    assert pages >= 2 and verify(copy)
    world.ledger.page = read  # type: ignore[method-assign]

    await (await SqlStore.connect(other_url)).close()  # a database of its own, to be written over
    await restore(other_url, copy)
    other = await SqlStore.connect(other_url)
    yield live, other, held
    await other.close()
    await live.close()


async def test_a_backup_taken_during_a_sync_restores_every_record_as_it_was(
    restored: tuple[SqlStore, SqlStore, dict[str, Any]],
) -> None:
    live, other, held = restored
    now = await everything(other.engine)
    now.pop("lpb_event_log", None), held.pop("lpb_event_log", None)  # a restored log has an epoch of its own
    assert now == held
    assert now["lpb_usage_rows"] != (await everything(live.engine))["lpb_usage_rows"]


async def test_an_engine_starts_on_a_restored_database_and_its_reads_are_equal(
    restored: tuple[SqlStore, SqlStore, dict[str, Any]], world: World
) -> None:
    """It resolves what was running and runs what was queued, as any start does. The rest reads the same."""
    live, other, _ = restored
    world.transport.steps = [ScriptedTransport.ok(manifest_ids=("restored",))]
    async with world.engine(live) as before:
        jobs = {job.id: job for job in await before.jobs.list_jobs(ALICE, limit=100)}
        ended = [job for job in jobs.values() if job.state not in ("running", "queued")]
        results = {job.id: await before.jobs.result(ALICE, job.id) for job in ended if job.result
                   and job.result.storage == "stored" and job.mode == "async"}  # fmt: skip
        keys = await before.keys.list_keys(ADMIN)
        actors = await before.payments.list_actors(ADMIN)
        sessions = await before.sessions.list_sessions(ALICE)
    assert len(ended) >= 10 and results and sessions
    async with world.engine(other) as after:
        await after.start()
        for _ in range(500):
            now = {job.id: job for job in await after.jobs.list_jobs(ALICE, limit=100)}
            if all(job.state not in ("running", "queued") for job in now.values()):
                break
            await asyncio.sleep(0.01)
        assert now.keys() == jobs.keys()
        was = {job.state: now[job.id].state for job in jobs.values() if job.state in ("running", "queued")}
        assert was == {"running": "uncertain", "queued": "succeeded"}
        for job in ended:  # cost sync may settle a payment, and the live engine's went on after the backup
            assert _without_decisions(now[job.id]) == _without_decisions(job)
        for job_id, result in results.items():
            assert await after.jobs.result(ALICE, job_id) == result
        assert await after.keys.list_keys(ADMIN) == keys
        assert await after.payments.list_actors(ADMIN) == actors
        assert await after.sessions.list_sessions(ALICE) == sessions


def _without_decisions(job: Any) -> Any:
    dumped = job.model_dump()
    for attempt in dumped["attempts"]:
        for session in attempt["sessions"]:
            for name in ("settled",):
                session.pop(name)
    return dumped


async def test_a_sync_after_a_restore_applies_each_newer_row_once(
    restored: tuple[SqlStore, SqlStore, dict[str, Any]], world: World, tmp_path: Path
) -> None:
    live, other, held = restored
    books = Books(other, world.clock, world.ledger)
    report = await books.costs.sync_once()
    missing = {row.id for row in world.ledger.rows} - {row["id"] for row in held["lpb_usage_rows"]}
    purged = {row["id"] for row in held["lpb_purged_usage"]}
    assert report.rows_new == len(missing - purged) > 0
    assert (await books.costs.sync_once()).rows_new == 0
    for job in await live.list_jobs("default", None, limit=100):
        mine, theirs = await other.get_projection(job.id), await live.get_projection(job.id)
        assert (mine and (mine.fees, mine.attempts)) == (theirs and (theirs.fees, theirs.attempts))
    allocation = next(iter(world.manager.allocations))
    assert (await books.reconcile(allocation)).balanced is True
    found = await verify_books(f"sqlite+aiosqlite:///{tmp_path / 'other.db'}", world.ledger, world.clock)
    assert (found.ok, found.rows_not_synced) == (True, 0)


async def test_a_reader_of_the_event_log_resyncs_after_a_restore_and_holds_what_the_store_does(
    restored: tuple[SqlStore, SqlStore, dict[str, Any]], world: World
) -> None:
    """ISS-46, D75 point 9. The reader had read the live log to its end, past the backup. The restored log has
    another name, so its cursor is refused, whether or not it is past the end, and the resync of
    docs/contracts/events.md#resync leaves it with every job and cost as the restored engine has them."""
    live, other, _ = restored
    async with world.engine(live) as before:
        read = await before.events.after(ADMIN, 0, 1000)
    async with world.engine(other) as after:
        for cursor in (0, read.next_cursor):
            with pytest.raises(CursorExpired) as refused:
                await after.events.after(ADMIN, cursor, 1000, read.epoch)
        resume, epoch = refused.value.resume_after, refused.value.epoch
        assert epoch != read.epoch

        async def rebuilt() -> tuple[dict[Any, Any], dict[Any, Any]]:
            jobs = {job.id: job for job in await after.jobs.list_jobs(ADMIN, limit=100)}
            return jobs, {job_id: await after.costs.for_job(ADMIN, job_id) for job_id in jobs}

        jobs, costs = await rebuilt()
        # What happens while it rebuilds, or after, is in the events from ``resume_after`` on.
        world.transport.steps = [ScriptedTransport.ok(manifest_ids=("later",))]
        await after.jobs.run(ALICE, JobRequest(app=APP))
        await after.costs.sync_once()
        page = await after.events.after(ADMIN, resume, 1000, epoch)
        assert {event.type for event in page.events} >= {"job.created", "job.finished", "cost.corrected"}
        for event in page.events:
            if event.type.startswith("job."):
                jobs[event.job_id] = Job.model_validate(event.payload)
            elif event.type.startswith("cost."):
                costs[event.job_id] = JobCost.model_validate(event.payload)
        now_jobs, now_costs = await rebuilt()
        assert {i: (j.state, j.failure) for i, j in jobs.items()} == {
            i: (j.state, j.failure) for i, j in now_jobs.items()
        }
        final = {i: cost for i, cost in now_costs.items() if cost.status in ("observed", "corrected")}
        assert {i: (costs[i].fees, costs[i].attempts) for i in final} == {
            i: (cost.fees, cost.attempts) for i, cost in final.items()
        }


async def test_a_restore_without_its_secret_key_fails_the_first_paid_job_and_signs_nothing(
    restored: tuple[SqlStore, SqlStore, dict[str, Any]], world: World
) -> None:
    """``LPB_SECRET_KEY`` is backed up apart from the database. With another one the engine starts, and the
    first job fails before any call, naming the setting; nothing of the job is left to charge for."""
    _, other, _ = restored
    async with world.engine(other, secret_key=generate_secret_key()) as engine:
        before = list(world.transport.calls)
        jobs = {job.id for job in await engine.jobs.list_jobs(ALICE, limit=100)}
        world.transport.steps = [ScriptedTransport.ok(manifest_ids=("never",))]
        with pytest.raises(EngineError, match="LPB_SECRET_KEY"):
            await engine.jobs.run(ALICE, JobRequest(app=APP))
        assert world.transport.calls == before
        [job] = [each for each in await engine.jobs.list_jobs(ALICE, limit=100) if each.id not in jobs]
        assert (job.state, job.attempts) == ("failed", ())
        assert (await engine.costs.for_job(ALICE, job.id)).status == "none"
    async with world.engine(other) as engine:  # the right one is found again, and the same job runs
        assert (await engine.jobs.run(ALICE, JobRequest(app=APP))).job.state == "succeeded"
