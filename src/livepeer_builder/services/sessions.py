"""Persistent sessions (ISS-27, D70): a session is a job that holds one paid reservation.

``open`` checks ``jobs.run``, the request's ceilings and the engine's session limits, all before any
payment. A repeated ``operation_ref`` answers the session it names, in any state (D70 point 5), unless that
one never reached a runner, which a new one supersedes (D57). The job is written (mode ``session``, its id
the session's), the session ``opening``, and the dispatcher reserves the app's persistent runners as it
runs a job's: the same attempts, payment evidence, refusals and failover (D52, D54, D55). Once reserved,
the stop address goes to the SecretStore (P2: never on a record), and the session is ``open``.

A watcher ends each session at the first of: its owner's close, ``idle_timeout_s`` with no traffic
(``touch``), ``max_duration_s``, the end of its funding (the orchestrator released it, or refused a
renewal for good, Q8), or the engine's stop. Ending stops the reservation (the orchestrator is told unless
it released the session itself), records the ending, deletes the stop address and ends the job
``succeeded``: the session was open and paid for. A session that never opened is ``failed`` /
``open_failed``, and its job says why. A restart finds the sessions it left: each is told to stop from
its stored address, best effort, and ends ``interrupted``; its job is resolved as any running job is
(``recover_interrupted``). Deadlines use the event loop's clock.
"""

import asyncio
import contextlib
import functools
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

from livepeer_builder.contracts import (
    OPERATION_REPLAYED,
    ActorContext,
    Attempt,
    Job,
    JobRequest,
    Operation,
    ProxiedRequest,
    ResourceRef,
    SecretRef,
    Session,
    SessionEnding,
    SessionRequest,
)
from livepeer_builder.contracts.paging import SESSIONS
from livepeer_builder.contracts.sessions import proxy_path
from livepeer_builder.errors import InvalidRequest, JobFailed, NotFound, OperationConflict
from livepeer_builder.protocols import (
    AccessPolicy,
    AppSocket,
    Clock,
    JobRepo,
    ProxiedReply,
    Reservation,
    ReservationTransport,
    SessionAddresses,
    SessionRepo,
    SessionSocket,
)
from livepeer_builder.services.admission import AdmissionLimiter
from livepeer_builder.services.dispatch import Dispatcher
from livepeer_builder.services.operations import claim_operation, never_reached_a_runner
from livepeer_builder.services.ownership import check_owner, sees_every_actor
from livepeer_builder.services.paging import after_job
from livepeer_builder.services.redaction import ManifestRedaction, shown_to_reader
from livepeer_builder.services.request_identity import request_fingerprint
from livepeer_builder.utils import run_shielded

_LOG = logging.getLogger(__name__)
RESERVE_TIMEOUT_S = 30.0  # the reserve: a 402, a signature and the paid answer


@dataclass(frozen=True)
class SessionLimits:
    max_sessions: int = 16  # LPB_MAX_SESSIONS
    max_per_actor: int = 2  # LPB_MAX_SESSIONS_PER_ACTOR
    max_duration_s: int = 86_400  # LPB_SESSION_MAX_DURATION_S: the most a request may ask for
    max_idle_s: int = 3600  # LPB_SESSION_MAX_IDLE_S
    drain_timeout_s: float = 10.0  # LPB_SESSION_DRAIN_TIMEOUT_S


@dataclass
class _Live:
    """A session this process holds open: its reservation, its job's attempts and its watcher."""

    session: Session
    job: Job
    reservation: Reservation
    secret: SecretRef  # where its stop address is kept
    attempts: list[Attempt]
    last_activity: float  # on the event loop's clock: when it opened, then its latest traffic
    opened: float = 0.0  # when it opened, on the event loop's clock: max_duration_s counts from here
    in_flight: int = 0  # proxied requests whose answers have not ended: no idle while one streams
    ended_as: SessionEnding | None = None  # set as it ends, before its sockets close
    closing: asyncio.Event = field(default_factory=asyncio.Event)
    ending: SessionEnding = "closed"  # what a close means: the owner's, or the engine's stop
    watcher: "asyncio.Task[Session] | None" = None


class SessionService:
    def __init__(
        self,
        store: JobRepo,
        sessions: SessionRepo,
        addresses: SessionAddresses,
        dispatcher: Dispatcher,
        transport: ReservationTransport,
        policy: AccessPolicy,
        clock: Clock,
        limits: SessionLimits | None = None,
        redaction: ManifestRedaction | None = None,
    ) -> None:
        self.redaction = redaction or ManifestRedaction()  # what the caller sees of a failed open's job (P2)
        self._store = store
        self._sessions = sessions
        self._addresses = addresses
        self._dispatcher = dispatcher
        self._transport = transport
        self._policy = policy
        self._clock = clock
        self.limits = limits or SessionLimits()
        # Counted apart from jobs, by actor: the limiter's per-key cap is the per-actor one.
        limits = self.limits
        self._admission = AdmissionLimiter(limits.max_sessions, limits.max_per_actor, noun="session")
        self._live: dict[UUID, _Live] = {}

    # -- the facade (SessionManager) -------------------------------------------------------------------

    @shown_to_reader
    async def open(self, actor: ActorContext, request: SessionRequest) -> Session:
        """Reserve and fund a session; the existing one for a repeated ``operation_ref``."""
        self._policy.check(actor, Operation.JOBS_RUN, ResourceRef(kind="job", tenant_id=actor.tenant_id))
        OPERATION_REPLAYED.set(False)  # set again below for a repeat, as jobs.submit marks one
        self._within_ceilings(request)
        job_request = session_job_request(request)
        fingerprint = request_fingerprint(job_request)
        retrying, existing = await self._repeat(actor, request, fingerprint)
        if existing is not None:
            OPERATION_REPLAYED.set(True)
            return existing
        async with contextlib.AsyncExitStack() as slot:
            # NoCapacity, before anything is written or paid
            await slot.enter_async_context(self._admission.admit(f"{actor.tenant_id}/{actor.actor_id}"))
            job = self._new_job(actor, job_request)
            await claim_operation(self._store, job, fingerprint, retrying)
            session = opening_session(job, request)
            await self._sessions.create_session(session)
            attempts: list[Attempt] = []
            try:
                held = await self._dispatcher.reserve(job, actor, job_request, attempts, self._transport)
            except JobFailed:
                await run_shielded(self._never_opened(session))
                raise
            except BaseException as exc:
                await run_shielded(self._dispatcher.close_after_error(job, attempts, exc))
                await run_shielded(self._never_opened(session))
                raise
            live = await self._opened(session, job, held, attempts)
            live.watcher = asyncio.create_task(self._watch(live, slot.pop_all()))
        return live.session

    async def close(self, actor: ActorContext, session_id: UUID) -> Session:
        """End a session its caller may run: the session as it ended, or as it is when it already had."""
        session = await self._owned(actor, Operation.JOBS_RUN, session_id)
        live = self._live.get(session.id)
        if live is None or live.watcher is None:
            return session
        live.closing.set()
        return await asyncio.shield(live.watcher)

    async def get(self, actor: ActorContext, session_id: UUID) -> Session:
        return await self._owned(actor, Operation.JOBS_READ, session_id)

    async def list_sessions(
        self, actor: ActorContext, *, limit: int = 50, cursor: str | None = None
    ) -> list[Session]:
        """Newest first: the caller's own; an admin's or an auditor's, every actor's in its tenant.
        ``cursor`` continues after a page's last session (ISS-29)."""
        target = None if sees_every_actor(actor) else actor.actor_id
        resource = ResourceRef(kind="job", tenant_id=actor.tenant_id, owner_actor_id=target)
        self._policy.check(actor, Operation.JOBS_READ, resource)
        after = after_job(cursor, SESSIONS)
        return await self._sessions.list_sessions(actor.tenant_id, target, limit, after)

    async def forward(self, actor: ActorContext, session_id: UUID, request: ProxiedRequest) -> ProxiedReply:
        """One request to the session's app, its answer streamed back. The idle timer does not run while
        an answer streams, and starts again when the last one ends."""
        session = await self._owned(actor, Operation.JOBS_RUN, session_id)
        live = self._live.get(session.id)
        if live is None:  # opening, ended, or held by an engine that is gone
            raise NotFound(f"session {session_id} is not open")
        live.in_flight += 1
        self.touch(session.id)
        try:
            reply = await live.reservation.forward(request)
        except BaseException:
            self._quiet(live)
            raise
        return _Streaming(reply, functools.partial(self._quiet, live))

    async def connect(self, actor: ActorContext, session_id: UUID, request: ProxiedRequest) -> SessionSocket:
        """A WebSocket to the session's app. Each frame restarts the idle timer, and no idle ending comes
        while the socket is open; the session's end closes it."""
        session = await self._owned(actor, Operation.JOBS_RUN, session_id)
        live = self._live.get(session.id)
        if live is None:
            raise NotFound(f"session {session_id} is not open")
        live.in_flight += 1
        self.touch(session.id)
        try:
            socket = await live.reservation.connect(request)
        except BaseException:
            self._quiet(live)
            raise
        traffic = functools.partial(self.touch, session.id)
        return RelayedSocket(socket, functools.partial(self._quiet, live), traffic, lambda: live.ended_as)

    def touch(self, session_id: UUID) -> None:
        """Traffic through the proxy: the idle timer starts again."""
        live = self._live.get(session_id)
        if live is not None:
            live.last_activity = asyncio.get_running_loop().time()

    def _quiet(self, live: _Live) -> None:
        """One proxied request ended: when it was the last, the idle timer counts from now."""
        live.in_flight -= 1
        live.last_activity = asyncio.get_running_loop().time()

    # -- the engine's lifecycle ------------------------------------------------------------------------

    async def recover(self) -> int:
        """End what a restart found open: stop each from its stored address, then record ``interrupted``.
        Its job is the job service's to resolve, as any job left running is."""
        found = await self._sessions.live_sessions()
        for session, secret in found:
            if secret is not None:
                with contextlib.suppress(Exception):  # a stop address lost: the session lapses on its own
                    await self._transport.stop_reserved(await self._addresses.read(secret))
                with contextlib.suppress(Exception):
                    await self._addresses.forget(secret)
            await self._sessions.save_session(self._ended(session, "closed", "interrupted"), None)
        if found:
            _LOG.warning(
                "recovered interrupted sessions", extra={"event": "sessions.recovered", "count": len(found)}
            )
        return len(found)

    async def drain(self) -> None:
        """The engine stops: close every open session, waiting at most the drain timeout; what is left
        is ended by the next start (``recover``)."""
        watchers = []
        for live in list(self._live.values()):
            live.ending = "engine_stopped"
            live.closing.set()
            if live.watcher is not None:
                watchers.append(live.watcher)
        if not watchers:
            return
        _, pending = await asyncio.wait(watchers, timeout=self.limits.drain_timeout_s)
        for watcher in pending:
            watcher.cancel()

    # -- inside ------------------------------------------------------------------------------------------

    def _within_ceilings(self, request: SessionRequest) -> None:
        ceilings = (
            (
                "max_duration_s",
                request.max_duration_s,
                self.limits.max_duration_s,
                "LPB_SESSION_MAX_DURATION_S",
            ),
            ("idle_timeout_s", request.idle_timeout_s, self.limits.max_idle_s, "LPB_SESSION_MAX_IDLE_S"),
        )
        for name, asked, most, setting in ceilings:
            if asked > most:
                raise InvalidRequest(f"{name} may be at most {most} ({setting})")

    async def _repeat(
        self, actor: ActorContext, request: SessionRequest, fingerprint: str
    ) -> tuple[UUID | None, Session | None]:
        """The job a new session supersedes, or the session a repeat is answered with (D70 point 5)."""
        if request.operation_ref is None:
            return None, None
        found = await self._store.job_by_operation_ref(actor.tenant_id, actor.actor_id, request.operation_ref)
        if found is None:
            return None, None
        holder, held_fingerprint = found
        if holder.mode != "session" or held_fingerprint not in (None, fingerprint):
            raise OperationConflict(holder)
        if never_reached_a_runner(holder):
            return holder.id, None
        session = await self._sessions.get_session(holder.id)
        if session is None:  # a session job whose record a supplied store did not keep
            raise OperationConflict(holder)
        return None, session

    def _new_job(self, actor: ActorContext, request: JobRequest) -> Job:
        now = self._clock.now()
        return Job(
            id=uuid4(), actor_id=actor.actor_id, tenant_id=actor.tenant_id, mode="session",
            operation_ref=request.operation_ref, app=request.app, capability=None, model=None,
            state="running", attempts=(), failure=None, result=None, usage=None, created_at=now,
            completed_at=None, started_at=now,
        )  # fmt: skip

    async def _opened(
        self, session: Session, job: Job, reservation: Reservation, attempts: list[Attempt]
    ) -> _Live:
        """Keep the stop address, then record the session open. Either write failing stops what it holds."""
        try:
            secret = await self._addresses.keep(session.id, reservation.control_url)
            opened = session.model_copy(update={"state": "open", "opened_at": self._clock.now()})
            await self._sessions.save_session(opened, secret)
        except BaseException as exc:
            await run_shielded(reservation.stop())
            await run_shielded(self._dispatcher.close_after_error(job, attempts, exc))
            await run_shielded(self._never_opened(session))
            raise
        now = asyncio.get_running_loop().time()
        live = _Live(opened, job, reservation, secret, attempts, last_activity=now, opened=now)
        self._live[session.id] = live
        return live

    async def _never_opened(self, session: Session) -> None:
        await self._sessions.save_session(self._ended(session, "failed", "open_failed"), None)

    def _ended(self, session: Session, state: str, ending: SessionEnding) -> Session:
        return session.model_copy(update={"state": state, "ending": ending, "closed_at": self._clock.now()})

    async def _watch(self, live: _Live, slot: contextlib.AsyncExitStack) -> Session:
        """End the session at its first ending, then give its slot back, whatever happens."""
        async with slot:
            try:
                ending = await self._first_ending(live)
            except asyncio.CancelledError:
                await run_shielded(self._end(live, "engine_stopped"))
                raise
            return await run_shielded(self._end(live, ending))

    async def _first_ending(self, live: _Live) -> SessionEnding:
        loop = asyncio.get_running_loop()
        ends_at = live.opened + live.session.max_duration_s
        funding: asyncio.Future[Any] = asyncio.ensure_future(live.reservation.ended())
        closing: asyncio.Future[Any] = asyncio.ensure_future(live.closing.wait())
        try:
            while True:
                idle = live.session.idle_timeout_s
                # while an answer streams, look again an idle period later: it may have ended by then
                idle_at = loop.time() + idle if live.in_flight else live.last_activity + idle
                wait = max(0.0, min(ends_at, idle_at) - loop.time())
                await asyncio.wait({funding, closing}, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
                if closing.done():
                    return live.ending
                if funding.done() and (ended := funding.result()) is not None:
                    return ended  # type: ignore[no-any-return]
                now = loop.time()
                if now >= ends_at:
                    return "max_duration"
                if not live.in_flight and now >= live.last_activity + idle:
                    return "idle"
                if funding.done():  # an unfunded runner's: nothing more to wait for there
                    funding = asyncio.ensure_future(asyncio.Event().wait())
        finally:
            funding.cancel()
            closing.cancel()

    async def _end(self, live: _Live, ending: SessionEnding) -> Session:
        """Stop the reservation, record the ending, drop the stop address and end the job."""
        live.ended_as = ending  # first: a relayed socket closes with the stop and says why
        self._live.pop(live.session.id, None)
        if ending != "released":  # one the orchestrator released has no funding left and nothing to stop
            await live.reservation.stop()
        ended = self._ended(live.session, "closed", ending)
        await self._sessions.save_session(ended, None)
        with contextlib.suppress(Exception):
            await self._addresses.forget(live.secret)
        await self._dispatcher.finish(live.job, "succeeded", None, None, live.attempts)
        _LOG.info("session ended", extra={"event": "sessions.ended", "session_id": str(live.session.id)})
        return ended

    async def _owned(self, actor: ActorContext, operation: Operation, session_id: UUID) -> Session:
        """A session the caller may act on; another actor's, or none, is ``NotFound`` (D44)."""
        self._policy.check(actor, operation, ResourceRef(kind="job", tenant_id=actor.tenant_id))
        session = await self._sessions.get_session(session_id)
        missing = f"session {session_id} not found"
        if session is None:
            raise NotFound(missing)
        resource = ResourceRef(kind="job", tenant_id=session.tenant_id, owner_actor_id=session.actor_id)
        check_owner(self._policy, actor, operation, resource, missing)
        return session


def session_job_request(request: SessionRequest) -> JobRequest:
    """The session's job request: what the job records, and what a repeat is compared by. The reserve
    sends the runner an empty object; the limits ride along, so a repeat with others is a conflict."""
    limits = {"max_duration_s": request.max_duration_s, "idle_timeout_s": request.idle_timeout_s}
    return JobRequest(
        app=request.app,
        mode="session",
        operation_ref=request.operation_ref,
        payload=limits,
        timeout_s=RESERVE_TIMEOUT_S,
    )


def opening_session(job: Job, request: SessionRequest) -> Session:
    return Session(
        id=job.id, job_id=job.id, tenant_id=job.tenant_id, actor_id=job.actor_id, app=request.app,
        state="opening", proxy_path=proxy_path(job.id), created_at=job.created_at, opened_at=None,
        closed_at=None, max_duration_s=request.max_duration_s, idle_timeout_s=request.idle_timeout_s,
    )  # fmt: skip


class _Streaming:
    """A proxied answer whose end, however it comes, tells the session its request is done."""

    def __init__(self, reply: ProxiedReply, done: Callable[[], None]) -> None:
        self.status_code = reply.status_code
        self.headers = reply.headers
        self._reply = reply
        self._done: Callable[[], None] | None = done

    async def chunks(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._reply.chunks():
                yield chunk
        finally:
            self._finish()

    async def aclose(self) -> None:
        try:
            await self._reply.aclose()
        finally:
            self._finish()

    def _finish(self) -> None:
        done, self._done = self._done, None
        if done is not None:
            done()


class RelayedSocket:
    """A socket to a session's app that counts as traffic: every frame restarts the idle timer, and its
    close tells the session that one of its requests is done."""

    def __init__(
        self,
        socket: AppSocket,
        done: Callable[[], None],
        traffic: Callable[[], None],
        ending: Callable[[], SessionEnding | None],
    ) -> None:
        self._socket = socket
        self.protocol = socket.protocol
        self._traffic, self._ending = traffic, ending
        self._done: Callable[[], None] | None = done

    @property
    def ending(self) -> SessionEnding | None:
        return self._ending()

    @property
    def close_code(self) -> int | None:
        return self._socket.close_code

    async def receive(self) -> str | bytes | None:
        frame = await self._socket.receive()
        if frame is None:
            self._finish()
        else:
            self._traffic()
        return frame

    async def send(self, frame: str | bytes) -> None:
        self._traffic()
        await self._socket.send(frame)

    async def close(self) -> None:
        try:
            await self._socket.close()
        finally:
            self._finish()

    def _finish(self) -> None:
        done, self._done = self._done, None
        if done is not None:
            done()
