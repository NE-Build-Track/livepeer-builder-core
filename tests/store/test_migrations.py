"""The schema starts at one migration, ``0100``, and a run that dies changes nothing (#158, D89).

SQLite's driver opens a transaction at the first ``INSERT``, ``UPDATE`` or ``DELETE`` and not at a
``CREATE TABLE`` or an ``ALTER TABLE``. A migration's statements that ran before any row was written would
therefore be committed one by one, and a run that died would leave them behind for the next one to fail on.
The migration environment opens the transaction itself before the first statement, so the tables, the
columns and the revision of a run are committed together or not at all. PostgreSQL always did that.
"""

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import event, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from livepeer_builder.errors import InvalidRequest
from livepeer_builder.store import (
    SqlStore,
    backup,
    create_engine,
    current_revision,
    head_revision,
    restore,
    upgrade,
)
from livepeer_builder.store import schema as t
from livepeer_builder.store.migrate import alembic_config
from livepeer_builder.testing import FixedClock
from tests.store.conftest import make_job

# Every revision with the one below it, oldest first.
STEPS = [
    (script.revision, str(script.down_revision or "base"))
    for script in reversed(list(ScriptDirectory.from_config(alembic_config()).walk_revisions()))
]


class _Killed(Exception):
    """The process died part-way through a migration run."""


class _Dies:
    """Counts the statements a run sends, and kills the run once ``after`` of them were sent. With none
    given, the run is killed after its last statement, before its commit."""

    def __init__(self, after: int | None) -> None:
        self.after, self.sent = after, 0

    def __call__(self, *_: Any) -> None:
        if self.sent == self.after:
            raise _Killed
        self.sent += 1


async def dies(engine: AsyncEngine, revision: str, *, after: int | None = None) -> int:
    """Run the migration to ``revision`` and kill it (see ``_Dies``). Answers how many statements ran."""
    killer = _Dies(after)
    event.listen(engine.sync_engine, "before_cursor_execute", killer)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: command.upgrade(alembic_config(sync), revision))
            raise _Killed
    except _Killed:
        return killer.sent
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", killer)


async def read(engine: AsyncEngine, reader: Callable[[Any], Any]) -> Any:
    async with engine.connect() as conn:
        return await conn.run_sync(lambda sync: reader(inspect(sync)))


async def schema(engine: AsyncEngine) -> dict[str, Any]:
    """The revision the database records, and every table with its columns and indexes."""

    def tables(inspector: Any) -> dict[str, Any]:
        return {
            name: (
                [(c["name"], str(c["type"]), c["nullable"]) for c in inspector.get_columns(name)],
                sorted(str(index["name"]) for index in inspector.get_indexes(name)),
            )
            for name in inspector.get_table_names()
        }

    return {"revision": await current_revision(engine), "tables": await read(engine, tables)}


def test_the_first_migration_is_0100() -> None:
    """The release before this one ended at 0027. The next script is 0101, on top of this one."""
    assert STEPS[0] == ("0100", "base")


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


async def test_a_new_database_has_an_event_log_with_a_name_of_its_own_and_nothing_else(
    tmp_path: Path,
) -> None:
    """The two rows the engine cannot work without: the log's name with its next number, and its floor."""
    epochs = set()
    for name in ("one.db", "two.db"):
        engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / name}")
        await upgrade(engine)
        async with engine.connect() as conn:
            rows = {
                table.name: [dict(row) for row in (await conn.execute(select(table))).mappings()]
                for table in t.metadata.sorted_tables
            }
        await engine.dispose()
        [counter], [floor] = rows.pop("lpb_event_log"), rows.pop("lpb_event_floor")
        assert (counter["next_sequence"], len(counter["epoch"]), floor["floor"]) == (1, 36, 0)
        assert not any(rows.values())
        epochs.add(counter["epoch"])
    assert len(epochs) == 2


@pytest.mark.parametrize(("revision", "below"), STEPS, ids=[revision for revision, _ in STEPS])
async def test_a_run_that_dies_after_any_statement_changes_nothing(
    database_url: str, revision: str, below: str
) -> None:
    """Each revision's step, killed after each of its statements in turn and once more before its commit:
    the database has the tables, the columns and the revision it had, and the next run goes through."""
    engine = create_engine(database_url)
    try:
        if below != "base":
            await upgrade(engine, below)
        before = await schema(engine)
        statements = await dies(engine, revision)
        assert await schema(engine) == before, f"{revision}: died before its commit"
        for sent in range(1, statements):
            await dies(engine, revision, after=sent)
            assert await schema(engine) == before, f"{revision}: died after {sent} statements"
        await upgrade(engine, revision)
        assert await current_revision(engine) == revision
    finally:
        await engine.dispose()


# -- a database another release made ---------------------------------------------------------------------


async def stamp(engine: AsyncEngine, revision: str) -> None:
    """The database as another release's, by the revision it records."""
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE lpb_alembic_version SET version_num = :v"), {"v": revision})


@pytest.mark.parametrize("revision", ["0001", "0027", "9999"])
async def test_a_database_another_release_made_is_refused_and_left_as_it_is(
    database_url: str, clock: FixedClock, revision: str
) -> None:
    """It is neither upgraded nor emptied. The message names the database and says what to do instead."""
    store = await SqlStore.connect(database_url)
    job = make_job(clock)
    await store.create_job(job, None)
    await stamp(store.engine, revision)
    before = await schema(store.engine)
    for migrate in (upgrade(store.engine), SqlStore.connect(database_url)):
        with pytest.raises(InvalidRequest) as refused:
            await migrate
        said = str(refused.value)
        assert f"is at schema revision {revision}, which this package (at {head_revision()})" in said
        assert "Point LPB_DATABASE_URL at an empty database" in said and "run `lpb migrate`" not in said
    assert await schema(store.engine) == before
    assert await store.get_job(job.id) == job
    await store.close()


async def test_a_backup_another_release_made_is_not_restored(tmp_path: Path, clock: FixedClock) -> None:
    """No engine of this release would start on it, and the live database would be gone."""
    url, saved = f"sqlite+aiosqlite:///{tmp_path / 'live.db'}", tmp_path / "saved.db"
    store = await SqlStore.connect(url)
    await backup(url, saved)
    job = make_job(clock)
    await store.create_job(job, None)
    old = create_engine(f"sqlite+aiosqlite:///{saved}")
    await stamp(old, "0027")
    await old.dispose()
    with pytest.raises(InvalidRequest, match=r"0027.*another release made it.*was not changed"):
        await restore(url, saved)
    assert await store.get_job(job.id) == job
    await store.close()


# -- two migrates at once --------------------------------------------------------------------------------


async def test_a_migrate_on_sqlite_waits_for_another_one_and_goes_on_from_its_revision(
    tmp_path: Path,
) -> None:
    """The run takes SQLite's one write lock before it reads the revision. A second migrate at the same
    moment therefore waits for the first (up to the busy timeout) and goes on from the revision that one
    wrote. Had it read the revision first, it would fail on the first table the other had made."""
    engine, other = (create_engine(f"sqlite+aiosqlite:///{tmp_path / 'engine.db'}") for _ in range(2))
    try:
        async with other.begin() as first:  # another process, which has migrated and not committed yet
            await first.run_sync(lambda sync: command.upgrade(alembic_config(sync), "head"))
            second = asyncio.ensure_future(upgrade(engine))
            await asyncio.sleep(0.3)
            assert not second.done()
        await second
        assert await current_revision(engine) == head_revision()
    finally:
        await engine.dispose()
        await other.dispose()


async def test_a_migrate_with_nothing_to_do_on_sqlite_takes_no_lock(tmp_path: Path) -> None:
    """An engine that starts on a migrated database only reads the revision: it does not wait for a
    writer, and is not refused "database is locked" when the write outlasts the busy timeout."""
    engine, other = (create_engine(f"sqlite+aiosqlite:///{tmp_path / 'engine.db'}") for _ in range(2))
    try:
        await upgrade(engine)
        async with other.connect() as writer:
            await writer.exec_driver_sql("BEGIN IMMEDIATE")
            await upgrade(engine)
            await upgrade(engine, head_revision())  # named: the same as none, and it reads only
            await writer.exec_driver_sql("ROLLBACK")
    finally:
        await engine.dispose()
        await other.dispose()


async def test_a_migrate_that_read_its_revision_runs_nothing_without_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revision is read without the lock to see whether there is anything to do. When it is the one
    asked for, Alembic is not run, so the revision is not read a second time, and nothing that happened in
    between can be migrated outside the lock (review of #106)."""
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'engine.db'}")
    try:
        read = MigrationContext.get_current_revision
        reads: list[str | None] = []

        def at_the_head_until_it_is_read_again(context: MigrationContext) -> str | None:
            reads.append(read(context))
            return head_revision() if len(reads) <= 2 else reads[-1]  # upgrade's own check, and env.py's

        monkeypatch.setattr(MigrationContext, "get_current_revision", at_the_head_until_it_is_read_again)
        await upgrade(engine)
        monkeypatch.undo()
        assert reads == [None, None] and await current_revision(engine) is None  # nothing ran
        await upgrade(engine)  # the next migrate reads it again, under the lock
        assert await current_revision(engine) == head_revision()
    finally:
        await engine.dispose()
