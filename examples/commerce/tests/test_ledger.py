"""The ledger's writes, which keep the fixture's books whatever runs at once (review of #342).

An order and its line are recorded together. A page, or a resync, is saved only while its reader is still where
it was read from. A resync forgets the revisions of every line its reader's feed holds: an admin's and an
auditor's feed holds the whole tenant's.
"""

import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest
from commerce_example import InvoiceLine
from commerce_example.ledger import Ledger

from conftest import BUYER, World


def line(actor: str, network: str | None, revision: int) -> InvoiceLine:
    return InvoiceLine(
        tenant_id="acme",
        order_id="1001",
        actor_id=actor,
        retail=Decimal("1.50"),
        network=None if network is None else Decimal(network),
        cost_class="pending" if network is None else "delivered",
        pending=network is None,
        revision=revision,
    )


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
    held = world.shop.invoice(BUYER, "1001")
    assert held is not None and held.pending


def test_a_page_read_from_a_place_the_reader_has_left_is_not_saved(tmp_path: Path) -> None:
    """Two calls read from cursor 0. One saves its page, to 4. The other's answer comes later, an empty page at
    0: it writes nothing and returns ``None``, so the cursor never goes back."""
    ledger = Ledger(tmp_path / "ledger.db")
    assert ledger.apply("acme", "alice", [line("alice", "0.01", 1)], 4, "e1", read_at=(0, None)) == 1
    assert ledger.apply("acme", "alice", [], 0, "e1", read_at=(0, None)) is None
    assert ledger.cursor("acme", "alice") == (4, "e1")
    assert ledger.rebuild("acme", "alice", [], [], 2, "e2", read_at=(0, None)) is None
    assert ledger.cursor("acme", "alice") == (4, "e1")
    ledger.close()


@pytest.mark.parametrize("tenant_wide", [True, False], ids=["an auditor", "one actor"])
def test_a_resync_forgets_the_revisions_of_every_line_its_reader_holds(
    tmp_path: Path, tenant_wide: bool
) -> None:
    """Alice's line was written from r2. A restored log holds only r1 for her job. An auditor's resync reads it:
    the auditor's feed holds alice's events, so her line forgets r2 and takes r1. A reader whose feed holds only
    its own lines leaves hers alone."""
    ledger = Ledger(tmp_path / "ledger.db")
    ledger.apply("acme", "alice", [line("alice", "0.03", 2)], 6, "before")
    ledger.rebuild("acme", "auditor", [], [line("alice", "0.01", 1)], 3, "restored", tenant_wide=tenant_wide)
    held = ledger.invoice("acme", "alice", "1001")
    assert held is not None
    assert (held.network, held.revision) == ((Decimal("0.01"), 1) if tenant_wide else (Decimal("0.03"), 2))
    ledger.close()
