"""The engine's sessions, events feed and reserved features, as ``assemble`` builds them (ISS-27, ISS-29,
ISS-46).

A reserved placeholder is bound to the engine's final policy, which it checks before its 501, and a
supplied implementation is kept as it was given. The engine builds its own ``SessionService`` when nothing
else was supplied, it runs jobs, its transport reserves persistent runners and its store keeps sessions.
"""

import logging
from typing import TYPE_CHECKING
from uuid import UUID

from livepeer_builder.config import EngineSettings
from livepeer_builder.contracts import SecretRef
from livepeer_builder.errors import InvalidRequest, NotFound
from livepeer_builder.protocols import (
    AccessPolicy,
    EventRepo,
    ReservationTransport,
    SecretStore,
    SessionRepo,
)
from livepeer_builder.services.dispatch import Dispatcher
from livepeer_builder.services.events import StoreEventFeed
from livepeer_builder.services.redaction import ManifestRedaction
from livepeer_builder.services.reserved import ReservedEventFeed, ReservedSessions
from livepeer_builder.services.sessions import SessionLimits, SessionService

if TYPE_CHECKING:
    from livepeer_builder.runtime.assembly import EngineParts


def built_sessions(
    settings: EngineSettings,
    parts: "EngineParts",
    dispatcher: Dispatcher,
    runs_jobs: bool,
    redaction: ManifestRedaction,
) -> SessionService | None:
    """The engine's sessions (ISS-27) when nothing else was supplied, it runs jobs, its transport reserves
    and its store keeps sessions; otherwise none."""
    store, transport = parts.store, parts.transport
    if not isinstance(parts.sessions, ReservedSessions) or not runs_jobs:
        return None
    if not isinstance(transport, ReservationTransport) or not isinstance(store, SessionRepo):
        return None
    limits = SessionLimits(
        max_sessions=settings.max_sessions,
        max_per_actor=settings.max_sessions_per_actor,
        max_duration_s=settings.session_max_duration_s,
        max_idle_s=settings.session_max_idle_s,
        drain_timeout_s=settings.session_drain_timeout_s,
    )
    addresses = StoredSessionAddresses(parts.secret_store)
    return SessionService(
        store, store, addresses, dispatcher, transport, parts.policy, parts.clock, limits, redaction
    )


def built_events(
    parts: "EngineParts", runs_jobs: bool, redaction: ManifestRedaction
) -> StoreEventFeed | None:
    """The engine's events feed (ISS-46) when nothing else was supplied, it runs jobs and its store keeps the
    log; otherwise none."""
    if not isinstance(parts.events, ReservedEventFeed) or not runs_jobs:
        return None
    if not isinstance(parts.store, EventRepo):
        return None
    return StoreEventFeed(parts.store, parts.policy, redaction)


def checked[T](part: T, policy: AccessPolicy) -> T:
    """A reserved placeholder bound to the engine's final policy, which it checks before its 501 (ISS-29);
    a supplied implementation as it is."""
    if isinstance(part, ReservedEventFeed | ReservedSessions):
        return part.checked_by(policy)  # type: ignore[return-value]
    return part


class StoredSessionAddresses:
    """``SessionAddresses`` in the engine's SecretStore, each under its session's own name (P2).

    The built-in store keeps nothing without ``LPB_SECRET_KEY``. An address it refuses is kept in memory
    instead, under a reference no store resolves: the session runs as any other, and a restart, which ends
    it ``interrupted``, cannot send its stop. Refusing the open instead would be too late, after payment.
    """

    def __init__(self, secrets: SecretStore) -> None:
        self._secrets = secrets
        self._held: dict[str, str] = {}

    async def keep(self, session_id: UUID, address: str) -> SecretRef:
        name = f"session:{session_id}"
        try:
            return await self._secrets.put(name, address)
        except InvalidRequest:  # the built-in store without LPB_SECRET_KEY
            ref = SecretRef(ref=f"{_IN_MEMORY}{name}")
            self._held[ref.ref] = address
            _LOG.warning(
                "no secret store keeps a session's stop address: a restart cannot stop it",
                extra={"event": "sessions.address_in_memory", "session_id": str(session_id)},
            )
            return ref

    async def read(self, ref: SecretRef) -> str:
        if ref.ref.startswith(_IN_MEMORY):
            if ref.ref not in self._held:  # held by an engine that is gone
                raise NotFound(f"session stop address {ref.ref}")
            return self._held[ref.ref]
        return await self._secrets.get(ref)

    async def forget(self, ref: SecretRef) -> None:
        if ref.ref.startswith(_IN_MEMORY):
            self._held.pop(ref.ref, None)
            return
        await self._secrets.delete(ref)


_IN_MEMORY = "in-memory:"
_LOG = logging.getLogger(__name__)
