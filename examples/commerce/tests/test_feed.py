"""The fixture reads the events feed (ISS-46, docs/contracts/events.md) as each tenant's one reader: cursors,
corrections and the resync.

Sequences in the comments are the engine's: an order's job writes ``job.created`` and ``job.finished``, and
``World.charge`` a cost event. ``READER`` is acme's reader, an auditor's credential.
"""

import sqlite3
from collections.abc import Awaitable, Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from commerce_example import EngineChanges, InvoiceLine
from commerce_example.app import APP

from conftest import BUYER, ELSEWHERE, OTHER, READER, World, reader, spy
from livepeer_builder import JobRequest

MakeWorld = Callable[..., Awaitable[World]]


def _held(world: World, order_id: str) -> InvoiceLine:
    line = world.shop.invoice(BUYER, order_id)
    assert line is not None
    return line


async def _settled(world: World, order_id: str, usd: str = "0.02") -> UUID:
    """An order whose cost has come, applied."""
    job_id = await world.shop.place_order(BUYER, order_id)
    await world.charge(BUYER, job_id, usd)
    assert await world.shop.apply_changes(READER) == 1
    return job_id


async def test_the_feed_drives_an_invoice_line_from_pending_to_final(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cost event carries the cost: no cost is read, and a pending line is not read again either (#286)."""
    reads = spy(monkeypatch, world.engine.costs, "for_job")
    job_id = await world.shop.place_order(BUYER, "1001")
    assert await world.shop.apply_changes(READER) == 0  # 1 and 2: a job event writes nothing
    assert await world.shop.apply_changes(READER) == 0
    assert _held(world, "1001").pending
    await world.charge(BUYER, job_id, "0.02")  # 3, cost.observed
    assert await world.shop.apply_changes(READER) == 1
    line = _held(world, "1001")
    assert (line.pending, line.network, line.cost_class, line.corrected) == (
        False,
        Decimal("0.02"),
        "delivered",
        False,
    )
    assert await world.shop.apply_changes(READER) == 0
    assert reads == []


async def test_the_cursor_survives_a_new_process(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    job_id = await _settled(world, "1001")
    cursor, epoch = world.shop.ledger.cursor("acme")
    assert cursor == 3 and epoch is not None
    restarted = world.restart()
    asked = spy(monkeypatch, world.engine.events, "after")
    assert await restarted.apply_changes(READER) == 0
    assert [(call[1], call[3]) for call in asked] == [(3, epoch)]  # where the last process stopped
    await world.charge(BUYER, job_id, "0.01")
    assert await restarted.apply_changes(READER) == 1
    assert _held(world, "1001").network == Decimal("0.03")


async def test_a_correction_updates_a_final_line_once(world: World) -> None:
    """A late charge corrects the cost. The payload is the whole new cost, never the difference."""
    job_id = await _settled(world, "1001")
    await world.charge(BUYER, job_id, "0.01")  # 4, cost.corrected
    assert await world.shop.apply_changes(READER) == 1
    line = _held(world, "1001")
    assert (line.network, line.pending, line.corrected) == (Decimal("0.03"), False, True)
    assert line.retail == Decimal("1.50")
    assert line.as_json()["corrected"] is True
    assert await world.shop.apply_changes(READER) == 0
    assert _held(world, "1001") == line


async def test_a_replayed_event_changes_nothing(world: World) -> None:
    """The reader's cursor goes back to 0: the correction (4) is read twice, and the first cost (3) is from
    earlier in the feed than the line's: neither changes it."""
    job_id = await _settled(world, "1001")
    await world.charge(BUYER, job_id, "0.01")
    await world.shop.apply_changes(READER)
    line = _held(world, "1001")
    _cursor, epoch = world.shop.ledger.cursor("acme")
    world.shop.ledger.apply("acme", (), 0, epoch)
    assert await world.shop.apply_changes(READER) == 0
    assert _held(world, "1001") == line
    assert world.shop.ledger.cursor("acme") == (4, epoch)


async def test_a_410_leads_to_a_resync_and_then_continues(
    make_world: MakeWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Events are kept a day. A correction's event is deleted before the reader reads it: the resync reads
    every order's cost, the final line's too, and the correction is found there."""
    world = await make_world(retention_events_days=1)
    first = await _settled(world, "1001")  # 1 to 3; the reader is at 3
    await world.charge(BUYER, first, "0.01")  # 4, never read
    world.clock.advance(timedelta(days=2).total_seconds())
    second = await world.shop.place_order(BUYER, "1002")  # 5 and 6
    assert (await world.engine.purge()).events_deleted == 4
    reads = spy(monkeypatch, world.engine.costs, "for_job")
    assert await world.shop.apply_changes(READER) == 2  # both lines, rebuilt
    assert len(reads) == 2
    line = _held(world, "1001")
    assert (line.network, line.corrected) == (Decimal("0.03"), True)
    assert world.shop.ledger.cursor("acme")[0] == 6  # resume_after
    await world.charge(BUYER, second, "0.02")  # 7
    assert await world.shop.apply_changes(READER) == 1
    assert (_held(world, "1002").network, len(reads)) == (Decimal("0.02"), 2)


async def test_an_epoch_change_leads_to_a_resync(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """``lpb events new-epoch``, as after a restore: the epoch the reader holds is no longer the log's."""
    job_id = await _settled(world, "1001")
    _cursor, before = world.shop.ledger.cursor("acme")
    epoch = await world.engine.store.new_epoch()  # type: ignore[attr-defined]
    reads = spy(monkeypatch, world.engine.costs, "for_job")
    assert await world.shop.apply_changes(READER) == 1
    assert len(reads) == 1
    assert world.shop.ledger.cursor("acme") == (3, epoch) and epoch != before
    assert _held(world, "1001").network == Decimal("0.02")
    await world.charge(BUYER, job_id, "0.01")  # a correction, in the new epoch
    assert await world.shop.apply_changes(READER) == 1
    assert (_held(world, "1001").network, _held(world, "1001").corrected, len(reads)) == (
        Decimal("0.03"),
        True,
        1,
    )


async def test_a_job_the_list_no_longer_has_is_settled_from_its_events(make_world: MakeWorld) -> None:
    """Jobs are kept a day and events a week (step 3 of the resync). Bob's old events raise the floor past the
    reader's cursor, and the jobs list no longer has alice's first order's job: only its events do."""
    world = await make_world(retention_jobs_days=1, retention_events_days=7)
    await world.shop.place_order(OTHER, "2001")  # 1 and 2
    world.clock.advance(timedelta(days=6).total_seconds())
    gone = await world.shop.place_order(BUYER, "1001")  # 3 and 4
    await world.charge(BUYER, gone, "0.02")  # 5
    world.clock.advance(timedelta(days=2).total_seconds())
    await world.shop.place_order(BUYER, "1002")  # 6 and 7
    report = await world.engine.purge()
    assert (report.jobs_deleted, report.events_deleted) == (2, 2)
    assert await world.shop.apply_changes(READER) == 2  # 1002 from its cost, 1001 from its event
    line = _held(world, "1001")
    assert (line.pending, line.network) == (False, Decimal("0.02"))
    assert _held(world, "1002").pending
    assert world.shop.ledger.cursor("acme")[0] == 7


async def test_an_order_the_ledger_lost_gets_its_line_from_a_final_cost(world: World) -> None:
    """A crash after the job ran, before the order was recorded. The cost names its order, in an event and
    in a resync's read. A cost that is not final writes only a line the ledger holds."""

    async def ran(order_id: str) -> UUID:
        return (
            await world.engine.jobs.run(BUYER, JobRequest(app=APP, operation_ref=f"order:{order_id}"))
        ).job.id

    await world.charge(BUYER, await ran("1001"), "0.02")
    assert await world.shop.apply_changes(READER) == 1
    await world.charge(BUYER, await ran("1002"), "0.02")
    await ran("1003")
    await world.engine.store.new_epoch()  # type: ignore[attr-defined]
    assert await world.shop.apply_changes(READER) == 2  # 1001 and 1002, from the resync
    assert (_held(world, "1001").network, _held(world, "1002").network) == (Decimal("0.02"), Decimal("0.02"))
    assert world.shop.invoice(BUYER, "1003") is None


async def test_a_page_whose_write_fails_is_saved_with_nothing_and_read_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One page holds both cost events. The second line's write fails: the first line and the cursor are
    not saved either, and the next call applies the page whole."""
    for order_id in ("1001", "1002"):
        await world.charge(BUYER, await world.shop.place_order(BUYER, order_id), "0.02")
    ledger = world.shop.ledger
    written: list[InvoiceLine] = []
    real = ledger._take

    def fails_second(line: InvoiceLine, epoch: str | None, position: int) -> bool:
        written.append(line)
        if len(written) == 2:
            raise sqlite3.OperationalError("disk I/O error")
        return real(line, epoch, position)

    monkeypatch.setattr(ledger, "_take", fails_second)
    with pytest.raises(sqlite3.OperationalError):
        await world.shop.apply_changes(READER)
    assert ledger.cursor("acme") == (0, None)
    assert _held(world, "1001").pending
    monkeypatch.undo()
    assert await world.shop.apply_changes(READER) == 2
    assert not _held(world, "1001").pending and not _held(world, "1002").pending


async def test_a_resync_whose_cost_read_fails_is_done_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing of a failed resync is saved, so the next call meets the 410 again. The correction is at or
    before ``resume_after``: only the rebuild of the final line brings it."""
    job_id = await _settled(world, "1001")
    await world.engine.store.new_epoch()  # type: ignore[attr-defined]
    await world.charge(BUYER, job_id, "0.01")  # 4, cost.corrected
    real = world.engine.costs.for_job
    failures = [RuntimeError("cost read failed")]

    async def fails_once(*args: Any) -> Any:
        if failures:
            raise failures.pop()
        return await real(*args)

    monkeypatch.setattr(world.engine.costs, "for_job", fails_once)
    saved = world.shop.ledger.cursor("acme")
    with pytest.raises(RuntimeError):
        await world.shop.apply_changes(READER)
    assert world.shop.ledger.cursor("acme") == saved
    assert await world.shop.apply_changes(READER) == 1
    line = _held(world, "1001")
    assert (line.network, line.corrected) == (Decimal("0.03"), True)
    assert world.shop.ledger.cursor("acme")[0] == 4


async def test_changes_reach_events_past_the_first_page(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.shop.changes = EngineChanges(world.engine, page_size=2)
    for n in range(3):
        await world.charge(BUYER, await world.shop.place_order(BUYER, f"200{n}"), "0.02")  # 9 events
    asked = spy(monkeypatch, world.engine.events, "after")
    assert await world.shop.apply_changes(READER) == 3
    assert [call[1] for call in asked] == [0, 2, 4, 6, 8, 9]


@pytest.mark.parametrize("page_size", [0, -1, 501])
def test_a_page_size_the_jobs_list_refuses_is_refused(page_size: int) -> None:
    with pytest.raises(ValueError, match="from 1 to 500"):
        EngineChanges(object(), page_size=page_size)  # type: ignore[arg-type]


async def test_each_tenant_has_its_reader_and_its_cursor(world: World) -> None:
    """Acme's reader settles both of acme's actors' lines, and none of globex's: globex has a reader and a
    cursor of its own. The sequences are the log's, which counts every tenant's events."""
    buyers = (BUYER, OTHER, ELSEWHERE)
    jobs = [await world.shop.place_order(actor, "1001") for actor in buyers]  # 1 to 6
    for actor, job_id in zip(buyers, jobs, strict=True):
        await world.charge(actor, job_id, "0.02")  # 7, 8 and 9
    assert await world.shop.apply_changes(READER) == 2
    assert not world.shop.invoice(OTHER, "1001").pending  # type: ignore[union-attr]
    assert world.shop.invoice(ELSEWHERE, "1001").pending  # type: ignore[union-attr]
    assert world.shop.ledger.cursor("globex") == (0, None)
    assert await world.shop.apply_changes(reader("globex")) == 1
    assert (world.shop.ledger.cursor("acme")[0], world.shop.ledger.cursor("globex")[0]) == (8, 9)
    assert not world.shop.invoice(ELSEWHERE, "1001").pending  # type: ignore[union-attr]


async def test_a_reader_of_its_own_events_alone_is_refused(world: World) -> None:
    """Only the tenant's reader writes a line's cost: a buyer's credential reads only the buyer's events."""
    with pytest.raises(ValueError, match="read whole"):
        await world.shop.apply_changes(BUYER)
