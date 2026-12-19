"""ISS-29 (D72) on ISS-30's shared description: every error answer is an RFC 9457 problem.

``problems.describe`` maps each engine error to its problem, and REST sends it as
``application/problem+json``; the MCP adapter (ISS-30) sends the same body. Every problem has ``type``,
``title``, ``status``, ``detail`` and a stable ``code``. A failed job's problem says its ``kind``,
``reason``, ``category`` and ``recovery`` (ISS-28) and has ``Retry-After`` exactly when its recovery is
``retry``; an error with no job record that says what to do next has ``category`` and ``recovery`` too.
A 422 lists FastAPI's field errors under ``errors``. An error that never leaves the services is a 500
with code ``internal`` and none of its own words. Every engine error type is answered, and the published
schema declares the problem on every operation.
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

from livepeer_builder.contracts import ActorAllocation, Attempt, Failure, FailureKind, Job, SecretRef
from livepeer_builder.errors import (
    AccessDenied,
    AlreadyAllotted,
    CursorExpired,
    CursorMismatch,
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
    SessionAppUnavailable,
    UnsupportedForBackend,
)
from livepeer_builder.http import create_app
from livepeer_builder.problems import INTERNAL_DETAIL, PROBLEM_CONTENT_TYPE, describe, problem_type, title_of
from livepeer_builder.testing import make_engine

NOW = datetime(2026, 12, 2, tzinfo=UTC)
JOB_ID = "Livepeer-Job-Id"


def job(state: str = "failed", failure: Failure | None = None, *attempts: Attempt) -> Job:
    return Job.model_validate(
        {
            "id": uuid4(), "actor_id": "alice", "tenant_id": "default", "operation_ref": "op-1",
            "mode": "immediate", "app": "a/b", "capability": None, "model": None, "state": state,
            "attempts": attempts, "failure": failure, "result": None, "usage": None, "created_at": NOW,
            "completed_at": None if state in ("queued", "running") else NOW,
        }
    )  # fmt: skip


def failed(kind: FailureKind, *outcomes: str, state: str = "failed", **fields: Any) -> Job:
    job_id = uuid4()
    attempts = [
        Attempt.model_validate(
            {
                "job_id": job_id,
                "number": n,
                "runner_url": "https://r",
                "orchestrator_url": "https://o",
                "allocation_id": None,
                "sessions": (),
                "payment_sent": False,
                "outcome": outcome,
                "status_code": None,
                "started_at": NOW,
                "ended_at": NOW,
            }
        )
        for n, outcome in enumerate(outcomes, start=1)
    ]
    return job(state, Failure(kind=kind, message="m", **fields), *attempts)


ALICE_ALLOTTED = ActorAllocation(
    tenant_id="default", actor_id="alice", grant_id="grant-1", allocation_id="alloc-1", api_key_id="key-1",
    secret_ref=SecretRef(ref="mem:1"), currency="USD", status="active", created_at=NOW, updated_at=NOW,
)  # fmt: skip


@dataclass(frozen=True)
class Case:
    error: EngineError
    status: int
    code: str
    members: dict[str, Any]  # beyond type, title, status, detail and code
    headers: dict[str, str] = field(default_factory=dict)  # a job's id is added for a job's problem


def case(
    error: EngineError, status: int, code: str, *, retry_after: str | None = None, **members: Any
) -> Case:
    held = getattr(error, "job", None)
    headers = {JOB_ID: str(held.id)} if isinstance(held, Job) else {}
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return Case(error, status, code, members, headers)


def dumped(held: Job) -> dict[str, Any]:
    return held.model_dump(mode="json")


def job_failed(held: Job) -> dict[str, Any]:
    assert held.failure is not None
    return {
        "kind": held.failure.kind,
        "reason": held.failure.reason,
        "category": held.category,
        "recovery": held.recovery,
        "job": dumped(held),
    }


QUEUED, RUNNING, SUCCEEDED = job("queued"), job("running"), job("succeeded")
NO_RUNNER = failed("no_offering")
FULL = failed("no_capacity")
REFUSED_PAYER = failed("payment", "payment", reason="not_authorized")
REFUSED_PAYMENT = failed("payment", reason="not_authorized")
SIGNER_AWAY = failed("payment", "payment", reason="signer_unavailable")
REJECTED = failed("runner_rejected", "http", status_code=418)
REJECTED_OWN_STATUS = failed("runner_rejected", status_code=418)
REJECTED_PLAIN = failed("runner_rejected")
LOST = failed("unreachable", "unreachable")  # the request may have gone out: check, no Retry-After
UNREACHABLE = failed("unreachable")  # no attempt yet: recovery is retry
NOT_CONNECTED = failed("unreachable", "not_connected", reason="not_connected")
TIMED_OUT = failed("timeout")
REFUSED = failed("refused")
UNPROVISIONED = failed("not_provisioned")
EXHAUSTED = failed("payment", reason="allowance_exhausted")
PAYMENT = failed("payment")
CANCELLED = failed("abandoned", reason="cancelled")
NO_FAILURE = job("failed")
FOR_AN_ADMIN = {"category": "payment", "recovery": "admin"}
FIX_IT = {"category": "validation", "recovery": "fix_request"}
WHO = {"category": "access", "recovery": "fix_request"}
CASES = [
    case(NotAuthenticated("no credential"), 401, "not_authenticated", **WHO),
    case(JobFailed(NO_RUNNER), 404, "job_failed", retry_after="5", **job_failed(NO_RUNNER)),
    case(JobFailed(FULL), 503, "job_failed", retry_after="5", **job_failed(FULL)),
    case(JobFailed(REFUSED_PAYER), 403, "job_failed", **job_failed(REFUSED_PAYER)),
    case(JobFailed(REFUSED_PAYMENT), 403, "job_failed", **job_failed(REFUSED_PAYMENT)),
    case(JobFailed(SIGNER_AWAY), 503, "job_failed", retry_after="10", **job_failed(SIGNER_AWAY)),
    case(JobFailed(REJECTED), 418, "job_failed", **job_failed(REJECTED)),  # a runner's own 4xx passes through
    case(JobFailed(REJECTED_OWN_STATUS), 418, "job_failed", **job_failed(REJECTED_OWN_STATUS)),
    case(JobFailed(REJECTED_PLAIN), 422, "job_failed", **job_failed(REJECTED_PLAIN)),
    case(JobFailed(LOST), 503, "job_failed", **job_failed(LOST)),
    case(JobFailed(UNREACHABLE), 503, "job_failed", retry_after="5", **job_failed(UNREACHABLE)),
    case(JobFailed(NOT_CONNECTED), 503, "job_failed", retry_after="5", **job_failed(NOT_CONNECTED)),
    case(JobFailed(TIMED_OUT), 504, "job_failed", **job_failed(TIMED_OUT)),
    case(JobFailed(REFUSED), 503, "job_failed", retry_after="5", **job_failed(REFUSED)),
    case(JobFailed(UNPROVISIONED), 402, "job_failed", **job_failed(UNPROVISIONED)),
    case(JobFailed(EXHAUSTED), 402, "job_failed", **job_failed(EXHAUSTED)),
    case(JobFailed(PAYMENT), 503, "job_failed", retry_after="10", **job_failed(PAYMENT)),
    case(JobFailed(CANCELLED), 410, "job_failed", **job_failed(CANCELLED)),
    case(
        JobFailed(NO_FAILURE),
        502,
        "job_failed",
        kind="runner_error",
        reason=None,
        category=None,
        recovery=None,
        job=dumped(NO_FAILURE),
    ),
    case(OperationExists(SUCCEEDED), 409, "operation_exists", job=dumped(SUCCEEDED)),
    case(OperationInProgress(RUNNING, 7), 409, "operation_in_progress", retry_after="7", job=dumped(RUNNING)),
    case(OperationConflict(SUCCEEDED, "different request"), 409, "operation_conflict"),
    case(JobNotFinished(QUEUED, 3), 409, "job_not_finished", retry_after="3", job=dumped(QUEUED)),
    case(JobNotQueued(SUCCEEDED), 409, "job_not_queued", job=dumped(SUCCEEDED)),
    case(ResultExpired(SUCCEEDED, "kept 7 days"), 410, "result_expired", job=dumped(SUCCEEDED)),
    case(AlreadyAllotted(ALICE_ALLOTTED), 409, "already_allotted", actor=ALICE_ALLOTTED.model_dump(mode="json")),
    case(CursorMismatch("read again"), 400, "cursor_mismatch", **FIX_IT),
    case(SecretReferenceNotKept("too long"), 500, "secret_reference_not_kept"),
    case(NoCapacity("full", 11), 503, "no_capacity", retry_after="11", category="capacity", recovery="retry"),
    case(NotImplementedInMilestone("sessions", "M4", "ISS-27"), 501, "not_implemented", milestone="M4", ticket="ISS-27"),
    case(AccessDenied("no"), 403, "access_denied", **WHO),
    case(NotFound("gone"), 404, "not_found", **WHO),
    case(InvalidRequest("bad"), 400, "invalid_request", **FIX_IT),
    case(InvalidCursor("list again"), 400, "invalid_cursor", **FIX_IT),
    case(CursorExpired("old", floor=4, resume_after=9, epoch="e-1"), 410, "cursor_expired", floor=4, resume_after=9, epoch="e-1", **FIX_IT),
    case(NotProvisioned("no allocation"), 402, "not_provisioned", **FOR_AN_ADMIN),
    case(IdentityUnavailable("keys"), 503, "identity_unavailable", retry_after="5", category="access", recovery="retry"),
    case(ProviderUnavailable("away"), 503, "provider_unavailable", retry_after="5", category="payment", recovery="retry"),
    case(ProviderOutcomeUnknown("lost the answer"), 503, "provider_outcome_unknown", category="payment", recovery="check"),
    case(  # a session's app beyond the proxy (ISS-27): the session stays open, so sending again may work
        SessionAppUnavailable("unreached"), 502, "session_app_unavailable", category="execution", recovery="retry"
    ),
    case(ProviderError(409, "conflict at the provider"), 409, "provider_rejected"),  # 400, 404, 409, 422 pass
    case(ProviderError(418, "odd answer"), 502, "provider_error"),
    case(RunnerCallError("refused", "https://runner.example/x", payment_sent=False), 500, "internal"),
    case(UnsupportedForBackend("no"), 500, "internal"),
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


def expected_body(pinned: Case) -> dict[str, Any]:
    words = INTERNAL_DETAIL if pinned.code == "internal" else str(pinned.error)
    standard = {
        "type": problem_type(pinned.code),
        "title": title_of(pinned.code),
        "status": pinned.status,
        "detail": words,
        "code": pinned.code,
    }
    return standard | pinned.members


@pytest.mark.parametrize("pinned", CASES, ids=lambda pinned: f"{type(pinned.error).__name__}-{pinned.status}")
async def test_each_engine_error_is_answered_as_its_problem(pinned: Case) -> None:
    async with raising(pinned.error) as (client, challenge):
        answer = await client.get("/test/raise")
    assert answer.headers["content-type"] == PROBLEM_CONTENT_TYPE
    assert (answer.status_code, answer.json()) == (pinned.status, expected_body(pinned))
    headers = dict(pinned.headers)
    if isinstance(pinned.error, NotAuthenticated) and challenge:
        headers["WWW-Authenticate"] = challenge
    assert {name: answer.headers.get(name) for name in headers} == headers
    if (
        "Retry-After" not in headers
    ):  # an answer that does not ask the caller to come back says nothing of when
        assert "Retry-After" not in answer.headers

    described = describe(pinned.error)
    assert (described.status, described.code, described.body) == (
        pinned.status,
        pinned.code,
        expected_body(pinned),
    )
    assert described.headers == pinned.headers
    if isinstance(pinned.error, JobFailed):  # kind and reason stay on the job, beside the code job_failed
        failure = pinned.error.job.failure
        recorded = described.body["job"]["failure"]
        if failure is None:
            assert recorded is None
        else:
            assert (recorded["kind"], recorded["reason"]) == (failure.kind, failure.reason)


@pytest.mark.parametrize(
    "held", [NO_RUNNER, FULL, REFUSED_PAYER, SIGNER_AWAY, REJECTED, LOST, NOT_CONNECTED, CANCELLED]
)
def test_a_failed_job_asks_its_caller_to_come_back_exactly_when_its_recovery_is_retry(held: Job) -> None:
    assert ("Retry-After" in describe(JobFailed(held)).headers) == (held.recovery == "retry")


async def test_an_internal_error_keeps_its_words_for_the_log() -> None:
    """A ``RunnerCallError`` that reached a route would have named a runner's address: the caller reads
    only that the engine failed."""
    leaky = RunnerCallError("refused", "https://runner.example/secret-path", payment_sent=False)
    async with raising(leaky) as (client, _):
        answer = await client.get("/test/raise")
    assert "runner.example" not in answer.text and answer.json()["detail"] == INTERNAL_DETAIL


async def test_a_422_is_a_problem_that_lists_fastapis_field_errors() -> None:
    async with make_engine() as engine:
        assert engine.keys is not None
        token = (await engine.keys.bootstrap_admin()).token
        app = create_app(engine, manage_lifecycle=False)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://engine"
        ) as client:
            answer = await client.post(
                "/v1/jobs", json={"app": ""}, headers={"Authorization": f"Bearer {token}"}
            )
    assert (answer.status_code, answer.headers["content-type"]) == (422, PROBLEM_CONTENT_TYPE)
    body = answer.json()
    assert {name: body[name] for name in ("type", "title", "status", "code", "category", "recovery")} == {
        "type": problem_type("validation_failed"),
        "title": "Validation failed",
        "status": 422,
        "code": "validation_failed",
        "category": "validation",
        "recovery": "fix_request",
    }
    assert [entry["loc"] for entry in body["errors"]] == [["body", "app"]]


def _error_status(status: str) -> bool:
    return status in ("4XX", "5XX") or (len(status) == 3 and status.isdigit() and status[0] in "45")


async def test_the_published_schema_declares_the_problem_on_every_operation() -> None:
    async with make_engine() as engine:
        schema = create_app(engine, manage_lifecycle=False).openapi()
    problem = {PROBLEM_CONTENT_TYPE: {"schema": {"$ref": "#/components/schemas/ProblemBody"}}}
    health = {"application/json": {"schema": {"$ref": "#/components/schemas/EngineHealth"}}}
    missing = []
    for path, operations in schema["paths"].items():
        for method, operation in operations.items():
            for status, response in operation["responses"].items():
                if not _error_status(status):
                    continue
                content = response.get("content")
                if path == "/readyz" and status == "503":
                    assert content == health
                    continue
                if path == "/v1/jobs" and method == "post" and status in ("4XX", "5XX"):
                    assert content is not None
                    assert content[PROBLEM_CONTENT_TYPE] == problem[PROBLEM_CONTENT_TYPE]
                    assert "*/*" in content  # a stream may return the runner's own body
                    continue
                if content != problem:
                    missing.append(f"{method.upper()} {path} {status}")
    assert not missing
    # a declared 4XX stands for the 422 FastAPI would document: its own body, a list under "detail", is gone
    assert not [
        path
        for path, operations in schema["paths"].items()
        for o in operations.values()
        if "422" in o["responses"]
    ]
    assert "HTTPValidationError" not in schema["components"]["schemas"]


def test_every_engine_error_type_has_a_pinned_problem() -> None:
    def walk(base: type[EngineError]) -> set[type[EngineError]]:
        found = set(base.__subclasses__())
        return found.union(*(walk(sub) for sub in found))

    pinned = {type(item.error) for item in CASES}
    assert not sorted(error.__name__ for error in walk(EngineError) - pinned), (
        "pin how the new error answers in CASES (and give it a code in problems.describe if it is answered)"
    )
