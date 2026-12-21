"""The ledger's writes, which keep the fixture's books whatever runs at once (review of #342).

Each tenant has one reader, the only writer of a line's cost. An order and its pending line are recorded
together. A page, or a resync, is saved only while the reader is still where it was read from. A line takes a
cost only from later in the feed than the one it holds: a later position, or another log after a restore.
"""

import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest
from commerce_example import InvoiceLine
from commerce_example.ledger import Ledger

from conftest import BUYER, World


def line(network: str | None, actor: str = "alice") -> InvoiceLine:
    return InvoiceLine(
        tenant_id="acme",
        order_id="1001",
        actor_id=actor,
        retail=Decimal("1.50"),
        network=None if network is None else Decimal(network),
        cost_class="pending" if network is None else "delivered",
        pending=network is None,
    )


def held(ledger: Ledger) -> Decimal | None:
    found = ledger.invoice("acme", "alice", "1001")
    assert found is not None
    return found.network


@pytest.fixture
def ledger(tmp_path: Path) -> Ledger:
    return Ledger(tmp_path / "ledger.db")


async def test_an_order_whose_line_cannot_be_written_is_not_recorded(world: World) -> None:
    """The job ran and its order is recorded with its line, or neither is: an order never lacks its line."""
    other = sqlite3.connect(world.path)
    other.execute(
        "CREATE TRIGGER no_lines BEFORE INSERT ON invoice_lines BEGIN SELECT RAISE(ABORT, 'full'); END"
    )
    other.commit()
    world.transport.steps = [world.transport.ok()]
    with pytest.raises(sqlite3.DatabaseError, match="full"):
        await world.shop.place_order(BUYER, "1001")
    assert world.shop.invoice(BUYER, "1001") is None
    assert other.execute("SELECT COUNT(*) FROM orders").fetchone() == (0,)
    other.execute("DROP TRIGGER no_lines")
    other.commit()
    other.close()
    job_id = await world.shop.place_order(BUYER, "1001")  # the repeat reads the job, and records both
    assert world.shop.ledger.order_of(str(job_id)) == ("acme", "alice", "1001")
    found = world.shop.invoice(BUYER, "1001")
    assert found is not None and found.pending


def test_a_page_read_from_a_place_the_reader_has_left_is_not_saved(ledger: Ledger) -> None:
    """Two calls read from cursor 0. One saves its page, to 4. The other's answer comes later, an empty page at
    0: it writes nothing and returns ``None``, so the cursor never goes back. A resync from 0 neither."""
    assert ledger.apply("acme", [(line("0.01"), 3)], 4, "e1", read_at=(0, None)) == 1
    assert ledger.apply("acme", [], 0, "e1", read_at=(0, None)) is None
    assert ledger.cursor("acme") == (4, "e1")
    assert ledger.rebuild("acme", [], [], 2, "e2", read_at=(0, None)) is None
    assert ledger.cursor("acme") == (4, "e1")


def test_a_line_takes_a_cost_only_from_later_in_the_feed(ledger: Ledger) -> None:
    """In one log, a cost from an earlier position, or the same one read again, changes nothing. A restored log
    counts its positions again: its costs replace the line whatever their position."""
    ledger.apply("acme", [(line("0.03"), 4)], 4, "e1")
    assert ledger.apply("acme", [(line("0.05"), 3), (line("0.04"), 4)], 4, "e1") == 0
    assert held(ledger) == Decimal("0.03")
    assert ledger.apply("acme", [(line("0.04"), 6)], 6, "e1") == 1
    assert ledger.apply("acme", [(line("0.02"), 2)], 2, "restored") == 1
    assert held(ledger) == Decimal("0.02")


def test_what_a_resync_read_is_never_replaced_by_an_older_event(ledger: Ledger) -> None:
    """A resync reads the corrected $0.03 up to position 4. An event from before that place, the first cost of
    $0.02 at 3, changes nothing when it comes after (review of #342). One from later does."""
    ledger.rebuild("acme", [(line("0.03"), True)], [], 4, "e1")
    assert ledger.apply("acme", [(line("0.02"), 3)], 4, "e1") == 0
    assert held(ledger) == Decimal("0.03")
    assert ledger.apply("acme", [(line("0.05"), 7)], 7, "e1") == 1


def test_what_a_resync_read_never_replaces_a_later_event(ledger: Ledger) -> None:
    """The line holds a cost from position 7. A resync that read up to 5 takes nothing over it."""
    ledger.apply("acme", [(line("0.03"), 7)], 7, "e1")
    assert ledger.rebuild("acme", [(line("0.02"), True)], [], 5, "e1") == 0
    assert held(ledger) == Decimal("0.03")


def test_an_order_recorded_during_a_resync_still_takes_its_final_cost(ledger: Ledger) -> None:
    """A retry of the order opens its pending line while a resync reads the costs (review of #342). The pending
    line holds no place in the feed, so the final cost the resync read replaces it."""
    ledger.record_order("job-1", line(None))
    assert ledger.rebuild("acme", [(line("0.02"), True)], [], 5, "e2") == 1
    assert held(ledger) == Decimal("0.02")
    ledger.record_order("job-1", line(None))  # a repeat leaves the final line as it is
    assert held(ledger) == Decimal("0.02")


def test_a_cost_that_is_not_final_opens_no_line(ledger: Ledger) -> None:
    pending = (line(None, actor="bob"), False)
    assert ledger.rebuild("acme", [pending], [], 5, "e1") == 0
    assert ledger.invoice("acme", "bob", "1001") is None
