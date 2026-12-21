"""How a session comes up, and what a restart does with one that did not end (ISS-27).

``Openings`` holds the sessions this process is still opening, from before their ``opening`` row is written
to their watcher. A repeat of its ``operation_ref`` hands that row's id out (D70 point 5), so a close can
arrive while the reserve is under way. That close waits for the open to settle, then ends what it opened:
it never answers ``opening`` while the opener goes on to keep, and pay for, the reservation (Cursor, #225).
An open that does not complete is cleaned up in one task (``unopened``): under anyio a cancelled scope
raises at the first await of each shielded call, so steps in separate ones would be skipped, and the
waiting close would never wake (Cursor, #227).

``record_open`` keeps the stop address and writes its reference onto the ``opening`` row before the row
says ``open``, so a restart in between can still stop the paid reservation. When a write fails, the kept
address is forgotten; the caller stops the reservation.

``recover_found`` ends what a restart found live: each is stopped from its stored address when it has one,
and one that never reached ``open`` ends as an open that failed (``failed`` / ``open_failed``), not
``closed``. Its job is the job service's to resolve, as any job left running is.
"""

import asyncio
import contextlib
import logging
from collections.abc import Callable
from typing import Any
from uuid import UUID

from livepeer_builder.contracts import Attempt, Job, SecretRef, Session, SessionEnding
from livepeer_builder.protocols import (
    Reservation,
    ReservationTransport,
    SessionAddresses,
    SessionRepo,
)
from livepeer_builder.services.dispatch import Dispatcher
from livepeer_builder.utils import run_shielded

_LOG = logging.getLogger(__name__)


class Openings:
    """The sessions this process is opening, each settled when its open succeeded or failed."""

    def __init__(
        self,
        sessions: SessionRepo,
        dispatcher: Dispatcher,
        ended: Callable[[Session, str, SessionEnding], Session],
    ) -> None:
        self._settled: dict[UUID, asyncio.Event] = {}
        self._sessions, self._dispatcher, self._ended = sessions, dispatcher, ended

    def start(self, session_id: UUID) -> None:
        self._settled[session_id] = asyncio.Event()

    def done(self, session_id: UUID) -> None:
        settled = self._settled.pop(session_id, None)
        if settled is not None:
            settled.set()

    async def unopened(
        self,
        session: Session,
        job: Job,
        attempts: list[Attempt],
        exc: BaseException | None = None,
        reservation: Reservation | None = None,
    ) -> None:
        """Clean up an open that did not complete, in one task: stop what it reserved, end its job as the
        error ends it, record its row ``open_failed``, then settle it. The row is written even when its
        insert raised: it may have committed first, and an update for one that did not matches no row."""
        try:
            if reservation is not None:
                await reservation.stop()
            if exc is not None:
                await self._dispatcher.close_after_error(job, attempts, exc)
            await self._sessions.save_session(self._ended(session, "failed", "open_failed"), None)
        finally:
            self.done(session.id)

    async def settled(self, session_id: UUID) -> bool:
        """Wait for an open this process is bringing up: ``True`` when there was one."""
        settled = self._settled.get(session_id)
        if settled is None:
            return False
        await asyncio.shield(settled.wait())
        return True


async def record_open(
    sessions: SessionRepo,
    addresses: SessionAddresses,
    session: Session,
    reservation: Reservation,
    update: dict[str, Any],
) -> tuple[Session, SecretRef]:
    """The session recorded ``open``, and its stop address's reference, kept on its row from ``opening``."""
    secret = await addresses.keep(session.id, reservation.control_url)
    try:
        await sessions.save_session(session, secret)  # the reference first: a restart can stop it
        opened = session.model_copy(update=update)
        await sessions.save_session(opened, secret)
    except BaseException:
        with contextlib.suppress(Exception):
            await run_shielded(addresses.forget(secret))
        raise
    return opened, secret


async def recover_found(
    sessions: SessionRepo,
    addresses: SessionAddresses,
    transport: ReservationTransport,
    ended: Callable[[Session, str, SessionEnding], Session],
) -> int:
    """End what a restart found live: stop each from its stored address, then record its end."""
    found = await sessions.live_sessions()
    for session, secret in found:
        if secret is not None:
            with contextlib.suppress(Exception):  # a stop address lost: the session lapses on its own
                await transport.stop_reserved(await addresses.read(secret))
            with contextlib.suppress(Exception):
                await addresses.forget(secret)
        opened = session.state == "open"  # one that never reached open ends as an open that failed
        ending: SessionEnding = "interrupted" if opened else "open_failed"
        await sessions.save_session(ended(session, "closed" if opened else "failed", ending), None)
    if found:
        _LOG.warning(
            "recovered interrupted sessions", extra={"event": "sessions.recovered", "count": len(found)}
        )
    return len(found)
