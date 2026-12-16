"""#114 C13 on each backend: usage rows set aside by cost sync, and the table that names them (0012).

PostgreSQL refuses a text longer than its column and a NUL; SQLite takes both. The cost sync decides
what the store can keep before it writes, so it behaves the same on each: these tests pass on SQLite and,
in CI, on PostgreSQL, where one such row used to fail its page on every pass.
"""

import asyncio
import json
from datetime import timedelta
from decimal import Decimal
from typing import Any, get_args

import pytest
from sqlalchemy import String, column, insert, inspect, select, table

from livepeer_builder.contracts import SetAsideReason, SetAsideUsage, SyncCheckpoint, UsageRow
from livepeer_builder.contracts.costs import USAGE_ROW_LIMITS as LIMITS
from livepeer_builder.services.costs import CostSyncWorker
from livepeer_builder.store import SqlStore, create_engine, purge, upgrade
from livepeer_builder.store import schema as t
from livepeer_builder.store.migrate import downgrade
from livepeer_builder.testing import FakeUsageSource, FixedClock


def usage_row(clock: FixedClock, row_id: str, **fields: Any) -> UsageRow:
    values: dict[str, Any] = {
        "id": row_id, "event_id": None, "status": "applied", "manifest_id": f"m-{row_id}",
        "allocation_id": "a1", "payment_session_id": f"s-{row_id}", "request_id": None, "pipeline": None,
        "computed_fee_eth": Decimal("0.000000000000000001"), "computed_fee_usd": None, "currency": None,
        "created_at": clock.now(),
    }  # fmt: skip
    return UsageRow(**(values | fields))


async def recorded(store: SqlStore) -> list[tuple[str, str, str | None, str | None]]:
    columns = t.usage_set_aside.c
    query = select(columns.id, columns.reason, columns.computed_fee_eth, columns.computed_fee_usd)
    async with store.engine.connect() as conn:
        return sorted(tuple(row) for row in await conn.execute(query))


async def test_cost_sync_sets_aside_rows_the_store_cannot_keep_and_moves_the_cursor(
    database_url: str, clock: FixedClock
) -> None:
    store = await SqlStore.connect(database_url)
    rows = [
        usage_row(clock, "u1"),
        usage_row(clock, "long", manifest_id="m" * 201),
        usage_row(clock, "nul", payment_session_id="s\x00"),
        usage_row(clock, "surrogate", allocation_id="a\ud800"),
        usage_row(clock, "i" * 201),
        usage_row(clock, "u2"),
    ]
    worker = CostSyncWorker(FakeUsageSource(rows, page_size=4), store)
    report, new_rows = await worker.sync_once()
    assert [row.id for row in new_rows] == ["u1", "u2"]
    assert (report.pages, report.rows_seen, report.rows_new, report.rows_set_aside) == (2, 6, 2, 4)
    checkpoint = await store.cost_checkpoint()
    assert checkpoint is not None and checkpoint.resume_cursor == "c4"
    everything = await recorded(store)
    assert sorted((reason, fee_eth, fee_usd) for _, reason, fee_eth, fee_usd in everything) == [
        ("unstorable_allocation_id", "1E-18", None),
        ("unstorable_id", "1E-18", None),
        ("unstorable_manifest_id", "1E-18", None),
        ("unstorable_payment_session_id", "1E-18", None),
    ]
    named = sorted(key for key, _, _, _ in everything if not key.startswith("sha256:"))
    assert named == ["long", "nul", "surrogate"]  # the fourth has no id the table can keep: a digest
    assert await store.count_set_aside_usage() == 4
    again, _ = await worker.sync_once()  # the last page is read again: nothing is recorded twice
    assert (again.rows_new, again.rows_set_aside) == (0, 0)
    assert await store.count_set_aside_usage() == 4
    await store.close()


async def test_a_set_aside_row_is_recorded_once_with_its_reason_and_fee(database_url: str) -> None:
    store = await SqlStore.connect(database_url)
    first = SetAsideUsage(
        id="u-1", reason="unknown_status", computed_fee_eth=Decimal("0.000000039"),
        computed_fee_usd=Decimal("0.0001"), raw='{"id": "u-1", "status": "mystery"}',
    )  # fmt: skip
    no_fee = SetAsideUsage(id="sha256:" + "0" * 64, reason="missing_id")
    assert await store.set_aside_usage([first, no_fee]) == [first, no_fee]
    later = first.model_copy(update={"reason": "unreadable_created_at", "computed_fee_eth": Decimal(7)})
    assert await store.set_aside_usage([later, later]) == []  # the first record of an id is kept
    assert await store.set_aside_usage([]) == []
    assert await recorded(store) == [
        ("sha256:" + "0" * 64, "missing_id", None, None),
        ("u-1", "unknown_status", "3.9E-8", "0.0001"),
    ]
    assert await store.count_set_aside_usage() == 2
    assert await contents(store) == {
        "sha256:" + "0" * 64: "",
        "u-1": '{"id": "u-1", "status": "mystery"}',  # the first record's
    }
    await store.close()


async def contents(store: SqlStore) -> dict[str, str | None]:
    async with store.engine.connect() as conn:
        found = await conn.execute(select(t.usage_set_aside.c.id, t.usage_set_aside.c.content))
        return {row.id: row.content for row in found}


async def test_the_content_is_kept_though_the_engine_dies_before_its_log_line(
    database_url: str, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T29: the record committed first and the WARNING, the content's one copy, came after."""
    store = await SqlStore.connect(database_url)

    def killed(*_: object, **__: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("livepeer_builder.services.costs._LOG.warning", killed)
    source = FakeUsageSource([usage_row(clock, "long", manifest_id="m" * 201)])
    with pytest.raises(KeyboardInterrupt):
        await CostSyncWorker(source, store).sync_once()
    kept = (await contents(store))["long"]
    assert kept is not None and json.loads(kept)["manifest_id"] == "m" * 201
    await store.close()


async def test_any_content_is_kept_up_to_2000_characters(database_url: str) -> None:
    """A source's own text may hold what no text column takes: it must not stop the record (#114)."""
    store = await SqlStore.connect(database_url)
    odd = SetAsideUsage(id="odd", reason="unreadable_row", raw="a\x00b\ud800c")
    long = SetAsideUsage(id="long", reason="unreadable_row", raw="x" * 5000)
    assert await store.set_aside_usage([odd, long]) == [odd, long]
    assert await contents(store) == {"odd": "a\ufffdb\ufffdc", "long": "x" * 2000}
    await store.close()


async def test_records_from_before_the_content_was_kept_say_so(database_url: str) -> None:
    engine = create_engine(database_url)
    await upgrade(engine, "0025")
    old = {"id": "old", "reason": "missing_id", "set_aside_at": FixedClock().now()}
    async with engine.begin() as conn:
        before_0026 = table("lpb_usage_set_aside", *(column(n, t.usage_set_aside.c[n].type) for n in old))
        await conn.execute(insert(before_0026).values(old))
    await upgrade(engine)
    store = SqlStore(engine)
    assert await contents(store) == {"old": None}
    await downgrade(engine, "0025")
    assert await store.count_set_aside_usage() == 1
    await store.close()


async def test_a_row_another_sync_set_aside_since_this_one_looked_is_recorded_once(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review of #144: the background loop and an admin's sync read the same page at once. Both saw the
    id as absent and both inserted it; the slower one failed on the primary key, and its pass ended
    before the cursor moved. Here the slower sync's look finds nothing, as it does when the faster one
    has not committed yet, and the row is there by the time it inserts."""
    store = await SqlStore.connect(database_url)
    row = SetAsideUsage(id="u-1", reason="unknown_status", computed_fee_eth=Decimal("0.5"))
    assert await store.set_aside_usage([row]) == [row]  # the faster sync
    monkeypatch.setattr("livepeer_builder.store.sql.chunks", lambda ids: [])  # the slower one looked first
    slower = row.model_copy(update={"reason": "unreadable_created_at"})
    other = SetAsideUsage(id="u-2", reason="unreadable_fee")
    assert await store.set_aside_usage([slower, other]) == [other]  # not new to it, so not logged twice
    assert await recorded(store) == [
        ("u-1", "unknown_status", "0.5", None),  # the first record of an id is kept
        ("u-2", "unreadable_fee", None, None),
    ]
    await store.close()


async def stored_usage(store: SqlStore) -> list[str]:
    async with store.engine.connect() as conn:
        return sorted((await conn.execute(select(t.usage_rows.c.id))).scalars())


async def test_a_usage_row_another_sync_stored_since_this_one_looked_is_stored_once(
    database_url: str, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same two syncs, on a page of rows the store keeps: the slower one failed on the primary key
    of ``lpb_usage_rows`` and its pass ended before the cursor moved (review of #144; the write is from
    before #114). The row is not new to it, and its cursor still moves."""
    store = await SqlStore.connect(database_url)
    first, second = usage_row(clock, "u1"), usage_row(clock, "u2")
    assert await store.apply_usage([first], SyncCheckpoint(resume_cursor="c1")) == [first]  # the faster
    monkeypatch.setattr("livepeer_builder.store.sql.chunks", lambda ids: [])  # the slower one looked first
    assert await store.apply_usage([first, second], SyncCheckpoint(resume_cursor="c2")) == [second]
    assert await stored_usage(store) == ["u1", "u2"]
    checkpoint = await store.cost_checkpoint()
    assert checkpoint is not None and checkpoint.resume_cursor == "c2"
    await store.close()


async def test_the_first_two_syncs_of_a_store_at_once_both_end_and_store_each_row_once(
    database_url: str, clock: FixedClock
) -> None:
    """No row and no cursor yet, and two syncs write the same page at the same moment: both end, the page
    is new to one of them, and one cursor is kept."""
    store = await SqlStore.connect(database_url)
    page = [usage_row(clock, "u1"), usage_row(clock, "u2")]
    aside = [SetAsideUsage(id="bad", reason="unknown_status")]

    async def sync() -> tuple[list[SetAsideUsage], list[UsageRow]]:
        recorded_now = await store.set_aside_usage(aside)
        return recorded_now, await store.apply_usage(page, SyncCheckpoint(resume_cursor="c1"))

    answers = await asyncio.gather(sync(), sync())
    assert sorted(len(set_aside) for set_aside, _ in answers) == [0, 1]
    assert sorted(row.id for _, new in answers for row in new) == ["u1", "u2"]
    assert await stored_usage(store) == ["u1", "u2"] and await store.count_set_aside_usage() == 1
    checkpoint = await store.cost_checkpoint()
    assert checkpoint is not None and checkpoint.resume_cursor == "c1"
    await store.close()


async def test_set_aside_rows_outlive_retention_and_the_table_downgrades(
    database_url: str, clock: FixedClock
) -> None:
    """0012: the record of what cost sync left out is kept (no purge), and a downgrade drops the table."""
    engine = create_engine(database_url)
    await upgrade(engine)
    store = SqlStore(engine)
    await store.set_aside_usage([SetAsideUsage(id="u-1", reason="unknown_status")])
    clock.advance(timedelta(days=400).total_seconds())
    await purge(engine, clock.now(), jobs_days=1, usage_days=1)
    assert await store.count_set_aside_usage() == 1
    await downgrade(engine, "0011")
    async with engine.connect() as conn:
        tables = await conn.run_sync(lambda sync: inspect(sync).get_table_names())
    assert "lpb_usage_set_aside" not in tables and "lpb_usage_rows" in tables
    await upgrade(engine)
    assert await store.count_set_aside_usage() == 0
    await store.close()


def test_the_intake_limits_are_the_usage_table_columns() -> None:
    """Cost sync sets aside what ``lpb_usage_rows`` cannot keep: its limits are that table's lengths."""
    lengths = {
        column.name: column.type.length
        for column in t.usage_rows.c
        if isinstance(column.type, String) and column.name != "status"  # a UsageStatus: four fixed words
    }
    assert lengths == LIMITS, (
        "contracts/costs.py USAGE_ROW_LIMITS must list every text column of lpb_usage_rows"
    )
    assert t.usage_set_aside.c.id.type.length == LIMITS["id"]
    assert t.usage_set_aside.c.computed_fee_eth.type.length == LIMITS["computed_fee_eth"]


def test_the_unstorable_reasons_are_the_intake_limits() -> None:
    """``unstorable_<field>`` is built from ``USAGE_ROW_LIMITS``; ``SetAsideReason`` has to list every one."""
    listed = {code for code in get_args(SetAsideReason) if code.startswith("unstorable_")}
    built = {f"unstorable_{field}" for field in LIMITS}
    assert listed == built, (
        "contracts/costs.py SetAsideReason must list unstorable_<field> for every USAGE_ROW_LIMITS field"
    )
