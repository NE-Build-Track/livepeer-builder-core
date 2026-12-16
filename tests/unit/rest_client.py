"""A test-only ``ActorApi`` over REST (ISS-29, D72 point 6): the facade contract's third side.

Each call goes through ``create_app`` on an ``httpx.ASGITransport``, as the actor the case names: a test
authenticator reads that actor from a header (``ActorFromHeader``), so the engine's policy and the answer
rule run as they do for any credential. A problem answer is turned back into the engine error its ``code``
names, with the job it carries, so a case that passes on the facade and on the FakeEngine passes here only
when REST answers the same. ``PROBLEM_ERRORS`` must hold every code REST answers with: a code it does not
know fails the case.

Members with no route (``discovery.candidates``, the lifecycle) and the synchronous ones (``health``,
``discovery.runners``) are the facade's alone, and a case that needs them stays on the two facade sides.
"""

from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx

from livepeer_builder.contracts import (
    ActorContext,
    Allowance,
    AuthRequest,
    CostSummary,
    EventPage,
    Job,
    JobCost,
    JobRequest,
    JobResult,
    Me,
    Session,
    SessionRequest,
)
from livepeer_builder.contracts.http import OCTET_STREAM
from livepeer_builder.errors import (
    AccessDenied,
    CursorExpired,
    EngineError,
    IdentityUnavailable,
    InvalidCursor,
    InvalidRequest,
    JobFailed,
    JobNotFinished,
    JobNotQueued,
    NoCapacity,
    NotAuthenticated,
    NotFound,
    NotProvisioned,
    OperationConflict,
    OperationExists,
    OperationInProgress,
    ProviderUnavailable,
    ResultExpired,
    SessionAppUnavailable,
)
from livepeer_builder.http import create_app
from livepeer_builder.utils import json_body

ACTOR_HEADER = "x-test-actor"
JOB_ID = "livepeer-job-id"


def as_actor(actor: ActorContext) -> dict[str, str]:
    return {ACTOR_HEADER: actor.model_dump_json()}


def instant(when: datetime) -> str:
    """``when`` as a query time. REST refuses one with no offset (T25), and the facade reads such a time
    as UTC, so that is the offset sent. Any other offset is sent as given: REST judges its range itself."""
    return (when if when.utcoffset() is not None else when.replace(tzinfo=UTC)).isoformat()


class ActorFromHeader:
    """The case's actor, from the header the REST side sends: as a deployment's own authenticator would
    read an identity provider's token. No engine key is involved."""

    async def authenticate(self, request: AuthRequest) -> ActorContext | None:
        sent = request.header(ACTOR_HEADER)
        return None if sent is None else ActorContext.model_validate_json(sent)

    def challenge(self) -> str | None:
        return None


def _job(body: dict[str, Any]) -> Job:
    return Job.model_validate(body["job"])


def _gone(body: dict[str, Any]) -> ResultExpired:
    """``result_expired``: its ``detail`` is the whole sentence, so the facade's ``why`` is what follows the
    prefix ``ResultExpired`` puts before it (not the sentence again; Cursor, #235)."""
    job = _job(body)
    prefix = f"the result of job {job.id} is gone: "
    detail = str(body["detail"])
    return ResultExpired(job, detail.removeprefix(prefix))


def _wait(body: dict[str, Any], default: int) -> int:
    """The ``Retry-After`` REST answered beside the problem (``RETRY_AFTER_S``, set by ``raise_problem``)."""
    return int(body.get(RETRY_AFTER_S) or default)


RETRY_AFTER_S = "retry_after_s"  # the Retry-After header, carried to the mapping with the body


# Each problem code REST answers with, and the error the facade raises for it.
PROBLEM_ERRORS: dict[str, Callable[[dict[str, Any]], EngineError]] = {
    "not_authenticated": lambda body: NotAuthenticated(body["detail"]),
    "access_denied": lambda body: AccessDenied(body["detail"]),
    "not_found": lambda body: NotFound(body["detail"]),
    "invalid_request": lambda body: InvalidRequest(body["detail"]),
    "validation_failed": lambda body: InvalidRequest(
        "; ".join(str(e["msg"]) for e in body.get("errors", ()))
    ),
    "invalid_cursor": lambda body: InvalidCursor(body["detail"]),
    "cursor_expired": lambda body: CursorExpired(
        body["detail"], floor=body["floor"], resume_after=body["resume_after"], epoch=body["epoch"]
    ),
    "job_failed": lambda body: JobFailed(_job(body)),
    "operation_exists": lambda body: OperationExists(_job(body)),
    "operation_in_progress": lambda body: OperationInProgress(_job(body), _wait(body, 1)),
    "operation_conflict": lambda body: OperationConflict(_job(body), body["detail"]),
    "job_not_finished": lambda body: JobNotFinished(_job(body), _wait(body, 1)),
    "job_not_queued": lambda body: JobNotQueued(_job(body)),
    "result_expired": _gone,
    "no_capacity": lambda body: NoCapacity(body["detail"], _wait(body, 5)),
    "not_provisioned": lambda body: NotProvisioned(body["detail"]),
    # answered at authentication, before any facade call, as not_authenticated is
    "identity_unavailable": lambda body: IdentityUnavailable(body["detail"]),
    "provider_unavailable": lambda body: ProviderUnavailable(body["detail"]),
    "session_app_unavailable": lambda body: SessionAppUnavailable(body["detail"]),
}


class RestJobs:
    def __init__(self, rest: "RestEngine") -> None:
        self._rest = rest
        self.streaming = RestStreaming(rest) if rest.streams else None

    async def run(self, actor: ActorContext, request: JobRequest) -> JobResult:
        answer = await self._rest.send(actor, "POST", "/v1/jobs", json=request.model_dump(mode="json"))
        job = await self.get(actor, UUID(answer.headers[JOB_ID]))
        content_type = answer.headers.get("content-type", OCTET_STREAM)
        data = json_body(answer.content, content_type)  # as the facade works it out (Cursor, #235)
        return JobResult(
            job=job,
            status_code=answer.status_code,
            content=answer.content,
            content_type=content_type,
            data=data,
        )

    async def submit(self, actor: ActorContext, request: JobRequest) -> Job:
        answer = await self._rest.send(actor, "POST", "/v1/jobs", json=request.model_dump(mode="json"))
        return Job.model_validate(answer.json())

    async def get(self, actor: ActorContext, job_id: UUID) -> Job:
        return Job.model_validate((await self._rest.send(actor, "GET", f"/v1/jobs/{job_id}")).json())

    async def list_jobs(
        self,
        actor: ActorContext,
        *,
        limit: int = 50,
        before: datetime | None = None,
        cursor: str | None = None,
    ) -> Sequence[Job]:
        query: dict[str, str] = {"limit": str(limit)}
        if before is not None:
            query["before"] = before.isoformat()
        if cursor is not None:
            query["cursor"] = cursor
        answer = await self._rest.send(actor, "GET", "/v1/jobs", params=query)
        return [Job.model_validate(item) for item in answer.json()]

    async def result(self, actor: ActorContext, job_id: UUID) -> JobResult:
        answer = await self._rest.send(actor, "GET", f"/v1/jobs/{job_id}/result")
        content_type = answer.headers.get("content-type", OCTET_STREAM)
        data = json_body(answer.content, content_type)
        job = await self.get(actor, job_id)
        return JobResult(
            job=job, status_code=200, content=answer.content, content_type=content_type, data=data
        )

    async def cancel(self, actor: ActorContext, job_id: UUID) -> Job:
        return Job.model_validate((await self._rest.send(actor, "POST", f"/v1/jobs/{job_id}/cancel")).json())

    async def report_usage(self, actor: ActorContext, job_id: UUID, quantities: Mapping[str, int]) -> Job:
        body = {"quantities": dict(quantities)}
        return Job.model_validate(
            (await self._rest.send(actor, "POST", f"/v1/jobs/{job_id}/usage", json=body)).json()
        )


class RestStreaming:
    """``POST /v1/jobs?stream=true``: a stream a caller reads to its end, or stops by leaving."""

    def __init__(self, rest: "RestEngine") -> None:
        self._rest = rest

    async def stream(self, actor: ActorContext, request: JobRequest) -> "RestStream":
        sent = self._rest._client.stream(
            "POST",
            "/v1/jobs",
            params={"stream": "true"},
            json=request.model_dump(mode="json"),
            headers=as_actor(actor),
        )
        answer = await sent.__aenter__()
        if answer.status_code >= 400 and "problem" in answer.headers.get("content-type", ""):
            await answer.aread()
            await sent.__aexit__(None, None, None)
            await self._rest.raise_problem(actor, answer)
        job = await self._rest.jobs.get(actor, UUID(answer.headers[JOB_ID]))
        return RestStream(self._rest, actor, sent, answer, job)


class RestStream:
    """A stream over REST. Its end is read back from the job, as a REST caller would: a job that did not
    succeed raises ``JobFailed`` once the body ends, as the facade's stream raises it."""

    def __init__(
        self, rest: "RestEngine", actor: ActorContext, sent: Any, answer: httpx.Response, job: Job
    ) -> None:
        self._rest, self._actor, self._sent, self._answer = rest, actor, sent, answer
        self.job, self.finished = job, False
        self.status_code = answer.status_code
        self.content_type = answer.headers.get("content-type", OCTET_STREAM)
        self.headers = tuple((name, value) for name, value in answer.headers.items() if name != JOB_ID)

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._chunks()

    async def _chunks(self) -> AsyncIterator[bytes]:
        async for chunk in self._answer.aiter_raw():
            yield chunk
        await self.aclose()
        if self.job.state != "succeeded":
            raise JobFailed(self.job)

    async def __aenter__(self) -> "RestStream":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Leave: the engine sees its caller go (D38), and the job's end is read back."""
        if not self.finished:
            self.finished = True
            await self._sent.__aexit__(None, None, None)
            self.job = await self._rest.jobs.get(self._actor, self.job.id)

    async def complete(self) -> None:
        raise NotImplementedError("a REST caller cannot say it has what it needs: it leaves (aclose)")

    async def disconnected(self) -> None:
        raise NotImplementedError("a REST caller's disconnect is aclose")


class RestCosts:
    def __init__(self, rest: "RestEngine") -> None:
        self._rest = rest

    async def for_job(self, actor: ActorContext, job_id: UUID) -> JobCost:
        return JobCost.model_validate((await self._rest.send(actor, "GET", f"/v1/jobs/{job_id}/cost")).json())

    async def summary(
        self,
        actor: ActorContext,
        start: datetime | None = None,
        end: datetime | None = None,
        actor_id: str | None = None,
    ) -> CostSummary:
        query = {name: instant(when) for name, when in (("start", start), ("end", end)) if when is not None}
        if actor_id is not None:
            query["actor_id"] = actor_id
        answer = await self._rest.send(actor, "GET", "/v1/costs/summary", params=query)
        return CostSummary.model_validate(answer.json())


class RestAllowance:
    def __init__(self, rest: "RestEngine") -> None:
        self._rest = rest

    async def allowance(self, actor: ActorContext, actor_id: str | None = None) -> Allowance:
        query = {} if actor_id is None else {"actor_id": actor_id}
        return Allowance.model_validate(
            (await self._rest.send(actor, "GET", "/v1/allowance", params=query)).json()
        )


class RestSessions:
    def __init__(self, rest: "RestEngine") -> None:
        self._rest = rest

    async def open(self, actor: ActorContext, request: SessionRequest) -> Session:
        answer = await self._rest.send(actor, "POST", "/v1/sessions", json=request.model_dump(mode="json"))
        return Session.model_validate(answer.json())

    async def get(self, actor: ActorContext, session_id: UUID) -> Session:
        return Session.model_validate(
            (await self._rest.send(actor, "GET", f"/v1/sessions/{session_id}")).json()
        )

    async def list_sessions(
        self, actor: ActorContext, *, limit: int = 50, cursor: str | None = None
    ) -> Sequence[Session]:
        query = {"limit": str(limit), **({} if cursor is None else {"cursor": cursor})}
        answer = await self._rest.send(actor, "GET", "/v1/sessions", params=query)
        return [Session.model_validate(item) for item in answer.json()]

    async def close(self, actor: ActorContext, session_id: UUID) -> Session:
        answer = await self._rest.send(actor, "POST", f"/v1/sessions/{session_id}/close")
        return Session.model_validate(answer.json())


class RestEvents:
    def __init__(self, rest: "RestEngine") -> None:
        self._rest = rest

    async def after(
        self, actor: ActorContext, cursor: int, limit: int = 500, epoch: str | None = None
    ) -> EventPage:
        query = {"after": str(cursor), "limit": str(limit), **({} if epoch is None else {"epoch": epoch})}
        answer = await self._rest.send(actor, "GET", "/v1/events", params=query)
        return EventPage.model_validate(answer.json())


class RestEngine:
    """The REST side of an engine: the members a case calls over HTTP, the rest left to the engine."""

    def __init__(self, engine: Any, client: httpx.AsyncClient) -> None:
        self._engine, self._client = engine, client
        self.streams = engine.jobs.streaming is not None  # the transport streams: so does POST /v1/jobs
        self.jobs = RestJobs(self)
        self.costs = RestCosts(self)
        self.payments = RestAllowance(self)
        self.sessions = RestSessions(self)
        self.events = RestEvents(self)
        self.discovery = engine.discovery  # synchronous members: the facade's own

    async def whoami(self, actor: ActorContext) -> Me:
        return Me.model_validate((await self.send(actor, "GET", "/v1/me")).json())

    def health(self) -> Any:
        return self._engine.health()

    async def send(self, actor: ActorContext, method: str, path: str, **sent: Any) -> httpx.Response:
        answer = await self._client.request(method, path, headers=as_actor(actor), **sent)
        await self.raise_problem(actor, answer)
        return answer

    async def raise_problem(self, actor: ActorContext, answer: httpx.Response) -> None:
        """The engine error a problem answer names; nothing for any other answer."""
        if answer.status_code < 400 or "application/problem+json" not in answer.headers.get(
            "content-type", ""
        ):
            return
        body = answer.json()
        if "Retry-After" in answer.headers:
            body[RETRY_AFTER_S] = answer.headers["Retry-After"]
        if "job" not in body and JOB_ID in answer.headers:  # a conflict names its job by id alone
            held = await self._client.get(f"/v1/jobs/{answer.headers[JOB_ID]}", headers=as_actor(actor))
            body["job"] = held.json()
        known = PROBLEM_ERRORS.get(body["code"])
        if known is None:
            raise AssertionError(f"the REST side maps no error to the problem code {body['code']!r}: {body}")
        raise known(body)


@asynccontextmanager
async def over_rest(engine: Any) -> AsyncIterator[RestEngine]:
    """``engine``, built with ``ActorFromHeader`` among its authenticators, as REST serves it."""
    app = create_app(engine, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://engine") as client:
        yield RestEngine(engine, client)
