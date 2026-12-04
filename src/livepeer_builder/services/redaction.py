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
carries. The problem bodies that show that job whole are ``job_failed``, ``operation_exists``,
``operation_in_progress``, ``job_not_finished``, ``job_not_queued`` and ``result_expired``;
``operation_conflict`` drops it (``problems.py``), though its exception keeps it, redacted too.
"""

import contextlib
import functools
import hashlib
import hmac
import secrets
from collections.abc import Awaitable, Callable, Iterator
from typing import Any, Protocol, cast

from livepeer_builder.contracts import ActorContext, Job, JobResult
from livepeer_builder.errors import EngineError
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
        return job.model_copy(update={"attempts": attempts})

    def answer[T](self, reader: ActorContext, found: T) -> T:
        """A service's answer as ``reader`` sees it: a job, a list of jobs, or a job's result."""
        if isinstance(found, Job):
            return self.job(reader, found)  # type: ignore[return-value]
        if isinstance(found, JobResult):
            return found.model_copy(update={"job": self.job(reader, found.job)})
        if isinstance(found, list | tuple) and all(isinstance(item, Job) for item in found):
            return type(found)(self.job(reader, item) for item in found)
        return found

    @contextlib.contextmanager
    def errors(self, reader: ActorContext) -> Iterator[None]:
        """The job an error carries, as ``reader`` sees it."""
        try:
            yield
        except EngineError as exc:
            carried = getattr(exc, "job", None)
            if isinstance(carried, Job):
                exc.job = self.job(reader, carried)  # type: ignore[attr-defined]
                if carried.mode == "session" and not sees_every_actor(reader):
                    self._causes(exc)
            raise

    def _causes(self, error: BaseException) -> None:
        """Every error behind a session job's names its manifests hashed, as the job does: the
        ``RunnerCallError`` a ``JobFailed`` was raised from holds the raw ``manifest_ids`` (P2)."""
        seen: list[BaseException] = []
        behind: BaseException | None = error
        while behind is not None and behind not in seen:
            seen.append(behind)
            named = getattr(behind, "manifest_ids", None)
            if isinstance(named, tuple) and named:
                hashed = tuple(n if n.startswith(HASHED) else self.hashed(n) for n in named)
                behind.manifest_ids = hashed  # type: ignore[attr-defined]
            behind = behind.__cause__ or behind.__context__


class Redacts(Protocol):
    redaction: ManifestRedaction


def shown_to_reader[F: Callable[..., Awaitable[Any]]](method: F) -> F:
    """A service method, whose first argument is the actor, whose answer and whose errors' job that actor
    sees redacted. The method keeps its signature, so the service still conforms to its facade."""

    @functools.wraps(method)
    async def shown(self: Redacts, *args: Any, **kwargs: Any) -> Any:
        reader: ActorContext = args[0] if args else kwargs["actor"]
        with self.redaction.errors(reader):
            return self.redaction.answer(reader, await method(self, *args, **kwargs))

    return cast(F, shown)
