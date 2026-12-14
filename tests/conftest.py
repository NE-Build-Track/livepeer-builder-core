"""Shared fixtures: a real SQLite store, a fixed clock, fakes, and an engine factory."""

import asyncio
import contextlib
import gc
import sqlite3
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
from livepeer_gateway.remote_signer import get_signer_info

from livepeer_builder import BuilderEngine, EngineSettings, EngineSupply
from livepeer_builder.contracts import ActorContext, AllotRequest, Money, Runner
from livepeer_builder.store import SqlStore
from livepeer_builder.testing import (
    FakeAllocationManager,
    FakeUsageSource,
    FixedClock,
    ScriptedStreamTransport,
    runner,
)
from livepeer_builder.testing import make_engine as make_shared_engine
from livepeer_builder.testing.engine import overlay

MEMORY_URL = "sqlite+aiosqlite:///:memory:"


def settings(**values: object) -> EngineSettings:
    """An engine that can start in a test: a memory database and a discovery address nothing reads."""
    return EngineSettings.model_validate(
        {
            "database_url": MEMORY_URL,
            "log_json": False,
            "discovery_url": "http://127.0.0.1:9/discovery",
            **values,
        }
    )


@pytest.fixture(autouse=True)
def no_collection_inside_a_test() -> Iterator[None]:
    """Many tests measure real time in tenths of a second (stream deadlines, call timings, the engine's
    loops), and a full garbage collection stops the process for longer: 0.3 s and more late in the suite,
    about fifty times a run. One that fell inside a deadline failed the test, on whichever commit happened
    to put one there. The collector is off while any test runs, its fixtures included, and on between
    tests, where what the test made is collected."""
    gc.disable()
    try:
        yield
    finally:
        gc.enable()


@pytest.fixture(autouse=True)
def no_signer_identity_from_an_earlier_test() -> None:
    """The payment SDK remembers a signer's identity per URL for the life of the process. A test's fake
    signer listens on a port the system picks, and when that is a port an earlier test's signer had, the
    SDK does not ask who the signer is: a test that lists the calls it expects then fails, about once in
    some dozens of runs. Every test starts with nothing remembered."""
    get_signer_info.cache_clear()  # type: ignore[attr-defined]


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock()


async def _migrated_schema() -> str:
    """Migrate one file to head, checkpoint its WAL, and return the ``iterdump()``.

    The script is the tables, the indexes and the ``lpb_alembic_version`` row. A worker keeps that
    text and replays it; the file itself is not the database the tests use.
    """
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "template.db"
        opened = await SqlStore.connect(f"sqlite+aiosqlite:///{path}")
        await opened.close()
        with sqlite3.connect(path) as connection:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            script = "\n".join(connection.iterdump())
    if 'INSERT INTO "lpb_alembic_version"' not in script:
        raise RuntimeError("the schema template has no lpb_alembic_version row")
    return script


async def _load_schema(opened: SqlStore, script: str) -> None:
    """Run ``script`` on the connection ``opened`` already holds."""
    async with opened.engine.connect() as conn:
        raw = await conn.get_raw_connection()
        driver = raw.driver_connection
        if not isinstance(driver, aiosqlite.Connection):
            raise RuntimeError("the memory store is not an aiosqlite connection")
        await driver.executescript(script)
        await conn.commit()


@pytest.fixture(scope="session")
def migrated_schema() -> str:
    """The head schema, migrated once per worker."""
    return asyncio.run(_migrated_schema())


@pytest.fixture
async def store(migrated_schema: str) -> AsyncIterator[SqlStore]:
    """An empty migrated database on the one connection a ``:memory:`` store keeps.

    Alembic ran in ``migrated_schema``. This opens with ``migrate=False`` and applies that script, then
    closes the store as before. A file copy would not be that single connection.
    """
    opened = await SqlStore.connect(MEMORY_URL, migrate=False)
    await _load_schema(opened, migrated_schema)
    yield opened
    await opened.close()


@pytest.fixture
def transport() -> ScriptedStreamTransport:
    return ScriptedStreamTransport()


@pytest.fixture
def manager() -> FakeAllocationManager:
    """The payment provider, holding a grant for the tenant ``default``: a tenant's id is its grant's
    id (D83), so an actor is allotted from the grant its tenant names. A test with another tenant adds
    that grant (``add_grant``) or onboards the tenant."""
    provider = FakeAllocationManager()
    provider.add_grant("default")
    return provider


@pytest.fixture
def usage() -> FakeUsageSource:
    return FakeUsageSource()


@pytest.fixture
def admin() -> ActorContext:
    return ActorContext(actor_id="operator", credential_kind="clearinghouse_admin")


@pytest.fixture
def alice() -> ActorContext:
    return ActorContext(
        actor_id="alice", permissions=frozenset({"discover", "jobs.run", "jobs.read", "costs.read"})
    )


@pytest.fixture
def bob() -> ActorContext:
    return ActorContext(
        actor_id="bob", permissions=frozenset({"discover", "jobs.run", "jobs.read", "costs.read"})
    )


EngineFactory = Callable[..., Awaitable[BuilderEngine]]


async def allot(engine: BuilderEngine, *actors: ActorContext) -> None:
    """Give each actor an allocation of 5 USD, as an admin does. A job needs one: an actor with no
    allocation fails ``not_provisioned`` before any payment, and there is no shared key."""
    operator = ActorContext(actor_id="operator", credential_kind="clearinghouse_admin")
    provider = engine.payments._manager  # the fake provider under this engine
    for actor in actors:
        # A tenant's id is its grant's id (D83): the provider holds a grant for each actor's tenant.
        if isinstance(provider, FakeAllocationManager) and actor.tenant_id not in provider.held:
            provider.add_grant(actor.tenant_id)
        request = AllotRequest(
            operation_ref=f"allot:{actor.tenant_id}:{actor.actor_id}",
            tenant_id=actor.tenant_id,
            actor_id=actor.actor_id,
            amount=Money(amount=Decimal(5), currency="USD"),
        )
        await engine.payments.allot(operator, request)


@pytest.fixture
async def make_engine(
    store: SqlStore,
    clock: FixedClock,
    transport: ScriptedStreamTransport,
    manager: FakeAllocationManager,
    usage: FakeUsageSource,
) -> AsyncIterator[EngineFactory]:
    """Builds engines with livepeer_builder.testing.make_engine over this test's shared fakes."""
    async with contextlib.AsyncExitStack() as engines:

        async def factory(
            runners: tuple[Runner, ...] = (runner(),), *, supply: EngineSupply | None = None, **settings: Any
        ) -> BuilderEngine:
            shared = EngineSupply(
                store=store,
                clock=clock,
                transport=transport,
                allocation_manager=manager,
                grants_manager=manager,
                usage_source=usage,
            )
            built = make_shared_engine(runners=runners, supply=overlay(shared, supply), **settings)
            return await engines.enter_async_context(built)

        yield factory
