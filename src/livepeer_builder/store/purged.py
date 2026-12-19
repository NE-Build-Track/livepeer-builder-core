"""What retention removed from the books, and how nothing of it is counted twice (ISS-35, D79).

The provider reports a purged job's fees as spent for ever, so the engine has to go on accounting for them.
A cached usage row that is applied is therefore always in exactly one place:

1. its job's cost, while a kept job has its payment session (``charges.attributed``);
2. the running total of its allocation (``lpb_purged_fees``), once a purge deleted the row (``counted``);
   an allocation has a row there, at zero, from the first purge of a job it paid for: migration 0027 refuses
   to step a database back that anything was purged from, and a job with no payment session leaves no other
   mark;
3. the fees of a purged job still cached: its session is in ``lpb_purged_sessions`` (``of_purged_job``);
4. ``unattributed``, when it is in none of those.

**The total counts a row once, by its id.** Deleting a row writes its id to ``lpb_purged_usage`` in the same
transaction, and only an id written by that insert is added to the total. Cost sync reads the ledger's last
page again on every pass, and the whole ledger when the provider refuses its cursor, so a deleted row does
come back. It is then cached as any other, read by no cost (place 2 comes before 3 and 4), and the next
purge deletes it without adding it again.

**A job's purge writes the ids of its payment sessions, not rows.** Its rows stay cached until usage
retention takes them, however many there are, so the purge holds the write lock no longer than before.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy import exists, select, update
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.elements import ColumnElement

from livepeer_builder.contracts import Fees, add_fees
from livepeer_builder.store import schema as t
from livepeer_builder.store.charges import attributed
from livepeer_builder.store.rows import chunks, insert_once

Row = Mapping[Any, Any]


def counted() -> ColumnElement[bool]:
    """The usage row was purged before and is cached again: its fee is in the running total."""
    return exists().where(t.purged_usage.c.id == t.usage_rows.c.id)


def of_purged_job() -> ColumnElement[bool]:
    """The usage row's payment session was one of a job that retention has deleted since."""
    return exists().where(t.purged_sessions.c.id == t.usage_rows.c.payment_session_id)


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


async def usage_deleted(conn: AsyncConnection, rows: Sequence[Row]) -> None:
    """A purge deleted these usage rows in this transaction: remember each, and add its fee to the total of
    its allocation unless an earlier purge did."""
    new: set[str] = set()
    kept = {
        row["id"]: {"id": row["id"], "payment_session_id": row["payment_session_id"], "counted": _counts(row)}
        for row in rows
    }
    for chunk in chunks(list(kept)):
        once = insert_once(conn, t.purged_usage).values([kept[row_id] for row_id in chunk])
        new.update((await conn.execute(once.returning(t.purged_usage.c.id))).scalars())
    fees: dict[str, list[Fees]] = {}
    for row in rows:
        if row["id"] in new and _counts(row):
            fees.setdefault(row["allocation_id"], []).append(fee_of(row))
    await _add(conn, fees)


def _counts(row: Row) -> bool:
    """Whether the row's fee goes into its allocation's total: only a charge that was applied is one. A
    quarantined row is deleted like any other, and is no charge the books have to account for."""
    return row["status"] == "applied" and bool(row["allocation_id"])


def in_the_total() -> ColumnElement[bool]:
    """The deleted usage row's fee is in a purged total, or may be: of a row deleted before 0027 it is not
    known until the provider's usage has said."""
    return t.purged_usage.c.counted.is_not(False)


async def jobs_deleted(conn: AsyncConnection, sessions: Sequence[Row], payers: Sequence[str] = ()) -> None:
    """A purge deleted jobs with these payment sessions, in this transaction. Their ids stay known as purged
    jobs', so their charges are not counted as nobody's.

    ``payers`` are the allocations that paid for those jobs. Each has a row in ``lpb_purged_fees`` from then
    on, at zero if it has no purged fee yet. A job that paid and had no payment session id leaves nothing
    else behind, and migration 0027 has to know that something was purged to refuse a downgrade."""
    ids = sorted({row["payment_session_id"] for row in sessions if row["payment_session_id"]})
    for chunk in chunks(ids):
        await conn.execute(insert_once(conn, t.purged_sessions).values([{"id": name} for name in chunk]))
    for allocation_id in sorted(payers):
        await conn.execute(insert_once(conn, t.purged_fees).values(_zero(allocation_id)))


def _zero(allocation_id: str) -> dict[str, Any]:
    return {"allocation_id": allocation_id, "fee_eth": "0", "fee_usd": "0", "row_count": 0}


async def _add(conn: AsyncConnection, fees: Mapping[str, Sequence[Fees]]) -> None:
    """Add to each allocation's total, exactly, in Python. The row is locked while it is read and written."""
    table = t.purged_fees
    for allocation_id in sorted(fees):  # one lock order for every purge
        await conn.execute(insert_once(conn, table).values(_zero(allocation_id)))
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
