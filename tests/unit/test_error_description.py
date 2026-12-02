"""ISS-30, slice 1: ``errors.describe`` is the one mapping from an engine error to what a caller is told.

REST's handlers answer from it, and the MCP adapter (ISS-30) and the problem bodies of ISS-29 will build
on it, so the adapters cannot drift. The mapping moved out of ``http/app.py`` with no change in what a
REST caller sees: every answer in ``CASES`` is pinned as the handlers on ``releases/m4`` gave it before
the move, and each is checked both over REST and against ``describe``. Every engine error type is either
answered or named internal, so a new one has to pick a side.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from livepeer_builder.contracts import ActorAllocation, Failure, FailureKind, Job, SecretRef
from livepeer_builder.errors import (
    AccessDenied,
    AlreadyAllotted,
    CursorMismatch,
    EngineError,
    InvalidRequest,
    JobFailed,
    JobNotFinished,
    JobNotQueued,
    NoCapacity,
    NotAuthenticated,
    NotFound,
    NotImplementedInMilestone,
    NotProvisioned,
    OperationConflict,
    OperationExists,
    OperationInProgress,
    ProviderError,
    ProviderOutcomeUnknown,
    ProviderUnavailable,
    ResultExpired,
    RunnerCallError,
    SecretReferenceNotKept,
    UnsupportedForBackend,
    describe,
)
from livepeer_builder.http import create_app
from livepeer_builder.http.app import _ANSWERED
from livepeer_builder.testing import make_engine

NOW = datetime(2026, 12, 2, tzinfo=UTC)
JOB_ID = "Livepeer-Job-Id"
# Errors that never leave the services: a route that raised one would answer a bare 500.
INTERNAL: frozenset[type[EngineError]] = frozenset({RunnerCallError, UnsupportedForBackend})


def job(state: str = "failed", failure: Failure | None = None) -> Job:
    return Job.model_validate(
        {
            "id": uuid4(), "actor_id": "alice", "tenant_id": "default", "operation_ref": "op-1",
            "mode": "immediate", "app": "a/b", "capability": None, "model": None, "state": state,
            "attempts": (), "failure": failure, "result": None, "usage": None, "created_at": NOW,
            "completed_at": None if state in ("queued", "running") else NOW,
        }
    )  # fmt: skip


def failed(kind: FailureKind, **fields: Any) -> Job:
    return job("failed", Failure(kind=kind, message="m", payment_sent=False, **fields))


ALICE_ALLOTTED = ActorAllocation(
    tenant_id="default", actor_id="alice", grant_id="grant-1", allocation_id="alloc-1", api_key_id="key-1",
    secret_ref=SecretRef(ref="mem:1"), currency="USD", status="active", created_at=NOW, updated_at=NOW,
)  # fmt: skip


@dataclass(frozen=True)
class Case:
    error: EngineError
    status: int
    code: str  # Problem.code, stable; REST's body carries it only where the answer already named one
    body: dict[str, Any]  # beside "error", which is always the error's text
    headers: dict[str, str] = field(default_factory=dict)  # among others; a job's id is added below


def case(
    error: EngineError,
    status: int,
    code: str,
    *,
    retry_after: str | None = None,
    in_body: bool = False,
    **body: Any,
) -> Case:
    held = getattr(error, "job", None)
    headers = {JOB_ID: str(held.id)} if isinstance(held, Job) else {}
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    if in_body:  # REST already sends this code; the others gain it in the body with ISS-29
        body = {"code": code, **body}
    return Case(error, status, code, body, headers)


def dumped(held: Job) -> dict[str, Any]:
    return held.model_dump(mode="json")


QUEUED, RUNNING, SUCCEEDED = job("queued"), job("running"), job("succeeded")
(
    BUSY,
    REFUSED_PAYMENT,
    PAYMENT,
    REFUSED,
    UNREACHABLE,
    TIMED_OUT,
    NO_OFFERING,
    UNPROVISIONED,
    EXHAUSTED,
    CANCELLED,
    REJECTED,
    REJECTED_PLAIN,
    NO_FAILURE,
) = (
    failed("no_capacity"),
    failed("payment", reason="not_authorized"),
    failed("payment"),
    failed("refused"),
    failed("unreachable"),
    failed("timeout"),
    failed("no_offering"),
    failed("not_provisioned"),
    failed("payment", reason="allowance_exhausted"),
    failed("abandoned", reason="cancelled"),
    failed("runner_rejected", status_code=418),
    failed("runner_rejected"),
    job("failed"),
)
CASES = [
    case(NotAuthenticated("no credential"), 401, "not_authenticated"),
    case(JobFailed(BUSY), 503, "job_failed", retry_after="5", job=dumped(BUSY)),
    case(JobFailed(REFUSED_PAYMENT), 403, "job_failed", job=dumped(REFUSED_PAYMENT)),  # a refusal: no Retry-After
    case(JobFailed(PAYMENT), 503, "job_failed", retry_after="10", job=dumped(PAYMENT)),
    case(JobFailed(REFUSED), 503, "job_failed", retry_after="5", job=dumped(REFUSED)),
    case(JobFailed(UNREACHABLE), 503, "job_failed", retry_after="5", job=dumped(UNREACHABLE)),
    case(JobFailed(TIMED_OUT), 504, "job_failed", job=dumped(TIMED_OUT)),
    case(JobFailed(NO_OFFERING), 404, "job_failed", job=dumped(NO_OFFERING)),
    case(JobFailed(UNPROVISIONED), 402, "job_failed", job=dumped(UNPROVISIONED)),
    case(JobFailed(EXHAUSTED), 402, "job_failed", job=dumped(EXHAUSTED)),
    case(JobFailed(CANCELLED), 410, "job_failed", job=dumped(CANCELLED)),
    case(JobFailed(REJECTED), 418, "job_failed", job=dumped(REJECTED)),  # a runner's own 4xx passes through
    case(JobFailed(REJECTED_PLAIN), 422, "job_failed", job=dumped(REJECTED_PLAIN)),  # no status of its own
    case(JobFailed(NO_FAILURE), 502, "job_failed", job=dumped(NO_FAILURE)),  # no failure: the runner_error path
    case(OperationExists(SUCCEEDED), 409, "operation_exists", in_body=True, job=dumped(SUCCEEDED)),
    case(OperationInProgress(RUNNING, 7), 409, "operation_in_progress", retry_after="7", in_body=True, job=dumped(RUNNING)),
    case(OperationConflict(SUCCEEDED, "different request"), 409, "operation_conflict", in_body=True),
    case(JobNotFinished(QUEUED, 3), 409, "job_not_finished", retry_after="3", in_body=True, job=dumped(QUEUED)),
    case(JobNotQueued(SUCCEEDED), 409, "job_not_queued", in_body=True, job=dumped(SUCCEEDED)),
    case(ResultExpired(SUCCEEDED, "kept 7 days"), 410, "result_expired", in_body=True, job=dumped(SUCCEEDED)),
    case(AlreadyAllotted(ALICE_ALLOTTED), 409, "already_allotted", in_body=True, actor=ALICE_ALLOTTED.model_dump(mode="json")),
    case(CursorMismatch("read again"), 400, "cursor_mismatch", in_body=True),
    case(SecretReferenceNotKept("too long"), 500, "secret_reference_not_kept", in_body=True),
    case(NoCapacity("full", 11), 503, "no_capacity", retry_after="11"),
    case(NotImplementedInMilestone("sessions", "M4", "ISS-27"), 501, "not_implemented", milestone="M4", ticket="ISS-27"),
    case(AccessDenied("no"), 403, "access_denied"),
    case(NotFound("gone"), 404, "not_found"),
    case(InvalidRequest("bad"), 400, "invalid_request"),
    case(NotProvisioned("no allocation"), 402, "not_provisioned"),
    case(ProviderUnavailable("away"), 503, "provider_unavailable"),
    case(ProviderOutcomeUnknown("lost the answer"), 503, "provider_outcome_unknown"),
    case(ProviderError(409, "conflict at the provider"), 409, "provider_rejected"),  # 400, 404, 409, 422
    case(ProviderError(418, "odd answer"), 502, "provider_error"),  # any other status is the engine's 502
]  # fmt: skip


@asynccontextmanager
async def raising(error: Exception) -> AsyncIterator[tuple[httpx.AsyncClient, str | None]]:
    """A client of the engine's REST app with one more route, which raises ``error``; and the engine's
    challenge."""
    async with make_engine() as engine:
        app: FastAPI = create_app(engine, manage_lifecycle=False)

        async def route() -> None:
            raise error

        app.add_api_route("/test/raise", route, methods=["GET"])
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://engine") as client:
            yield client, engine.authenticator.challenge()


def _case_id(pinned: Case) -> str:
    error = pinned.error
    if isinstance(error, JobFailed):
        failure = error.job.failure
        if failure is None:
            return "JobFailed_no_failure"
        reason = f"_{failure.reason}" if failure.reason else ""
        status = f"_{failure.status_code}" if failure.status_code else ""
        return f"JobFailed_{failure.kind}{reason}{status}"
    if isinstance(error, ProviderError):
        return f"ProviderError_{error.status_code}"
    return type(error).__name__


@pytest.mark.parametrize("pinned", CASES, ids=_case_id)
async def test_rest_answers_each_engine_error_as_it_did_and_as_describe_says(pinned: Case) -> None:
    async with raising(pinned.error) as (client, challenge):
        answer = await client.get("/test/raise")
    expected = {"error": str(pinned.error), **pinned.body}
    assert (answer.status_code, answer.json()) == (pinned.status, expected)
    headers = dict(pinned.headers)
    if isinstance(pinned.error, NotAuthenticated) and challenge:
        headers["WWW-Authenticate"] = challenge
    assert {name: answer.headers.get(name) for name in headers} == headers
    if (
        "Retry-After" not in headers
    ):  # an answer that does not ask the caller to come back says nothing of when
        assert "Retry-After" not in answer.headers

    problem = describe(pinned.error)
    assert problem is not None
    assert (problem.status, problem.code, problem.body) == (pinned.status, pinned.code, expected)
    assert problem.headers == pinned.headers
    if isinstance(pinned.error, JobFailed):  # kind and reason stay on the job, beside the code job_failed
        failure = pinned.error.job.failure
        recorded = problem.body["job"]["failure"]
        if failure is None:
            assert recorded is None
        else:
            assert (recorded["kind"], recorded["reason"]) == (failure.kind, failure.reason)


@pytest.mark.parametrize(
    "error", [RunnerCallError("refused", "HTTP 503", payment_sent=False), UnsupportedForBackend("no")]
)
async def test_an_internal_error_is_described_as_none_and_rest_answers_a_bare_500(error: EngineError) -> None:
    assert describe(error) is None
    async with raising(error) as (client, _):
        answer = await client.get("/test/raise")
    assert (answer.status_code, answer.text) == (500, "Internal Server Error")


def test_every_engine_error_type_is_answered_or_named_internal() -> None:
    def walk(base: type[EngineError]) -> set[type[EngineError]]:
        found = set(base.__subclasses__())
        return found.union(*(walk(sub) for sub in found))

    # Exact type, not a parent: OperationInProgress and ProviderOutcomeUnknown answer differently from
    # the class they extend, so issubclass against _ANSWERED would count them as placed without a pin.
    pinned = {type(item.error) for item in CASES}
    unplaced = {
        error.__name__ for error in walk(EngineError) if error not in INTERNAL and error not in pinned
    }
    assert not unplaced, (
        f"{sorted(unplaced)}: pin each in CASES (its own code, when it differs from its parent) and add it "
        "to errors.describe and http.app._ANSWERED, or, if it never leaves the services, to INTERNAL"
    )


def test_every_answered_type_has_a_pinned_case() -> None:
    pinned = {type(item.error) for item in CASES}
    assert not [error.__name__ for error in _ANSWERED if error not in pinned]
