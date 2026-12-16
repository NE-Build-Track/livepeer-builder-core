"""What retention removed from the books, and how nothing of it is counted twice (ISS-35, D79).

The provider reports a purged job's fees as spent for ever, so the engine has to go on accounting for them.
A cached usage row that is applied is therefore always in exactly one place:

1. its job's cost, while a kept job's log entry is matched with its session (``attributed``);
2. the running total of its allocation (``lpb_purged_fees``), once a purge deleted the row (``counted``);
3. the fees of a purged job still cached: its session is in ``lpb_purged_keys`` (``of_purged_job``);
4. ``unattributed``, when it is in none of those.

**The total counts a row once, by its id.** Deleting a row writes its id to ``lpb_purged_usage`` in the same
transaction, and only an id written by that insert is added to the total. Cost sync reads the ledger's last
page again on every pass, and the whole ledger when the provider refuses its cursor, so a deleted row does
come back. It is then cached as any other, read by no cost (place 2 comes before 3 and 4), and the next
purge deletes it without adding it again.

**A job's purge writes keys, not rows.** Its rows stay cached until usage retention takes them, however many
there are, so the purge holds the write lock no longer than before.
"""

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.elements import ColumnElement

from livepeer_builder.contracts import AttemptCost, Fees, add_fees
from livepeer_builder.store import schema as t
from livepeer_builder.store.rows import CHUNK, chunks, dialect_insert, insert_once

Row = Mapping[Any, Any]
Key = tuple[str, str]  # (allocation_id, manifest_id)


def attributed() -> ColumnElement[bool]:
    """The usage row is in a kept job's cost: its session is matched with one of the job's log entries."""
    return exists().where(
        t.payment_sessions.c.payment_session_id == t.usage_rows.c.payment_session_id,
        t.payment_sessions.c.match_status == "matched",
    )


def counted() -> ColumnElement[bool]:
    """The usage row was purged before and is cached again: its fee is in the running total."""
    return exists().where(t.purged_usage.c.id == t.usage_rows.c.id)


def of_purged_job() -> ColumnElement[bool]:
    """The usage row's session was matched with a job that retention has deleted since."""
    return exists().where(t.purged_keys.c.payment_session_id == t.usage_rows.c.payment_session_id)


def in_use() -> ColumnElement[bool]:
    """A kept job's cost needs the usage row: it is matched with it, or waits to be (R4). Cost sync stores
    a page before it matches it, and a purge can run between the two."""
    waits = exists().where(
        t.payment_sessions.c.manifest_id == t.usage_rows.c.manifest_id,
        t.payment_sessions.c.match_status == "unmatched",
        t.payment_sessions.c.payment_state != "unpaid",
        t.attempts.c.job_id == t.payment_sessions.c.job_id,
        t.attempts.c.number == t.payment_sessions.c.attempt_number,
        t.attempts.c.allocation_id == t.usage_rows.c.allocation_id,
    )
    return or_(attributed(), waits)


async def key_was_purged(conn: AsyncConnection, allocation_id: str, manifest_id: str) -> bool:
    keys = t.purged_keys.c
    query = select(keys.manifest_id).where(
        keys.allocation_id == allocation_id, keys.manifest_id == manifest_id
    )
    return (await conn.execute(query)).first() is not None


async def purged_fees(conn: AsyncConnection, allocation_id: str) -> Fees:
    """The allocation's fees of places 2 and 3: the running total, and a purged job's rows still cached."""
    table, usage = t.purged_fees, t.usage_rows
    total = (await conn.execute(select(table).where(table.c.allocation_id == allocation_id))).mappings()
    cached = select(usage.c.computed_fee_eth, usage.c.computed_fee_usd).where(
        usage.c.allocation_id == allocation_id,
        usage.c.status == "applied",
        ~attributed(),
        ~counted(),
        of_purged_job(),
    )
    rows = (await conn.execute(cached)).mappings()
    return add_fees([*(total_of(row) for row in total), *(fee_of(row) for row in rows)])


async def usage_deleted(conn: AsyncConnection, rows: Sequence[Row]) -> list[Key]:
    """A purge deleted these usage rows in this transaction: remember each, and add its fee to the total of
    its allocation unless an earlier purge did. Returns the keys that have lost a row."""
    keys = await _remember_keys(
        conn,
        (
            (row["allocation_id"], row["manifest_id"], None)
            for row in rows
            if row["status"] == "applied" and row["payment_session_id"]  # what matching counts
        ),
    )
    new: set[str] = set()
    for chunk in chunks([row["id"] for row in rows]):
        values = [{"id": row_id} for row_id in chunk]
        once = insert_once(conn, t.purged_usage).values(values).returning(t.purged_usage.c.id)
        new.update((await conn.execute(once)).scalars())
    fees: dict[str, list[Fees]] = {}
    for row in rows:
        if row["id"] in new and row["status"] == "applied" and row["allocation_id"]:
            fees.setdefault(row["allocation_id"], []).append(fee_of(row))
    await _add(conn, fees)
    return keys


async def jobs_deleted(
    conn: AsyncConnection,
    jobs: Mapping[str, int],
    attempts: Sequence[Row],
    sessions: Sequence[Row],
    costs: Sequence[Row],
) -> list[Key]:
    """A purge deleted these jobs (id and evidence version) with the rows given, in this transaction. The
    sessions they were matched with stay known as purged jobs'. Returns the keys that have lost an entry."""
    allocation = {(row["job_id"], row["number"]): row["allocation_id"] for row in attempts}
    paid = [row for row in sessions if row["payment_state"] != "unpaid"]  # a refused one took no part
    matched = [row for row in paid if row["match_status"] == "matched" and row["payment_session_id"]]
    keys = await _remember_keys(
        conn,
        (
            (
                allocation.get((row["job_id"], row["attempt_number"])),
                row["manifest_id"],
                row["payment_session_id"] if row["match_status"] == "matched" else None,
            )
            for row in paid
        ),
    )
    said = {
        (row["job_id"], attempt.attempt_number): attempt.fees
        for row in costs
        if row["evidence_version"] >= jobs.get(row["job_id"], 0)  # the stored cost stands for the job
        for attempt in (AttemptCost.model_validate(each) for each in row["attempts"])
    }
    await _add_what_no_row_says(conn, allocation, matched, said)
    return keys


async def _add_what_no_row_says(
    conn: AsyncConnection,
    allocation: Mapping[tuple[str, int], str | None],
    matched: Sequence[Row],
    said: Mapping[tuple[str, int], Fees],
) -> None:
    """A release before this one deleted a kept job's usage rows and left its stored cost, which is then the
    only figure of them. The part no cached row accounts for goes to the total with the job. Since this
    release a kept job's rows are never deleted, so there is nothing left over."""
    by_attempt: dict[tuple[str, int], list[str]] = {key: [] for key, fees in said.items() if fees.row_count}
    for row in matched:
        by_attempt.get((row["job_id"], row["attempt_number"]), []).append(row["payment_session_id"])
    usage = t.usage_rows.c
    cached: dict[str, int] = {}
    for chunk in chunks(sorted({session for found in by_attempt.values() for session in found})):
        mine = and_(usage.payment_session_id.in_(chunk), usage.status == "applied")
        query = select(usage.payment_session_id, func.count()).where(mine).group_by(usage.payment_session_id)
        cached.update((session, count) for session, count in await conn.execute(query))
    missing: dict[str, list[Fees]] = {}
    for key, sessions in by_attempt.items():
        left, whose = sum(cached.get(session, 0) for session in sessions), allocation.get(key)
        if whose is None or said[key].row_count <= left:
            continue
        mine = and_(usage.payment_session_id.in_(sessions), usage.status == "applied")
        rows = await conn.execute(select(usage.computed_fee_eth, usage.computed_fee_usd).where(mine))
        missing.setdefault(whose, []).append(_less(said[key], add_fees(fee_of(r) for r in rows.mappings())))
    await _add(conn, missing)


async def _remember_keys(
    conn: AsyncConnection, found: Iterable[tuple[str | None, str | None, str | None]]
) -> list[Key]:
    """Never matched again. A key recorded before gains the session it had no purged job for."""
    keys: dict[Key, str | None] = {}
    for allocation_id, manifest_id, session in found:
        if allocation_id and manifest_id:
            keys[allocation_id, manifest_id] = session or keys.get((allocation_id, manifest_id))
    table = t.purged_keys
    ordered = [
        {"allocation_id": allocation, "manifest_id": manifest, "payment_session_id": session}
        for (allocation, manifest), session in sorted(keys.items(), key=lambda item: item[0])
    ]
    for start in range(0, len(ordered), CHUNK):
        write = dialect_insert(conn, table).values(ordered[start : start + CHUNK])
        known = func.coalesce(table.c.payment_session_id, write.excluded.payment_session_id)
        key = [table.c.allocation_id, table.c.manifest_id]
        await conn.execute(
            write.on_conflict_do_update(index_elements=key, set_={"payment_session_id": known})
        )
    return sorted(keys)


async def _add(conn: AsyncConnection, fees: Mapping[str, Sequence[Fees]]) -> None:
    """Add to each allocation's total, exactly, in Python. The row is locked while it is read and written."""
    table = t.purged_fees
    for allocation_id in sorted(fees):  # one lock order for every purge
        zero = {"allocation_id": allocation_id, "fee_eth": "0", "fee_usd": "0", "row_count": 0}
        await conn.execute(insert_once(conn, table).values(zero))
        mine = table.c.allocation_id == allocation_id
        row = (await conn.execute(select(table).where(mine).with_for_update())).mappings().one()
        total = add_fees([total_of(row), *fees[allocation_id]])
        usd = None if total.fee_usd is None else str(total.fee_usd)
        values = {"fee_eth": str(total.fee_eth), "fee_usd": usd, "row_count": total.row_count}
        await conn.execute(update(table).where(mine).values(values))


def total_of(row: Row) -> Fees:
    usd = row["fee_usd"]
    return Fees(
        fee_eth=Decimal(row["fee_eth"]),
        fee_usd=None if usd is None else Decimal(usd),
        row_count=row["row_count"],
    )


def fee_of(row: Row) -> Fees:
    """One applied row's fee, as cost classification reads it: no ETH fee is 0, no USD price is unknown."""
    eth, usd = row["computed_fee_eth"], row["computed_fee_usd"]
    return Fees(fee_eth=Decimal(eth or 0), fee_usd=None if usd is None else Decimal(usd), row_count=1)


def _less(whole: Fees, part: Fees) -> Fees:
    known = whole.fee_usd is not None and part.fee_usd is not None
    return Fees(
        fee_eth=whole.fee_eth - part.fee_eth,
        fee_usd=(whole.fee_usd or Decimal(0)) - (part.fee_usd or Decimal(0)) if known else None,
        row_count=whole.row_count - part.row_count,
    )
