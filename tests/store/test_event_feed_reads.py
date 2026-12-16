"""ISS-46: reading the event log and deleting its oldest part, on SQLite and on PostgreSQL (D75)."""

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update

from livepeer_builder.contracts import Job
from livepeer_builder.store import SqlStore, backup, create_engine, restore
from livepeer_builder.store import schema as t
from livepeer_builder.store.migrate import downgrade
from livepeer_builder.store.rows import CHUNK
from livepeer_builder.testing import FixedClock
from tests.store.conftest import make_job


@pytest.fixture
async def sql(database_url: str) -> AsyncIterator[SqlStore]:
    store = await SqlStore.connect(database_url)
    yield store
    await store.close()


async def created(store: SqlStore, clock: FixedClock, **fields: Any) -> Job:
    """A job that has just been stored: one event."""
    job = make_job(clock, state="running").model_copy(update={"completed_at": None, **fields})
    await store.create_job(job, "fp")
    return job


async def purge_events(store: SqlStore, clock: FixedClock, days: int = 1) -> int:
    return await store.purge_events(clock.now() - timedelta(days=days))


async def test_an_empty_log_says_where_it_stands(sql: SqlStore) -> None:
    found = await sql.events_after("default", None, 0, 10)
    assert (found.events, found.floor, found.head, found.scoped_head) == ((), 0, 0, 0)
    assert found.epoch


async def test_a_read_is_scoped_ordered_and_limited(sql: SqlStore, clock: FixedClock) -> None:
    alices = [await created(sql, clock, actor_id="alice") for _ in range(2)]
    await created(sql, clock, actor_id="bob")
    await created(sql, clock, actor_id="alice", tenant_id="globex")
    alices.append(await created(sql, clock, actor_id="alice"))

    found = await sql.events_after("default", "alice", 0, 10)
    assert [event.job_id for event in found.events] == [job.id for job in alices]
    assert [event.sequence for event in found.events] == [1, 2, 5]
    assert (found.head, found.scoped_head) == (5, 5)
    assert Job.model_validate(found.events[0].payload) == alices[0]

    tenant = await sql.events_after("default", None, 1, 2)
    assert [event.sequence for event in tenant.events] == [2, 3]  # every actor's, after the cursor
    bob = await sql.events_after("default", "bob", 3, 10)
    assert (bob.events, bob.head, bob.scoped_head) == ((), 5, 3)  # nothing new, and where bob's log ends
    nobody = await sql.events_after("default", "carol", 0, 10)
    assert (nobody.events, nobody.scoped_head) == ((), 0)


async def test_retention_deletes_a_prefix_and_raises_the_floor(sql: SqlStore, clock: FixedClock) -> None:
    old = await created(sql, clock)
    clock.advance(timedelta(hours=1).total_seconds())
    # times need not follow sequences: the second event is dated after the third
    await created(sql, clock, created_at=clock.now() + timedelta(days=5))
    await created(sql, clock)
    clock.advance(timedelta(days=2).total_seconds())
    kept = await created(sql, clock)

    assert await purge_events(sql, clock) == 3  # everything up to the last old one, so no hole is left
    found = await sql.events_after("default", None, 0, 10)
    assert [event.job_id for event in found.events] == [kept.id]
    assert (found.floor, found.head) == (3, 4)
    assert await sql.get_job(old.id) is not None  # an event goes without its job
    assert await purge_events(sql, clock) == 0
    assert (await sql.events_after("default", None, 0, 10)).floor == 3


async def test_a_job_purge_leaves_the_events(sql: SqlStore, clock: FixedClock) -> None:
    job = await created(sql, clock)
    await sql.finish_job(job.id, "succeeded", None, None, clock.now())
    clock.advance(timedelta(days=30).total_seconds())
    assert (await sql.maintenance.purge(clock.now(), 1, 1)).jobs_deleted == 1
    assert len((await sql.events_after("default", None, 0, 10)).events) == 2


async def test_a_long_log_is_deleted_in_chunks_each_with_its_floor(
    sql: SqlStore, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert CHUNK > 2
    monkeypatch.setattr("livepeer_builder.store.event_log.CHUNK", 2)
    for _ in range(5):
        await created(sql, clock)
    clock.advance(timedelta(days=2).total_seconds())
    assert await purge_events(sql, clock) == 5
    assert (await sql.events_after("default", None, 0, 10)).floor == 5
    await created(sql, clock)  # the counter goes on: a number is never used twice
    assert [e.sequence for e in (await sql.events_after("default", None, 5, 10)).events] == [6]


async def test_a_purge_never_leaves_a_hole_a_reader_is_not_told_of(
    sql: SqlStore, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reads beside a purge: whatever a page lacks, its own floor covers."""
    monkeypatch.setattr("livepeer_builder.store.event_log.CHUNK", 1)
    for _ in range(30):
        await created(sql, clock)
    clock.advance(timedelta(days=2).total_seconds())

    async def read_all_along(purging: "asyncio.Task[int]") -> int:
        reads = 0
        while not purging.done():
            found = await sql.events_after("default", None, 0, 100)
            assert [e.sequence for e in found.events] == list(range(found.floor + 1, 31))
            reads += 1
        return reads

    purging = asyncio.create_task(purge_events(sql, clock))
    reads = await read_all_along(purging)
    assert await purging == 30 and reads > 0


async def test_an_open_purge_does_not_hold_up_a_writer(sql: SqlStore, clock: FixedClock) -> None:
    if sql.engine.dialect.name != "postgresql":
        pytest.skip("SQLite has one writer: it waits for one chunk at most")
    await created(sql, clock)
    async with sql.engine.begin() as purging:  # the two writes a purge makes, not committed
        await purging.execute(update(t.event_floor).values(floor=1))
        await purging.execute(t.events.delete().where(t.events.c.sequence <= 1))
        job = await asyncio.wait_for(created(sql, clock), timeout=5)
    assert [e.job_id for e in (await sql.events_after("default", None, 1, 10)).events] == [job.id]


async def test_a_new_epoch_renames_the_log_and_keeps_it(sql: SqlStore, clock: FixedClock) -> None:
    await created(sql, clock)
    before = await sql.events_after("default", None, 0, 10)
    epoch = await sql.new_epoch()
    after = await sql.events_after("default", None, 0, 10)
    assert after.epoch == epoch != before.epoch
    assert after.events == before.events


async def test_a_log_with_no_counter_row_is_an_error_and_not_an_empty_page(sql: SqlStore) -> None:
    async with sql.engine.begin() as conn:
        await conn.execute(t.event_log.delete())
    with pytest.raises(RuntimeError, match="counter row"):
        await sql.events_after("default", None, 0, 10)


async def test_a_restore_renames_the_restored_log_and_leaves_the_backup_alone(
    tmp_path: Path, clock: FixedClock
) -> None:
    url, saved = f"sqlite+aiosqlite:///{tmp_path / 'live.db'}", tmp_path / "saved.db"
    store = await SqlStore.connect(url)
    await created(store, clock)
    before = await store.events_after("default", None, 0, 10)
    await backup(url, saved)
    await created(store, clock)
    await store.close()

    await restore(url, saved)
    store = await SqlStore.connect(url, migrate=False)
    found = await store.events_after("default", None, 0, 10)
    await store.close()
    assert found.events == before.events and found.epoch != before.epoch
    async with (copy := create_engine(f"sqlite+aiosqlite:///{saved}")).connect() as conn:
        assert (await conn.execute(select(t.event_log.c.epoch))).scalar_one() == before.epoch
    await copy.dispose()


async def test_a_backup_from_before_the_log_is_restored(tmp_path: Path) -> None:
    old, url = tmp_path / "old.db", f"sqlite+aiosqlite:///{tmp_path / 'live.db'}"
    store = await SqlStore.connect(f"sqlite+aiosqlite:///{old}")
    await downgrade(store.engine, "0023")
    await store.close()
    await restore(url, old)
    store = await SqlStore.connect(url)  # the upgrade gives the log its first epoch
    assert (await store.events_after("default", None, 0, 10)).epoch
    await store.close()
