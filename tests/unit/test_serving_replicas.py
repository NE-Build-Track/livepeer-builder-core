"""``LPB_OWNS_WORK=false``: a serving replica beside one owning engine.

One database, one owner and any number of replicas (docs/design-docs/2026-12-30-serving-replicas.md).
The owner is what every deployment was before the setting: it resolves interrupted jobs at start, runs
cost sync, retention and the async worker, and holds the live sessions. A replica serves the routes of
its role over the same database, but resolves nothing, runs no loop but discovery, and builds no
``SessionService``: a watcher, an idle clock and an in-flight count live in one process, so a session
belongs to the engine that opened it.

The default (``owns_work=True``) is every existing deployment: these tests pin that a replica is a
choice, and that the choice changes exactly the ownership machinery and nothing else.
"""

import asyncio
from collections.abc import AsyncIterator

import pytest

from livepeer_builder import EngineSupply
from livepeer_builder.contracts import ActorContext, SessionRequest
from livepeer_builder.errors import NotImplementedInMilestone
from livepeer_builder.services.reserved import ReservedSessions
from livepeer_builder.services.sessions import SessionService
from livepeer_builder.testing import ScriptedReservation, ScriptedReservations
from tests.conftest import EngineFactory
from tests.unit.test_roles import LOOPS, running_loops


@pytest.fixture
async def no_loop_left() -> AsyncIterator[None]:
    yield
    assert running_loops() == set()


async def test_an_engine_that_owns_work_starts_everything_it_started_before(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch, no_loop_left: None
) -> None:
    """The default is ownership: recovery runs and all four loops start, as before the setting existed."""
    engine = await make_engine(retention_jobs_days=30, retention_interval_s=3600)
    recovered: list[bool] = []

    async def recover() -> int:
        recovered.append(True)
        return 0

    monkeypatch.setattr(engine.jobs, "recover_interrupted", recover)
    await engine.start()
    try:
        await asyncio.sleep(0.05)
        assert running_loops() == LOOPS
        assert recovered
    finally:
        await engine.stop()


async def test_an_owner_holds_sessions_when_its_transport_reserves(
    make_engine: EngineFactory,
) -> None:
    """The owner builds the ``SessionService`` exactly when it did before: it runs jobs, its transport
    reserves persistent runners and its store keeps sessions (``runtime/session_parts.py``)."""
    engine = await make_engine(
        supply=EngineSupply(transport=ScriptedReservations(reservations=[ScriptedReservation()]))
    )
    assert isinstance(engine.sessions, SessionService)


async def test_a_serving_replica_runs_discovery_alone_and_resolves_nothing(
    make_engine: EngineFactory, monkeypatch: pytest.MonkeyPatch, no_loop_left: None
) -> None:
    """The owner's jobs are the owner's to resolve, and two engines resolving one database's are the
    race T44 names. The replica still reads discovery and checks the schema, and it still serves."""
    engine = await make_engine(owns_work=False, retention_jobs_days=30, retention_interval_s=3600)
    recovered: list[bool] = []

    async def recover() -> int:
        recovered.append(True)
        return 0

    monkeypatch.setattr(engine.jobs, "recover_interrupted", recover)
    await engine.start()
    try:
        await asyncio.sleep(0.05)
        assert running_loops() == {"lpb-discovery"}
        assert not recovered
        assert engine.health().ready  # it read discovery, so it can serve
    finally:
        await engine.stop()


async def test_a_serving_replica_holds_no_session(make_engine: EngineFactory, alice: ActorContext) -> None:
    """A session's watcher, idle clock and in-flight count are process state. The replica builds no
    ``SessionService`` even with a transport that reserves and a store that keeps sessions, so its
    session routes answer the placeholder's loud 501, after the permission, as a clearinghouse's do —
    and no session row is written beside the owner's."""
    engine = await make_engine(
        owns_work=False,
        supply=EngineSupply(transport=ScriptedReservations(reservations=[ScriptedReservation()])),
    )
    assert not isinstance(engine.sessions, SessionService)
    assert isinstance(engine.sessions, ReservedSessions)
    with pytest.raises(NotImplementedInMilestone, match="this engine does not offer persistent sessions"):
        await engine.sessions.open(alice, SessionRequest(app="example/echo"))


async def test_a_clearinghouse_owns_nothing_even_when_it_is_told_to(
    make_engine: EngineFactory, no_loop_left: None
) -> None:
    """Ownership is the work half's: a clearinghouse runs no job to own (D82), and ``owns_work`` changes
    nothing for it. It starts discovery alone whatever the setting says."""
    for value in (True, False):
        engine = await make_engine(role="clearinghouse", http_private_port=18099, owns_work=value)
        await engine.start()
        try:
            await asyncio.sleep(0.05)
            assert running_loops() == {"lpb-discovery"}
        finally:
            await engine.stop()
