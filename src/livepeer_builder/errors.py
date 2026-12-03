"""Engine errors. Each maps to one HTTP status in livepeer_builder.http (see docs/contracts/engine.md).

``describe`` is that mapping as data, shared by every adapter (REST and MCP), so they cannot drift (ISS-30).
"""

from dataclasses import dataclass, field
from typing import Any

from livepeer_builder.contracts import (
    ActorAllocation,
    AttemptOutcome,
    CallTimings,
    Job,
    OperationRecord,
    PaymentReason,
)


class EngineError(Exception):
    """Base error for the engine."""


class NotAuthenticated(EngineError):
    """No credential, or a credential an authenticator recognized but rejected (401)."""


class AccessDenied(EngineError):
    """Authenticated, but the policy refuses this operation or resource (403)."""


class NotFound(EngineError):
    """No such record visible to this actor (404). Never reveals another actor's records."""


class InvalidRequest(EngineError):
    """The request is malformed or names an unsupported option (400)."""


class OperationExists(EngineError):
    """This (tenant, actor, operation_ref) already dispatched a job with the same request (409).

    ``job`` is that job. ``operation`` is set instead when the reference names an admin command (D57,
    ISS-11); such a repeat is answered with the command's result, so only ``OperationInProgress`` carries one.
    """

    def __init__(self, holder: Job | OperationRecord) -> None:
        super().__init__(f"operation_ref {holder.operation_ref!r} already used by {_name(holder)}")
        self.job, self.operation = _held(holder)


class OperationInProgress(OperationExists):
    """The job or admin command holding this operation_ref is still running (409, ``Retry-After``; D57).
    Ask again later.

    An ``OperationExists``, so callers that catch that keep working."""

    def __init__(self, holder: Job | OperationRecord, retry_after_s: int = 1) -> None:
        EngineError.__init__(
            self, f"operation_ref {holder.operation_ref!r} is still running as {_name(holder)}"
        )
        self.job, self.operation = _held(holder)
        # A job may end any second; a stuck admin command can be resumed only once it is stale.
        self.retry_after_s = retry_after_s


class OperationConflict(EngineError):
    """The operation_ref was reused with a different request body (409). ``job`` or ``operation`` holds it.

    Also the answer to an allotment or a payment key rotation that would resume a run the other kind of
    command began (docs/contracts/payments.md, "Payment keys"): ``message`` then says which command began
    it."""

    def __init__(self, holder: Job | OperationRecord, message: str | None = None) -> None:
        super().__init__(
            message
            or f"operation_ref {holder.operation_ref!r} was used by {_name(holder)} with another request"
        )
        self.job, self.operation = _held(holder)


def _held(holder: Job | OperationRecord) -> tuple[Job | None, OperationRecord | None]:
    return (holder, None) if isinstance(holder, Job) else (None, holder)


def _name(holder: Job | OperationRecord) -> str:
    return f"job {holder.id}" if isinstance(holder, Job) else f"a {holder.command} command"


class JobFailed(EngineError):
    """The job ended without a result. Switch on ``job.failure.kind``."""

    def __init__(self, job: Job) -> None:
        failure = job.failure
        super().__init__(failure.message if failure is not None else f"job {job.id} {job.state}")
        self.job = job


class JobNotFinished(EngineError):
    """The job has not ended, so it has no result yet (409, ``job_not_finished``, ``Retry-After``; ISS-26).
    ``job`` is the job as it is now, ``queued`` or ``running``. Ask again later."""

    def __init__(self, job: Job, retry_after_s: int = 1) -> None:
        super().__init__(f"job {job.id} is {job.state}: it has no result yet")
        self.job = job
        self.retry_after_s = retry_after_s


class ResultExpired(EngineError):
    """The job succeeded and the engine no longer holds its result, or never did (410, ``result_expired``;
    ISS-26): a stored result past its time, or the result of an immediate job, which was returned once
    and not kept. ``job`` still records the result's size and hash."""

    def __init__(self, job: Job, why: str) -> None:
        super().__init__(f"the result of job {job.id} is gone: {why}")
        self.job = job


class JobNotQueued(EngineError):
    """A cancel of a job that is not waiting in the queue (409, ``job_not_queued``; D69): it is running,
    or it has ended. Only a queued job is cancelled; ``job`` is the job as it is now."""

    def __init__(self, job: Job) -> None:
        super().__init__(f"job {job.id} is {job.state}: only a queued job can be cancelled")
        self.job = job


class NoCapacity(EngineError):
    """Admission limits refused the job before dispatch (503 with Retry-After)."""

    def __init__(self, message: str, retry_after_s: int = 5) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class NotProvisioned(EngineError):
    """per_actor mode and this actor has no allocation. Allotment is always explicit."""


class AlreadyAllotted(EngineError):
    """Allotting to an actor that already has an allocation, under a new reference (409; D57). Nothing is
    applied, the amount included: adding to an allocation is ``top_up``."""

    def __init__(self, actor: ActorAllocation) -> None:
        super().__init__(
            f"actor {actor.actor_id!r} already has an allocation ({actor.allocation_id}); top it up instead"
        )
        self.actor = actor


class ProviderUnavailable(EngineError):
    """The payment provider or its usage feed cannot be reached or is not configured (503)."""


class ProviderOutcomeUnknown(ProviderUnavailable):
    """A command was sent to the payment provider and no answer says whether it was applied (503; D87,
    #168): the answer was lost, timed out, or was a server error. It may have been applied. Repeat the
    same request under the same ``operation_ref``: the operation ledger kept the reference, and the
    provider answers the repeat from its own record. Under a new reference it could apply twice.

    A ``ProviderUnavailable``, so callers that catch that keep working. That one alone says nothing
    was applied when a clearinghouse raises it."""


class ProviderError(EngineError):
    """The payment provider answered with an error status."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"provider HTTP {status_code}: {message}")
        self.status_code = status_code
        self.message = message


class SecretReferenceNotKept(EngineError):
    """The secret store returned, for a new payment key, a reference the engine's records cannot keep:
    one with a NUL or a lone surrogate (500, ``secret_reference_not_kept``; #158). The store's fault,
    not the caller's, and no refusal: the provider has minted the key, so to the operation ledger the
    outcome is unknown and the reference stays held, with nothing noted.

    The message says what was done (the copy stored under that reference was deleted again) and what
    to do next, which depends on the payment provider: repeat the same ``operation_ref`` where the
    provider replays the key, or replace a key a clearinghouse handed over once. It quotes no
    reference and no id. The REST service answers it as JSON, so its caller reads that message."""


class CursorMismatch(EngineError):
    """The provider rejected a usage cursor for this route or filter set."""


class NotImplementedInMilestone(EngineError):
    """A contract defined in M2 whose implementation belongs to a later milestone (501). A feature held
    by a decision, with no milestone yet, has ``milestone`` ``"held"`` and names the decision."""

    def __init__(self, feature: str, milestone: str, ticket: str, *, held_by: str | None = None) -> None:
        if held_by is None:
            super().__init__(f"{feature} is defined but not implemented until {milestone} ({ticket})")
        else:
            super().__init__(f"{feature} is defined but held by {held_by}; see {ticket}")
        self.feature = feature
        self.milestone = milestone
        self.ticket = ticket


class UnsupportedForBackend(EngineError):
    """The operation is not available for this database backend (for example SQLite-only backup)."""


class RunnerCallError(EngineError):
    """One runner call failed. Raised by a RunnerTransport.

    ``payment_sent`` is True once the signer's payment for the call was validated, before the paid
    request goes out (D41, D53): the allocation is charged, whatever happens next. The job may then
    fail over only to another orchestrator, and only when the failure did not run the work (D52).
    ``manifest_ids`` lists the orchestrator sessions the signer signed, one per session in signing
    order; with the Live Runner transport, a non-empty list means ``payment_sent``.
    ``payment_unknown`` is True when the signer was asked and gave no validated answer (a lost or
    malformed reply, a 5xx, a cancel): it may have charged, so the job must not pay anyone else.
    ``reason`` says why a payment failed, for the builder (D58); it becomes ``Failure.reason``.
    """

    def __init__(
        self,
        kind: AttemptOutcome,
        message: str,
        *,
        payment_sent: bool,
        manifest_ids: tuple[str, ...] = (),
        status_code: int | None = None,
        body: str | None = None,
        payment_unknown: bool = False,
        timings: CallTimings | None = None,
        reason: PaymentReason | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.payment_sent = payment_sent
        self.manifest_ids = manifest_ids
        self.status_code = status_code
        self.body = body
        self.payment_unknown = payment_unknown
        self.timings = timings
        self.reason = reason


# -- how an error answers a caller, on every adapter (ISS-30) ---------------------------------------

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
RETRY_AFTER = {"no_capacity": "5", "refused": "5", "unreachable": "5", "payment": "10"}
# A signer refusal is the payer's to fix, not a reason to retry (D58): no Retry-After. A job its caller
# cancelled while it was queued never ran and never will (D69): its result is gone for good.
REFUSAL_STATUS = {"not_authorized": 403, "allowance_exhausted": 402, "cancelled": 410}
_HELD = {"command", "operation_ref", "state"}  # what a 409 shows of an admin command holding the reference
# The errors answered with their message alone. REST's body carries no code for them yet (ISS-29 adds
# one to every problem), so ``Problem.code`` is the only place it is named until then.
_SIMPLE: tuple[tuple[type[EngineError], int, str], ...] = (
    (NotAuthenticated, 401, "not_authenticated"),
    (AccessDenied, 403, "access_denied"),
    (NotFound, 404, "not_found"),
    (InvalidRequest, 400, "invalid_request"),
    (NotProvisioned, 402, "not_provisioned"),
    (ProviderUnavailable, 503, "provider_unavailable"),
)
# The errors about one job, answered with the job and a code of their own (ISS-26).
_ABOUT_A_JOB: tuple[tuple[type[JobNotFinished | JobNotQueued | ResultExpired], int, str], ...] = (
    (JobNotFinished, 409, "job_not_finished"),
    (JobNotQueued, 409, "job_not_queued"),
    (ResultExpired, 410, "result_expired"),
)


@dataclass(frozen=True, slots=True)
class Problem:
    """An engine error as a caller sees it: ``status``, ``body`` and ``headers`` are REST's answer, and
    ``code`` is stable.

    REST sends ``body`` with ``status`` and ``headers``; ``code`` is in ``body`` only where REST's answer
    names one. MCP sends ``body`` plus ``status`` and ``code`` as a tool error. The challenge on a 401 is
    the authenticator's, so each adapter adds it.
    """

    status: int
    code: str
    body: dict[str, Any]
    headers: dict[str, str] = field(default_factory=dict)


def describe(exc: EngineError) -> Problem | None:
    """The status, code, body and headers for an engine error; ``None`` for one no adapter answers
    (an internal error such as ``RunnerCallError``, which never leaves the services)."""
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
        body = {"error": message, "code": "already_allotted", "actor": exc.actor.model_dump(mode="json")}
        return Problem(409, "already_allotted", body)
    if isinstance(exc, CursorMismatch):
        # A usage cursor the provider refuses for this tenant: the caller's to fix, by reading again.
        return Problem(400, "cursor_mismatch", {"error": message, "code": "cursor_mismatch"})
    if isinstance(exc, SecretReferenceNotKept):
        # A 500 that is the engine's own answer: the error's text is what the caller has to do next.
        code = "secret_reference_not_kept"
        return Problem(500, code, {"error": message, "code": code})
    if isinstance(exc, NoCapacity):
        return Problem(503, "no_capacity", {"error": message}, {"Retry-After": str(exc.retry_after_s)})
    if isinstance(exc, NotImplementedInMilestone):
        body = {"error": message, "milestone": exc.milestone, "ticket": exc.ticket}
        return Problem(501, "not_implemented", body)
    if isinstance(exc, ProviderError):
        return _provider_error(exc, message)
    if isinstance(exc, ProviderOutcomeUnknown):
        # A ProviderUnavailable for in-process callers, and a different code: the command may have been
        # applied, so a repeat uses the same operation_ref. provider_unavailable means nothing was.
        return Problem(503, "provider_outcome_unknown", {"error": message})
    return _simple(exc, message)


def _operation_exists(exc: OperationExists, message: str) -> Problem:
    """A repeat of a reference. One still running asks the caller to come back (D57)."""
    headers, held = _holder(exc)
    code = "operation_exists"
    if isinstance(exc, OperationInProgress):
        headers["Retry-After"] = str(exc.retry_after_s)
        code = "operation_in_progress"
    return Problem(409, code, {"error": message, "code": code, **held}, headers)


def _operation_conflict(exc: OperationConflict, message: str) -> Problem:
    headers, held = _holder(exc)
    held.pop("job", None)
    body = {"error": message, "code": "operation_conflict", **held}
    return Problem(409, "operation_conflict", body, headers)


def _about_a_job(exc: EngineError, message: str) -> Problem | None:
    for job_error, status, code in _ABOUT_A_JOB:
        if isinstance(exc, job_error):
            headers = {JOB_ID_HEADER: str(exc.job.id)}
            if isinstance(exc, JobNotFinished):
                headers["Retry-After"] = str(exc.retry_after_s)
            body = {"error": message, "code": code, "job": exc.job.model_dump(mode="json")}
            return Problem(status, code, body, headers)
    return None


def _provider_error(exc: ProviderError, message: str) -> Problem:
    """A status Batteries already sends passes through as ``provider_rejected`` (the ISS-29 table). Any
    other status is the engine's own 502, ``provider_error``: one code cannot cover both."""
    passed_through = exc.status_code in (400, 404, 409, 422)
    status = exc.status_code if passed_through else 502
    code = "provider_rejected" if passed_through else "provider_error"
    return Problem(status, code, {"error": message})


def _simple(exc: EngineError, message: str) -> Problem | None:
    for error_type, status, code in _SIMPLE:
        if isinstance(exc, error_type):
            return Problem(status, code, {"error": message})
    return None


def _job_failed(exc: JobFailed) -> Problem:
    failure = exc.job.failure
    kind = failure.kind if failure else "runner_error"
    refusal = REFUSAL_STATUS.get(failure.reason or "") if failure else None
    if refusal is not None:
        status = refusal
    elif failure and kind == "runner_rejected" and failure.status_code:
        status = failure.status_code
    else:
        status = FAILURE_STATUS.get(kind, 502)
    headers = {JOB_ID_HEADER: str(exc.job.id)}
    if kind in RETRY_AFTER and refusal is None:
        headers["Retry-After"] = RETRY_AFTER[kind]
    # job_failed, never the kind or the reason: those stay on the job, and a kind such as no_capacity
    # is already another error's code (the ISS-29 table). REST still omits code from this body (ISS-29).
    return Problem(status, "job_failed", {"error": str(exc), "job": exc.job.model_dump(mode="json")}, headers)


def _holder(exc: OperationExists | OperationConflict) -> tuple[dict[str, str], dict[str, Any]]:
    """The job holding a reference (its id as a header), or the admin command (D57, ISS-11)."""
    if exc.job is not None:
        return {JOB_ID_HEADER: str(exc.job.id)}, {"job": exc.job.model_dump(mode="json")}
    operation = exc.operation
    return {}, {} if operation is None else {"operation": operation.model_dump(include=_HELD)}
