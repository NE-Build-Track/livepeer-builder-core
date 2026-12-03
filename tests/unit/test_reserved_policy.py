"""ISS-29, decision 2: a reserved feature checks the caller's permission before it answers 501.

``assemble`` binds the reserved placeholders to the engine's final policy (a decorated one too), and
leaves a supplied events feed or session manager as it was given.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest

from livepeer_builder import EngineSupply
from livepeer_builder.contracts import ActorContext, SessionRequest
from livepeer_builder.errors import AccessDenied, NotImplementedInMilestone
from livepeer_builder.services.reserved import ReservedEventFeed, ReservedSessions
from tests.conftest import EngineFactory

NOBODY = ActorContext(actor_id="nobody")
RUNNER = ActorContext(actor_id="alice", permissions=frozenset({"jobs.run", "events.read"}))


async def test_the_reserved_sessions_check_jobs_run_before_their_501(make_engine: EngineFactory) -> None:
    engine = await make_engine()
    for call in (
        lambda actor: engine.sessions.open(actor, SessionRequest(app="example/live")),
        lambda actor: engine.sessions.close(actor, uuid4()),
    ):
        with pytest.raises(AccessDenied):
            await call(NOBODY)
        with pytest.raises(NotImplementedInMilestone):
            await call(RUNNER)


async def test_the_reserved_feed_checks_events_read_before_its_501(make_engine: EngineFactory) -> None:
    engine = await make_engine()
    with pytest.raises(AccessDenied):
        await engine.events.after(NOBODY, 0)
    with pytest.raises(NotImplementedInMilestone):
        await engine.events.after(RUNNER, 0)


class SuppliedSessions:
    """A deployment's own session manager: it is not the placeholder, so it is left as it was given."""

    async def open(self, actor: ActorContext, request: SessionRequest) -> Any:
        raise NotImplementedError

    async def close(self, actor: ActorContext, session_id: UUID) -> Any:
        raise NotImplementedError


async def test_a_supplied_feed_and_session_manager_are_kept_as_given(make_engine: EngineFactory) -> None:
    feed = ReservedEventFeed()
    engine = await make_engine(supply=EngineSupply(events=feed, sessions=SuppliedSessions()))  # type: ignore[arg-type]
    assert engine.events is not feed  # the placeholder, re-bound to the engine's policy
    assert isinstance(engine.sessions, SuppliedSessions)


async def test_an_unbound_placeholder_answers_501_to_anybody() -> None:
    """Built by hand with no policy, as an application that wires its own engine may do."""
    with pytest.raises(NotImplementedInMilestone):
        await ReservedSessions().close(NOBODY, uuid4())
    with pytest.raises(NotImplementedInMilestone):
        await ReservedEventFeed().after(NOBODY, 0)
