"""Orders, invoices, repeat handling and polled changes, through the public engine only."""

import ast
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from commerce_example import EngineChanges, InvoiceLine, Shop, invoice_routes
from commerce_example.app import _line
from embedded_example import SECRET, SignedSsoHeaderAuthenticator, sign

from livepeer_builder import (
    ActorContext,
    AllotRequest,
    AttemptCost,
    EngineSupply,
    Fees,
    JobCost,
    Money,
    Operation,
)
from livepeer_builder.http import create_app
from livepeer_builder.testing import FakeAllocationManager, ScriptedTransport, make_engine

PERMISSIONS = frozenset({Operation.JOBS_RUN, Operation.JOBS_READ, Operation.COSTS_READ, Operation.DISCOVER})
BUYER = ActorContext(actor_id="alice", tenant_id="acme", permissions=PERMISSIONS)
OTHER = ActorContext(actor_id="bob", tenant_id="acme", permissions=PERMISSIONS)
ELSEWHERE = ActorContext(actor_id="alice", tenant_id="globex", permissions=PERMISSIONS)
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


class SettledCosts:
    """Stands in for ``engine.costs.for_job`` once usage has arrived: every job's cost is final. It counts
    the reads, and raises once for a job named in ``fail``."""

    def __init__(self, fail: set[UUID] | None = None) -> None:
        self.reads = 0
        self.fail = fail or set()

    async def for_job(self, actor: ActorContext, job_id: UUID) -> JobCost:
        self.reads += 1
        if job_id in self.fail:
            self.fail.discard(job_id)
            raise RuntimeError("cost read failed")
        return _cost("delivered")


def _supply(transport: ScriptedTransport) -> EngineSupply:
    manager = FakeAllocationManager()
    manager.add_grant("acme")
    manager.add_grant("globex")
    return EngineSupply(
        transport=transport,
        allocation_manager=manager,
        grants_manager=manager,
        authenticators=(SignedSsoHeaderAuthenticator(SECRET),),
        api_keys=None,
    )


def _sso(actor_id: str, tenant_id: str) -> dict[str, str]:
    return {
        "x-sso-user": actor_id,
        "x-sso-tenant": tenant_id,
        "x-sso-team": "red",
        "x-sso-signature": sign(SECRET, actor_id, tenant_id, "red"),
    }


async def _allot(engine: object) -> None:
    admin = ActorContext(actor_id="ops", credential_kind="clearinghouse_admin")
    for tenant_id, actor_id in (("acme", "alice"), ("acme", "bob"), ("globex", "alice")):
        await engine.payments.allot(  # type: ignore[attr-defined]
            admin,
            AllotRequest(
                operation_ref=f"allot:{tenant_id}:{actor_id}",
                tenant_id=tenant_id,
                actor_id=actor_id,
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
    line = opened.invoice(BUYER, "1002")
    assert line is not None
    assert line.retail == Decimal("1.50")
    assert line.pending
    assert line.network is None  # pending is not zero and not an amount
    assert line.cost_class == "pending"


async def test_a_pending_invoice_settles_on_a_later_poll_and_is_then_never_read_again(
    shop, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    opened, transport, engine = shop
    transport.steps = [ScriptedTransport.ok(), ScriptedTransport.ok()]
    await opened.place_order(BUYER, "1003")
    await opened.place_order(BUYER, "1004")
    assert await opened.apply_changes(BUYER) == 2  # still pending: read again on every poll
    assert opened.invoice(BUYER, "1003").pending  # type: ignore[union-attr]
    settled = SettledCosts()
    monkeypatch.setattr(engine.costs, "for_job", settled.for_job)
    assert await opened.apply_changes(BUYER) == 2
    line = opened.invoice(BUYER, "1003")
    assert line is not None and not line.pending
    assert (line.network, line.cost_class) == (Decimal("0.02"), "delivered")
    assert await opened.apply_changes(BUYER) == 0
    restarted = Shop(engine, tmp_path / "commerce.db")
    assert await restarted.apply_changes(BUYER) == 0  # the settled lines are in the file
    assert restarted.ledger.invoice_count() == 2
    assert settled.reads == 2
    restarted.ledger.close()


async def test_a_failed_refresh_is_read_again_on_the_next_poll(shop, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    opened, transport, engine = shop
    transport.steps = [ScriptedTransport.ok(), ScriptedTransport.ok()]
    await opened.place_order(BUYER, "1006")
    failing = await opened.place_order(BUYER, "1007")
    monkeypatch.setattr(engine.costs, "for_job", SettledCosts(fail={failing}).for_job)
    with pytest.raises(RuntimeError):
        await opened.apply_changes(BUYER)
    assert await opened.apply_changes(BUYER) >= 1
    assert not opened.invoice(BUYER, "1007").pending  # type: ignore[union-attr]


async def test_changes_reach_jobs_past_the_first_page(shop) -> None:  # type: ignore[no-untyped-def]
    opened, transport, _engine = shop
    opened.changes = EngineChanges(_engine, page_size=2)
    transport.steps = [ScriptedTransport.ok() for _ in range(5)]
    placed = {await opened.place_order(BUYER, f"20{n}") for n in range(5)}
    assert {job.id for job in await opened.changes.pull(BUYER)} == placed
    assert await opened.apply_changes(BUYER) == 5


@pytest.mark.parametrize("page_size", [0, -1])
def test_a_page_size_below_one_is_refused(page_size: int) -> None:
    with pytest.raises(ValueError, match="at least 1"):
        EngineChanges(object(), page_size=page_size)  # type: ignore[arg-type]


async def test_two_actors_with_one_order_id_keep_their_own_orders(shop) -> None:  # type: ignore[no-untyped-def]
    opened, transport, _engine = shop
    transport.steps = [ScriptedTransport.ok(), ScriptedTransport.ok()]
    alices = await opened.place_order(BUYER, "1001")
    bobs = await opened.place_order(OTHER, "1001")
    assert alices != bobs
    assert opened.invoice(BUYER, "1001") is not None
    assert opened.invoice(OTHER, "1001") is not None
    assert opened.ledger.unsettled_order(str(alices)) == ("acme", "alice", "1001")
    assert opened.ledger.unsettled_order(str(bobs)) == ("acme", "bob", "1001")


async def test_one_user_id_in_two_tenants_keeps_its_own_orders_and_invoices(shop) -> None:  # type: ignore[no-untyped-def]
    opened, transport, engine = shop
    transport.steps = [ScriptedTransport.ok() for _ in range(3)]
    acme = await opened.place_order(BUYER, "1001")
    globex = await opened.place_order(ELSEWHERE, "1001")
    await opened.place_order(ELSEWHERE, "1008")
    assert acme != globex
    assert opened.ledger.unsettled_order(str(acme)) == ("acme", "alice", "1001")
    assert opened.ledger.unsettled_order(str(globex)) == ("globex", "alice", "1001")
    assert opened.ledger.invoice_count() == 3
    app = create_app(engine, manage_lifecycle=False)
    invoice_routes(opened)(app, engine)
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


async def test_the_invoice_route_requires_a_credential(shop) -> None:  # type: ignore[no-untyped-def]
    opened, transport, engine = shop
    transport.steps = [ScriptedTransport.ok()]
    await opened.place_order(BUYER, "1005")
    app = create_app(engine, manage_lifecycle=False)
    invoice_routes(opened)(app, engine)
    headers = _sso("alice", "acme")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        assert (await client.get("/v1/corp/invoice/1005")).status_code == 401
        found = await client.get("/v1/corp/invoice/1005", headers=headers)
    assert found.status_code == 200
    assert found.json()["retail"] == "1.50"
    assert found.json()["network"] is None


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
