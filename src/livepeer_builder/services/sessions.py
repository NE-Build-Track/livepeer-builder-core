"""Persistent sessions (ISS-27, D70; docs/contracts/engine.md#persistent-sessions).

A session is a job (mode ``session``) that holds one paid reservation on a persistent runner. The
engine reserves, funds, proxies and ends it; its caller only ever sees ``proxy_path``.

Rules this module enforces:

1. Opening needs ``jobs.run`` (D70 (3)) and a free session slot, globally (``LPB_MAX_SESSIONS``) and for
   the actor (``LPB_MAX_SESSIONS_PER_ACTOR``): a full engine is ``NoCapacity`` before anything is
   written or paid.
2. A repeated ``operation_ref`` answers with the session it names, in any state, and opens nothing; a
   different request under it is ``OperationConflict`` (D70 (5)). A session that never reached a runner
   is opened again under its reference (D57).
3. The reserve is the paid call, with the job's rules: the attempt is written before it, the manifest
   before the signer is asked (D54), refusals fail over (D52, D55). It goes only to persistent runners.
4. ``control_url`` goes to the secret store, never onto a record or a log; ``app_url`` stays in memory.
5. Every ending goes through one path (``LiveSession.end``): stop funding, ``POST {control_url}/stop``,
   delete the stop secret, record the session and its job. An opened session's job is ``succeeded``
   however it ended in the engine's hands; a restart leaves it ``uncertain`` (``recover``).
6. ``engine.stop()`` lets open sessions end for ``LPB_SESSION_DRAIN_TIMEOUT_S``, then ends the rest
   ``engine_stopped``.
"""

import asyncio
import functools
import hashlib
import json
import logging
from collections.abc import AsyncIterator, Sequence
from datetime import datetime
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
    SessionRecord,
    SessionRequest,
)
from livepeer_builder.contracts.sessions import proxy_path
from livepeer_builder.errors import (
    JobFailed,
    NoCapacity,
    NotFound,
    NotImplementedInMilestone,
    RunnerCallError,
)
from livepeer_builder.protocols import (
    AccessPolicy,
    Clock,
    EngineStore,
    Reservation,
    ReservationTransport,
    RunnerTransport,
    SecretStore,
    SessionRepo,
)
from livepeer_builder.services import session_proxy
from livepeer_builder.services.admission import AdmissionLimiter
from livepeer_builder.services.dispatch import Dispatcher
from livepeer_builder.services.evidence import SignedSessionRecorder, with_evidence
from livepeer_builder.services.job_runners import Nobody
from livepeer_builder.services.operations import check_async_operation, claim_async_operation
from livepeer_builder.services.ownership import check_owner, sees_every_actor
from livepeer_builder.services.session_live import LiveSession, SessionLimits
from livepeer_builder.services.session_proxy import ProxiedReply, ProxiedSocket
from livepeer_builder.utils import run_shielded

_LOG = logging.getLogger(__name__)
_FAILED_ENDINGS: frozenset[SessionEnding] = frozenset({"interrupted", "open_failed"})


def session_fingerprint(request: SessionRequest) -> str:
    """What a repeated open must repeat: the app. Limits may differ between repeats, as a job's do."""
    canonical = json.dumps({"app": request.app, "mode": "session"}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def control_secret_name(session_id: UUID) -> str:
    return f"lps/{session_id}"  # what the stop secret is, for people and the store: not its reference


class SessionService:
    """``engine.sessions`` (``SessionManager``)."""

    def __init__(
        self,
        store: EngineStore,
        dispatcher: Dispatcher,
        transport: RunnerTransport,
        policy: AccessPolicy,
        admission: AdmissionLimiter,
        secrets: SecretStore,
        clock: Clock,
        limits: SessionLimits | None = None,
    ) -> None:
        self._store = store
        self._dispatcher = dispatcher
        self._transport = transport if isinstance(transport, ReservationTransport) else None
        self._sessions = store if isinstance(store, SessionRepo) else None
        self._policy = policy
        self._admission = admission
        self._secrets = secrets
        self._clock = clock
        self.limits = limits or SessionLimits()
        self._live: dict[UUID, LiveSession] = {}
        self._opening: dict[tuple[str, str], int] = {}  # held slots, by (tenant, actor), opening or open

    # -- the facade ------------------------------------------------------------------------------------------

    async def open(self, actor: ActorContext, request: SessionRequest) -> Session:
        """Reserve a persistent runner for ``request.app`` and return the open session. Raises
        ``NoCapacity`` (before anything is written), ``JobFailed`` (the session's job, when no runner
        could be reserved) and, for a reference, ``OperationConflict``."""
        self._policy.check(actor, Operation.JOBS_RUN)
        self._admission.check_runs_jobs()
        transport, sessions = self._required()
        OPERATION_REPLAYED.set(False)
        fingerprint = session_fingerprint(request)
        held, retrying = await check_async_operation(
            self._store, actor, request.operation_ref, fingerprint, mode="session"
        )
        if held is not None:
            OPERATION_REPLAYED.set(True)
            return await self._session_of(held)
        owner = (actor.tenant_id, actor.actor_id)
        self._take_slot(owner)
        try:
            job = self._new_job(actor, request)
            write = functools.partial(self._store.create_job, job, fingerprint)
            held = await claim_async_operation(write, retrying, mode="session")
            if held is not None:
                OPERATION_REPLAYED.set(True)
                return await self._session_of(held)
            session = self._new_session(job, request)
            await sessions.put_session(SessionRecord(session=session))
            return await run_shielded(self._reserve(actor, job, session, request, transport, sessions))
        finally:
            self._give_slot(owner)

    async def close(self, actor: ActorContext, session_id: UUID) -> Session:
        """End the caller's session (``closed``). Closing a session that already ended answers with it."""
        session = await self._owned(actor, Operation.JOBS_RUN, session_id)
        live = self._live.get(session.id)
        if live is not None:
            await asyncio.wait([live.end("closed")])
        return await self._read(session.id) or session

    async def get(self, actor: ActorContext, session_id: UUID) -> Session:
        return await self._owned(actor, Operation.JOBS_READ, session_id)

    async def list_sessions(
        self, actor: ActorContext, *, limit: int = 50, before: datetime | None = None
    ) -> Sequence[Session]:
        """The caller's sessions; an admin's are every actor's in its tenant, as job reads are (D44)."""
        _, sessions = self._required()
        target = None if sees_every_actor(actor) else actor.actor_id
        resource = ResourceRef(kind="job", tenant_id=actor.tenant_id, owner_actor_id=target)
        self._policy.check(actor, Operation.JOBS_READ, resource)
        records = await sessions.list_sessions(actor.tenant_id, target, limit=limit, before=before)
        return [record.session for record in records]

    # -- for the proxy ---------------------------------------------------------------------------------------

    async def live(self, actor: ActorContext, session_id: UUID) -> LiveSession:
        """The open session the caller may send traffic to. ``NotFound`` for another actor's, which an
        admin may read but never use, and for one that is not open."""
        session = await self._owned(actor, Operation.JOBS_RUN, session_id)
        live = self._live.get(session.id)
        if live is None or live.finished or session.actor_id != actor.actor_id:
            raise NotFound(f"session {session_id} is not open")
        return live

    async def request(
        self,
        actor: ActorContext,
        session_id: UUID,
        method: str,
        path: str,
        query: str,
        headers: tuple[tuple[str, str], ...],
        body: AsyncIterator[bytes] | bytes,
    ) -> ProxiedReply:
        """One HTTP or SSE request through the caller's open session (``session_proxy.request``)."""
        live = await self.live(actor, session_id)
        return await session_proxy.request(live, method, path, query, headers, body)

    async def websocket(
        self,
        actor: ActorContext,
        session_id: UUID,
        path: str,
        query: str,
        headers: tuple[tuple[str, str], ...],
        subprotocols: tuple[str, ...],
    ) -> ProxiedSocket:
        """A WebSocket to the runner through the caller's open session (``session_proxy.websocket``)."""
        live = await self.live(actor, session_id)
        return await session_proxy.websocket(live, path, query, headers, subprotocols)

    # -- lifecycle -------------------------------------------------------------------------------------------

    async def recover(self) -> int:
        """After a restart: every session left opening or open was interrupted. Its job is resolved by
        ``recover_interrupted`` (a paid in-flight attempt is ``uncertain``); here the session is stopped
        at its orchestrator, best effort, from its stored stop address, and recorded ``interrupted``."""
        if self._sessions is None:
            return 0
        records = await self._sessions.unended_sessions()
        for record in records:
            await self._stop_stored(record.control_ref)
            ended = _ended(record.session, "interrupted", self._clock.now())
            await self._sessions.put_session(SessionRecord(session=ended))
        if records:
            _LOG.info(
                "interrupted sessions resolved", extra={"event": "sessions.recovered", "count": len(records)}
            )
        return len(records)

    async def drain(self) -> None:
        """Engine shutdown: open sessions may end for ``drain_timeout_s``; the rest end ``engine_stopped``.
        Returns once every end is recorded, so the store is never closed under a final write."""
        open_now = list(self._live.values())
        if not open_now:
            return
        waits = [asyncio.ensure_future(live.ended.wait()) for live in open_now]
        _, pending = await asyncio.wait(waits, timeout=self.limits.drain_timeout_s)
        for waiting in pending:
            waiting.cancel()
        ends = [live.end("engine_stopped") for live in open_now]
        await asyncio.wait(ends)
        _LOG.info("closed open sessions", extra={"event": "sessions.drained", "count": len(open_now)})

    # -- opening ---------------------------------------------------------------------------------------------

    def _required(self) -> tuple[ReservationTransport, SessionRepo]:
        if self._transport is None or self._sessions is None:
            missing = "transport" if self._transport is None else "store"
            raise NotImplementedInMilestone(
                f"persistent sessions with a supplied {missing} that has no session support", "M4", "ISS-27"
            )
        return self._transport, self._sessions

    def _take_slot(self, owner: tuple[str, str]) -> None:
        """Count a session opening for ``owner``, or refuse it. No await between the check and the count."""
        limits = self.limits
        if limits.max_sessions is not None and sum(self._opening.values()) >= limits.max_sessions:
            raise NoCapacity("engine is at its concurrent session limit")
        if limits.max_per_actor is not None and self._opening.get(owner, 0) >= limits.max_per_actor:
            raise NoCapacity("the actor is at its concurrent session limit")
        self._opening[owner] = self._opening.get(owner, 0) + 1

    def _give_slot(self, owner: tuple[str, str]) -> None:
        """Called when an open returns or fails; an open session holds its own slot (``_hold``)."""
        self._opening[owner] -= 1
        if not self._opening[owner]:
            del self._opening[owner]

    def _hold(self, owner: tuple[str, str]) -> None:
        self._opening[owner] = self._opening.get(owner, 0) + 1

    async def _reserve(
        self,
        actor: ActorContext,
        job: Job,
        session: Session,
        request: SessionRequest,
        transport: ReservationTransport,
        sessions: SessionRepo,
    ) -> Session:
        attempts: list[Attempt] = []
        try:
            reservation = await self._reserved(job, actor, request, attempts, transport)
        except BaseException as error:
            if not isinstance(error, JobFailed):
                await self._dispatcher.close_after_error(job, attempts, error)
            await sessions.put_session(
                SessionRecord(session=_ended(session, "open_failed", self._clock.now()))
            )
            raise
        try:
            ref = await self._secrets.put(control_secret_name(session.id), reservation.control_url)
            opened = session.model_copy(update={"state": "open", "opened_at": self._clock.now()})
            await sessions.put_session(SessionRecord(session=opened, control_ref=ref.ref))
        except BaseException as error:  # not recorded open: stop it now, and end the job as engine-stopped
            await reservation.stop()
            await self._dispatcher.close_after_error(job, attempts, error)
            await sessions.put_session(
                SessionRecord(session=_ended(session, "open_failed", self._clock.now()))
            )
            raise
        owner = (actor.tenant_id, actor.actor_id)
        self._hold(owner)
        live = LiveSession(
            session=opened,
            job=job,
            attempts=attempts,
            reservation=reservation,
            control_ref=ref.ref,
            limits=self.limits,
            on_end=functools.partial(self._finish, owner=owner),
        )
        self._live[opened.id] = live
        _LOG.info("session opened", extra={"event": "sessions.opened", "job_id": str(job.id), "app": job.app})
        return opened

    async def _reserved(
        self,
        job: Job,
        actor: ActorContext,
        request: SessionRequest,
        attempts: list[Attempt],
        transport: ReservationTransport,
    ) -> Reservation:
        """The reserve with failover, as ``Dispatcher.open`` runs a stream's first request (D52 to D55)."""
        as_job = JobRequest(app=request.app)  # what selection orders by; three attempts at most
        try:
            candidates, credential = await self._dispatcher.runners.choose(
                job.id, actor, as_job, queued=False, session=True
            )
        except Nobody as nobody:
            raise await self._dispatcher.fail(job, attempts, nobody.kind, str(nobody)) from nobody
        last: RunnerCallError | None = None
        for number, runner in enumerate(candidates, start=1):
            await self._dispatcher.start_attempt(job, number, runner, credential, attempts)
            recorder = SignedSessionRecorder(self._store, attempts)
            try:
                reservation = await transport.reserve(
                    runner, credential.token, recorder, timeout_s=self.limits.reserve_timeout_s
                )
            except RunnerCallError as error:
                failed = await self._dispatcher.attempt_failed(job, attempts, error, runner, candidates)
                if failed is not None:
                    raise failed from error
                last = error
                continue
            # Recorded now, still in flight: a restart while the session is open finds it paid (uncertain).
            attempts[-1] = with_evidence(attempts[-1], reservation.manifest_ids, reservation.payment_sent)
            attempts[-1] = attempts[-1].model_copy(
                update={"status_code": 200, "timings": reservation.timings}
            )
            try:
                await self._store.finish_attempt(attempts[-1])
            except BaseException:
                await reservation.stop()
                raise
            return reservation
        assert last is not None  # choose() raised for no runner, so one was tried
        raise await self._dispatcher.exhausted(job, attempts, last)

    # -- ending ----------------------------------------------------------------------------------------------

    async def _finish(self, live: LiveSession, ending: SessionEnding, *, owner: tuple[str, str]) -> None:
        """The one ending of an open session: stop funding and the session, drop the stop secret,
        record the attempt, the job and the session. Bounded by ``finalize_timeout_s``."""
        try:
            async with asyncio.timeout(self.limits.finalize_timeout_s):
                await live.reservation.stop()
            await self._delete_secret(live.control_ref)
            async with asyncio.timeout(self.limits.finalize_timeout_s):
                await self._record(live, ending)
        finally:
            self._live.pop(live.session.id, None)
            self._give_slot(owner)
        _LOG.info(
            "session ended",
            extra={"event": "sessions.ended", "job_id": str(live.job.id), "ending": ending},
        )

    async def _record(self, live: LiveSession, ending: SessionEnding) -> None:
        now = self._clock.now()
        live.attempts[-1] = live.attempts[-1].model_copy(update={"outcome": "succeeded", "ended_at": now})
        await self._store.finish_attempt(live.attempts[-1])
        await self._dispatcher.finish(live.job, "succeeded", None, None, live.attempts)
        assert self._sessions is not None
        await self._sessions.put_session(SessionRecord(session=_ended(live.session, ending, now)))

    async def _stop_stored(self, control_ref: str | None) -> None:
        if control_ref is None or self._transport is None:
            return
        try:
            control_url = await self._secrets.get(SecretRef(ref=control_ref))
            await self._transport.stop_reserved(control_url)
        except Exception as error:
            _LOG.warning(
                "could not stop an interrupted session",
                extra={"event": "sessions.stop_failed", "error_type": type(error).__name__},
            )
        await self._delete_secret(control_ref)

    async def _delete_secret(self, control_ref: str | None) -> None:
        if control_ref is None:
            return
        try:
            await self._secrets.delete(SecretRef(ref=control_ref))
        except Exception as error:
            _LOG.warning(
                "could not delete a session's stop secret",
                extra={"event": "sessions.secret_delete_failed", "error_type": type(error).__name__},
            )

    # -- reads -----------------------------------------------------------------------------------------------

    async def _owned(self, actor: ActorContext, operation: Operation, session_id: UUID) -> Session:
        """Permission (403), then the session, then ownership (404), as a job read (services/ownership.py)."""
        self._policy.check(actor, operation)
        session = await self._read(session_id)
        if session is None:
            raise NotFound(f"session {session_id} not found")
        resource = ResourceRef(kind="job", tenant_id=session.tenant_id, owner_actor_id=session.actor_id)
        check_owner(self._policy, actor, operation, resource, f"session {session_id} not found")
        return session

    async def _read(self, session_id: UUID) -> Session | None:
        _, sessions = self._required()
        record = await sessions.get_session(session_id)
        return None if record is None else record.session

    async def _session_of(self, job: Job) -> Session:
        """The session a repeated open names. Its job is ``session`` mode, so its row exists, unless the
        open failed before it was written: then the job alone says how it ended."""
        session = await self._read(job.id)
        if session is not None:
            return session
        now = job.completed_at or self._clock.now()
        base = self._new_session(job, SessionRequest(app=job.app))
        return _ended(base, "open_failed", now) if job.state not in ("queued", "running") else base

    def _new_job(self, actor: ActorContext, request: SessionRequest) -> Job:
        return Job(
            id=uuid4(),
            actor_id=actor.actor_id,
            tenant_id=actor.tenant_id,
            operation_ref=request.operation_ref,
            mode="session",
            app=request.app,
            capability=None,
            model=None,
            state="running",
            attempts=(),
            failure=None,
            result=None,
            usage=None,
            created_at=self._clock.now(),
            completed_at=None,
        )

    @staticmethod
    def _new_session(job: Job, request: SessionRequest) -> Session:
        return Session(
            id=job.id,
            job_id=job.id,
            tenant_id=job.tenant_id,
            actor_id=job.actor_id,
            app=job.app,
            state="opening",
            proxy_path=proxy_path(job.id),
            opened_at=None,
            closed_at=None,
            max_duration_s=request.max_duration_s,
            idle_timeout_s=request.idle_timeout_s,
        )


def _ended(session: Session, ending: SessionEnding, at: datetime) -> Session:
    state = "failed" if ending in _FAILED_ENDINGS else "closed"
    return session.model_copy(update={"state": state, "ending": ending, "closed_at": at})
