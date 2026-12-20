"""scripts/collect_evidence.py without a network and without money (ISS-36, D80).

The engine's answers are not written by hand: each test runs jobs on the real engine over the shared
fakes and lets the collector read its real REST app, so a change to the API that the collector would
misread fails here. Batteries is ``httpx.MockTransport`` with its own filters, cursor and item shape
(docs/references/batteries-api.md). The second payment configuration is the two real engines of
``tests/unit/test_work_through_a_clearinghouse.py``.
"""

import json
import runpy
import sqlite3
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest

from livepeer_builder import BuilderEngine, EngineSettings, EngineSupply, generate_secret_key
from livepeer_builder.contracts import (
    ActorContext,
    AllotRequest,
    JobRequest,
    Money,
    SessionRequest,
    UsageRow,
)
from livepeer_builder.errors import JobFailed, RunnerCallError
from livepeer_builder.http import create_app
from livepeer_builder.mcp_server.metadata import protected_resource
from livepeer_builder.store import purge
from livepeer_builder.testing import (
    FakeAllocationManager,
    FakeUsageSource,
    FixedClock,
    MemorySecretStore,
    ScriptedReservation,
    ScriptedReservations,
    ScriptedStreamTransport,
    ScriptedTransport,
    paid,
    payment_session_of,
    runner,
)
from tests.conftest import EngineFactory, allot, settings
from tests.unit.paying_ports import FIXED_APP
from tests.unit.test_sessions import persistent
from tests.unit.test_work_through_a_clearinghouse import (  # noqa: F401 - net and arrangement are fixtures
    Arrangement,
    arrangement,
    charged,
    net,
    run_job,
)

SCRIPT = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "collect_evidence.py"))
APP = "example/echo"
READ_TOKEN = "batteries-read-token-not-to-be-shown"
USD = Decimal("0.020063430140779057")


@dataclass
class Batteries:
    """``GET /v1/usage`` as Batteries serves it: exact filters, an opaque cursor, its own item shape."""

    usage: FakeUsageSource
    page_size: int = 1
    extra: list[dict[str, Any]] = field(default_factory=list)  # items the engine has not synced
    requests: list[httpx.Request] = field(default_factory=list)
    repeats_its_cursor: bool = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("Livepeer-Clearinghouse-Token") != READ_TOKEN:
            return httpx.Response(401, json={"error": "unauthorized"})
        if request.method != "GET" or request.url.path != "/v1/usage":
            return httpx.Response(403, json={"error": "forbidden"})
        query = dict(request.url.params)
        items = [_item(row) for row in self.usage.rows] + self.extra
        rows = [item for item in items if item["allocation_id"] == query["allocation_id"]]
        start = int(query.get("cursor", "0"))
        end = start + self.page_size
        following = str(end) if end < len(rows) else ""
        if self.repeats_its_cursor:
            following = query.get("cursor", "0")
        return httpx.Response(200, json={"items": rows[start:end], "next_cursor": following})


def _item(row: UsageRow) -> dict[str, Any]:
    def fee(value: Decimal | None) -> str | None:
        return None if value is None else format(value, "f")

    return row.model_dump(mode="json", exclude={"created_at", "computed_fee_eth", "computed_fee_usd"}) | {
        "computed_fee_eth": fee(row.computed_fee_eth),
        "computed_fee_usd": fee(row.computed_fee_usd),
        "created_at_ms": int(row.created_at.timestamp() * 1000),
    }


class Recorded(httpx.AsyncBaseTransport):
    """The engine's REST app, with every request kept and, for one path, another answer."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner, self.requests = inner, list[httpx.Request]()
        self.change: dict[str, Callable[[Any], Any]] = {}  # path suffix -> what it makes of the real body

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        response = await self.inner.handle_async_request(request)
        for suffix, change in self.change.items():
            if request.url.path.endswith(suffix):
                await response.aread()
                return httpx.Response(200, json=change(json.loads(response.content)), request=request)
        return response


@dataclass
class Stack:
    """Payment configuration 1 in one process: an engine in its ``both`` role, and Batteries."""

    engine: BuilderEngine
    transport: ScriptedStreamTransport
    manager: FakeAllocationManager
    usage: FakeUsageSource
    clock: FixedClock
    batteries: Batteries
    wire: Recorded
    auditor: str
    admin: ActorContext
    alice: ActorContext
    tmp_path: Path
    allocation: str = ""

    async def charge(self, manifest: str, usd: Decimal | None = USD, *, sync: bool = True) -> None:
        """Batteries accounts one signed ticket of alice's allocation, and the engine syncs it."""
        self.usage.rows.append(self.row(manifest, usd))
        self.manager.allocations[self.allocation].spent += usd or Decimal(0)
        if sync:
            await self.engine.costs.sync_now(self.admin)

    def row(self, manifest: str, usd: Decimal | None = USD, session: str | None = None) -> UsageRow:
        number = len(self.usage.rows) + 1
        return UsageRow(
            id=f"row-{number}", event_id=f"event-{number}", status="applied", manifest_id=manifest,
            allocation_id=self.allocation, payment_session_id=session or payment_session_of(manifest),
            request_id=None, pipeline="fixed", computed_fee_eth=Decimal("0.000000000012"),
            computed_fee_usd=usd, currency="usd", created_at=self.clock.now(),
        )  # fmt: skip

    async def image(self, manifest: str = "manifest-aa11", **request: Any) -> str:
        """One paid immediate job by alice, not charged yet."""

        self.transport.steps.append(ScriptedTransport.ok(manifest_ids=(manifest,)))
        result = await self.engine.jobs.run(self.alice, JobRequest(app=APP, **request))
        return str(result.job.id)

    async def collect(self, *jobs: str, row: str = "A", **options: Any) -> Any:
        """The collector's run over this stack: ``(exit code, the record or None)``."""
        out = self.tmp_path / "records"
        where = SCRIPT["Settings"](
            engine_url="http://engine", engine_token=self.auditor,
            batteries_url="http://batteries", batteries_token=READ_TOKEN,
        )  # fmt: skip
        async with (
            httpx.AsyncClient(transport=self.wire, base_url="http://engine") as engine,
            httpx.AsyncClient(
                transport=httpx.MockTransport(self.batteries.handle), base_url="http://batteries"
            ) as provider,
        ):
            run = SCRIPT["Run"](row=row, jobs=tuple(UUID(job) for job in jobs), out=out, **options)
            code = await SCRIPT["run"](run, where, engine=engine, provider=provider)
        path = out / f"{row}.json"
        return code, json.loads(path.read_text()) if path.exists() else None


async def a_stack(
    engine: BuilderEngine, transport: ScriptedStreamTransport, manager: FakeAllocationManager,
    usage: FakeUsageSource, clock: FixedClock, admin: ActorContext, alice: ActorContext, tmp_path: Path,
) -> Stack:  # fmt: skip
    """alice allotted and holding an engine key, and an auditor key for the collector."""
    await allot(engine, alice)
    assert engine.keys is not None
    issued = {"tenant_id": "default"}
    auditor = await engine.keys.issue(
        admin, kind="auditor", actor_id="evidence", operation_ref="key-evidence", **issued
    )
    await engine.keys.issue(admin, kind="actor", actor_id="alice", operation_ref="key-alice", **issued)
    actor = await engine.store.get_actor("default", "alice")
    assert auditor.token is not None and actor is not None
    return Stack(
        engine=engine, transport=transport, manager=manager, usage=usage, clock=clock,
        batteries=Batteries(usage), admin=admin, alice=alice, tmp_path=tmp_path, auditor=auditor.token,
        wire=Recorded(httpx.ASGITransport(app=create_app(engine, manage_lifecycle=False))),
        allocation=actor.allocation_id,
    )  # fmt: skip


@pytest.fixture
async def stack(
    make_engine: EngineFactory, transport: ScriptedStreamTransport, manager: FakeAllocationManager,
    usage: FakeUsageSource, clock: FixedClock, admin: ActorContext, alice: ActorContext, tmp_path: Path,
) -> Stack:  # fmt: skip
    engine = await make_engine(
        runners=(
            runner(url="https://orch.example/apps/echo", capacity_available=2),
            runner(url="https://orch-b.example/apps/echo", orchestrator_url=None),
        )
    )
    return await a_stack(engine, transport, manager, usage, clock, admin, alice, tmp_path)


# -- a row that passes --------------------------------------------------------------------------------------


async def test_an_observed_job_s_outcome_7_lists_exactly_its_session_s_rows(stack: Stack) -> None:
    """The guide's starter test, with two rows for one payment session and Batteries serving one a page."""
    job = await stack.image(operation_ref="iss36-a-1")
    await stack.charge("manifest-aa11", sync=False)
    await stack.charge("manifest-aa11", Decimal("0.01"))
    code, record = await stack.collect(job)
    assert code == 0
    charge = record["outcomes"]["7_usage_and_charge"]
    assert [row["id"] for row in charge["usage_rows"]] == ["row-1", "row-2"]
    assert {row["payment_session_id"] for row in charge["usage_rows"]} == {
        payment_session_of("manifest-aa11")
    }
    [cost] = charge["jobs"]
    assert (cost["job"], cost["status"]) == (job, "observed")
    assert cost["attempts"] == [
        {"attempt": 1, "class": "delivered", "fee_eth": "0.000000000024", "fee_usd": "0.030063430140779057",
         "rows": 2}
    ]  # fmt: skip
    assert cost["fees"] == cost["billable"]
    [reconciled] = charge["reconciliation"]
    assert reconciled["balanced"] is True and reconciled["allocation_id"] == stack.allocation
    assert record["spent_usd"] == "0.030063430140779057"


async def test_the_record_has_all_seven_outcomes(stack: Stack) -> None:
    catalog = stack.tmp_path / "catalog.json"
    catalog.write_text(json.dumps([o.model_dump(mode="json") for o in stack.engine.discovery.offerings()]))
    stack.clock.advance(40)
    job = await stack.image(operation_ref="iss36-a-1")
    await stack.charge("manifest-aa11")
    command = stack.tmp_path / "command.sh"
    command.write_text('curl -H "Authorization: Bearer $ACTOR_KEY" "$ENGINE/v1/jobs"\n')
    code, record = await stack.collect(
        job, catalog=catalog, command=command, funding="iss36-allot-a",
        stated={"node": "7fafb26", "batteries": "3ce0471", "discovery": "7fafb26", "sdk": "1.1.0"},
    )  # fmt: skip
    assert code == 0
    outcomes = record["outcomes"]
    assert list(outcomes) == [
        "1_credential", "2_discover", "3_rate", "4_invoke", "5_result", "6_pay", "7_usage_and_charge"
    ]  # fmt: skip
    credential = outcomes["1_credential"]
    assert (credential["kind"], credential["actor_id"]) == ("engine actor key", "alice")
    [key_id] = credential["key_ids"]
    assert key_id in {key.key_id for key in await stack.engine.store.list_access_keys("default")}
    [discovered] = outcomes["2_discover"]
    assert (discovered["app"], discovered["orchestrators"]) == (APP, ["orch.example"])
    [rate] = outcomes["3_rate"]
    assert rate["known_before_the_job"] is True
    assert (rate["low"]["amount"], rate["low"]["currency"], rate["low"]["unit"]) == ("0.10", "wei", "fixed")
    assert rate["low"]["source"] == "orchestrator" and rate["age_s"] > 0
    [invoked] = outcomes["4_invoke"]
    assert (invoked["job"], invoked["operation_ref"], invoked["mode"]) == (job, "iss36-a-1", "immediate")
    assert "$ACTOR_KEY" in record["command"]
    [result] = outcomes["5_result"]
    assert result["state"] == "succeeded" and result["failure"] is None
    assert result["result"]["content_type"] == "application/json" and len(result["result"]["sha256"]) == 64
    pay = outcomes["6_pay"]
    assert pay["funding_ref"] == "iss36-allot-a" and pay["allowance"]["granted"] == "5"
    [attempt] = pay["attempts"]
    assert attempt["allocation_id"] == stack.allocation and attempt["payment_sent"] is True
    assert attempt["sessions"] == [
        {"manifest": "<manifest-1>", "payment_session_id": payment_session_of("manifest-aa11"),
         "payment_state": "paid", "match": "matched"}
    ]  # fmt: skip
    assert record["limitations"] == []


async def test_a_failover_job_shows_both_attempts_and_billable_apart_from_fees(stack: Stack) -> None:
    stack.transport.steps = [
        RunnerCallError("refused", "full", status_code=503, payment_sent=True, payments=paid("manifest-bb22"))
    ]
    job = await stack.image("manifest-aa11")
    await stack.charge("manifest-bb22", Decimal("0.02"))
    await stack.charge("manifest-aa11", Decimal("0.03"))
    code, record = await stack.collect(job)
    assert code == 0
    [cost] = record["outcomes"]["7_usage_and_charge"]["jobs"]
    assert [(item["attempt"], item["class"], item["fee_usd"]) for item in cost["attempts"]] == [
        (1, "failed_after_payment", "0.02"),
        (2, "delivered", "0.03"),
    ]
    assert (cost["fees"]["fee_usd"], cost["billable"]["fee_usd"]) == ("0.05", "0.03")
    assert [item["orchestrator"] for item in record["outcomes"]["6_pay"]["attempts"]] == [
        "orch.example",
        "orch-b.example",
    ]


async def test_a_job_that_failed_before_any_payment_rides_on_the_row(stack: Stack) -> None:
    """Row A's failure observation: a second job with the allocation paused costs nothing, and its record
    says why it failed."""

    paid = await stack.image()
    stack.transport.steps = [
        RunnerCallError("payment", "refused", status_code=403, payment_sent=False, reason="not_authorized")
    ]
    with pytest.raises(JobFailed) as failed:
        await stack.engine.jobs.run(stack.alice, JobRequest(app=APP))
    await stack.charge("manifest-aa11")
    code, record = await stack.collect(paid, str(failed.value.job.id))
    assert code == 0
    _, refused = record["outcomes"]["5_result"]
    assert refused["failure"] == {
        "kind": "payment", "reason": "not_authorized", "category": "payment", "recovery": "admin",
        "status_code": 403, "payment_sent": False,
    }  # fmt: skip
    _, cost = record["outcomes"]["7_usage_and_charge"]["jobs"]
    assert (cost["status"], cost["attempts"]) == ("none", [])


async def test_an_async_job_is_row_c(stack: Stack) -> None:

    stack.transport.steps = [ScriptedTransport.ok(b"png", manifest_ids=("manifest-aa11",))]
    job = await stack.engine.jobs.submit(stack.alice, JobRequest(app=APP, mode="async"))
    code, _ = await stack.collect(str(job.id), row="C")
    assert code == 1  # it is still queued
    await stack.engine.jobs.worker.run_once()
    await stack.charge("manifest-aa11")
    code, record = await stack.collect(str(job.id), row="C")
    assert code == 0
    [result] = record["outcomes"]["5_result"]
    assert result["result"]["storage"] == "stored" and result["result"]["size_bytes"] == 3


async def test_a_session_is_row_d_with_how_it_ended(
    make_engine: EngineFactory, manager: FakeAllocationManager, usage: FakeUsageSource, clock: FixedClock,
    admin: ActorContext, alice: ActorContext, tmp_path: Path,
) -> None:  # fmt: skip
    """A session's manifest is a handle on it, and its fees are billionths of a dollar: a label and every
    digit. An allotment of exactly nothing left over is written as a number too."""
    transport = ScriptedReservations(reservations=[ScriptedReservation(manifest_ids=("manifest-dd44",))])
    engine = await make_engine((persistent(),), supply=EngineSupply(transport=transport))
    stack = await a_stack(engine, transport, manager, usage, clock, admin, alice, tmp_path)
    opened = await engine.sessions.open(alice, SessionRequest(app="example/live", max_duration_s=60))
    await stack.charge("manifest-dd44", Decimal("2.774842489E-9"), sync=False)
    assert (await stack.collect(str(opened.id), row="D"))[0] == 1  # it is still open
    await engine.sessions.close(alice, opened.id)
    await stack.charge("manifest-dd44", Decimal(0))
    code, record = await stack.collect(str(opened.id), row="D")
    assert code == 0
    [result] = record["outcomes"]["5_result"]
    assert (result["session"]["state"], result["session"]["ending"]) == ("closed", "closed")
    assert result["session"]["max_duration_s"] == 60 and result["result"] is None
    rows = record["outcomes"]["7_usage_and_charge"]["usage_rows"]
    assert [row["fee_usd"] for row in rows] == ["0.000000002774842489", "0"]
    assert {row["manifest"] for row in rows} == {"<manifest-1>"}
    assert record["spent_usd"] == "0.000000002774842489"


async def test_pins_are_what_the_services_report(stack: Stack) -> None:
    job = await stack.image()
    await stack.charge("manifest-aa11")
    code, record = await stack.collect(job, stated={"node": "7fafb26"})
    assert code == 0
    health = stack.engine.health()
    assert record["pins"]["reported"]["engine"] == {"role": "both", "version": health.version}
    assert record["pins"]["stated"] == {"node": "7fafb26"}
    # what neither a service reports nor a person stated is named, never left out in silence
    assert any("batteries, discovery, sdk" in text for text in record["limitations"])


def test_a_pin_a_service_reports_cannot_be_typed(capsys: pytest.CaptureFixture[str]) -> None:
    arguments = ["--row", "A", "--job", "00000000-0000-0000-0000-000000000001", "--pin", "engine=v1"]
    with pytest.raises(SystemExit) as stopped:
        SCRIPT["main"](arguments, env={})
    assert stopped.value.code == 2
    assert "the engine reports its own version" in capsys.readouterr().err


# -- a row that fails ---------------------------------------------------------------------------------------


async def test_a_pending_cost_fails_and_says_which_session_waits(
    stack: Stack, capsys: pytest.CaptureFixture[str]
) -> None:
    job = await stack.image()
    code, record = await stack.collect(job)
    assert (code, record) == (1, None)
    out = capsys.readouterr().out
    assert f"job {job}: its cost is still pending" in out
    assert "attempt 1, <manifest-1> (matched, paid)" in out
    assert "POST /v1/costs/sync" in out
    assert "manifest-aa11" not in out


async def test_an_unbalanced_reconciliation_fails(stack: Stack, capsys: pytest.CaptureFixture[str]) -> None:
    job = await stack.image()
    await stack.charge("manifest-aa11")
    stack.manager.allocations[stack.allocation].spent += Decimal("0.5")  # Batteries is ahead of the sync
    code, record = await stack.collect(job)
    assert (code, record) == (1, None)
    out = capsys.readouterr().out
    assert "is not balanced" in out and "0.520063430140779057" in out and "0.020063430140779057" in out


async def test_a_reconciliation_the_provider_could_not_answer_fails(
    stack: Stack, capsys: pytest.CaptureFixture[str]
) -> None:
    job = await stack.image()
    await stack.charge("manifest-aa11")
    stack.wire.change["/v1/costs/reconciliation"] = lambda body: body | {
        "balanced": None, "provider_spent": None
    }  # fmt: skip
    code, record = await stack.collect(job)
    assert (code, record) == (1, None)
    assert "could not be checked" in capsys.readouterr().out


async def test_a_paid_job_left_out_of_the_row_fails(stack: Stack, capsys: pytest.CaptureFixture[str]) -> None:
    """The picture runner refuses a first paid request and charges for it (#285): a row that lists only the
    second job would understate what it cost."""
    await stack.image("manifest-aa11")
    await stack.charge("manifest-aa11")
    listed = await stack.image("manifest-bb22")
    await stack.charge("manifest-bb22")
    code, record = await stack.collect(listed)
    assert (code, record) == (1, None)
    assert "usage row row-1" in capsys.readouterr().out


async def test_an_app_with_one_unpriced_runner_beside_a_paid_one_passes(stack: Stack) -> None:
    """The catalog lists the unpriced runners as a group of their own (#297 review)."""
    job = await stack.image()
    await stack.charge("manifest-aa11")

    def with_an_unpriced_group(offerings: list[dict[str, Any]]) -> list[dict[str, Any]]:
        unpriced = {"rate_status": "missing", "rate_low": None, "rate_high": None, "stale": True}
        return [*offerings, offerings[0] | unpriced]

    stack.wire.change["/v1/offerings"] = with_an_unpriced_group
    code, record = await stack.collect(job)
    assert code == 0
    assert (len(record["outcomes"]["2_discover"]), len(record["outcomes"]["3_rate"])) == (2, 1)
    assert not [limit for limit in record["limitations"] if "stale" in limit]


async def test_an_app_with_no_rate_at_all_fails(stack: Stack, capsys: pytest.CaptureFixture[str]) -> None:
    job = await stack.image()
    await stack.charge("manifest-aa11")
    stack.wire.change["/v1/offerings"] = lambda listed: [listed[0] | {"rate_status": "missing"}]
    assert (await stack.collect(job))[0] == 1
    assert f"{APP} is offered with no rate the engine can pay" in capsys.readouterr().out


async def test_a_stale_rate_is_a_limitation(stack: Stack) -> None:
    job = await stack.image()
    await stack.charge("manifest-aa11")
    stack.wire.change["/v1/offerings"] = lambda listed: [item | {"stale": True} for item in listed]
    code, record = await stack.collect(job)
    assert code == 0 and f"the catalog's rate of {APP} was stale when it was read" in record["limitations"]


async def test_the_order_the_jobs_are_named_in_changes_nothing(stack: Stack) -> None:
    """Each job is asked about at its own time: one key at the first, and either of two at the second."""
    first = await stack.image("manifest-aa11")
    await stack.charge("manifest-aa11")
    stack.clock.advance(60)
    assert stack.engine.keys is not None
    await stack.engine.keys.issue(
        stack.admin, kind="actor", actor_id="alice", tenant_id="default", operation_ref="key-alice-2"
    )
    stack.clock.advance(60)
    second = await stack.image("manifest-bb22")
    await stack.charge("manifest-bb22")
    outcomes = []
    for order in ((first, second), (second, first)):
        code, record = await stack.collect(*order)
        assert code == 0
        outcomes.append(record["outcomes"])
        (stack.tmp_path / "records" / "A.json").unlink()
    assert outcomes[0] == outcomes[1]
    assert len(outcomes[0]["1_credential"]["key_ids"]) == 2
    [unclear] = [text for text in record["limitations"] if "keys at job" in text]
    assert f"held 2 keys at job {second}" in unclear


async def test_a_malformed_answer_is_not_repeated(stack: Stack, capsys: pytest.CaptureFixture[str]) -> None:
    job = await stack.image()
    await stack.charge("manifest-aa11")
    address = "https://orch.internal/secret-path"
    stack.wire.change["/v1/offerings"] = lambda listed: [item | {"observed_at": address} for item in listed]
    assert (await stack.collect(job))[0] == 1
    said = capsys.readouterr().out
    assert "an answer is not what the contract says (ValueError in discovered)" in said
    assert "orch.internal" not in said and "secret-path" not in said


async def test_rows_from_before_the_row_s_first_job_are_counted_and_not_blamed(stack: Stack) -> None:
    """A dry run on the same allocation is in the count, so a final run can be read on its own."""
    await stack.image("manifest-aa11")
    await stack.charge("manifest-aa11")
    stack.clock.advance(600)
    listed = await stack.image("manifest-bb22")
    await stack.charge("manifest-bb22")
    code, record = await stack.collect(listed, earlier=1)
    assert code == 0
    charge = record["outcomes"]["7_usage_and_charge"]
    assert [row["id"] for row in charge["usage_rows"]] == ["row-2"]
    assert charge["earlier_rows_on_the_allocation"] == {
        "fee_eth": "0.000000000012",
        "fee_usd": str(USD),
        "rows": 1,
    }
    assert record["spent_usd"] == str(USD)


async def test_fees_of_purged_jobs_are_in_the_reconciliation(
    stack: Stack, capsys: pytest.CaptureFixture[str]
) -> None:
    """ISS-35: retention took an earlier job of the allocation, and the provider still counts its fee."""
    await stack.image("manifest-aa11")
    await stack.charge("manifest-aa11")
    stack.clock.advance(3 * 86400)
    purged = await purge(stack.engine.store.engine, stack.clock.now(), jobs_days=1, usage_days=1)  # type: ignore[attr-defined]
    assert (purged.jobs_deleted, purged.usage_rows_deleted) == (1, 1)
    listed = await stack.image("manifest-bb22")
    await stack.charge("manifest-bb22")
    code, record = await stack.collect(listed, earlier=1)
    assert code == 0
    [reconciled] = record["outcomes"]["7_usage_and_charge"]["reconciliation"]
    assert reconciled["balanced"] is True
    assert (reconciled["purged"]["fee_usd"], reconciled["purged"]["rows"]) == (str(USD), 1)

    (stack.tmp_path / "records" / "A.json").unlink()  # a record is never written over
    stack.manager.allocations[stack.allocation].spent += Decimal("0.5")
    assert (await stack.collect(listed, earlier=1))[0] == 1
    assert "the engine accounts for $0.040126860281558114" in capsys.readouterr().out  # both jobs' fees


async def test_an_engine_that_cannot_say_what_was_purged_is_read_as_before(stack: Stack) -> None:
    """``null`` from a supplied store, and no such field from an engine before ISS-35."""
    job = await stack.image()
    await stack.charge("manifest-aa11")
    for change in (
        lambda body: body | {"purged": None},
        lambda body: {name: value for name, value in body.items() if name != "purged"},
    ):
        stack.wire.change["/v1/costs/reconciliation"] = change
        code, record = await stack.collect(job)
        [reconciled] = record["outcomes"]["7_usage_and_charge"]["reconciliation"]
        assert (code, reconciled["purged"]) == (0, None)
        (stack.tmp_path / "records" / "A.json").unlink()


async def test_a_row_of_the_listed_manifest_on_another_payment_session_fails(
    stack: Stack, capsys: pytest.CaptureFixture[str]
) -> None:
    job = await stack.image()
    await stack.charge("manifest-aa11")
    stranger = stack.row("manifest-aa11", session="session-of-another")
    stack.batteries.extra = [_item(stranger)]
    code, record = await stack.collect(job)
    assert (code, record) == (1, None)
    assert "usage row row-2" in capsys.readouterr().out


async def test_the_engine_s_fees_must_equal_the_provider_s_rows(
    stack: Stack, capsys: pytest.CaptureFixture[str]
) -> None:
    job = await stack.image()
    await stack.charge("manifest-aa11")
    more = stack.row("manifest-aa11", Decimal("0.01"))  # accounted, and not synced by the engine yet
    stack.batteries.extra = [_item(more)]
    code, record = await stack.collect(job)
    assert (code, record) == (1, None)
    out = capsys.readouterr().out
    assert "the engine counts 1 rows, $0.020063430140779057" in out
    assert "the provider lists 2, $0.030063430140779057" in out


async def test_a_charge_the_engine_attributes_to_nobody_fails(
    stack: Stack, capsys: pytest.CaptureFixture[str]
) -> None:
    """It balances, since reconciliation counts an unattributed charge, and it is older than the row: only
    the engine's own count of it says that a charge on this allocation is nobody's."""
    await stack.charge("manifest-of-no-job", Decimal("0.01"))
    stack.clock.advance(600)
    job = await stack.image()
    await stack.charge("manifest-aa11")
    assert await stack.collect(job) == (1, None)
    out = capsys.readouterr().out
    assert "1 usage rows ($0.01) have no matching session in the engine's records" in out
    assert "not balanced" not in out


async def test_jobs_of_two_actors_are_not_one_row(
    stack: Stack, bob: ActorContext, capsys: pytest.CaptureFixture[str]
) -> None:
    job = await stack.image()
    await stack.charge("manifest-aa11")
    await allot(stack.engine, bob)
    stack.transport.steps.append(ScriptedTransport.ok(manifest_ids=()))
    other = await stack.engine.jobs.run(bob, JobRequest(app=APP))
    assert await stack.collect(job, str(other.job.id)) == (1, None)
    assert "more than one actor's" in capsys.readouterr().out


async def test_a_rate_read_after_the_job_is_not_called_known_before_it(stack: Stack) -> None:
    job = await stack.image()
    await stack.charge("manifest-aa11")
    stack.clock.advance(60)
    await stack.engine.discovery.refresh()
    code, record = await stack.collect(job)  # no --catalog: the engine's offerings as they are now
    assert code == 0
    assert record["outcomes"]["3_rate"][0]["known_before_the_job"] is False
    assert any("was read after the job" in text for text in record["limitations"])


async def test_an_uncertain_job_fails(stack: Stack, capsys: pytest.CaptureFixture[str]) -> None:

    stack.transport.steps = [
        RunnerCallError("timeout", "no answer", payment_sent=True, payments=paid("manifest-aa11"))
    ]
    with pytest.raises(JobFailed) as failed:
        await stack.engine.jobs.run(stack.alice, JobRequest(app=APP))
    await stack.charge("manifest-aa11")
    code, record = await stack.collect(str(failed.value.job.id))
    assert (code, record) == (1, None)
    out = capsys.readouterr().out
    assert "is uncertain" in out and "no job of the row was delivered" in out


async def test_a_job_filed_under_the_wrong_row_fails(
    stack: Stack, capsys: pytest.CaptureFixture[str]
) -> None:
    job = await stack.image()
    await stack.charge("manifest-aa11")
    assert await stack.collect(job, row="C") == (1, None)
    assert "its mode is immediate, and the row's jobs are async" in capsys.readouterr().out
    stack.wire.change["/readyz"] = lambda body: body | {"role": "work"}
    assert await stack.collect(job) == (1, None)
    assert "the engine's role is work, and payment configuration 1 runs both" in capsys.readouterr().out


async def test_a_sign_in_row_refuses_an_actor_that_holds_an_engine_key(
    stack: Stack, capsys: pytest.CaptureFixture[str]
) -> None:
    job = await stack.image()
    await stack.charge("manifest-aa11")
    code, _ = await stack.collect(job, row="B")
    assert code == 1
    assert "holds an engine key" in capsys.readouterr().out
    key = next(k for k in await stack.engine.store.list_access_keys("default") if k.actor_id == "alice")
    assert stack.engine.keys is not None
    await stack.engine.keys.revoke(stack.admin, key.key_id)
    stack.clock.advance(1)
    later = await stack.image("manifest-bb22")  # signed in with a token: alice has no key any more
    await stack.charge("manifest-bb22")
    code, record = await stack.collect(later, row="B", earlier=1)
    assert code == 0
    assert record["outcomes"]["1_credential"] == {
        "kind": "access token of the identity provider", "issuer": None, "subject": "alice"
    }  # fmt: skip
    assert any("issuer" in text for text in record["limitations"])
    # with the MCP endpoint's document served, the issuer is what the engine says it is
    served = protected_resource(
        settings(
            auth="jwt,api_keys", jwt_issuer="https://login.example", jwt_audience="https://engine.example",
            jwt_jwks_url="https://login.example/jwks", jwt_tenant_id="default",
            mcp_resource="https://engine.example/mcp",
        )
    )  # fmt: skip
    assert served is not None
    stack.wire.change["/.well-known/oauth-protected-resource/mcp"] = lambda _: served
    (stack.tmp_path / "records" / "B.json").unlink()
    code, record = await stack.collect(later, row="B", earlier=1)
    assert (code, record["outcomes"]["1_credential"]["issuer"]) == (0, "https://login.example")


async def test_a_key_given_between_two_jobs_of_a_sign_in_row_fails(
    stack: Stack, capsys: pytest.CaptureFixture[str]
) -> None:
    """The first job was signed in, and the second can have been sent with the key (#297 review)."""
    assert stack.engine.keys is not None
    key = next(k for k in await stack.engine.store.list_access_keys("default") if k.actor_id == "alice")
    await stack.engine.keys.revoke(stack.admin, key.key_id)
    stack.clock.advance(1)
    first = await stack.image("manifest-aa11")
    await stack.charge("manifest-aa11")
    stack.clock.advance(1)
    issued = {"kind": "actor", "actor_id": "alice", "tenant_id": "default", "operation_ref": "key-between"}
    await stack.engine.keys.issue(stack.admin, **issued)
    stack.clock.advance(1)
    second = await stack.image("manifest-bb22")
    await stack.charge("manifest-bb22")
    code, _ = await stack.collect(first, second, row="B")
    said = capsys.readouterr().out
    assert code == 1
    assert f"holds an engine key at job {second}" in said and f"at job {first}" not in said


async def test_a_charge_from_just_before_the_row_is_not_passed_over(
    stack: Stack, capsys: pytest.CaptureFixture[str]
) -> None:
    """A paid job of the row that nobody listed looks like an earlier pass's, and its cost was in no sum."""
    await stack.image("manifest-aa11")
    await stack.charge("manifest-aa11")
    stack.clock.advance(60)
    listed = await stack.image("manifest-bb22")
    await stack.charge("manifest-bb22")
    for earlier in (0, 2):
        code, record = await stack.collect(listed, earlier=earlier)
        assert (code, record) == (1, None)
        assert f"has 1 usage rows (${USD}) from before" in capsys.readouterr().out


# -- what it may touch, and what it may say -----------------------------------------------------------------


async def test_only_get_requests_are_sent(stack: Stack) -> None:
    job = await stack.image()
    await stack.charge("manifest-aa11")
    assert (await stack.collect(job))[0] == 0
    assert {request.method for request in stack.wire.requests} == {"GET"}
    assert {request.method for request in stack.batteries.requests} == {"GET"}
    assert len(stack.batteries.requests) == 1 and len(stack.wire.requests) >= 8


async def test_a_credential_that_can_write_is_refused_before_anything_is_read(
    stack: Stack, capsys: pytest.CaptureFixture[str]
) -> None:
    job = await stack.image()
    assert stack.engine.keys is not None
    stack.auditor = (await stack.engine.keys.bootstrap_admin()).token or ""
    code, record = await stack.collect(job)
    assert (code, record) == (1, None)
    assert "LPB_EVIDENCE_TOKEN is a clearinghouse_admin credential" in capsys.readouterr().out
    assert [request.url.path for request in stack.wire.requests] == ["/v1/me"]
    assert stack.batteries.requests == []


async def test_no_token_manifest_or_tenant_is_in_the_record_or_on_the_screen(
    stack: Stack, capsys: pytest.CaptureFixture[str]
) -> None:
    job = await stack.image()
    await stack.charge("manifest-aa11")
    assert (await stack.collect(job))[0] == 0
    text = (stack.tmp_path / "records" / "A.json").read_text() + capsys.readouterr().out
    for secret in (stack.auditor, READ_TOKEN, "lpk_", "lpg_", "Bearer", '"manifest-aa11"', '"default"'):
        assert secret not in text, secret
    assert "https://" not in text  # no runner's address


@pytest.mark.parametrize(
    "command",
    [
        'curl -H "Authorization: Bearer lpk_Ab12.secretsecret" x',
        "curl -H 'Authorization: Bearer eyJhbGciOi.eyJzdWIi.c2ln' x",
        f"curl -H 'Livepeer-Clearinghouse-Token: {READ_TOKEN}' x",
        "curl -d client_id=rest-builder -d client_secret=secretsecret x",
        'curl -d client_secret="secretsecret" x',
        """curl --json '{"password": "secretsecret"}' x""",
    ],
    ids=["access key", "JWT", "the collector's own token", "client secret", "quoted secret", "password"],
)
async def test_a_command_that_holds_a_credential_is_refused_and_not_repeated(
    stack: Stack, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    job = await stack.image()
    await stack.charge("manifest-aa11")
    path = stack.tmp_path / "command.sh"
    path.write_text(command)
    code, record = await stack.collect(job, command=path)
    assert (code, record) == (1, None)
    out = capsys.readouterr().out
    assert "holds a credential" in out
    assert "secretsecret" not in out and "eyJ" not in out and READ_TOKEN not in out


async def test_a_command_that_names_variables_is_in_the_record_as_it_was_run(stack: Stack) -> None:
    """The record is searched again once it is JSON, where a quote has a backslash before it (#305 review)."""
    job = await stack.image()
    await stack.charge("manifest-aa11")
    command = (
        'curl -d client_id=rest-builder -d client_secret="$REST_BUILDER_CLIENT_SECRET" $TOKENS | jq -er .access_token\n'
        """curl -H "Authorization: Bearer $KEY" --json '{"password": "$PASSWORD"}' $ENGINE/v1/jobs\n"""
    )
    path = stack.tmp_path / "command.sh"
    path.write_text(command)
    code, record = await stack.collect(job, command=path)
    assert (code, record["command"]) == (0, command)


@pytest.mark.parametrize("text", ['client_secret="secretsecret"', '{"password": "secretsecret"}'])
def test_a_quoted_secret_is_found_in_text_and_in_json(text: str) -> None:
    for written in (text, json.dumps(text), json.dumps(json.dumps(text))):
        assert SCRIPT["holds_a_secret"](written, ()), written


async def test_a_record_is_never_written_over(stack: Stack, capsys: pytest.CaptureFixture[str]) -> None:
    job = await stack.image()
    await stack.charge("manifest-aa11")
    assert (await stack.collect(job))[0] == 0
    first = (stack.tmp_path / "records" / "A.json").read_bytes()
    code, _ = await stack.collect(job)
    assert code == 1 and "already exists" in capsys.readouterr().out
    assert (stack.tmp_path / "records" / "A.json").read_bytes() == first


# -- answers that are not the contract's --------------------------------------------------------------------


async def test_a_job_that_is_not_there_fails_with_the_engine_s_code(
    stack: Stack, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = "00000000-0000-0000-0000-000000000001"
    code, _ = await stack.collect(missing)
    assert code == 1
    assert f"GET /v1/jobs/{missing} answered 404 (not_found)" in capsys.readouterr().out


async def test_a_provider_that_refuses_or_never_ends_fails(
    stack: Stack, capsys: pytest.CaptureFixture[str]
) -> None:
    job = await stack.image()
    await stack.charge("manifest-aa11")
    stack.batteries.repeats_its_cursor = True
    assert (await stack.collect(job))[0] == 1
    assert "the usage cursor did not advance" in capsys.readouterr().out

    def down(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("batteries.internal:8081 refused")

    stack.batteries.handle = down  # type: ignore[method-assign]
    assert (await stack.collect(job))[0] == 1
    out = capsys.readouterr().out
    assert "Batteries did not answer GET /v1/usage (ConnectError)" in out and "internal" not in out


def test_without_addresses_it_says_which_are_missing(capsys: pytest.CaptureFixture[str]) -> None:
    job = ["--job", "00000000-0000-0000-0000-000000000001"]
    assert SCRIPT["main"](["--row", "A", *job], env={}) == 2
    said = capsys.readouterr().out
    assert "LPB_EVIDENCE_URL and LPB_EVIDENCE_TOKEN" in said
    assert SCRIPT["main"](["--row", "G", *job], env={}) == 2
    assert "LPB_EVIDENCE_DATABASE" in capsys.readouterr().out


def test_the_rows_cover_every_value_once_at_least() -> None:
    """The proposed matrix (docs/exec-plans/completed/iss-36-funded-matrix.md): seven rows, every value."""
    rows = SCRIPT["ROWS"]
    assert list(rows) == list("ABCDEFG")
    assert {row.mode for row in rows.values()} == {"immediate", "async", "session"}
    assert {row.interface for row in rows.values()} == {"REST", "MCP", "facade"}
    assert {row.integration for row in rows.values()} == {"service", "embedded"}
    assert {row.access for row in rows.values()} == {"key", "sign-in", "app"}
    assert {row.configuration for row in rows.values()} == {1, 2}


# -- configuration 2: a payment clearinghouse ---------------------------------------------------------------


@dataclass
class Second:
    house: Arrangement
    engine_auditor: str
    house_auditor: str
    job: str = ""  # row G's: one paid job of the application's embedded engine


@pytest.fixture
async def second(arrangement: Arrangement) -> Second:  # noqa: F811
    """The two engines of configuration 2, each with a read-only key for the collector."""
    house = arrangement
    body = {"kind": "auditor", "actor_id": "evidence", "operation_ref": "key-evidence"}
    mine = await house.work.post(
        "/v1/keys", json=body | {"tenant_id": house.one.id}, headers=house.enterprise_admin
    )
    theirs = await house.outside.post("/v1/clearinghouse/keys", json=body, headers=house.one.admin)
    assert (mine.status_code, theirs.status_code) == (201, 201), mine.text + theirs.text
    return Second(house, mine.json()["token"], theirs.json()["token"])


async def collect_second(second: Second, row: str, job: str, out: Path, **options: Any) -> int:
    house = second.house
    where = SCRIPT["Settings"](
        engine_url="http://engine", engine_token=second.engine_auditor,
        clearinghouse_url=house.public.url, clearinghouse_token=second.house_auditor,
    )  # fmt: skip
    run = SCRIPT["Run"](row=row, jobs=(UUID(job),), out=out, **options)
    code: int = await SCRIPT["run"](run, where, engine=house.work)
    return code


async def test_row_f_reads_the_tenant_s_usage_at_the_clearinghouse(
    second: Second, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    house = second.house
    job = await _paid_async_job(house)
    await charged(house, "m-1", "0.25")
    synced = await house.work.post("/v1/costs/sync", headers=house.enterprise_admin)
    assert synced.status_code == 200, synced.text
    before = len(house.public.seen)
    assert await collect_second(second, "F", job, tmp_path) == 0, capsys.readouterr().out
    record = json.loads((tmp_path / "F.json").read_text())
    reported = record["pins"]["reported"]
    assert (reported["engine"]["role"], reported["clearinghouse"]["role"]) == ("work", "clearinghouse")
    assert record["spent_usd"] == "0.25"
    assert house.one.id not in json.dumps(record) and "<tenant>" in json.dumps(record)
    # the clearinghouse was asked with the auditor's key, or by the enterprise's engine with its own
    asked = {
        path for path, authorization in house.crossed()[before:] if second.house_auditor in authorization
    }
    assert asked == {"/v1/me", "/readyz", "/v1/clearinghouse/usage"}


async def test_a_clearinghouse_key_of_another_tenant_is_refused(
    second: Second, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    house = second.house
    job = await _paid_async_job(house)
    body = {"kind": "auditor", "actor_id": "evidence", "operation_ref": "key-evidence"}
    other = await house.outside.post("/v1/clearinghouse/keys", json=body, headers=house.two.admin)
    second.house_auditor = other.json()["token"]
    assert await collect_second(second, "F", job, tmp_path) == 1
    out = capsys.readouterr().out
    assert "another tenant" in out and house.two.id not in out


async def _paid_async_job(house: Arrangement) -> str:

    body = {"app": FIXED_APP, "payload": {"prompt": "a lighthouse"}, "mode": "async"}
    queued = await house.work.post("/v1/jobs", json=body, headers=house.alice)
    assert queued.status_code == 202, queued.text
    await house.enterprise.jobs.worker.run_once()
    return str(queued.json()["id"])


# -- row G: an embedded engine, which serves no REST --------------------------------------------------------


@pytest.fixture
async def embedded(arrangement: Arrangement, tmp_path: Path) -> AsyncIterator[tuple[Second, Path]]:  # noqa: F811
    """An application's engine in its ``work`` role with its records in a file, as ChatLPT's are, after
    one paid job whose cost it has synced. The application keeps running while the collector reads."""

    house = arrangement
    path = tmp_path / "app data" / "livepeer-builder.db"
    path.parent.mkdir()
    values = EngineSettings.model_validate(
        {
            "role": "work", "database_url": f"sqlite+aiosqlite:///{path}", "log_json": False,
            "secret_key": generate_secret_key(), "clearinghouse_url": house.public.url,
            "clearinghouse_token": house.one.admin["Authorization"].removeprefix("Bearer "),
            "clearinghouse_tenant_id": house.one.id, "signer_url": house.net.url,
        }
    )  # fmt: skip
    engine = await BuilderEngine.create(values, supply=EngineSupply(secret_store=MemorySecretStore()))
    try:
        await engine.discovery.refresh()
        operator = ActorContext(actor_id="app", credential_kind="clearinghouse_admin")
        user = ActorContext(actor_id="user-1", tenant_id=house.one.id, permissions=frozenset({"jobs.run"}))
        held = await engine.payments.allot(
            operator,
            AllotRequest(
                tenant_id=house.one.id, actor_id="user-1", operation_ref="allot-user-1",
                amount=Money(amount=Decimal(1), currency="USD"),
            ),
        )  # fmt: skip
        result = await engine.jobs.run(user, JobRequest(app=FIXED_APP, payload={"n": 1}))
        house.alice_allocation = held.allocation_id  # what ``charged`` charges
        await charged(house, "m-1", "0.25")
        await engine.costs.sync_now(operator)
        body = {"kind": "auditor", "actor_id": "evidence", "operation_ref": "key-evidence"}
        key = await house.outside.post("/v1/clearinghouse/keys", json=body, headers=house.one.admin)
        yield Second(house, "", key.json()["token"], str(result.job.id)), path
    finally:
        await engine.stop()


async def _collect_g(second: Second, path: Path, out: Path, **options: Any) -> int:
    where = SCRIPT["Settings"](
        database=path, clearinghouse_url=second.house.public.url, clearinghouse_token=second.house_auditor
    )
    run = SCRIPT["Run"](row="G", jobs=(UUID(second.job),), out=out, **options)
    code: int = await SCRIPT["run"](run, where)
    return code


async def test_row_g_reads_a_copy_of_the_embedded_engine_s_database(
    embedded: tuple[Second, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    second, path = embedded
    house, before = second.house, len(second.house.public.seen)
    kept = {file.name: file.read_bytes() for file in path.parent.iterdir()}
    catalog = tmp_path / "catalog.json"
    catalog.write_text(
        json.dumps([o.model_dump(mode="json") for o in house.enterprise.discovery.offerings()])
    )
    code = await _collect_g(second, path, tmp_path / "out", catalog=catalog)
    assert code == 0, capsys.readouterr().out
    record = json.loads((tmp_path / "out" / "G.json").read_text())
    assert record["outcomes"]["1_credential"] == {
        "kind": "the application's own sign-in",
        "actor_id": "user-1",
    }
    assert record["spent_usd"] == "0.25" and record["pins"]["reported"]["sdk"]
    # the application's database is as it was, and nothing but the read-only key went out
    assert {file.name: file.read_bytes() for file in path.parent.iterdir() if file.suffix == ".db"} == {
        name: content for name, content in kept.items() if name.endswith(".db")
    }
    assert {authorization for _, authorization in house.crossed()[before:]} == {
        f"Bearer {second.house_auditor}"
    }


async def test_row_g_refuses_a_database_of_another_release(
    embedded: tuple[Second, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    second, path = embedded
    old = tmp_path / "old.db"
    with sqlite3.connect(path) as source, sqlite3.connect(old) as copy:
        source.backup(copy)
        copy.execute("UPDATE lpb_alembic_version SET version_num = '0001'")
    assert await _collect_g(second, old, tmp_path / "out") == 1
    assert "schema revision 0001" in capsys.readouterr().out
    assert await _collect_g(second, tmp_path / "nothing.db", tmp_path / "out") == 1
    assert "cannot be read" in capsys.readouterr().out
    assert not (tmp_path / "nothing.db").exists()


async def test_row_g_says_in_words_that_its_copy_cannot_be_opened(
    embedded: tuple[Second, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Settings the copy's engine refuses end the run as any check does, and are not repeated."""
    second, path = embedded
    url = "http://house.invalid/secret-path"
    where = SCRIPT["Settings"](database=path, clearinghouse_url=url, clearinghouse_token=second.house_auditor)
    run = SCRIPT["Run"](row="G", jobs=(UUID(second.job),), out=tmp_path / "out")
    async with httpx.AsyncClient(base_url=second.house.public.url) as house:
        assert await SCRIPT["run"](run, where, provider=house) == 1
    said = capsys.readouterr().out
    assert "the embedded engine's copy cannot be opened (ValidationError)" in said
    assert "secret-path" not in said and second.house_auditor not in said


def test_times_are_read_in_both_shapes() -> None:
    """Batteries states a time in milliseconds and the clearinghouse in ISO 8601: one instant."""
    read = SCRIPT["provider_row"]
    base = {"id": "r", "status": "applied", "computed_fee_usd": "[error]", "computed_fee_eth": ""}
    one = read(base | {"created_at_ms": 1_760_000_000_000})
    two = read(base | {"created_at": "2025-10-09T08:53:20Z"})
    assert one.created_at == two.created_at == datetime.fromisoformat("2025-10-09T08:53:20+00:00")
    assert one.fee_usd is None and one.fee_eth is None


def test_the_tenant_s_id_is_taken_out_of_every_text_of_the_record() -> None:
    """An operation_ref or the command may hold it. Batteries' grant ids are 22 characters."""
    tenant = "AaJbtc4wcQ-nAgJiQxRbHw"
    record = {"command": f"curl $E/tenants/{tenant}/x", "outcomes": [{"ref": f"allot:{tenant}", "n": 1}]}
    assert SCRIPT["redacted"](record, tenant) == {
        "command": "curl $E/tenants/<tenant>/x",
        "outcomes": [{"ref": "allot:<tenant>", "n": 1}],
    }
