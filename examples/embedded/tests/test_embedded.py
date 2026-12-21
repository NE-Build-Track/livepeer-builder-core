"""The embedded example runs a real engine through the public API only."""

import dataclasses
from decimal import Decimal

import pytest
from embedded_example import (
    DIRECTORY,
    SECRET,
    AuditedVaultSecretStore,
    enterprise_decorations,
    enterprise_supply,
    sign,
)

from livepeer_builder import (
    AccessDenied,
    ActorContext,
    AllotRequest,
    AuthRequest,
    EngineSupply,
    JobRequest,
    Money,
    NotAuthenticated,
    NotFound,
    Operation,
)
from livepeer_builder.testing import FakeAllocationManager, FixedClock, ScriptedTransport, make_engine, runner


def priced(url: str, price: str, orchestrator: str = "https://orch.example") -> object:
    return runner(url=url, price=price).model_copy(update={"orchestrator_url": orchestrator})


def sso(user: str, tenant: str = "acme", signature: str | None = None) -> AuthRequest:
    team = DIRECTORY.get(user, "")
    return AuthRequest(
        method="POST",
        path="/v1/jobs",
        headers={
            "x-sso-user": user,
            "x-sso-tenant": tenant,
            "x-sso-team": team,
            "x-sso-signature": signature if signature is not None else sign(SECRET, user, tenant, team),
        },
    )


@pytest.fixture
async def enterprise_engine():  # type: ignore[no-untyped-def]
    transport = ScriptedTransport()
    vault = AuditedVaultSecretStore()
    manager = FakeAllocationManager()
    manager.add_grant("acme")  # the enterprise's tenant: its id is its grant's id (D83)
    supply = dataclasses.replace(
        enterprise_supply(SECRET),
        secret_store=vault,
        clock=FixedClock(),
        transport=transport,
        allocation_manager=manager,
        grants_manager=manager,
    )
    listed = (
        priced("https://orch.example/expensive", "0.50"),
        priced("https://orch.example/cheap", "0.10"),
        priced("https://rogue.example/unapproved", "0.01", orchestrator="https://rogue.example"),
    )
    async with make_engine(runners=listed, supply=supply, decorate=enterprise_decorations) as engine:
        yield engine, vault, transport


async def test_enterprise_build_runs_without_core_patches(enterprise_engine) -> None:  # type: ignore[no-untyped-def]
    engine, vault, transport = enterprise_engine
    admin = ActorContext(actor_id="ops", credential_kind="clearinghouse_admin")

    alice = await engine.authenticator.authenticate(sso("alice"))
    assert alice is not None and (alice.actor_id, alice.tenant_id) == ("alice", "acme")
    with pytest.raises(NotAuthenticated):
        await engine.authenticator.authenticate(sso("alice", signature="forged"))

    allotted = await engine.payments.allot(
        admin,
        AllotRequest(
            operation_ref="allot:acme:alice",
            tenant_id="acme",
            actor_id="alice",
            amount=Money(amount=Decimal(5), currency="USD"),
        ),
    )
    assert vault.audit[0] == ("put", "lpg/acme/alice")  # the payment key went to the enterprise vault
    assert allotted.secret_ref.ref.startswith("vault:lpg/acme/alice/")  # under a reference of its own

    transport.steps = [ScriptedTransport.ok()]
    result = await engine.jobs.run(alice, JobRequest(app="example/echo"))
    assert (
        transport.calls[0][0] == "https://orch.example/cheap"
    )  # price-aware routing; the unapproved runner never appears
    assert ("get", allotted.secret_ref.ref) in vault.audit

    bob = await engine.authenticator.authenticate(sso("bob"))
    carol = await engine.authenticator.authenticate(sso("carol"))
    assert bob is not None and carol is not None
    assert (await engine.jobs.get(bob, result.job.id)).id == result.job.id  # teammate can read
    with pytest.raises(NotFound):
        await engine.jobs.get(carol, result.job.id)  # other team: invisible
    with pytest.raises(AccessDenied):
        await engine.payments.allot(
            bob,
            AllotRequest(
                operation_ref="allot:acme:bob",
                tenant_id="acme",
                actor_id="bob",
                amount=Money(amount=Decimal(1), currency="USD"),
            ),
        )  # admin rules still come from the default policy


async def test_a_signature_holds_for_one_split_of_the_fields_only(enterprise_engine) -> None:  # type: ignore[no-untyped-def]
    """The SSO proxy signed (user "eve", tenant "acme|evil"). The same text split another way, user
    "eve|acme" in tenant "evil", is another identity and has another signature."""
    engine, _, _ = enterprise_engine
    assert sign(SECRET, "a|b", "c", "d") != sign(SECRET, "a", "b|c", "d")
    signed = sign(SECRET, "eve", "acme|evil", "")
    resplit = AuthRequest(
        method="GET",
        path="/v1/jobs",
        headers={
            "x-sso-user": "eve|acme",
            "x-sso-tenant": "evil",
            "x-sso-team": "",
            "x-sso-signature": signed,
        },
    )
    with pytest.raises(NotAuthenticated):
        await engine.authenticator.authenticate(resplit)


async def test_actors_the_directory_does_not_list_are_nobody_s_teammates(enterprise_engine) -> None:  # type: ignore[no-untyped-def]
    """Two API-key actors are in no team: neither reads the other's jobs or costs, as by default."""
    engine, _, transport = enterprise_engine
    admin = ActorContext(actor_id="ops", credential_kind="clearinghouse_admin")
    reads = frozenset({Operation.JOBS_RUN, Operation.JOBS_READ, Operation.COSTS_READ})
    dave, erin = (
        ActorContext(actor_id=name, tenant_id="acme", permissions=reads) for name in ("dave", "erin")
    )
    assert "dave" not in DIRECTORY and "erin" not in DIRECTORY
    amount = Money(amount=Decimal(5), currency="USD")
    await engine.payments.allot(
        admin, AllotRequest(operation_ref="allot:acme:dave", tenant_id="acme", actor_id="dave", amount=amount)
    )
    transport.steps = [ScriptedTransport.ok()]
    result = await engine.jobs.run(dave, JobRequest(app="example/echo"))
    assert (await engine.jobs.get(dave, result.job.id)).id == result.job.id
    with pytest.raises(NotFound):
        await engine.jobs.get(erin, result.job.id)
    with pytest.raises(NotFound):
        await engine.costs.for_job(erin, result.job.id)
    assert [job.id for job in await engine.jobs.list_jobs(erin)] == []


async def test_offerings_respect_the_allow_list(enterprise_engine) -> None:  # type: ignore[no-untyped-def]
    engine, _, _ = enterprise_engine
    alice = await engine.authenticator.authenticate(sso("alice"))
    runners = engine.discovery.runners(alice, "example/echo")
    assert {item.url for item in runners} == {"https://orch.example/expensive", "https://orch.example/cheap"}


def test_an_empty_sso_secret_stops_the_supply() -> None:
    """``SSO_SHARED_SECRET=`` reads as ``b""``, a key anyone can sign with (review of #336)."""
    with pytest.raises(ValueError, match="secret is empty"):
        enterprise_supply(b"")


def test_the_example_supply_is_built_from_the_public_types() -> None:
    supply = enterprise_supply(SECRET)
    assert isinstance(supply, EngineSupply)
    assert supply.secret_store is not None
