"""The FakeEngine's persistent sessions (ISS-27): the engine's ``SessionManager`` rules, with no runner and
no payment.

As the engine: ``jobs.run`` opens, closes and uses a session and ``jobs.read`` reads one; another actor's is
``NotFound``, and an admin reads and closes one but does not use it. The request's ceilings and the
per-actor limit are checked first. A repeated ``operation_ref`` answers the session it names, with
``OPERATION_REPLAYED`` set, and another request under it is ``OperationConflict``. An app no persistent
runner serves fails the job ``no_offering`` and the session ``failed`` / ``open_failed``. An open session's
job is ``running``, with one paid attempt on the app's first persistent runner; a close ends the session
``closed`` and its job ``succeeded``.

``forward`` answers with the next of ``replies`` for the session's app, or echoes the request (status
200, its body and content type), and records each request in ``forwarded``. The fake has no clock: a
session ends only when it is closed (``end`` lets a test end one another way).
"""

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID

from livepeer_builder.contracts import (
    OPERATION_REPLAYED,
    ActorContext,
    Attempt,
    Failure,
    Operation,
    ProxiedRequest,
    ResourceRef,
    Session,
    SessionEnding,
    SessionRequest,
)
from livepeer_builder.contracts.paging import MOST_JOBS, SESSIONS
from livepeer_builder.errors import (
    InvalidCursor,
    InvalidRequest,
    JobFailed,
    NoCapacity,
    NotFound,
    OperationConflict,
)
from livepeer_builder.protocols import SessionSocket
from livepeer_builder.services.ownership import check_owner, check_session_user, sees_every_actor
from livepeer_builder.services.paging import after_job, page_limit
from livepeer_builder.services.request_identity import request_fingerprint
from livepeer_builder.services.sessions import SessionLimits, opening_session, session_job_request
from livepeer_builder.store.sessions import NOT_IN_THE_LIST
from livepeer_builder.testing.fake_jobs import FakeJobs
from livepeer_builder.testing.fake_reservations import (
    ScriptedProxiedReply,
    ScriptedReply,
    ScriptedSocket,
    echo,
)
from livepeer_builder.testing.signing import signed_once


class FakeSessions:
    def __init__(self, jobs: FakeJobs, limits: SessionLimits | None = None) -> None:
        self._jobs = jobs
        self.limits = limits or SessionLimits()
        self.replies: dict[str, list[ScriptedReply]] = {}  # by app: what forward answers, in order
        self.forwarded: list[tuple[UUID, ProxiedRequest]] = []
        self.sockets: dict[str, list[ScriptedSocket]] = {}  # by app: what connect opens, in order
        self.connected: list[tuple[UUID, ScriptedSocket]] = []
        self._endings: dict[UUID, asyncio.Event] = {}  # set when a session ends: its sockets close
        self._sessions: dict[UUID, Session] = {}
        self._operations: dict[tuple[str, str, str], tuple[str, UUID]] = {}
        self._never = asyncio.Event()  # a held reply ends when its test sets its own event

    async def open(  # NOSONAR - async by protocol (SessionManager); the fake awaits nothing
        self, actor: ActorContext, request: SessionRequest
    ) -> Session:
        policy = self._jobs.policy
        policy.check(actor, Operation.JOBS_RUN, ResourceRef(kind="job", tenant_id=actor.tenant_id))
        OPERATION_REPLAYED.set(False)
        for name, asked, most in (
            ("max_duration_s", request.max_duration_s, self.limits.max_duration_s),
            ("idle_timeout_s", request.idle_timeout_s, self.limits.max_idle_s),
        ):
            if asked > most:
                raise InvalidRequest(f"{name} may be at most {most}")
        job_request = session_job_request(request)
        fingerprint = request_fingerprint(job_request)
        key = (actor.tenant_id, actor.actor_id, request.operation_ref or "")
        if request.operation_ref is not None and key in self._operations:
            held, session_id = self._operations[key]
            if held != fingerprint:
                raise OperationConflict(self._jobs.owned(actor, Operation.JOBS_READ, session_id))
            OPERATION_REPLAYED.set(True)
            return self._sessions[session_id]
        if sum(self._open_of(actor)) >= self.limits.max_per_actor:
            most = self.limits.max_per_actor
            raise NoCapacity(f"the actor has {most} sessions open (LPB_MAX_SESSIONS_PER_ACTOR)")
        job = self._jobs.record(actor, job_request, "running", None)
        offered = self._jobs.discovery.candidates(request.app)
        runners = [runner for runner in offered if runner.mode == "persistent"]
        if request.operation_ref is not None:
            self._operations[key] = (fingerprint, job.id)
        now = datetime.now(UTC)
        if not runners:
            failure = Failure(kind="no_offering", message=f"no persistent runner serves app {request.app}")
            ended = {"state": "failed", "failure": failure, "attempts": (), "completed_at": now}
            failed = self._jobs.keep(job.model_copy(update=ended))
            self._sessions[job.id] = opening_session(job, request).model_copy(
                update={"state": "failed", "ending": "open_failed", "closed_at": now}
            )
            raise JobFailed(self._jobs.shown(actor, failed))
        runner = runners[0]
        attempt = Attempt(
            job_id=job.id, number=1, runner_url=runner.url, orchestrator_url=runner.orchestrator_url,
            allocation_id=None, sessions=(signed_once("manifest-1"),), payment_sent=True,
            outcome="in_flight", status_code=200, started_at=now, ended_at=None,
        )  # fmt: skip  # in flight while the session is open, as the engine's (Cursor, #225)
        self._jobs.keep(job.model_copy(update={"attempts": (attempt,)}))
        update = {
            "state": "open",
            "opened_at": now,
            "keepalive_path": request.keepalive_path,
        }  # a fake runner declares none
        session = opening_session(job, request).model_copy(update=update)
        self._sessions[job.id] = session
        return session

    async def close(  # NOSONAR - async by protocol (SessionManager); the fake awaits nothing
        self, actor: ActorContext, session_id: UUID
    ) -> Session:
        session = self._owned(actor, Operation.JOBS_RUN, session_id)
        return self.end(session.id, "closed") if session.state == "open" else session

    async def get(  # NOSONAR - async by protocol (SessionManager); the fake awaits nothing
        self, actor: ActorContext, session_id: UUID
    ) -> Session:
        return self._owned(actor, Operation.JOBS_READ, session_id)

    async def list_sessions(  # NOSONAR - async by protocol (SessionManager); the fake awaits nothing
        self, actor: ActorContext, *, limit: int = 50, cursor: str | None = None
    ) -> Sequence[Session]:
        target = None if sees_every_actor(actor) else actor.actor_id
        resource = ResourceRef(kind="job", tenant_id=actor.tenant_id, owner_actor_id=target)
        self._jobs.policy.check(actor, Operation.JOBS_READ, resource)
        page_limit(limit, MOST_JOBS)
        after = after_job(cursor, SESSIONS)
        scope = [
            session
            for session in self._sessions.values()
            if session.tenant_id == actor.tenant_id and target in (None, session.actor_id)
        ]
        found = sorted(scope, key=lambda session: (session.created_at, str(session.id)), reverse=True)
        if after is not None:
            anchor = next((session for session in scope if session.id == after), None)
            if anchor is None:
                raise InvalidCursor(NOT_IN_THE_LIST)
            found = [s for s in found if (s.created_at, str(s.id)) < (anchor.created_at, str(anchor.id))]
        return found[:limit]

    async def forward(  # NOSONAR - async by protocol (SessionManager); the fake awaits nothing
        self, actor: ActorContext, session_id: UUID, request: ProxiedRequest
    ) -> ScriptedProxiedReply:
        session = self._owned(actor, Operation.JOBS_RUN, session_id)
        check_session_user(actor, session)
        if session.state != "open":
            raise NotFound(f"session {session_id} is not open")
        self.forwarded.append((session.id, request))
        waiting = self.replies.get(session.app) or []
        return ScriptedProxiedReply(waiting.pop(0) if waiting else echo(request), self._never)

    async def connect(  # NOSONAR - async by protocol (SessionManager); the fake awaits nothing
        self, actor: ActorContext, session_id: UUID, request: ProxiedRequest
    ) -> SessionSocket:
        """An echo socket (``ScriptedSocket``), or the next of ``sockets`` for the session's app."""
        session = self._owned(actor, Operation.JOBS_RUN, session_id)
        check_session_user(actor, session)
        if session.state != "open":
            raise NotFound(f"session {session_id} is not open")
        waiting = self.sockets.get(session.app) or []
        socket = (waiting.pop(0) if waiting else ScriptedSocket()).opened(request, self._ended(session.id))
        socket.relay = session.relay
        self.connected.append((session.id, socket))
        return socket

    def end(self, session_id: UUID, ending: SessionEnding) -> Session:
        """End an open session as the engine would: the session closed with ``ending``, its reserving attempt
        and its job succeeded."""
        now = datetime.now(UTC)
        update = {"state": "closed", "ending": ending, "closed_at": now}
        ended = self._sessions[session_id].model_copy(update=update)
        self._sessions[session_id] = ended
        for held_by, socket in self.connected:
            if held_by == session_id:
                socket.ending = ending
        self._ended(session_id).set()
        job = self._jobs.held(session_id)
        attempts = tuple(
            a.model_copy(update={"outcome": "succeeded", "ended_at": now}) if a.outcome == "in_flight" else a
            for a in job.attempts
        )
        self._jobs.keep(
            job.model_copy(update={"state": "succeeded", "completed_at": now, "attempts": attempts})
        )
        return ended

    def _ended(self, session_id: UUID) -> asyncio.Event:
        return self._endings.setdefault(session_id, asyncio.Event())

    def _open_of(self, actor: ActorContext) -> list[int]:
        return [
            1
            for session in self._sessions.values()
            if session.state == "open"
            and (session.tenant_id, session.actor_id) == (actor.tenant_id, actor.actor_id)
        ]

    def _owned(self, actor: ActorContext, operation: Operation, session_id: UUID) -> Session:
        """As the engine: the permission (403), then the session, then its owner (404)."""
        policy = self._jobs.policy
        policy.check(actor, operation, ResourceRef(kind="job", tenant_id=actor.tenant_id))
        missing = f"session {session_id} not found"
        session = self._sessions.get(session_id)
        if session is None:
            raise NotFound(missing)
        resource = ResourceRef(kind="job", tenant_id=session.tenant_id, owner_actor_id=session.actor_id)
        check_owner(policy, actor, operation, resource, missing)
        return session
