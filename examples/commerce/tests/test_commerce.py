"""Orders, invoices, repeat handling and polled changes, through the public engine only."""

import ast
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from commerce_example import InvoiceLine, Shop, invoice_routes
from embedded_example import SECRET, SignedSsoHeaderAuthenticator, sign

from livepeer_builder import ActorContext, AllotRequest, EngineSupply, Money, Operation
from livepeer_builder.http import create_app
from livepeer_builder.testing import FakeAllocationManager, ScriptedTransport, make_engine

BUYER = ActorContext(
    actor_id="alice",
    tenant_id="acme",
    permissions=frozenset(
        {Operation.JOBS_RUN, Operation.JOBS_READ, Operation.COSTS_READ, Operation.DISCOVER}
    ),
)


def _supply(transport: ScriptedTransport) -> EngineSupply:
    manager = FakeAllocationManager()
    manager.add_grant("acme")
    return EngineSupply(
        transport=transport,
        allocation_manager=manager,
        grants_manager=manager,
        authenticators=(SignedSsoHeaderAuthenticator(SECRET),),
        api_keys=None,
    )


async def _allot(engine: object) -> None:
    admin = ActorContext(actor_id="ops", credential_kind="clearinghouse_admin")
    await engine.payments.allot(  # type: ignore[attr-defined]
        admin,
        AllotRequest(
            operation_ref="allot:acme:alice",
            tenant_id="acme",
            actor_id="alice",
            amount=Money(amount=Decimal(5), currency="USD"),
        ),
    )


@pytest.fixture
async def shop(tmp_path: Path):  # type: ignore[no-untyped-def]
    transport = ScriptedTransport()
    async with make_engine(supply=_supply(transport)) as engine:
        opened = Shop(engine, tmp_path / "commerce.db")
        await _allot(engine)
        yield opened, transport, engine
        opened.ledger.close()


async def test_an_order_runs_one_job_and_a_retry_does_not_pay_again(shop) -> None:  # type: ignore[no-untyped-def]
    opened, transport, _engine = shop
    transport.steps = [ScriptedTransport.ok()]
    first = await opened.place_order(BUYER, "1001")
    second = await opened.place_order(BUYER, "1001")
    assert first == second
    assert len(transport.calls) == 1  # the retry read the existing job


async def test_a_pending_cost_stays_pending_on_the_invoice(shop) -> None:  # type: ignore[no-untyped-def]
    opened, transport, _engine = shop
    transport.steps = [ScriptedTransport.ok()]
    await opened.place_order(BUYER, "1002")
    line = opened.invoice("alice", "1002")
    assert line is not None
    assert line.retail == Decimal("1.50")
    assert line.pending
    assert line.network is None  # pending is not zero and not an amount
    assert line.cost_class == "pending"


async def test_changes_applied_twice_change_nothing_and_the_cursor_survives_restart(
    shop, tmp_path: Path
) -> None:  # type: ignore[no-untyped-def]
    opened, transport, engine = shop
    transport.steps = [ScriptedTransport.ok(), ScriptedTransport.ok()]
    await opened.place_order(BUYER, "1003")
    await opened.place_order(BUYER, "1004")
    assert await opened.apply_changes(BUYER) == 2
    assert opened.ledger.invoice_count() == 2
    assert await opened.apply_changes(BUYER) == 0
    cursor = opened.ledger.cursor()
    restarted = Shop(engine, tmp_path / "commerce.db")
    assert restarted.ledger.cursor() == cursor
    assert await restarted.apply_changes(BUYER) == 0
    assert restarted.ledger.invoice_count() == 2
    restarted.ledger.close()


async def test_the_invoice_route_requires_a_credential(shop) -> None:  # type: ignore[no-untyped-def]
    opened, transport, engine = shop
    transport.steps = [ScriptedTransport.ok()]
    await opened.place_order(BUYER, "1005")
    app = create_app(engine, manage_lifecycle=False)
    invoice_routes(opened)(app, engine)
    headers = {
        "x-sso-user": "alice",
        "x-sso-tenant": "acme",
        "x-sso-team": "red",
        "x-sso-signature": sign(SECRET, "alice", "acme", "red"),
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        assert (await client.get("/v1/corp/invoice/1005")).status_code == 401
        found = await client.get("/v1/corp/invoice/1005", headers=headers)
    assert found.status_code == 200
    assert found.json()["retail"] == "1.50"
    assert found.json()["network"] is None


def test_a_pending_line_cannot_store_zero() -> None:
    with pytest.raises(ValueError, match="pending"):
        InvoiceLine(
            order_id="1",
            actor_id="alice",
            retail=Decimal("1.50"),
            network=Decimal(0),
            cost_class="pending",
            pending=True,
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
