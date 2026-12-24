"""Engine errors. ``livepeer_builder.problems`` says how each answers a caller: an RFC 9457 problem with
one HTTP status and a stable code, on every adapter (docs/contracts/engine.md#problems).
"""

from livepeer_builder.contracts import (
    ActorAllocation,
    AttemptOutcome,
    CallTimings,
    Job,
    OperationRecord,
    PaymentReason,
    PaymentReport,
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


class InvalidCursor(InvalidRequest):
    """A paging cursor the engine did not write, written for another list, or naming an item that is not
    in the caller's list (400, ``invalid_cursor``; ISS-29). List again from the first page."""


class CursorExpired(EngineError):
    """The events feed cannot go on from this cursor (410, ``cursor_expired``; ISS-46): the events after it
    were deleted by retention, or the database was restored. Rebuild what you hold from the jobs and their
    costs, and from the events after ``floor`` for jobs no longer listed, then read on from ``resume_after``
    with ``epoch`` (docs/contracts/events.md#resync)."""

    def __init__(self, message: str, *, floor: int, resume_after: int, epoch: str) -> None:
        super().__init__(message)
        self.floor = floor
        self.resume_after = resume_after
        self.epoch = epoch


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
    it. And to a top-up whose unfinished record notes no actor, which is never resumed (#106 review):
    ``message`` says how it is settled."""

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


class SessionAppUnavailable(EngineError):
    """A session's app could not be reached through its proxy (502, ``session_app_unavailable``; ISS-27):
    no connection, or the connection broke before its answer began. The session stays open: send again,
    or close it. ``may_have_acted``: the request reached the app and may have done its work, so sending
    it again could do it twice; its problem's ``recovery`` is then ``check`` and not ``retry``."""

    def __init__(self, message: str, *, may_have_acted: bool = False) -> None:
        super().__init__(message)
        self.may_have_acted = may_have_acted


class ProviderUnavailable(EngineError):
    """The payment provider or its usage feed cannot be reached or is not configured (503). Nothing
    was sent."""


class IdentityUnavailable(ProviderUnavailable):
    """The identity provider's signing keys cannot be read (503). A retry, and not a payment: nothing
    was sent. A ``ProviderUnavailable``, so callers that catch that keep working."""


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
    by a decision, with no milestone yet, has ``milestone`` ``"held"`` and names the decision. A feature
    built in ``milestone`` that this engine's parts cannot run says why in ``unavailable``: it was
    answered as one not implemented yet (the sweep of #106)."""

    def __init__(
        self,
        feature: str,
        milestone: str,
        ticket: str,
        *,
        held_by: str | None = None,
        unavailable: str | None = None,
    ) -> None:
        if unavailable is not None:
            super().__init__(f"this engine does not offer {feature}: {unavailable} ({ticket})")
        elif held_by is None:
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
    ``payments`` reports each payment session the signer was asked for, in order, with its id and its final
    counts of signings (``PaymentReport``).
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
        payments: tuple[PaymentReport, ...] = (),
        status_code: int | None = None,
        body: str | None = None,
        payment_unknown: bool = False,
        timings: CallTimings | None = None,
        reason: PaymentReason | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.payment_sent = payment_sent
        self.payments = payments
        self.status_code = status_code
        self.body = body
        self.payment_unknown = payment_unknown
        self.timings = timings
        self.reason = reason


class InvalidSettings(ValueError):
    """This engine cannot start with its settings: one it needs is not set, or cannot be used. The words
    name the setting and hold no value, so ``lpb serve`` prints them as they are (#387)."""
