"""Orders, invoices and repeats, through the public engine only. The events feed is in test_feed.py."""

import ast
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from commerce_example import InvoiceLine, invoice_routes
from commerce_example.app import _line
from embedded_example import SECRET, sign

from conftest import BUYER, ELSEWHERE, OTHER, READER, World
from livepeer_builder import AttemptCost, Fees, JobCost
from livepeer_builder.http import create_app

PRICED = Fees(fee_eth=Decimal("0.001"), fee_usd=Decimal("0.02"), row_count=1)
UNPRICED = Fees(fee_eth=Decimal("0.001"), fee_usd=None, row_count=1)


def _cost(*classes: str, billable: Fees = PRICED, status: str = "observed") -> JobCost:
    attempts = tuple(
        AttemptCost(attempt_number=number, cost_class=cost_class, fees=PRICED)
        for number, cost_class in enumerate(classes, start=1)
    )
    now = datetime(2026, 12, 14, tzinfo=UTC)
    return JobCost(
        job_id=uuid4(),
        status=status,
        fees=PRICED,
        attempts=attempts,
        first_observed_at=now,
        updated_at=now,
        billable=billable,
    )


def _sso(actor_id: str, tenant_id: str) -> dict[str, str]:
    return {
        "x-sso-user": actor_id,
        "x-sso-tenant": tenant_id,
        "x-sso-team": "red",
        "x-sso-signature": sign(SECRET, actor_id, tenant_id, "red"),
    }


async def test_an_order_runs_one_job_and_a_retry_does_not_pay_again(world: World) -> None:
    first = await world.shop.place_order(BUYER, "1001")
    second = await world.shop.place_order(BUYER, "1001")
    assert first == second
    assert len(world.transport.calls) == 1  # the retry read the existing job


async def test_a_pending_cost_stays_pending_on_the_invoice(world: World) -> None:
    await world.shop.place_order(BUYER, "1002")
    line = world.shop.invoice(BUYER, "1002")
    assert line is not None
    assert line.retail == Decimal("1.50")
    assert line.pending
    assert line.network is None  # pending is not zero and not an amount
    assert line.cost_class == "pending"


async def test_a_repeat_of_a_settled_order_leaves_its_final_line(world: World) -> None:
    """The line opens once. A retry of the order after its cost came reads the job and changes nothing."""
    job_id = await world.shop.place_order(BUYER, "1003")
    await world.charge(BUYER, job_id, "0.02")
    assert await world.shop.apply_changes(READER) == 1
    assert await world.shop.place_order(BUYER, "1003") == job_id
    line = world.shop.invoice(BUYER, "1003")
    assert line is not None and (line.pending, line.network) == (False, Decimal("0.02"))
    assert await world.shop.apply_changes(READER) == 0
    assert len(world.transport.calls) == 1


async def test_two_actors_with_one_order_id_keep_their_own_orders(world: World) -> None:
    alices = await world.shop.place_order(BUYER, "1001")
    bobs = await world.shop.place_order(OTHER, "1001")
    assert alices != bobs
    assert world.shop.invoice(BUYER, "1001") is not None
    assert world.shop.invoice(OTHER, "1001") is not None
    assert world.shop.ledger.order_of(str(alices)) == ("acme", "alice", "1001")
    assert world.shop.ledger.order_of(str(bobs)) == ("acme", "bob", "1001")


async def test_one_user_id_in_two_tenants_keeps_its_own_orders_and_invoices(world: World) -> None:
    acme = await world.shop.place_order(BUYER, "1001")
    globex = await world.shop.place_order(ELSEWHERE, "1001")
    await world.shop.place_order(ELSEWHERE, "1008")
    assert acme != globex
    assert world.shop.ledger.order_of(str(acme)) == ("acme", "alice", "1001")
    assert world.shop.ledger.order_of(str(globex)) == ("globex", "alice", "1001")
    assert world.shop.ledger.invoice_count() == 3
    app = create_app(world.engine, manage_lifecycle=False)
    invoice_routes(world.shop)(app, world.engine)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        own = await client.get("/v1/corp/invoice/1001", headers=_sso("alice", "acme"))
        theirs = await client.get("/v1/corp/invoice/1008", headers=_sso("alice", "acme"))
    assert (own.status_code, own.json()["tenant_id"]) == (200, "acme")
    assert theirs.status_code == 404


def test_a_final_cost_with_no_usd_price_stays_pending() -> None:
    line = _line("acme", "alice", "1", _cost("delivered", billable=UNPRICED))
    assert line.pending
    assert line.network is None
    assert line.cost_class == "pending"


def test_a_failed_over_job_is_billed_as_delivered() -> None:
    line = _line("acme", "alice", "1", _cost("failed_after_payment", "delivered"))
    assert (line.cost_class, line.network, line.pending) == ("delivered", Decimal("0.02"), False)
    assert _line("acme", "alice", "1", _cost("delivered", "uncertain")).cost_class == "delivered"
    assert (
        _line("acme", "alice", "1", _cost("uncertain", "failed_after_payment")).cost_class
        == "failed_after_payment"
    )


async def test_the_invoice_route_requires_a_credential(world: World) -> None:
    await world.shop.place_order(BUYER, "1005")
    app = create_app(world.engine, manage_lifecycle=False)
    invoice_routes(world.shop)(app, world.engine)
    headers = _sso("alice", "acme")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        assert (await client.get("/v1/corp/invoice/1005")).status_code == 401
        found = await client.get("/v1/corp/invoice/1005", headers=headers)
    assert found.status_code == 200
    assert found.json()["retail"] == "1.50"
    assert found.json()["network"] is None
    assert found.json()["corrected"] is False


def test_a_pending_line_cannot_store_zero_and_a_final_one_needs_an_amount() -> None:
    with pytest.raises(ValueError, match="pending"):
        InvoiceLine(
            tenant_id="acme",
            order_id="1",
            actor_id="alice",
            retail=Decimal("1.50"),
            network=Decimal(0),
            cost_class="pending",
            pending=True,
        )
    with pytest.raises(ValueError, match="final"):
        InvoiceLine(
            tenant_id="acme",
            order_id="1",
            actor_id="alice",
            retail=Decimal("1.50"),
            network=None,
            cost_class="delivered",
            pending=False,
        )


def test_the_fixture_imports_nothing_from_the_engine_store() -> None:
    root = Path(__file__).resolve().parents[1] / "commerce_example"
    for path in root.glob("*.py"):
        text = path.read_text()
        assert "livepeer_builder.store" not in text
        assert "database_url" not in text
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("livepeer_builder.store")
