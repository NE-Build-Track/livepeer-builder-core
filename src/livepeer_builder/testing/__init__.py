"""Test doubles shipped with the package so builders can test without a funded signer.

The port fakes import contracts, errors and protocols only; supply them through
``BuilderEngine.create(settings, supply=EngineSupply(...))``. ``make_engine`` builds a real engine
over them (in-memory SQLite), and ``FakeEngine`` scripts the actor API at the engine level.
"""

from livepeer_builder.testing.clock import FixedClock
from livepeer_builder.testing.discovery import FAKE_DISCOVERY_URL, FakeDiscoveryService, serve
from livepeer_builder.testing.engine import make_engine
from livepeer_builder.testing.fake_engine import FakeEngine
from livepeer_builder.testing.fake_reservations import (
    ScriptedProxiedReply,
    ScriptedReply,
    ScriptedReservation,
    ScriptedReservations,
    ScriptedSocket,
)
from livepeer_builder.testing.fake_sessions import FakeSessions
from livepeer_builder.testing.fake_stream import FakeJobStream
from livepeer_builder.testing.fakes import (
    FakeAllocationManager,
    MemorySecretStore,
    ScriptedStream,
    ScriptedStreamTransport,
    ScriptedTransport,
    StreamScript,
    runner,
)
from livepeer_builder.testing.scripts import Fails, Raises, Reply
from livepeer_builder.testing.signing import paid, payment_session_of
from livepeer_builder.testing.usage import FakeUsageSource

__all__ = [
    "FAKE_DISCOVERY_URL",
    "Fails",
    "FakeAllocationManager",
    "FakeDiscoveryService",
    "FakeEngine",
    "FakeJobStream",
    "FakeSessions",
    "FakeUsageSource",
    "FixedClock",
    "MemorySecretStore",
    "Raises",
    "Reply",
    "ScriptedProxiedReply",
    "ScriptedReply",
    "ScriptedReservation",
    "ScriptedReservations",
    "ScriptedSocket",
    "ScriptedStream",
    "ScriptedStreamTransport",
    "ScriptedTransport",
    "StreamScript",
    "make_engine",
    "paid",
    "payment_session_of",
    "runner",
    "serve",
]
