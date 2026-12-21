"""Job contracts: requests, attempts, failures, results and measured usage (docs/contracts/engine.md)."""

import json
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import ConfigDict, Field, computed_field, field_validator, model_validator

from livepeer_builder.contracts.common import Contract, StoredText
from livepeer_builder.contracts.http import request_headers, request_path
from livepeer_builder.contracts.operations import OperationRef

# "immediate": the caller waits for the runner's answer (jobs.run). "async": the job is queued and a worker
# runs it; the caller reads its end back by id (jobs.submit, ISS-26). "session": the job holds a
# persistent runner's reservation, opened with sessions.open (ISS-27, D70 point 5); no job request has it.
ExecutionMode = Literal["immediate", "async", "session"]

HttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
SessionMatch = Literal["unmatched", "matched", "ambiguous"]
# D54: ``unknown`` before the signer answers (it may have charged), then ``paid`` or ``unpaid`` (refused).
PaymentState = Literal["unknown", "paid", "unpaid"]


class JobRequest(Contract):
    model_config = ConfigDict(ser_json_bytes="base64", val_json_bytes="base64")
    app: Annotated[StoredText, Field(min_length=1)]  # the runner app a discovery entry advertises
    path: str = ""  # appended to the runner URL; must start with "/" when set, and be normal (#113, C3)
    method: HttpMethod = "POST"
    payload: dict[str, Any] | None = None
    raw_body: bytes | None = Field(
        default=None, strict=True, repr=False, json_schema_extra={"maxLength": 11184812}
    )
    content_type: str | None = Field(default=None, min_length=1, max_length=256)
    headers: tuple[tuple[str, str], ...] = Field(default=(), repr=False)
    return_http_errors: bool = False

    @field_validator("raw_body")
    @classmethod
    def _body_limit(cls, value: bytes | None) -> bytes | None:
        if value is not None and len(value) > 8388608:
            raise ValueError("raw_body exceeds 8 MiB decoded limit")
        return value

    @field_validator("path")
    @classmethod
    def _normal_path(cls, value: str) -> str:
        return request_path(value)

    @field_validator("headers")
    @classmethod
    def _headers(cls, value: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
        return request_headers(value)

    @field_validator("content_type")
    @classmethod
    def _media_type(cls, value: str | None) -> str | None:
        if value is not None and any(ord(c) < 32 or ord(c) > 126 for c in value):
            raise ValueError("Invalid content type")
        return value

    operation_ref: OperationRef | None = None  # the caller's retry key, as admin commands': never "" (C19)
    capability: StoredText | None = None  # label only in M2; resolution is a later contract
    model: StoredText | None = None
    mode: ExecutionMode = "immediate"
    max_attempts: int = Field(default=3, ge=1, le=10)
    timeout_s: float = Field(default=300.0, gt=0, le=3600)  # the whole job, from its start to the last byte
    # streams only (D35): request → first body chunk (capped at timeout_s), and the longest gap between
    # chunks once data flows. None turns the idle limit off.
    first_byte_timeout_s: float = Field(default=60.0, gt=0, le=3600)
    idle_timeout_s: float | None = Field(default=60.0, gt=0, le=3600)

    @field_validator("payload")
    @classmethod
    def _payload_is_json(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        """The runner receives the payload as JSON, so it is checked here, before any attempt or payment."""
        if value is not None:
            try:
                json.dumps(value)
            except (TypeError, ValueError) as error:
                raise ValueError(f"payload must be JSON: {error}") from error
        return value

    @model_validator(mode="after")
    def _first_byte_within_total(self) -> "JobRequest":
        if self.raw_body is not None and self.payload is not None:
            raise ValueError("Use either payload or raw_body")
        if self.raw_body is not None and self.content_type is None:
            raise ValueError("raw_body requires an explicit content_type")
        if "first_byte_timeout_s" in self.model_fields_set and self.first_byte_timeout_s > self.timeout_s:
            raise ValueError("first_byte_timeout_s cannot be longer than timeout_s")
        return self


# "payment_refused": the signer refused to pay *this orchestrator* (bad payment params, price above the
# session ceiling). Another orchestrator may succeed, so the job fails over (D26, D52).
# "payment": any other payment failure.
# "abandoned": the caller stopped reading a stream before the runner finished
# (docs/contracts/engine.md#streaming).
# "payment_unknown": the signer was asked and gave neither a validated payment nor a refusal (a lost or
# malformed reply, a 5xx, a cancel), so it may have charged; the job is uncertain (D53).
# "not_connected": the engine never had a connection to the runner (a name that did not resolve, a refused
# connection, a failed TLS handshake, a connect timeout), so no byte of the request was written (D71 Q2).
# It fails over as "unreachable" does, and a job it ends fails "unreachable" with reason "not_connected".
AttemptOutcome = Literal[
    "in_flight",
    "succeeded",
    "refused",
    "unreachable",
    "not_connected",
    "payment_refused",
    "payment",
    "timeout",
    "http",
    "abandoned",
    "payment_unknown",
]


class SignedSession(Contract):
    """One payment session of an attempt, stored before the signer is asked (D54).

    ``manifest_id`` is the orchestrator's label from the 402 challenge. ``payment_session_id`` is the payment
    provider's id of the session, from the signer's answer: every charge of the session carries it, and it is
    how the job's charges are found (D88). ``match`` is ``matched`` once the id is known and ``unmatched``
    until then. ``ambiguous`` is only on payments from before migration 0027: more than one session or entry
    shared the manifest, which is how charges were found then.

    ``payment_state`` is ``unknown`` until the signer answers: it may have charged. A validated
    reply makes it ``paid``, which is final, and a refusal ``unpaid``, which has no charge.

    ``answered`` and ``unanswered`` count its signings (``PaymentReport``), once its paying is over. ``None``
    is unknown and never 0: the engine stopped during the call, or the transport did not say.
    """

    manifest_id: str
    payment_session_id: str | None = None
    match: SessionMatch = "unmatched"
    payment_state: PaymentState = "paid"  # rows from before D54 are signatures the signer confirmed
    answered: int | None = None
    unanswered: int | None = None
    # False for a payment from before the engine recorded ids and counts (migration 0027): it is held to none
    recorded: bool = True
    # Why no further charge is waited for (D88): ``waited``, a charge that may never have been made did not
    # come in time; ``written_off``, an operator said so. ``None``: the charges that are stored decide
    settled: Literal["waited", "written_off"] | None = None


class PaymentReport(Contract):
    """What a transport knows of one payment session of one runner call (ISS-49). Each signing is one charge
    at the payment provider, however many tickets it holds, so signings are what a job's charges are held to.

    ``payment_session_id`` is the provider's own id of the session, from the signer's answer: every charge of
    the session carries it. ``None`` when no answer came, or none that names it. ``answered`` counts the
    signings the signer answered with a payment: each is a charge. ``unanswered`` counts those that may be
    one: no usable answer, any 5xx, or a call that ended while it waited. One the signer refused is in
    neither. ``seq`` is the session's place among those of its call, from 0: two may share a manifest.

    **A count that is left out is not said, and is not 0.** A transport that lists a session and gives no
    counts says that the call paid it and that it did not count: the session is ``paid``, its counts stay
    unknown, and its cost waits for its charge as one from before the counts did. To say that the signer
    refused a session, give both counts as 0: with only one of them given and no signing answered, the session
    is ``unknown``, since the count that would say whether a charge may have been made is the one left out.
    """

    manifest_id: str
    payment_session_id: str | None = None
    answered: int | None = Field(default=None, ge=0)
    unanswered: int | None = Field(default=None, ge=0)
    seq: int = Field(default=0, ge=0)

    @property
    def payment_state(self) -> PaymentState:
        if self.answered or (self.answered is None and self.unanswered is None):
            return "paid"
        # a refusal is two counts of 0. With one of them left out, a charge there may be was not counted
        return "unpaid" if self.answered == 0 and self.unanswered == 0 else "unknown"


class CallTimings(Contract):
    """Where one runner call's time went before the runner answered, in milliseconds (#89). A step the
    call never reached is ``None``, and each step adds up its repeats."""

    challenge_ms: int | None = None  # the unpaid requests, until their 402s
    signing_ms: int | None = None  # the signer's answers
    response_ms: int | None = None  # the request the runner answered, until its response headers


class Attempt(Contract):
    """One runner call. Written as ``in_flight`` before the call, updated after it."""

    job_id: UUID
    number: int
    runner_url: str | None
    orchestrator_url: str | None
    allocation_id: str | None  # the allocation whose key paid; None when the call was unpaid
    sessions: tuple[SignedSession, ...]  # one entry per manifest asked for, in signing order
    payment_sent: bool
    outcome: AttemptOutcome
    status_code: int | None
    started_at: datetime
    ended_at: datetime | None
    timings: CallTimings | None = None  # None when the transport doesn't measure, or the call is open


FailureKind = Literal[
    "no_offering",
    "no_capacity",
    "not_provisioned",
    "refused",
    "unreachable",
    "payment",
    "payment_unknown",
    "timeout",
    "runner_rejected",
    "runner_error",
    "interrupted",
    "abandoned",
    # The runner answered an async job and the reply was larger than the engine stores, so no result is
    # kept (D69, ISS-26). The attempt keeps its outcome and its payment; the job is failed.
    "result_not_stored",
]


# Why a payment failed, for the builder (D58). Set only on ``payment`` and ``payment_unknown`` failures.
# "not_authorized": the signer refused the payer's key or allocation (401, 403). "allowance_exhausted":
# it refused because the allocation is spent (402). "signer_unavailable": the signer could not be
# reached, or failed, before anything was signed. "signer_unknown": it was asked and gave no answer, so
# it may have charged.
PaymentReason = Literal["not_authorized", "allowance_exhausted", "signer_unavailable", "signer_unknown"]
# Why a job failed, where its kind alone does not say: a payment reason (D58); "cancelled", the caller's
# cancel of a job that was still queued (D69, ISS-26), when nothing ran and nothing was paid; and, since
# ISS-28 (D71), why a job was ``interrupted`` ("restart": the engine stopped while it ran;
# "final_save_failed": the runner answered and the engine lost the job's end), why a queued job failed
# ``no_capacity`` ("queue_expired": it waited ``LPB_ASYNC_QUEUE_TTL_S`` and was never dispatched), and
# that a job failed ``unreachable`` because no runner could be connected to ("not_connected", Q2).
FailureReason = Literal[
    "not_authorized",
    "allowance_exhausted",
    "signer_unavailable",
    "signer_unknown",
    "cancelled",
    "restart",
    "final_save_failed",
    "queue_expired",
    "not_connected",
    "released",
]
_REASON_KINDS: dict[str, FailureKind] = {
    "signer_unknown": "payment_unknown",
    "cancelled": "abandoned",
    "restart": "interrupted",
    "final_save_failed": "interrupted",
    "queue_expired": "no_capacity",
    "not_connected": "unreachable",
    "released": "abandoned",
}


def reason_fits(kind: FailureKind, reason: FailureReason) -> bool:
    """``signer_unknown`` belongs to ``payment_unknown``, ``cancelled`` to ``abandoned`` (the caller gave
        the job up), ``restart`` and ``final_save_failed`` to ``interrupted``, ``queue_expired`` to
        ``no_capacity``, ``not_connected`` to ``unreachable``, and ``released`` (the orchestrator released a
    metered stream's session while it ran, T17) to ``abandoned``; every other reason belongs to ``payment``
        (D58)."""
    return kind == _REASON_KINDS.get(reason, "payment")


# What a failure is about (ISS-28, D71), read from the job's own record: ``Job.category``.
FailureCategory = Literal["validation", "access", "capacity", "execution", "payment", "reporting"]
# What is safe next (ISS-28, D71): ``Job.recovery``. "retry": nothing reached a runner and nothing was paid,
# so the same ``operation_ref`` dispatches again. "resume": the engine runs it by itself (a queued job).
# "check": it may have run or been paid; read the job and its cost before sending anything again.
# "fix_request": the request is wrong for this runner. "admin": an admin must act first (allot or top up an
# allocation, re-authorize). "final": it ran and failed, or was given up; new work is the caller's choice.
Recovery = Literal["retry", "resume", "check", "fix_request", "admin", "final"]
_DERIVED = frozenset({"category", "recovery"})


class Failure(Contract):
    kind: FailureKind
    message: str
    status_code: int | None = None  # the runner's own status, or the signer's for a payment failure
    body: str | None = None  # the runner's own words, bounded; never the signer's (D58)
    payment_sent: bool = False
    reason: FailureReason | None = None  # payment failures (D58), a cancel (D69), and since ISS-28 (D71)

    @model_validator(mode="after")
    def _reason_fits_kind(self) -> "Failure":
        if self.reason is not None and not reason_fits(self.kind, self.reason):
            raise ValueError(f"reason {self.reason!r} does not fit kind {self.kind!r}")
        return self


# "queued": an async job waiting for a worker (ISS-26); nothing was dispatched or paid yet.
JobState = Literal["queued", "running", "succeeded", "failed", "uncertain"]


class ResultRef(Contract):
    """Where a result lives, and its shape. An immediate result is ``inline``: returned once and not
    retained. An async job's is ``stored`` (ISS-26): the engine keeps the bytes until ``expires_at`` and
    serves them at ``location``. A stored reference with no location names a result the engine could
    not keep (the job failed ``result_not_stored``): its size and hash are all that is left."""

    storage: Literal["inline", "stored"]
    content_type: str
    size_bytes: int
    sha256: str
    location: str | None = None  # the REST path that serves a stored result
    expires_at: datetime | None = None  # when the stored bytes go; None: with the job, or never stored


class MeasuredUsage(Contract):
    """Work done, in units the capability defines. Retains its source and is never equated with cost."""

    quantities: dict[str, int]
    source: Literal["app_reported", "engine_meter"]
    reported_at: datetime


class Job(Contract):
    id: UUID
    actor_id: str
    tenant_id: str
    operation_ref: str | None
    mode: ExecutionMode
    app: str
    capability: str | None
    model: str | None
    state: JobState
    attempts: tuple[Attempt, ...]
    failure: Failure | None
    result: ResultRef | None
    usage: MeasuredUsage | None
    created_at: datetime
    completed_at: datetime | None
    # When a worker claimed an async job (ISS-26): its timeout_s counts from here. None while it is queued,
    # and for an immediate job, which starts when it is created.
    started_at: datetime | None = None

    @model_validator(mode="before")
    @classmethod
    def _derived_fields_are_not_input(cls, data: Any) -> Any:
        """``category`` and ``recovery`` are computed from the rest of the job, so a job read back from its
        own JSON drops them and computes them again."""
        if isinstance(data, dict) and not _DERIVED.isdisjoint(data):
            return {key: value for key, value in data.items() if key not in _DERIVED}
        return data

    @computed_field  # type: ignore[prop-decorator]
    @property
    def category(self) -> FailureCategory | None:
        """What the failure is about (ISS-28): ``None`` for a job that has not failed."""
        from livepeer_builder.contracts.recovery import classify  # it reads Job: imported when first used

        return classify(self)[0]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def recovery(self) -> Recovery | None:
        """What is safe next (ISS-28): ``resume`` for a queued job; ``None`` for one running or succeeded."""
        from livepeer_builder.contracts.recovery import classify

        return classify(self)[1]


class RunnerReply(Contract):
    """What a RunnerTransport returns for one successful call."""

    status_code: int
    content: bytes
    content_type: str
    data: dict[str, Any] | None
    payments: tuple[PaymentReport, ...]  # each payment session of the call, in order, with its final counts
    payment_sent: bool
    timings: CallTimings | None = None
    # Set by ``BoundedRunnerTransport.call_bounded`` (ISS-26): the size and SHA-256 of the runner's
    # whole reply. ``content`` is then all of it, or empty when it was longer than the caller keeps.
    size_bytes: int | None = Field(default=None, ge=0)
    sha256: str | None = None


class JobResult(Contract):
    job: Job
    status_code: int
    content: bytes
    content_type: str
    data: dict[str, Any] | None
