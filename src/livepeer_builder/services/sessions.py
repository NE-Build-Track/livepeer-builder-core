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
import logging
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
    ResourceRef,
    SecretRef,
    Session,
    SessionEnding,
    SessionRequest,
)
from livepeer_builder.contracts.sessions import proxy_path
from livepeer_builder.errors import (
    InvalidRequest,
    JobFailed,
    NotFound,
    OperationConflict,
    OperationExists,
    OperationInProgress,
)
from livepeer_builder.protocols import (
    AccessPolicy,
    Clock,
    JobRepo,
    Reservation,
    ReservationTransport,
    SessionAddresses,
    SessionRepo,
)
from livepeer_builder.services.admission import AdmissionLimiter
from livepeer_builder.services.dispatch import Dispatcher
from livepeer_builder.services.evidence import with_evidence
from livepeer_builder.services.operations import CLAIMS, never_reached_a_runner
from livepeer_builder.services.ownership import check_owner, sees_every_actor
from livepeer_builder.services.redaction import ManifestRedaction, shown_to_reader
from livepeer_builder.services.request_identity import request_fingerprint
from livepeer_builder.utils import run_shielded

_LOG = logging.getLogger(__name__)
RESERVE_TIMEOUT_S = 30.0  # the reserve: a 402, a signature and the paid answer


SETUP_DEADLINE_S = 10.0  # a session its caller has not used within this of the open ends idle (ISS-27)
HELD_WARNING_S = 900.0  # a session only the keepalive holds, with no caller activity this long, is logged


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
    last_activity: float  # on the event loop's clock: when it opened, then its caller's latest traffic
    opened: float = 0.0  # when it opened, on the event loop's clock: max_duration_s counts from here
    closing: asyncio.Event = field(default_factory=asyncio.Event)
    ending: SessionEnding = "closed"  # what a close means: the owner's, or the engine's stop
    used: bool = False  # its caller has sent traffic: until then the setup deadline counts, not idle
    in_flight: int = 0  # requests and sockets open through the proxy, which hold it at the node
    nudged: asyncio.Event = field(default_factory=asyncio.Event)  # the caller's traffic: look again
    warned: bool = False  # logged as held by the keepalive alone since its caller's last traffic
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
        self._within_ceilings(request)
        job_request = _as_job(request)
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
            session = _opening(job, request)
            attempts: list[Attempt] = []
            try:
                await self._sessions.create_session(session)
            except BaseException as exc:  # the job holds its reference running: end it as a failed reserve
                await run_shielded(self._dispatcher.close_after_error(job, attempts, exc))
                raise
            try:
                held = await self._dispatcher.reserve(job, actor, job_request, attempts, self._transport)
            except JobFailed:
                await run_shielded(self._never_opened(session))
                raise
            except BaseException as exc:
                await run_shielded(self._dispatcher.close_after_error(job, attempts, exc))
                await run_shielded(self._never_opened(session))
                raise
            keepalive = request.keepalive_path or held.keepalive  # the caller's, then the runner's, then none
            live = await self._opened(session, job, held, attempts, keepalive)
            live.watcher = asyncio.create_task(self._watch(live, slot.pop_all()))
        return live.session

    async def close(self, actor: ActorContext, session_id: UUID) -> Session:
        """End a session its caller may run: the session as it ended, or as it is when it already had."""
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

    async def list_sessions(self, actor: ActorContext, limit: int = 50) -> list[Session]:
        """Newest first: the caller's own; an admin's or an auditor's, every actor's in its tenant."""
        target = None if sees_every_actor(actor) else actor.actor_id
        resource = ResourceRef(kind="job", tenant_id=actor.tenant_id, owner_actor_id=target)
        self._policy.check(actor, Operation.JOBS_READ, resource)
        return await self._sessions.list_sessions(actor.tenant_id, target, limit)

    def touch(self, session_id: UUID) -> None:
        """The caller's traffic through the proxy: the idle timer starts again. The engine's keepalive
        is not traffic here."""
        live = self._live.get(session_id)
        if live is not None:
            live.last_activity = asyncio.get_running_loop().time()
            live.used, live.warned = True, False
            live.nudged.set()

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
    ) -> _Live:
        """Keep the stop address, then record the session open. Either write failing stops what it holds."""
        try:
            secret = await self._addresses.keep(session.id, reservation.control_url)
            update = {"state": "open", "opened_at": self._clock.now(), "keepalive_path": keepalive}
            opened = session.model_copy(update=update)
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

    async def _first_ending(self, live: _Live) -> SessionEnding:
        loop = asyncio.get_running_loop()
        ends_at = live.opened + live.session.max_duration_s
        funding: asyncio.Future[Any] = asyncio.ensure_future(live.reservation.ended())
        closing: asyncio.Future[Any] = asyncio.ensure_future(live.closing.wait())
        kept: asyncio.Future[Any] = asyncio.ensure_future(self._kept_alive(live))
        nudged: asyncio.Future[Any] = asyncio.ensure_future(live.nudged.wait())
        try:
            while True:
                wait = max(0.0, _next_look(live, ends_at) - loop.time())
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
                if _idle(live, now):
                    return "idle"
                _warn_if_held(live, now)
                if funding.done():  # an unfunded runner's: nothing more to wait for there
                    funding = asyncio.ensure_future(asyncio.Event().wait())
                if nudged.done():
                    live.nudged.clear()
                    nudged = asyncio.ensure_future(live.nudged.wait())
        finally:
            for waiting in (funding, closing, kept, nudged):
                waiting.cancel()

    async def _kept_alive(self, live: _Live) -> None:
        """The keepalive, until the node says the session is gone; for none, a wait that never ends."""
        path = live.session.keepalive_path
        if path is None:
            await asyncio.Event().wait()
            return
        await live.reservation.kept_alive(path, lambda: live.in_flight > 0)

    async def _end(self, live: _Live, ending: SessionEnding) -> Session:
        """Stop the reservation, record the ending, drop the stop address and end the job. Every ending
        stops: the SDK's payment loop never stops by itself while the signer skips cycles (ported from
        John's 893b235c), and a stop the orchestrator answers 404 is one it had released. The session
        stays live until its row and its job are written, so a close can try again after a failed write.
        The attempt is written succeeded before the row says closed: a restart that finds the attempt in
        flight finds the session open, and one that finds it succeeded, the lost final save (#225)."""
        await live.reservation.stop()
        await self._attempt_ended(live)
        ended = self._ended(live.session, "closed", ending)
        await self._sessions.save_session(ended, None)
        with contextlib.suppress(Exception):
            await self._addresses.forget(live.secret)
        await self._dispatcher.finish(live.job, "succeeded", None, None, live.attempts)
        self._live.pop(live.session.id, None)
        _LOG.info("session ended", extra={"event": "sessions.ended", "session_id": str(live.session.id)})
        return ended

    async def _attempt_ended(self, live: _Live) -> None:
        """The reserving attempt ends with its session, with what the session paid: it stays in flight
        while the session is open, so a restart resolves an open session as interrupted and maybe paid, not
        as a lost final save (Cursor, #225)."""
        held = live.reservation
        live.attempts[-1] = with_evidence(live.attempts[-1], held.manifest_ids, held.payment_sent).model_copy(
            update={"outcome": "succeeded", "ended_at": self._clock.now()}
        )
        await self._store.finish_attempt(live.attempts[-1])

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


def _next_look(live: _Live, ends_at: float) -> float:
    """When the watcher looks again, on the event loop's clock, unless the caller's traffic wakes it."""
    times = [ends_at]
    if not live.used:
        times.append(live.opened + min(SETUP_DEADLINE_S, live.session.idle_timeout_s))
    elif live.in_flight:
        pass  # an open request or socket holds it; its end is traffic, which wakes the watcher
    elif live.session.keepalive_path is None:
        times.append(live.last_activity + live.session.idle_timeout_s)
    elif not live.warned:
        times.append(live.last_activity + HELD_WARNING_S)
    return min(times)


def _idle(live: _Live, now: float) -> bool:
    """Idle counts the caller's traffic only. Before its first, the setup deadline; after it, the idle
    limit, which does not run while a request or socket is open or while the keepalive holds the session:
    max_duration_s is then the backstop, so a peer-to-peer call is not ended mid-call (ISS-27)."""
    if not live.used:
        return now >= live.opened + min(SETUP_DEADLINE_S, live.session.idle_timeout_s)
    if live.in_flight or live.session.keepalive_path is not None:
        return False
    return now >= live.last_activity + live.session.idle_timeout_s


def _warn_if_held(live: _Live, now: float) -> None:
    """A session only the keepalive holds, with no caller traffic for HELD_WARNING_S, is logged once: a
    runner that never stops a session its caller left keeps it paid for until max_duration_s."""
    if live.warned or live.in_flight or live.session.keepalive_path is None:
        return
    if live.used and now >= live.last_activity + HELD_WARNING_S:
        live.warned = True
        _LOG.warning(
            "a session is held by its keepalive alone",
            extra={
                "event": "sessions.held_by_keepalive",
                "session_id": str(live.session.id),
                "quiet_s": round(now - live.last_activity),
            },
        )


def _as_job(request: SessionRequest) -> JobRequest:
    """The session's job request: what the job records, and what a repeat is compared by. The reserve
    sends the runner an empty object; the limits and the keepalive path ride along, so a repeat with others
    is a conflict (the path decides whether idle runs). A request with no path compares as before it."""
    limits: dict[str, object] = {
        "max_duration_s": request.max_duration_s,
        "idle_timeout_s": request.idle_timeout_s,
    }
    if request.keepalive_path is not None:
        limits["keepalive_path"] = request.keepalive_path
    return JobRequest(
        app=request.app,
        mode="session",
        operation_ref=request.operation_ref,
        payload=limits,
        timeout_s=RESERVE_TIMEOUT_S,
    )


def _opening(job: Job, request: SessionRequest) -> Session:
    return Session(
        id=job.id, job_id=job.id, tenant_id=job.tenant_id, actor_id=job.actor_id, app=request.app,
        state="opening", proxy_path=proxy_path(job.id), created_at=job.created_at, opened_at=None,
        closed_at=None, max_duration_s=request.max_duration_s, idle_timeout_s=request.idle_timeout_s,
    )  # fmt: skip
