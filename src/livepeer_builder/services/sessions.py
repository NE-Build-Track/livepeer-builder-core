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
from collections.abc import AsyncIterator
from dataclasses import dataclass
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
    Session,
    SessionEnding,
    SessionRequest,
)
from livepeer_builder.contracts.paging import MOST_JOBS, SESSIONS
from livepeer_builder.contracts.sessions import proxy_path
from livepeer_builder.errors import (
    InvalidRequest,
    JobFailed,
    NotFound,
    OperationConflict,
    OperationExists,
    OperationInProgress,
    SessionAppUnavailable,
)
from livepeer_builder.protocols import (
    AccessPolicy,
    Clock,
    JobRepo,
    Reservation,
    ReservationTransport,
    SessionAddresses,
    SessionReply,
    SessionRepo,
    SessionSocket,
)
from livepeer_builder.services.admission import AdmissionLimiter
from livepeer_builder.services.dispatch import Dispatcher
from livepeer_builder.services.evidence import with_payments
from livepeer_builder.services.operations import CLAIMS, never_reached_a_runner
from livepeer_builder.services.ownership import check_owner, check_session_user, sees_every_actor
from livepeer_builder.services.paging import after_job, page_limit
from livepeer_builder.services.redaction import ManifestRedaction, shown_to_reader
from livepeer_builder.services.request_identity import request_fingerprint
from livepeer_builder.services.session_live import (
    LiveSession,
    RelayedSocket,
    StreamingReply,
    is_idle,
    next_look,
    traffic,
    warn_if_held,
)
from livepeer_builder.services.session_opening import Openings, record_open, recover_found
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
        self._live: dict[UUID, LiveSession] = {}
        self._openings = Openings(sessions, dispatcher, self._ended)  # those this process is opening (#225)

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
            if (raced := await self._claim(job, fingerprint, retrying)) is not None:
                OPERATION_REPLAYED.set(True)
                return raced
            session = opening_session(job, request)
            attempts: list[Attempt] = []
            self._openings.start(session.id)  # before the row is readable; done at the watcher, or unopened
            try:
                await self._sessions.create_session(session)
            except BaseException as exc:  # the job holds its reference running: end it as a failed reserve
                await run_shielded(
                    self._openings.unopened(session, job, attempts, exc)
                )  # it may have committed
                raise
            try:
                held = await self._dispatcher.reserve(job, actor, job_request, attempts, self._transport)
            except JobFailed:
                await run_shielded(self._openings.unopened(session, job, attempts))
                raise
            except BaseException as exc:
                await run_shielded(self._openings.unopened(session, job, attempts, exc))
                raise
            keepalive = request.keepalive_path or held.keepalive  # the caller's, then the runner's, then none
            live = await self._opened(session, job, held, attempts, keepalive)
            live.watcher = asyncio.create_task(self._watch(live, slot.pop_all()))
            self._openings.done(session.id)
        return live.session

    async def close(self, actor: ActorContext, session_id: UUID) -> Session:
        """End a session its caller may run: the session as it ended, or as it is when it already had."""
        session = await self._owned(actor, Operation.JOBS_RUN, session_id)
        if await self._openings.settled(session.id) or session.state == "opening":  # read again once settled
            session = await self._owned(actor, Operation.JOBS_RUN, session_id)
        live = self._live.get(session.id)
        if live is None or live.watcher is None:
            return session
        if live.watcher.done() and live.watcher.exception() is not None:  # its end failed to be written
            return await run_shielded(self._end(live, live.ending))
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
        page_limit(limit, MOST_JOBS)
        after = after_job(cursor, SESSIONS)
        return await self._sessions.list_sessions(actor.tenant_id, target, limit, after)

    async def forward(self, actor: ActorContext, session_id: UUID, request: ProxiedRequest) -> SessionReply:
        """One request to the session's app, its answer streamed back. The idle timer does not run while
        an answer streams, and starts again when the last one ends. For the session's own actor only, as
        ``connect`` is: an admin gets the ``NotFound`` of a session that is not theirs."""
        async with self._busy(actor, session_id) as live:
            try:
                reply = await live.reservation.forward(request)
            except SessionAppUnavailable:
                if live.ended_as is None:
                    raise
                ended = f"session {session_id} ended before its app answered; the app may have done the work"
                raise NotFound(ended) from None
        return StreamingReply(reply, functools.partial(self._quiet, live), lambda: live.ended_as)

    async def connect(self, actor: ActorContext, session_id: UUID, request: ProxiedRequest) -> SessionSocket:
        """A WebSocket to the session's app. Each frame restarts the idle timer, and no idle ending comes
        while the socket is open; the session's end closes it."""
        async with self._busy(actor, session_id) as live:
            socket = await live.reservation.connect(request)
        on_frame = functools.partial(self.touch, live.session.id)
        done = functools.partial(self._quiet, live)
        return RelayedSocket(socket, done, on_frame, lambda: live.ended_as, live.session.relay)

    @contextlib.asynccontextmanager
    async def _busy(self, actor: ActorContext, session_id: UUID) -> AsyncIterator[LiveSession]:
        """The caller's open session, busy from here: its idle timer stops while ``in_flight`` is above
        zero. A failure inside ends that at once (``_quiet``); otherwise the reply or socket the caller
        hands back ends it."""
        live = self._live.get(session_id)  # an open one says whose it is, with no read: that never changes
        session = await self._owned(actor, Operation.JOBS_RUN, session_id, live.session if live else None)
        check_session_user(actor, session)  # its own, whatever the policy allows
        live = live or self._live.get(session_id)
        if live is None:  # opening, ended, or held by an engine that is gone
            raise NotFound(f"session {session_id} is not open")
        live.in_flight += 1
        self.touch(session.id)
        try:
            yield live
        except BaseException:
            self._quiet(live)
            raise

    def touch(self, session_id: UUID) -> None:
        """The caller's traffic through the proxy: the idle timer starts again. The engine's keepalive
        is not traffic here."""
        live = self._live.get(session_id)
        if live is not None:
            traffic(live)

    def _quiet(self, live: LiveSession) -> None:
        """One proxied request ended: when it was the last, the idle timer counts from now."""
        live.in_flight -= 1
        traffic(live)

    # -- the engine's lifecycle ------------------------------------------------------------------------

    async def recover(self) -> int:
        """End what a restart found live (``session_opening.recover_found``): stopped from its stored
        address, ``interrupted`` once open and ``open_failed`` before."""
        return await recover_found(self._sessions, self._addresses, self._transport, self._ended)

    async def drain(self) -> None:
        """The engine stops: close every open session, waiting at most the drain timeout; what is left
        is ended by the next start (``recover``)."""
        watchers = []
        for live in self._live.values():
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
        if held_fingerprint not in (None, fingerprint):
            raise OperationConflict(holder)
        return await self._held_by(holder)

    async def _held_by(self, holder: Job) -> tuple[UUID | None, Session | None]:
        """A repeat of the request ``holder`` holds the reference for: the job a new session supersedes,
        or the session to answer with. Its session row comes after its job: while it is not written yet
        the open is in progress, and a holder that ended without one ran (Cursor, #225)."""
        if holder.mode != "session":
            raise OperationConflict(holder)
        if never_reached_a_runner(holder):
            return holder.id, None
        session = await self._sessions.get_session(holder.id)
        if session is None:
            raise OperationInProgress(holder) if holder.state == "running" else OperationExists(holder)
        return None, session

    async def _claim(self, job: Job, fingerprint: str, retrying: UUID | None) -> Session | None:
        """Write the session's job before anything is paid; ``None`` once it is written. An open that took
        the reference since ``_repeat`` holds it for the same request (the store compared fingerprints),
        so this one is its repeat and answers its session (D70 point 5), never the immediate-job rule."""
        for _ in range(CLAIMS):
            try:
                found = {} if retrying is None else {"retry_of": retrying}
                await self._store.create_job(job, fingerprint, **found)
                return None
            except OperationExists as taken:
                if taken.job is None:  # a JobRepo raises with the job; anything else is not ours to answer
                    raise
                holder = taken.job
                retrying, session = await self._held_by(holder)
                if session is not None:
                    return session
        raise OperationInProgress(holder)  # other opens keep taking it first

    def _new_job(self, actor: ActorContext, request: JobRequest) -> Job:
        now = self._clock.now()
        return Job(
            id=uuid4(), actor_id=actor.actor_id, tenant_id=actor.tenant_id, mode="session",
            operation_ref=request.operation_ref, app=request.app, capability=None, model=None,
            state="running", attempts=(), failure=None, result=None, usage=None, created_at=now,
            completed_at=None, started_at=now,
        )  # fmt: skip

    async def _opened(
        self,
        session: Session,
        job: Job,
        reservation: Reservation,
        attempts: list[Attempt],
        keepalive: str | None,
    ) -> LiveSession:
        """Keep the stop address, then record the session open (``record_open``). A write failing stops
        what it holds."""
        try:
            update = {"state": "open", "opened_at": self._clock.now(), "keepalive_path": keepalive}
            opened, secret = await record_open(self._sessions, self._addresses, session, reservation, update)
        except BaseException as exc:
            await run_shielded(self._openings.unopened(session, job, attempts, exc, reservation))
            raise
        now = asyncio.get_running_loop().time()
        live = LiveSession(opened, job, reservation, secret, attempts, last_activity=now, opened=now)
        self._live[session.id] = live
        return live

    def _ended(self, session: Session, state: str, ending: SessionEnding) -> Session:
        return session.model_copy(update={"state": state, "ending": ending, "closed_at": self._clock.now()})

    async def _watch(self, live: LiveSession, slot: contextlib.AsyncExitStack) -> Session:
        """End the session at its first ending, then give its slot back, whatever happens. A wait that
        fails ends it ``interrupted``; an end whose writes fail leaves it live, for a later close."""
        async with slot:
            try:
                live.ending = await self._first_ending(live)
            except asyncio.CancelledError:
                live.ending = "engine_stopped"
                await run_shielded(self._end(live, live.ending))
                raise
            except Exception as exc:
                _LOG.warning(
                    "a session's watch failed",
                    extra={"event": "sessions.watch_failed", "error_type": type(exc).__name__},
                )
                live.ending = "interrupted"
            return await run_shielded(self._end(live, live.ending))

    async def _first_ending(self, live: LiveSession) -> SessionEnding:
        loop = asyncio.get_running_loop()
        ends_at = live.opened + live.session.max_duration_s
        funding: asyncio.Future[Any] = asyncio.ensure_future(live.reservation.ended())
        closing: asyncio.Future[Any] = asyncio.ensure_future(live.closing.wait())
        kept: asyncio.Future[Any] = asyncio.ensure_future(self._kept_alive(live))
        nudged: asyncio.Future[Any] = asyncio.ensure_future(live.nudged.wait())
        try:
            while True:
                wait = max(0.0, next_look(live, ends_at) - loop.time())
                waits = {funding, closing, kept, nudged}
                await asyncio.wait(waits, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
                if closing.done():
                    return live.ending
                if kept.done():
                    kept.result()
                    return "interrupted"  # the node's "session not found", which nobody asked for
                if funding.done() and (ended := funding.result()) is not None:
                    return "interrupted" if ended == "released" else ended
                now = loop.time()
                if now >= ends_at:
                    return "max_duration"
                if is_idle(live, now):
                    return "idle"
                warn_if_held(live, now)
                if funding.done():  # an unfunded runner's: nothing more to wait for there
                    funding = asyncio.ensure_future(asyncio.Event().wait())
                if nudged.done():
                    live.nudged.clear()
                    nudged = asyncio.ensure_future(live.nudged.wait())
        finally:
            for waiting in (funding, closing, kept, nudged):
                waiting.cancel()

    async def _kept_alive(self, live: LiveSession) -> None:
        """The keepalive, until the node says the session is gone; for none, a wait that never ends."""
        path = live.session.keepalive_path
        if path is None:
            await asyncio.Event().wait()
            return
        await live.reservation.kept_alive(path, lambda: live.in_flight > 0)

    async def _end(self, live: LiveSession, ending: SessionEnding) -> Session:
        """Stop the reservation, record the ending, drop the stop address and end the job. Every ending
        stops: the SDK's payment loop never stops by itself while the signer skips cycles (ported from
        John's 893b235c), and a stop the orchestrator answers 404 is one it had released. The session
        stays live until its row and its job are written, so a close can try again after a failed write."""
        live.ended_as = ending  # first: a relayed socket closes with the stop and says why
        await live.reservation.stop()
        await self._attempt_ended(live)  # before the row says closed: else a restart reads it open (#225)
        ended = self._ended(live.session, "closed", ending)
        await self._sessions.save_session(ended, None)
        with contextlib.suppress(Exception):
            await self._addresses.forget(live.secret)
        await self._dispatcher.finish(live.job, "succeeded", None, None, live.attempts)
        self._live.pop(live.session.id, None)
        _LOG.info("session ended", extra={"event": "sessions.ended", "session_id": str(live.session.id)})
        return ended

    async def _attempt_ended(self, live: LiveSession) -> None:
        """The reserving attempt ends with its session, with what the session paid: it stays in flight
        while the session is open, so a restart resolves an open session as interrupted and maybe paid, not
        as a lost final save (Cursor, #225)."""
        live.attempts[-1] = with_payments(
            live.attempts[-1], live.reservation, final=True, outcome="succeeded", ended_at=self._clock.now()
        )
        await self._store.finish_attempt(live.attempts[-1])

    async def _owned(
        self, actor: ActorContext, operation: Operation, session_id: UUID, held: Session | None = None
    ) -> Session:
        """A session the caller may act on; another actor's, or none, is ``NotFound`` (D44). One the engine
        holds open is given as ``held``, and is not read."""
        self._policy.check(actor, operation, ResourceRef(kind="job", tenant_id=actor.tenant_id))
        session = held or await self._sessions.get_session(session_id)
        missing = f"session {session_id} not found"
        if session is None:
            raise NotFound(missing)
        resource = ResourceRef(kind="job", tenant_id=session.tenant_id, owner_actor_id=session.actor_id)
        check_owner(self._policy, actor, operation, resource, missing)
        return session


def session_job_request(request: SessionRequest) -> JobRequest:
    """The session's job request: what the job records, and what a repeat is compared by. The reserve
    sends the runner an empty object; the limits, the keepalive path and the relay ride along, so a repeat
    with others is a conflict (the path decides whether idle runs, the relay is the caller's protocol). A
    request with no path, relayed verbatim (the default), compares as before either."""
    limits: dict[str, object] = {
        "max_duration_s": request.max_duration_s,
        "idle_timeout_s": request.idle_timeout_s,
    }
    if request.keepalive_path is not None:
        limits["keepalive_path"] = request.keepalive_path
    if request.relay != "verbatim":
        limits["relay"] = request.relay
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
        relay=request.relay,
    )  # fmt: skip
