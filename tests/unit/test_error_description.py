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
    body: dict[str, Any]  # beside "error", which is always the error's text
    headers: dict[str, str] = field(default_factory=dict)  # among others; a job's id is added below


def case(error: EngineError, status: int, *, retry_after: str | None = None, **body: Any) -> Case:
    held = getattr(error, "job", None)
    headers = {JOB_ID: str(held.id)} if isinstance(held, Job) else {}
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return Case(error, status, body, headers)


def dumped(held: Job) -> dict[str, Any]:
    return held.model_dump(mode="json")


QUEUED, RUNNING, SUCCEEDED = job("queued"), job("running"), job("succeeded")
BUSY, REFUSED_PAYMENT, REJECTED = (
    failed("no_capacity"),
    failed("payment", reason="not_authorized"),
    failed("runner_rejected", status_code=418),
)
CASES = [
    case(NotAuthenticated("no credential"), 401),
    case(JobFailed(BUSY), 503, retry_after="5", job=dumped(BUSY)),
    case(JobFailed(REFUSED_PAYMENT), 403, job=dumped(REFUSED_PAYMENT)),  # a signer refusal: no Retry-After
    case(JobFailed(REJECTED), 418, job=dumped(REJECTED)),  # a runner's own 4xx passes through
    case(OperationExists(SUCCEEDED), 409, code="operation_exists", job=dumped(SUCCEEDED)),
    case(OperationInProgress(RUNNING, 7), 409, retry_after="7", code="operation_in_progress", job=dumped(RUNNING)),
    case(OperationConflict(SUCCEEDED, "different request"), 409, code="operation_conflict"),
    case(JobNotFinished(QUEUED, 3), 409, retry_after="3", code="job_not_finished", job=dumped(QUEUED)),
    case(JobNotQueued(SUCCEEDED), 409, code="job_not_queued", job=dumped(SUCCEEDED)),
    case(ResultExpired(SUCCEEDED, "kept 7 days"), 410, code="result_expired", job=dumped(SUCCEEDED)),
    case(AlreadyAllotted(ALICE_ALLOTTED), 409, code="already_allotted", actor=ALICE_ALLOTTED.model_dump(mode="json")),
    case(CursorMismatch("read again"), 400, code="cursor_mismatch"),
    case(SecretReferenceNotKept("too long"), 500, code="secret_reference_not_kept"),
    case(NoCapacity("full", 11), 503, retry_after="11"),
    case(NotImplementedInMilestone("sessions", "M4", "ISS-27"), 501, milestone="M4", ticket="ISS-27"),
    case(AccessDenied("no"), 403),
    case(NotFound("gone"), 404),
    case(InvalidRequest("bad"), 400),
    case(NotProvisioned("no allocation"), 402),
    case(ProviderUnavailable("away"), 503),
    case(ProviderOutcomeUnknown("lost the answer"), 503),
    case(ProviderError(409, "conflict at the provider"), 409),  # 400, 404, 409 and 422 pass through
    case(ProviderError(418, "odd answer"), 502),  # any other status is the engine's 502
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


@pytest.mark.parametrize("pinned", CASES, ids=lambda pinned: type(pinned.error).__name__)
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
    assert (problem.status, problem.body) == (pinned.status, expected)
    assert problem.headers == pinned.headers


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

    unplaced = {
        error.__name__
        for error in walk(EngineError)
        if error not in INTERNAL and not issubclass(error, _ANSWERED)
    }
    assert not unplaced, (
        f"{sorted(unplaced)}: add each to errors.describe and http.app._ANSWERED, or, if it never leaves "
        "the services, to INTERNAL in this test"
    )


def test_every_answered_type_has_a_pinned_case() -> None:
    pinned = {type(item.error) for item in CASES}
    assert not [error.__name__ for error in _ANSWERED if error not in pinned]
