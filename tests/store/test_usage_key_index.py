"""A4: migration 0023, the index on a usage row's key (``allocation_id``, ``manifest_id``). SQLite and
PostgreSQL.

``_match_key`` looks a key up on every sync, inside ``match_sessions``'s write transaction, for each
unmatched or ambiguous key. On SQLite the test asks the planner which index that lookup uses. PostgreSQL's
planner scans a small table sequentially whatever indexes it has, so there the test asserts only that the
index exists. Neither asserts a timing.
"""

from decimal import Decimal
from typing import Any

from sqlalchemy import event, inspect
from sqlalchemy.ext.asyncio import AsyncEngine

from livepeer_builder.contracts import SyncCheckpoint, UsageRow
from livepeer_builder.store import SqlStore, create_engine, current_revision, head_revision, upgrade
from livepeer_builder.store.migrate import downgrade
from livepeer_builder.testing import FixedClock

INDEX = "lpb_usage_rows_key"


async def usage_indexes(engine: AsyncEngine) -> dict[str, list[str]]:
    async with engine.connect() as conn:
        found = await conn.run_sync(lambda sync: inspect(sync).get_indexes("lpb_usage_rows"))
    return {index["name"]: list(index["column_names"]) for index in found}


async def test_the_key_index_is_there_after_0023_and_gone_after_its_downgrade(database_url: str) -> None:
    engine = create_engine(database_url)
    try:
        await upgrade(engine)
        assert await current_revision(engine) == head_revision() == "0023"
        assert (await usage_indexes(engine))[INDEX] == ["allocation_id", "manifest_id"]

        await downgrade(engine, "0022")
        assert INDEX not in await usage_indexes(engine)
        await upgrade(engine)
        assert INDEX in await usage_indexes(engine)
    finally:
        await engine.dispose()


async def test_matching_a_key_reads_the_key_index(database_url: str, clock: FixedClock) -> None:
    store = await SqlStore.connect(database_url)
    try:
        row = UsageRow(
            id="u1", event_id=None, status="applied", manifest_id="m1", allocation_id="a1", payment_session_id="s1",
            request_id=None, pipeline=None, computed_fee_eth=Decimal("1"), computed_fee_usd=None, currency=None,
            created_at=clock.now(),
        )  # fmt: skip
        await store.apply_usage([row], SyncCheckpoint(resume_cursor="c1"))
        lookups: list[tuple[str, Any]] = []

        def capture(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
            if "DISTINCT lpb_usage_rows.payment_session_id" in statement:
                lookups.append((statement, parameters))

        event.listen(store.engine.sync_engine, "before_cursor_execute", capture)
        try:
            await store.match_sessions([row])  # the row's key is looked up by _match_key
        finally:
            event.remove(store.engine.sync_engine, "before_cursor_execute", capture)
        assert len(lookups) == 1
        if store.engine.dialect.name != "sqlite":  # PostgreSQL plans a small table as a scan
            assert INDEX in await usage_indexes(store.engine)
            return
        statement, parameters = lookups[0]
        async with store.engine.connect() as conn:
            plan = (await conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters)).all()
        assert any(INDEX in str(step) for step in plan), plan
    finally:
        await store.close()
