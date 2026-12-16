"""The books rebuilt in a copy, and compared (ISS-35, D79; docs/contracts/payments.md#checking-the-books).

The engine's records and the provider's ledger decide every cost. What is derived from them is the cached
usage rows, the sync cursor, each log entry's match and the stored costs. ``runtime/cost_verification.py``
runs the cost sync of this release over two copies made here: one as the engine left it, and one whose
derived data was deleted (``reset_derived``), which reads the whole ledger again. ``compare`` says where they
differ.

**The live database is only read.** It is opened so that the database itself refuses a write
(``open_read_only``), and the copies are SQLite files of their own whatever it is. ``copy_books`` takes the
tables that decide a cost, in one snapshot: no payment key, access key, request or result leaves it.

A SQLite file is opened as the engine opens it, with every write refused (``query_only``). Any reader of a
WAL database needs its ``-wal`` and ``-shm`` files, and makes them when they are not there. A reader that may
write the database removes them again when it is the last to close it, as an engine does when it stops; a
read-only one cannot, and leaves files the engine's own user may not be able to write. So the check needs
the right to write the file, and leaves nothing beside a stopped engine's database. An engine that starts
meanwhile shares the files under SQLite's own locks, as with any other connection.

Left out of the comparison, because they say how a cost came about and not what it is: a stored cost's
``status`` (``corrected`` depends on what it was before), ``revision`` and timestamps (D79 point 2). Also an
``unpaid`` entry's match, which no cost reads.
"""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from sqlalchemy import ColumnElement, Select, String, Table, cast, delete, event, func, insert, select, update
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from livepeer_builder.contracts import CostDifference, Fees, SetAsideRecord, add_fees
from livepeer_builder.errors import InvalidRequest
from livepeer_builder.store import purged
from livepeer_builder.store import schema as t
from livepeer_builder.store.backup import sqlite_path
from livepeer_builder.store.cost_reads import consistent_reads
from livepeer_builder.store.migrate import current_revision, head_revision
from livepeer_builder.store.rows import projection

COPIED: tuple[Table, ...] = (  # a job before its rows
    t.jobs, t.attempts, t.payment_sessions, t.cost_projections, t.usage_rows, t.cost_cursor,
    t.usage_set_aside, t.purged_fees, t.purged_usage, t.purged_keys,
)  # fmt: skip
PAGE = 1000

Row = dict[str, Any]


@asynccontextmanager
async def open_read_only(database_url: str) -> AsyncIterator[AsyncEngine]:
    """The database, at this release's revision, so that a write to it fails in the database."""
    if make_url(database_url).get_backend_name() == "sqlite":
        engine = _sqlite_read_only(sqlite_path(database_url))
    else:
        engine = create_async_engine(database_url, execution_options={"postgresql_readonly": True})
    try:
        found, needed = await current_revision(engine), head_revision()
        if found != needed:
            raise InvalidRequest(
                f"the database is at schema revision {found or 'none'} and this release reads {needed}: "
                "run the release it is at, or `lpb migrate` first"
            )
        yield engine
    finally:
        await engine.dispose()


def _sqlite_read_only(path: Path) -> AsyncEngine:
    """The file, opened to write and refusing every write (see the module's docstring)."""
    if not path.exists():
        raise InvalidRequest(f"database {path} does not exist")
    if not os.access(path, os.W_OK):
        raise InvalidRequest(
            f"this user cannot write {path}: run `lpb costs verify` as the user the engine runs as. SQLite "
            "would leave a -wal and a -shm file beside the database that the engine could not write"
        )
    existing = {"mode": "rw", "uri": "true"}  # never makes a database file
    file = f"file:{quote(str(path.resolve()))}"
    engine = create_async_engine(URL.create("sqlite+aiosqlite", database=file, query=existing))

    @event.listens_for(engine.sync_engine, "connect")
    def _refuse_writes(dbapi_connection: Any, _: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA query_only=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

    return engine


async def copy_books(live: AsyncEngine, copy: AsyncEngine) -> None:
    """Everything that decides a cost, as one moment of ``live`` had it, into an empty migrated database."""
    async with consistent_reads(live) as reads, copy.begin() as writes:
        for table in COPIED:
            async with reads.stream(select(table)) as found:
                async for page in found.mappings().partitions(PAGE):
                    await writes.execute(insert(table), [dict(row) for row in page])


async def reset_derived(copy: AsyncEngine) -> None:
    """Delete what cost sync derived. What the signer answered (``payment_state``, ``payment_sent``), what
    was set aside and what retention purged are records, and stay."""
    async with copy.begin() as conn:
        for table in (t.usage_rows, t.cost_cursor, t.cost_projections):
            await conn.execute(delete(table))
        await conn.execute(
            update(t.payment_sessions).values(match_status="unmatched", payment_session_id=None)
        )


async def count(copy: AsyncEngine, table: Table) -> int:
    async with copy.connect() as conn:
        return int((await conn.execute(select(func.count()).select_from(table))).scalar_one())


async def set_aside(copy: AsyncEngine) -> list[SetAsideRecord]:
    aside = t.usage_set_aside
    async with copy.connect() as conn:
        rows = (await conn.execute(select(aside).order_by(aside.c.set_aside_at, aside.c.id))).mappings()
        return [SetAsideRecord.model_validate(dict(row)) for row in rows]


async def compare(stored: AsyncEngine, rebuilt: AsyncEngine) -> list[CostDifference]:
    """Where the two copies differ, after the cost sync of this release ran over each."""
    async with stored.connect() as left, rebuilt.connect() as right:
        return [
            *await _side_by_side("job_cost", _costs(left), _costs(right)),
            *await _side_by_side("match", _matches(left), _matches(right)),
            *await _allocations(left, right),
            *[
                found
                for found in await _side_by_side("usage_row", _usage(left), _usage(right))
                if found.stored is not None  # one the engine does not hold is judged by what it cost
            ],
        ]


async def _side_by_side(
    kind: Literal["job_cost", "match", "usage_row"],
    stored: AsyncIterator[tuple[str, Row]],
    rebuilt: AsyncIterator[tuple[str, Row]],
) -> list[CostDifference]:
    """Both sides in the order of their ids, one row of each in memory."""
    found: list[CostDifference] = []
    left, right = await anext(stored, None), await anext(rebuilt, None)
    while left is not None or right is not None:
        key = min(side[0] for side in (left, right) if side is not None)
        mine = left[1] if left is not None and left[0] == key else None
        theirs = right[1] if right is not None and right[0] == key else None
        if mine != theirs:
            found.append(CostDifference(kind=kind, id=key, stored=mine, rebuilt=theirs))
        left = left if mine is None else await anext(stored, None)
        right = right if theirs is None else await anext(rebuilt, None)
    return found


async def _rows(conn: AsyncConnection, query: Select[Any]) -> AsyncIterator[Any]:
    async with conn.stream(query) as rows:
        async for row in rows.mappings():
            yield row


async def _costs(conn: AsyncConnection) -> AsyncIterator[tuple[str, Row]]:
    costs = t.cost_projections
    async for row in _rows(conn, select(costs).order_by(costs.c.job_id)):
        cost = projection(row)
        yield (
            row["job_id"],
            {
                "fees": _fees(cost.fees),
                "attempts": [
                    {"attempt_number": a.attempt_number, "cost_class": a.cost_class, "fees": _fees(a.fees)}
                    for a in cost.attempts
                ],
            },
        )


async def _matches(conn: AsyncConnection) -> AsyncIterator[tuple[str, Row]]:
    entries = t.payment_sessions.c
    name = entries.job_id + "/" + cast(entries.attempt_number, String) + "/" + entries.manifest_id
    query = select(name.label("name"), entries.match_status, entries.payment_session_id)
    async for row in _rows(conn, query.where(entries.payment_state != "unpaid").order_by(name)):
        yield (
            row["name"],
            {"match": row["match_status"], "payment_session_id": row["payment_session_id"]},
        )


async def _usage(conn: AsyncConnection) -> AsyncIterator[tuple[str, Row]]:
    """What of a cached row decides a cost."""
    usage = t.usage_rows.c
    async for row in _rows(conn, select(t.usage_rows).order_by(usage.id)):
        yield (
            row["id"],
            {
                "status": row["status"],
                "allocation_id": row["allocation_id"],
                "manifest_id": row["manifest_id"],
                "payment_session_id": row["payment_session_id"],
                **_fees(purged.fee_of(row)),
            },
        )


async def _allocations(left: AsyncConnection, right: AsyncConnection) -> list[CostDifference]:
    """The fees of each allocation that no kept job's cost has. The engine counts them as unattributed, and in
    the running total once retention deleted them; the rebuild holds every one of their rows."""
    held = await _unclaimed(left, ~purged.counted())
    async for row in _rows(left, select(t.purged_fees)):
        held.setdefault(row["allocation_id"], []).append(purged.total_of(row))
    there = await _unclaimed(right)
    found: list[CostDifference] = []
    for allocation in sorted(held.keys() | there.keys()):
        mine, theirs = (_fees(add_fees(side.get(allocation, ()))) for side in (held, there))
        if mine != theirs:
            found.append(CostDifference(kind="allocation", id=allocation, stored=mine, rebuilt=theirs))
    return found


async def _unclaimed(conn: AsyncConnection, *also: ColumnElement[bool]) -> dict[str, list[Fees]]:
    usage = t.usage_rows.c
    query = select(usage.allocation_id, usage.computed_fee_eth, usage.computed_fee_usd).where(
        usage.status == "applied", usage.allocation_id.is_not(None), ~purged.attributed(), *also
    )
    sums: dict[str, list[Fees]] = {}
    async for row in _rows(conn, query):
        so_far = sums.get(row["allocation_id"], [])
        sums[row["allocation_id"]] = [add_fees([*so_far, purged.fee_of(row)])]
    return sums


def _fees(fees: Fees) -> Row:
    usd = fees.fee_usd
    return {
        "fee_eth": _amount(fees.fee_eth),
        "fee_usd": None if usd is None else _amount(usd),
        "row_count": fees.row_count,
    }


def _amount(amount: Decimal) -> str:
    """As text, every digit of it, in one form: ``1.50`` is ``1.5``, and ``1E-18`` is written out.
    ``Decimal.normalize`` would round it to 28 digits first (#298 review)."""
    text = f"{amount:f}"
    text = text.rstrip("0").rstrip(".") if "." in text else text
    return "0" if text == "-0" else text
