"""How an engine error answers a caller, on every adapter: an RFC 9457 problem (ISS-29, D72; ISS-30).

``describe`` maps each ``EngineError`` to a ``Problem``: its HTTP status, a stable ``code``, the words for
the caller (``detail``), the members that say more (``extensions``) and the headers. REST sends
``Problem.body`` as ``application/problem+json``; the MCP adapter (ISS-30) sends the same body as a tool
error. One mapping, so the adapters cannot drift (docs/contracts/engine.md#problems).

Every problem has ``type``, ``title``, ``status``, ``detail`` and ``code``. ``code`` is what a client
branches on: a stable, open set, so a client tolerates a code and a member it does not know. A failed
job's problem also has ``job``, ``kind``, ``reason``, ``category`` and ``recovery`` (ISS-28), and has
``Retry-After`` exactly when its ``recovery`` is ``retry``. An error with no job record that says what to
do next (a refused credential, a full engine) has ``category`` and ``recovery`` too.
"""

from dataclasses import dataclass, field
from typing import Any

from livepeer_builder.contracts import FailureCategory, Recovery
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
    SecretReferenceNotKept,
    SessionAppUnavailable,
)

PROBLEM_CONTENT_TYPE = "application/problem+json"
# A problem's ``type`` names its code. It is an identifier, not an address: nothing is served there.
PROBLEM_TYPE = "urn:livepeer-builder:problem:{code}"
JOB_ID_HEADER = "Livepeer-Job-Id"
FAILURE_STATUS = {
    "no_offering": 404,
    "no_capacity": 503,
    "not_provisioned": 402,
    "refused": 503,
    "unreachable": 503,
    "payment": 503,
    "payment_unknown": 503,
    "timeout": 504,
    "runner_rejected": 422,
    "runner_error": 502,
    "interrupted": 502,
    "result_not_stored": 502,  # the runner answered, and its reply was more than the engine stores
}
# How long a failed job whose recovery is ``retry`` asks its caller to wait, by kind; 5 seconds otherwise.
RETRY_AFTER = {"payment": "10"}
# A signer refusal is the payer's to fix (D58), and a job its caller cancelled while it was queued never
# ran and never will (D69): each has a status of its own.
REFUSAL_STATUS = {"not_authorized": 403, "allowance_exhausted": 402, "cancelled": 410}
_HELD = {"command", "operation_ref", "state"}  # what a 409 shows of an admin command holding the reference
_TITLES = {
    "not_authenticated": "Not authenticated",
    "identity_unavailable": "Identity provider unavailable",
    "access_denied": "Access denied",
    "not_found": "Not found",
    "invalid_request": "Invalid request",
    "invalid_cursor": "Invalid cursor",
    "validation_failed": "Validation failed",
    "not_provisioned": "No allocation",
    "provider_unavailable": "Payment provider unavailable",
    "provider_outcome_unknown": "Payment provider outcome unknown",
    "provider_rejected": "Refused by the payment provider",
    "provider_error": "Payment provider error",
    "job_failed": "Job failed",
    "operation_exists": "Operation reference already used",
    "operation_in_progress": "Operation in progress",
    "operation_conflict": "Operation reference used for another request",
    "job_not_finished": "Job not finished",
    "job_not_queued": "Job not queued",
    "result_expired": "Result gone",
    "already_allotted": "Already allotted",
    "cursor_mismatch": "Cursor refused",
    "cursor_expired": "Cursor expired",
    "secret_reference_not_kept": "Secret reference not kept",
    "no_capacity": "No capacity",
    "session_app_unavailable": "Session app unavailable",
    "not_implemented": "Not implemented",
    "internal": "Internal error",
}
# The errors answered with their words alone, each with its status and code.
_SIMPLE: tuple[tuple[type[EngineError], int, str], ...] = (
    (NotAuthenticated, 401, "not_authenticated"),
    (AccessDenied, 403, "access_denied"),
    (NotFound, 404, "not_found"),
    (InvalidRequest, 400, "invalid_request"),
    (NotProvisioned, 402, "not_provisioned"),
    (IdentityUnavailable, 503, "identity_unavailable"),  # before its parent: the title is not a payment
    (ProviderUnavailable, 503, "provider_unavailable"),
    (SessionAppUnavailable, 502, "session_app_unavailable"),
)
# A boundary error whose recovery is retry asks the caller to come back. A job's wait is its own.
_RETRY_AFTER = {"provider_unavailable": "5", "identity_unavailable": "5"}
# What an error with no job record says to do next (ISS-28): the same two words a job carries.
BOUNDARY: dict[str, tuple[FailureCategory, Recovery]] = {
    "not_authenticated": ("access", "fix_request"),
    "access_denied": ("access", "fix_request"),
    "not_found": ("access", "fix_request"),
    "invalid_request": ("validation", "fix_request"),
    "invalid_cursor": ("validation", "fix_request"),
    "validation_failed": ("validation", "fix_request"),
    "not_provisioned": ("payment", "admin"),
    "no_capacity": ("capacity", "retry"),
    "cursor_mismatch": ("validation", "fix_request"),
    "cursor_expired": ("validation", "fix_request"),
    "identity_unavailable": ("access", "retry"),
    "provider_unavailable": ("payment", "retry"),
    "provider_outcome_unknown": ("payment", "check"),
    "runner_list_unread": ("capacity", "retry"),
    "session_app_unavailable": ("execution", "retry"),
}
# The errors about one job, answered with the job and a code of their own (ISS-26).
_ABOUT_A_JOB: tuple[tuple[type[JobNotFinished | JobNotQueued | ResultExpired], int, str], ...] = (
    (JobNotFinished, 409, "job_not_finished"),
    (JobNotQueued, 409, "job_not_queued"),
    (ResultExpired, 410, "result_expired"),
)
INTERNAL_DETAIL = "the engine failed while answering this request; its log says why"


def problem_type(code: str) -> str:
    return PROBLEM_TYPE.format(code=code)


def title_of(code: str) -> str:
    return _TITLES.get(code) or code.replace("_", " ").capitalize()


@dataclass(frozen=True, slots=True)
class Problem:
    """An engine error as a caller sees it. ``body`` is the RFC 9457 problem; ``headers`` go beside it."""

    status: int
    code: str
    detail: str
    extensions: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def body(self) -> dict[str, Any]:
        standard = {
            "type": problem_type(self.code),
            "title": title_of(self.code),
            "status": self.status,
            "detail": self.detail,
            "code": self.code,
        }
        return standard | self.extensions


def problem(
    status: int, code: str, detail: str, headers: dict[str, str] | None = None, **extra: Any
) -> Problem:
    """A problem with this code's ``category`` and ``recovery`` when it has them (``BOUNDARY``)."""
    advice = BOUNDARY.get(code)
    said = {"category": advice[0], "recovery": advice[1]} if advice else {}
    return Problem(status, code, detail, said | extra, headers or {})


def describe(exc: EngineError) -> Problem:
    """The problem an engine error answers. One that never leaves the services (``RunnerCallError``,
    ``UnsupportedForBackend``) is a 500 with code ``internal`` and no words of its own: its text may
    name an address, and the engine logs it."""
    message = str(exc)
    if isinstance(exc, JobFailed):
        return _job_failed(exc)
    if isinstance(exc, OperationExists):
        return _operation_exists(exc, message)
    if isinstance(exc, OperationConflict):
        return _operation_conflict(exc, message)
    about_a_job = _about_a_job(exc, message)
    if about_a_job is not None:
        return about_a_job
    if isinstance(exc, AlreadyAllotted):
        return problem(409, "already_allotted", message, actor=exc.actor.model_dump(mode="json"))
    if isinstance(exc, CursorMismatch):
        # A usage cursor the provider refuses for this tenant: the caller's to fix, by reading again.
        return problem(400, "cursor_mismatch", message)
    if isinstance(exc, CursorExpired):
        said: dict[str, Any] = {"floor": exc.floor, "resume_after": exc.resume_after, "epoch": exc.epoch}
        return problem(410, "cursor_expired", message, **said)
    if isinstance(exc, SecretReferenceNotKept):
        # A 500 that is the engine's own answer: the error's text is what the caller has to do next.
        return problem(500, "secret_reference_not_kept", message)
    if isinstance(exc, NoCapacity):
        return problem(503, "no_capacity", message, {"Retry-After": str(exc.retry_after_s)})
    if isinstance(exc, InvalidCursor):  # before InvalidRequest, of which it is one
        return problem(400, "invalid_cursor", message)
    if isinstance(exc, NotImplementedInMilestone):
        return problem(501, "not_implemented", message, milestone=exc.milestone, ticket=exc.ticket)
    if isinstance(exc, ProviderError):
        return _provider_error(exc, message)
    if isinstance(exc, ProviderOutcomeUnknown):
        # The command may have been applied, so a repeat uses the same operation_ref (D87).
        # provider_unavailable means nothing was sent.
        return problem(503, "provider_outcome_unknown", message)
    if isinstance(exc, SessionAppUnavailable) and exc.may_have_acted:
        return problem(502, "session_app_unavailable", message, recovery="check")
    found = _simple(exc, message)
    if found is not None:
        return found
    return problem(500, "internal", INTERNAL_DETAIL)


def _operation_exists(exc: OperationExists, message: str) -> Problem:
    """A repeat of a reference. One still running asks the caller to come back (D57)."""
    headers, held = _holder(exc)
    code = "operation_exists"
    if isinstance(exc, OperationInProgress):
        headers["Retry-After"] = str(exc.retry_after_s)
        code = "operation_in_progress"
    return problem(409, code, message, headers, **held)


def _operation_conflict(exc: OperationConflict, message: str) -> Problem:
    headers, held = _holder(exc)
    held.pop("job", None)
    return problem(409, "operation_conflict", message, headers, **held)


def _about_a_job(exc: EngineError, message: str) -> Problem | None:
    for job_error, status, code in _ABOUT_A_JOB:
        if isinstance(exc, job_error):
            headers = {JOB_ID_HEADER: str(exc.job.id)}
            if isinstance(exc, JobNotFinished):
                headers["Retry-After"] = str(exc.retry_after_s)
            return problem(status, code, message, headers, job=exc.job.model_dump(mode="json"))
    return None


def _provider_error(exc: ProviderError, message: str) -> Problem:
    """A status Batteries already sends passes through as ``provider_rejected``. Any other status is
    the engine's own 502, ``provider_error``: one code cannot cover both."""
    passed_through = exc.status_code in (400, 404, 409, 422)
    status = exc.status_code if passed_through else 502
    code = "provider_rejected" if passed_through else "provider_error"
    return problem(status, code, message)


def _simple(exc: EngineError, message: str) -> Problem | None:
    for error_type, status, code in _SIMPLE:
        if isinstance(exc, error_type):
            wait = _RETRY_AFTER.get(code)
            return problem(status, code, message, {"Retry-After": wait} if wait else None)
    return None


def _job_failed(exc: JobFailed) -> Problem:
    job = exc.job
    failure = job.failure
    kind = failure.kind if failure else "runner_error"
    reason = failure.reason if failure else None
    refusal = REFUSAL_STATUS.get(reason or "")
    if refusal is not None:
        status = refusal
    elif failure and kind == "runner_rejected" and failure.status_code:
        status = failure.status_code
    else:
        status = FAILURE_STATUS.get(kind, 502)
    headers = {JOB_ID_HEADER: str(job.id)}
    if job.recovery == "retry":  # and only then: a caller told to come back may send the same reference
        headers["Retry-After"] = RETRY_AFTER.get(kind, "5")
    said = {
        "kind": kind,
        "reason": reason,
        "category": job.category,
        "recovery": job.recovery,
        "job": job.model_dump(mode="json"),
    }
    return Problem(status, "job_failed", str(exc), said, headers)


def _holder(exc: OperationExists | OperationConflict) -> tuple[dict[str, str], dict[str, Any]]:
    """The job holding a reference (its id as a header), or the admin command (D57, ISS-11)."""
    if exc.job is not None:
        return {JOB_ID_HEADER: str(exc.job.id)}, {"job": exc.job.model_dump(mode="json")}
    operation = exc.operation
    return {}, {} if operation is None else {"operation": operation.model_dump(include=_HELD)}
