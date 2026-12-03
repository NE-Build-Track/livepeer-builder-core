"""ISS-29: the M3 journey keeps working over REST (builder-core-console docs/product-specs/m3-journey.md).

The seven outcomes the reference application showed in M3, each by the calls that serve it today: the
admin routes moved under ``/v1/keys`` and ``/v1/clearinghouse`` with ISS-31 (#163, #164), and those moves
are listed in docs/contracts/rest.md#breaking-changes. Each step pins its status and the members a client
reads, so a change that would break the journey fails here, and ``check_api_compat.py`` (ISS-29, slice 5)
guards the same answers against the release spec.
"""

from collections.abc import AsyncIterator

import httpx
import pytest

from livepeer_builder.contracts import ActorContext
from livepeer_builder.http import create_app
from livepeer_builder.runtime import BuilderEngine
from livepeer_builder.testing import ScriptedStreamTransport, ScriptedTransport, StreamScript
from tests.conftest import EngineFactory

APP = "example/echo"
ALLOCATION = "/v1/clearinghouse/tenants/default/actors/alice/allocation"


@pytest.fixture
async def journey(
    make_engine: EngineFactory,
) -> AsyncIterator[tuple[httpx.AsyncClient, BuilderEngine, dict[str, str]]]:
    engine = await make_engine()
    assert engine.keys is not None
    admin = await engine.keys.bootstrap_admin()
    app = create_app(engine, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        yield client, engine, {"Authorization": f"Bearer {admin.token}"}


async def test_the_seven_outcomes_of_the_m3_journey_over_rest(
    journey: tuple[httpx.AsyncClient, BuilderEngine, dict[str, str]], transport: ScriptedStreamTransport
) -> None:
    client, _engine, admin = journey

    # 1. Obtain one credential: an admin issues an actor key, and the builder signs in with it.
    issued = await client.post(
        "/v1/keys",
        json={"kind": "actor", "tenant_id": "default", "actor_id": "alice", "operation_ref": "journey-key"},
        headers=admin,
    )
    assert issued.status_code == 201, issued.text
    alice = {"Authorization": f"Bearer {issued.json()['token']}"}
    assert {"key", "token"} <= set(issued.json()) and {"key_id", "kind", "actor_id"} <= set(
        issued.json()["key"]
    )
    assert (await client.get("/v1/jobs", headers=alice)).json() == []

    # 6 (first, as an admin does it before any paid job). Pay without holding crypto: alice's allocation.
    allotted = await client.post(
        ALLOCATION,
        json={"amount": {"amount": "5", "currency": "USD"}, "operation_ref": "journey-allot"},
        headers=admin,
    )
    assert allotted.status_code == 201, allotted.text
    assert {"allocation_id", "actor_id", "status"} <= set(allotted.json())

    # 2. Discover capabilities, and 3. understand the expected rate: the public catalog.
    offerings = await client.get("/v1/offerings")
    assert offerings.status_code == 200
    (offering,) = [item for item in offerings.json() if item["app"] == APP]
    assert {"app", "runner_count", "ready_count"} <= set(offering)

    # 4. Invoke a capability: a stream, then an immediate job.
    transport.opens = [StreamScript(events=[b"data: hello\n\n"])]
    streamed = await client.post(
        "/v1/jobs?stream=true", json={"app": APP, "operation_ref": "journey-chat"}, headers=alice
    )
    assert (streamed.status_code, streamed.text) == (200, "data: hello\n\n")
    transport.steps = [ScriptedTransport.ok(b'{"image": "..."}')]
    ran = await client.post("/v1/jobs", json={"app": APP, "operation_ref": "journey-image"}, headers=alice)
    assert (ran.status_code, ran.json()) == (200, {"image": "..."})
    job_id = ran.headers["Livepeer-Job-Id"]

    # 5. Receive a result or an understandable failure: the job record.
    job = await client.get(f"/v1/jobs/{job_id}", headers=alice)
    assert job.status_code == 200
    assert (job.json()["state"], job.json()["operation_ref"], len(job.json()["attempts"])) == (
        "succeeded",
        "journey-image",
        1,
    )
    assert {"category", "recovery"} <= set(job.json())  # ISS-28: null for a job that succeeded

    # 7. See usage and the resulting charge.
    cost = await client.get(f"/v1/jobs/{job_id}/cost", headers=alice)
    assert cost.status_code == 200 and cost.json()["job_id"] == job_id
    assert {"status", "fees", "attempts", "billable"} <= set(cost.json())
    summary = await client.get("/v1/costs/summary", headers=alice)
    assert summary.status_code == 200 and "jobs_with_cost" in summary.json()
    allowance = await client.get("/v1/allowance", headers=alice)
    assert allowance.status_code == 200 and {"granted", "spent"} <= set(allowance.json())


async def test_the_journey_needs_its_allocation(
    journey: tuple[httpx.AsyncClient, BuilderEngine, dict[str, str]], transport: ScriptedStreamTransport
) -> None:
    """Outcome 6's other side: an actor nobody allotted gets a failure that says why, and pays nothing."""
    client, engine, _admin = journey
    assert engine.keys is not None
    operator = ActorContext(actor_id="operator", credential_kind="clearinghouse_admin")
    bob = await engine.keys.issue(operator, kind="actor", actor_id="bob", operation_ref="journey-bob")
    refused = await client.post(
        "/v1/jobs", json={"app": APP}, headers={"Authorization": f"Bearer {bob.token}"}
    )
    assert refused.status_code == 402
    assert refused.json()["job"]["failure"]["kind"] == "not_provisioned"
    assert transport.calls == []
