"""The ledger's writes, which keep the fixture's books whatever runs at once (review of #342).

An order and its line are recorded together. A page, or a resync, is saved only while its reader is still where
it was read from, and each scope of a reader keeps its own place. A revision counts only in the log it came
from, and a resync never writes over a line another reader wrote since it began.
"""

import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest
from commerce_example import InvoiceLine
from commerce_example.ledger import Ledger

from conftest import BUYER, OTHER, World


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


def test_a_revision_counts_only_in_the_log_it_came_from(tmp_path: Path) -> None:
    """Alice's line was written from r2 of the log ``before``. The engine is restored, and its log ``restored``
    issues r1 again for her job. A reader new to the tenant reads it with no 410 to tell it of the restore: the
    event replaces the line, though its revision is lower. In the same log, r1 after r2 changes nothing."""
    ledger = Ledger(tmp_path / "ledger.db")
    ledger.apply("acme", "alice", [line("alice", "0.03", 2)], 6, "before")
    ledger.apply("acme", "alice", [line("alice", "0.05", 1)], 7, "before")
    held = ledger.invoice("acme", "alice", "1001")
    assert held is not None and (held.network, held.revision) == (Decimal("0.03"), 2)
    ledger.apply("acme", "auditor", [line("alice", "0.02", 1)], 3, "restored", tenant_wide=True)
    held = ledger.invoice("acme", "alice", "1001")
    assert held is not None and (held.network, held.revision) == (Decimal("0.02"), 1)
    ledger.close()


def test_a_resync_leaves_a_line_another_reader_wrote_since_it_began(tmp_path: Path) -> None:
    """An auditor's resync takes the lines' versions, then reads alice's cost, $0.02. Meanwhile alice reads a
    correction, $0.03, and saves it. The resync writes its read over nothing that changed since it began: the
    correction stays, and alice, whose cursor is past it, never reads it again."""
    ledger = Ledger(tmp_path / "ledger.db")
    ledger.apply("acme", "alice", [line("alice", "0.02", 1)], 4, "e1")
    held = ledger.versions("acme", None)
    ledger.apply("acme", "alice", [line("alice", "0.03", 2)], 6, "e1")
    read = [(line("alice", "0.02", 0), True)]
    assert ledger.rebuild("acme", "auditor", read, [], 6, "e1", tenant_wide=True, versions=held) == 0
    kept = ledger.invoice("acme", "alice", "1001")
    assert kept is not None and (kept.network, kept.revision) == (Decimal("0.03"), 2)
    ledger.close()


async def test_an_actor_read_as_a_tenant_admin_keeps_a_cursor_of_its_own(world: World) -> None:
    """Bob's cost comes before alice's in the feed. Alice reads her own events past it. Read as the tenant's
    admin, alice's feed holds bob's too: it starts from its own cursor, not hers, and bob's line is settled."""
    world.transport.steps = [world.transport.ok(), world.transport.ok()]
    bobs = await world.shop.place_order(OTHER, "2001")
    alices = await world.shop.place_order(BUYER, "1001")
    await world.charge(OTHER, bobs, "0.02")
    await world.charge(BUYER, alices, "0.01")
    await world.shop.apply_changes(BUYER)
    own = world.shop.ledger.cursor("acme", "alice")
    assert own[0] > 0 and world.shop.invoice(OTHER, "2001").pending  # type: ignore[union-attr]
    admin = BUYER.model_copy(update={"credential_kind": "tenant_admin"})
    await world.shop.apply_changes(admin)
    settled = world.shop.invoice(OTHER, "2001")
    assert settled is not None and settled.network == Decimal("0.02")
    assert world.shop.ledger.cursor("acme", "alice") == own  # the own-events place is untouched
