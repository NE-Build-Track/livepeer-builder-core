"""A list's ``limit`` is held to REST's bound in-process too (``services/paging.page_limit``).

REST refuses a ``limit`` outside its bound with 422 before the facade is called. An embedded caller reached
the store with any: 0 was an empty page, which a caller that pages until a short page never left (the
commerce fixture's ``page[-1]``, review of #106), and SQLite reads a negative one as no limit at all.
"""

import pytest

from livepeer_builder import EngineSupply
from livepeer_builder.contracts import ActorContext
from livepeer_builder.contracts.paging import MOST_ACTORS, MOST_COSTS, MOST_JOBS, MOST_USAGE_ROWS
from livepeer_builder.errors import AccessDenied, InvalidRequest
from livepeer_builder.runtime import BuilderEngine
from livepeer_builder.services.paging import page_limit
from livepeer_builder.services.policy import DefaultPolicy
from livepeer_builder.services.tenant_usage import TenantUsage
from livepeer_builder.testing import FakeEngine, FakeUsageSource, MemorySecretStore, ScriptedReservations
from tests.conftest import EngineFactory
from tests.unit.test_sessions import ALICE, persistent

OPERATOR = ActorContext(actor_id="operator", credential_kind="clearinghouse_admin")


def outside(most: int) -> list[int]:
    return [0, -1, most + 1]


@pytest.fixture
async def engine(make_engine: EngineFactory) -> BuilderEngine:
    supply = EngineSupply(transport=ScriptedReservations(), secret_store=MemorySecretStore())
    return await make_engine((persistent(),), supply=supply)


def test_a_limit_from_1_to_the_bound_is_taken() -> None:
    assert (page_limit(1, 25), page_limit(25, 25)) == (1, 25)
    for limit in outside(25):
        with pytest.raises(InvalidRequest, match="limit is from 1 to 25"):
            page_limit(limit, 25)


@pytest.mark.parametrize("limit", outside(MOST_JOBS))
async def test_the_jobs_and_sessions_lists_refuse_a_limit_rest_refuses(
    engine: BuilderEngine, limit: int
) -> None:
    with pytest.raises(InvalidRequest, match=f"limit is from 1 to {MOST_JOBS}"):
        await engine.jobs.list_jobs(ALICE, limit=limit)
    with pytest.raises(InvalidRequest, match=f"limit is from 1 to {MOST_JOBS}"):
        await engine.sessions.list_sessions(ALICE, limit=limit)
    assert list(await engine.jobs.list_jobs(ALICE, limit=MOST_JOBS)) == []


@pytest.mark.parametrize("limit", outside(MOST_COSTS))
async def test_the_cost_projections_refuse_a_limit_rest_refuses(engine: BuilderEngine, limit: int) -> None:
    with pytest.raises(InvalidRequest, match=f"limit is from 1 to {MOST_COSTS}"):
        await engine.costs.recent(ALICE, limit=limit)


@pytest.mark.parametrize("limit", outside(MOST_ACTORS))
async def test_the_actors_list_refuses_a_limit_rest_refuses(engine: BuilderEngine, limit: int) -> None:
    with pytest.raises(InvalidRequest, match=f"limit is from 1 to {MOST_ACTORS}"):
        await engine.payments.list_actors(OPERATOR, limit=limit)


@pytest.mark.parametrize("limit", outside(MOST_USAGE_ROWS))
async def test_a_tenants_usage_page_refuses_a_limit_rest_refuses(limit: int) -> None:
    usage = TenantUsage(FakeUsageSource(), DefaultPolicy())
    with pytest.raises(InvalidRequest, match=f"limit is from 1 to {MOST_USAGE_ROWS}"):
        await usage.page(OPERATOR, "acme", limit=limit)


async def test_a_permission_is_checked_before_the_limit() -> None:
    """D44: a caller with no right to the list learns nothing, not even that its limit is wrong."""
    nobody = ActorContext(actor_id="nobody", permissions=frozenset())
    usage = TenantUsage(FakeUsageSource(), DefaultPolicy())
    with pytest.raises(AccessDenied):
        await usage.page(nobody, "acme", limit=0)


@pytest.mark.parametrize("limit", outside(MOST_JOBS))
async def test_the_fake_engine_refuses_the_same_limits(limit: int) -> None:
    fake = FakeEngine()
    with pytest.raises(InvalidRequest, match=f"limit is from 1 to {MOST_JOBS}"):
        await fake.jobs.list_jobs(ALICE, limit=limit)
    with pytest.raises(InvalidRequest, match=f"limit is from 1 to {MOST_JOBS}"):
        await fake.sessions.list_sessions(ALICE, limit=limit)


NOT_WHOLE: list[object] = [1.5, 2.0, True, "5", None]


@pytest.mark.parametrize("limit", NOT_WHOLE, ids=repr)
async def test_a_limit_that_is_no_whole_number_is_refused_as_rest_refuses_it(
    engine: BuilderEngine, limit: object
) -> None:
    """Review of #106: ``1.5`` is from 1 to the bound, so it passed and reached the fake's slice as a
    ``TypeError`` and a store's ``LIMIT`` as whatever its database makes of it. REST refuses it before the
    facade is called, and ``True``, which counts as 1, with it."""
    given: int = limit  # type: ignore[assignment]  # what a caller without a type checker passes
    with pytest.raises(InvalidRequest, match="limit is a whole number from 1 to 25"):
        page_limit(given, 25)
    fake = FakeEngine()
    for listing in (
        engine.jobs.list_jobs(ALICE, limit=given),
        engine.sessions.list_sessions(ALICE, limit=given),
        engine.costs.recent(ALICE, limit=given),
        engine.payments.list_actors(OPERATOR, limit=given),
        fake.jobs.list_jobs(ALICE, limit=given),
        fake.sessions.list_sessions(ALICE, limit=given),
    ):
        with pytest.raises(InvalidRequest, match="limit is a whole number from 1 to"):
            await listing
