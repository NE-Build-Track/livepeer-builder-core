"""What a reader who is not an admin sees of a session job's manifests (ISS-27, defect P2; D70 point 6, Q6).

A persistent runner's session is named by the manifest the orchestrator handed out when it was reserved, so
a raw ``manifest_id`` on a session job is a handle on a session that runs. The credentials that read every
actor's records (an admin of the engine or of the tenant, and an auditor) read it as it is: they reconcile
costs, and the usage rows they read carry it anyway. An actor, the job's own included, reads a keyed hash
in its place: the same for the same manifest, so attempts still line up, and of no use to reach the
session. Every other job, whose manifest named one finished request, is shown as it was stored.

The key is derived from ``LPB_SECRET_KEY`` when the engine has one, so a hash stays the same across
restarts. Without one it is random per process, and a hash changes when the engine restarts.

``shown_to_reader`` applies it to a service method's answer, and to the job any error leaving the method
carries. A session ``JobFailed`` is rebuilt for every reader, an admin and an auditor included: the cause
is a new ``RunnerCallError`` with the structured evidence and none of the transport exception, whose
context can hold the session's stop address. Those credentials' job on that error stays the stored one,
failure text included. Any other refusal carrying a session job a reader sees redacted is rebuilt too, so
no frame on the traceback the caller catches holds the stored job. The problem bodies that
show that job whole are ``job_failed``, ``operation_exists``, ``operation_in_progress``,
``job_not_finished``, ``job_not_queued`` and ``result_expired``; ``operation_conflict`` drops it
(``problems.py``), though its exception keeps it, redacted too.
"""

import functools
import hashlib
import hmac
import secrets
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, cast

from livepeer_builder.contracts import ActorContext, Job, JobResult
from livepeer_builder.errors import EngineError, JobFailed, RunnerCallError
from livepeer_builder.services.ownership import sees_every_actor

HASHED = "hmac-sha256:"  # what a redacted manifest_id starts with
_KEY_LABEL = b"livepeer-builder manifest redaction\x00"


class ManifestRedaction:
    def __init__(self, key: bytes | None = None) -> None:
        self._key = key if key is not None else secrets.token_bytes(32)

    @classmethod
    def keyed_by(cls, secret_key: str | None) -> "ManifestRedaction":
        """Derived from the engine's ``LPB_SECRET_KEY``, never the key itself; random without one."""
        if not secret_key:
            return cls()
        return cls(hashlib.sha256(_KEY_LABEL + secret_key.encode()).digest())

    def hashed(self, manifest_id: str) -> str:
        digest = hmac.new(self._key, manifest_id.encode(), hashlib.sha256).hexdigest()
        return f"{HASHED}{digest[:32]}"

    def job(self, reader: ActorContext, job: Job) -> Job:
        """``job`` as ``reader`` sees it."""
        if job.mode != "session" or sees_every_actor(reader):
            return job
        attempts = tuple(
            attempt.model_copy(
                update={
                    "sessions": tuple(
                        signed.model_copy(update={"manifest_id": self.hashed(signed.manifest_id)})
                        for signed in attempt.sessions
                    )
                }
            )
            for attempt in job.attempts
        )
        failure = job.failure
        if failure is not None and (attempts or failure.body is not None):
            # A transport can quote session handles in either free-text field.
            failure = failure.model_copy(update={"message": _hidden_failure(failure.kind), "body": None})
        return job.model_copy(update={"attempts": attempts, "failure": failure})

    def job_payload(self, reader: ActorContext, payload: dict[str, Any]) -> dict[str, Any]:
        """An event's payload as ``reader`` sees it (ISS-46): a session job hidden as ``job`` hides it, and
        any other payload as it is. It works on the stored JSON, which an older engine may have written."""
        if payload.get("mode") != "session" or sees_every_actor(reader):
            return payload
        attempts = [
            {
                **attempt,
                "sessions": [
                    {**signed, "manifest_id": self.hashed(signed["manifest_id"])}
                    for signed in attempt.get("sessions", ())
                ],
            }
            for attempt in payload.get("attempts", ())
        ]
        shown = {**payload, "attempts": attempts}
        failure = payload.get("failure")
        if failure is not None and (attempts or failure.get("body") is not None):
            shown["failure"] = {**failure, "message": _hidden_failure(failure["kind"]), "body": None}
        return shown

    def answer[T](self, reader: ActorContext, found: T) -> T:
        """A service's answer as ``reader`` sees it: a job, a list of jobs, or a job's result."""
        if isinstance(found, Job):
            return self.job(reader, found)  # type: ignore[return-value]
        if isinstance(found, JobResult):
            return found.model_copy(update={"job": self.job(reader, found.job)})
        if isinstance(found, list | tuple) and all(isinstance(item, Job) for item in found):
            return type(found)(self.job(reader, item) for item in found)
        return found

    def caller_error(self, reader: ActorContext, error: EngineError) -> EngineError:
        """The exception ``reader`` may catch.

        A session ``JobFailed`` is always a new exception, so a reader who sees the stored job (an admin
        or an auditor) does not keep the transport exception it was raised from. The stored job is a
        local here only: the frame that raises the result does not keep it on its traceback.
        """
        carried = getattr(error, "job", None)
        if not isinstance(carried, Job) or carried.mode != "session":
            return error
        shown = self.job(reader, carried)
        if not isinstance(error, JobFailed):
            return error if shown is carried else _refusal_with(error, shown)
        failed = JobFailed(shown)
        self.attach_runner_cause(failed, error.__cause__, redact_manifests=shown is not carried)
        return failed

    def attach_runner_cause(
        self,
        failed: JobFailed,
        error: BaseException | None,
        *,
        redact_manifests: bool = True,
    ) -> None:
        """Keep structured reserve evidence. The transport's body and chained exceptions are private.

        ``redact_manifests`` is false for a reader who sees the stored job: the manifest stays raw there,
        as it does on the job. The new cause is never the transport exception, so its context is empty.
        """
        if not isinstance(error, RunnerCallError):
            return
        payments = error.payments
        if redact_manifests:
            payments = tuple(
                p.model_copy(update={"manifest_id": self.hashed(p.manifest_id)}) for p in payments
            )
        failed.__cause__ = RunnerCallError(
            error.kind,
            str(failed),
            payment_sent=error.payment_sent,
            payments=payments,
            status_code=error.status_code,
            payment_unknown=error.payment_unknown,
            timings=error.timings,
            reason=error.reason,
        )


def _hidden_failure(kind: str) -> str:
    return f"Session job failed ({kind})."


def _refusal_with(error: EngineError, job: Job) -> EngineError:
    """A new refusal of ``error``'s type, message and fields, carrying ``job``. It has no traceback and no
    chain: the original's traceback holds the service's frames, whose locals hold the stored job.
    Built without ``__init__``, whose arguments differ by type (``JobNotQueued``, ``OperationInProgress``)."""
    fresh = type(error).__new__(type(error), *error.args)
    fresh.__dict__.update(error.__dict__)
    fresh.job = job  # type: ignore[attr-defined]
    return fresh


class Redacts(Protocol):
    redaction: ManifestRedaction


def shown_to_reader[F: Callable[..., Awaitable[Any]]](method: F) -> F:
    """A service method, whose first argument is the actor, whose answer and whose errors' job that actor
    sees redacted. The method keeps its signature, so the service still conforms to its facade."""

    @functools.wraps(method)
    async def shown(self: Redacts, *args: Any, **kwargs: Any) -> Any:
        reader: ActorContext = args[0] if args else kwargs["actor"]
        try:
            found = await method(self, *args, **kwargs)
        except EngineError as exc:
            outgoing = self.redaction.caller_error(reader, exc)
        else:
            return self.redaction.answer(reader, found)
        # Outside the handler, so the caught error is not this raise's context. This frame holds the
        # exception the caller may see, not the stored job ``caller_error`` redacted.
        raise outgoing

    return cast(F, shown)
