"""What a failed attempt means for its job, which runner is tried next (D52), and how an end is logged."""

import asyncio
import functools
import logging
from collections.abc import Coroutine, Iterator, Sequence
from datetime import datetime
from typing import Any, Literal, cast
from urllib.parse import urlsplit
from uuid import UUID

from livepeer_builder.contracts import (
    Attempt,
    AttemptOutcome,
    CallTimings,
    Failure,
    FailureKind,
    FailureReason,
    Job,
    JobState,
    Runner,
    reason_fits,
)
from livepeer_builder.contracts.recovery import NOT_RUN_STATUSES
from livepeer_builder.errors import RunnerCallError
from livepeer_builder.protocols import Clock, JobRepo, RunnerStream
from livepeer_builder.utils import BODY_LIMIT, spawn_shielded

_LOG = logging.getLogger(__name__)

Verdict = Literal["failover", "failed", "uncertain"]

FAILOVER_OUTCOMES: frozenset[AttemptOutcome] = frozenset(
    {"refused", "unreachable", "not_connected", "payment_refused"}
)
# Paid, it may have run. A paid attempt that never connected is kept with them: its payment was signed for
# a request that never went out, and how the engine treats a payment stays as it was (D71 Q2 is unpaid).
UNCERTAIN_OUTCOMES: frozenset[AttemptOutcome] = frozenset({"unreachable", "not_connected", "timeout"})
_PAID_FAILOVER_OUTCOMES: frozenset[AttemptOutcome] = frozenset({"refused", "payment_refused"})
# 502 and 504: the proxy lost the runner, so the work may have run. A 500 ran and failed.
MAY_HAVE_RUN_STATUSES = frozenset({502, 504})
# An async job claimed this often with no attempt ever written is not claimed again (D69 (2)). The
# claims counted are the ones that were not given back by a job that only had to wait (the store's
# ``requeue_unstarted``): a claim given back keeps its number and uses up none of these.
MAX_CLAIMS = 3


def attempt_verdict(
    outcome: AttemptOutcome, status_code: int | None, paid: bool, *, payment_unknown: bool = False
) -> Verdict:
    """``payment_unknown`` stops the job: the signer may have charged, so nobody else is paid."""
    not_run = outcome == "http" and status_code in NOT_RUN_STATUSES
    if payment_unknown or outcome == "payment_unknown":
        return "uncertain"
    if not paid:
        return "failover" if outcome in FAILOVER_OUTCOMES or not_run else "failed"
    if outcome in UNCERTAIN_OUTCOMES or (outcome == "http" and status_code in MAY_HAVE_RUN_STATUSES):
        return "uncertain"
    return "failover" if outcome in _PAID_FAILOVER_OUTCOMES or not_run else "failed"


def payment_unresolved(attempts: Sequence[Attempt]) -> bool:
    """Only the last attempt can leave a restarted job ``uncertain``."""
    if not attempts:
        return False
    last = max(attempts, key=lambda attempt: attempt.number)
    if last.outcome == "in_flight" and not last.payment_sent and refused_everything(last):
        return False  # every manifest it stored before signing was refused: nothing was paid (D54)
    if last.outcome in ("in_flight", "payment_unknown"):  # under way, or the signer may have charged
        return True
    return last.payment_sent and attempt_verdict(last.outcome, last.status_code, True) != "failover"


def refused_everything(attempt: Attempt) -> bool:
    """The attempt asked the signer at least once, and every manifest was refused. An attempt with no
    stored manifest may predate D54, so it does not count."""
    return bool(attempt.sessions) and all(session.payment_state == "unpaid" for session in attempt.sessions)


async def recover_interrupted(store: JobRepo, clock: Clock) -> int:
    """Resolve jobs a restart left ``running``. One that may hold a payment for work with an unknown
    outcome becomes ``uncertain``; attempts it failed over from do not count (D52).

    An async job a worker claimed and wrote no attempt for is the exception (D69 (2), ISS-26): the
    attempt row is written before any runner call, so nothing went out, and it goes back to the queue.
    ``MAX_CLAIMS`` claims that count, so a job that brings the engine down before its first attempt is
    not claimed for ever: after the last it is resolved like any other. A job with an attempt is never run
    again by the engine. Returns the jobs resolved, not the ones put back."""
    recovered = requeued = 0
    for job in await store.jobs_in_state("running"):
        unstarted = job.mode == "async" and not job.attempts
        if unstarted and await store.requeue_unstarted(job.id, MAX_CLAIMS):
            requeued += 1
            continue
        state, failure = interrupted_end(job.attempts, session=job.mode == "session")
        await store.finish_job(job.id, state, failure, None, clock.now())
        recovered += 1
    if recovered or requeued:
        _LOG.warning(
            "recovered interrupted jobs",
            extra={"event": "jobs.recovered", "count": recovered, "requeued": requeued},
        )
    return recovered


def interrupted_end(attempts: Sequence[Attempt], *, session: bool = False) -> tuple[JobState, Failure]:
    """How a job ends that the engine stopped running and will not run again: ``uncertain`` if it may
    hold a payment for work with an unknown outcome. A restart ends a ``running`` job so, and the async
    worker ends so a job it stopped before its first attempt that cannot go back to the queue.

    The reason says which (ISS-28, D71): ``final_save_failed`` when the last attempt had succeeded, so the
    runner answered and the engine lost the job's end (G3), and ``restart`` otherwise. A failed final save
    is never ``succeeded``: the caller may never have had the answer. A ``session`` job's attempt is in
    flight while the session is open, and succeeded once it ended: a session found open is ``restart``,
    ``uncertain`` only when its reserve paid (``_unresolved``), and one whose job end was lost after its
    attempt succeeded is that lost final save (ISS-27, ISS-28, #225)."""
    last = max(attempts, key=lambda attempt: attempt.number, default=None)
    answered = last is not None and last.outcome == "succeeded"
    failure = Failure(
        kind="interrupted",
        message=(
            "the runner answered and the engine stopped before it recorded the job's end"
            if answered
            else "the engine stopped while this job was running"
        ),
        payment_sent=any(attempt.payment_sent for attempt in attempts),
        reason="final_save_failed" if answered else "restart",
    )
    state: JobState = "uncertain" if answered or _unresolved(attempts, session) else "failed"
    return state, failure


def _unresolved(attempts: Sequence[Attempt], session: bool) -> bool:
    """Whether a payment may be unresolved. A ``session`` job's reserve that returned (``in_flight`` with
    its status, until the session ends) is not a call under way: what it paid is known (#225)."""
    last = max(attempts, key=lambda attempt: attempt.number, default=None)
    returned = last is not None and last.status_code is not None and last.outcome == "in_flight"
    if session and last is not None and returned:
        return last.payment_sent or any(signed.payment_state != "unpaid" for signed in last.sessions)
    return payment_unresolved(attempts)


def error_end(attempts: Sequence[Attempt], cause: str, *, session: bool = False) -> tuple[JobState, Failure]:
    """How a job ends that an error of the engine's own stopped, ``cause`` being the error's name.

    When the last attempt had succeeded, the runner answered and this error is the write of the job's
    end failing while the process is still up (G3). That is the same end as a restart that finds the
    attempt already ``succeeded``: ``interrupted`` / ``final_save_failed``, ``uncertain`` even when
    nothing was paid, because the caller may never have had the answer (D71). Any other error of the
    engine's own stays ``runner_error``, ``uncertain`` only when a payment may be unresolved: for a
    ``session`` job, one after its reserve returned is unresolved only when the reserve paid (ISS-27).
    """
    last = max(attempts, key=lambda attempt: attempt.number, default=None)
    if last is not None and last.outcome == "succeeded":
        return interrupted_end(attempts)
    failure = Failure(
        kind="runner_error",
        message=f"engine error: {cause}",
        payment_sent=any(attempt.payment_sent for attempt in attempts),
    )
    return ("uncertain" if _unresolved(attempts, session) else "failed"), failure


def log_end(job: Job, state: JobState, completed: datetime, *, written: bool) -> None:
    """One line for a running job's end, or a warning when it had already ended (``written`` is false)."""
    said: dict[str, Any] = {"job_id": str(job.id), "state": state}
    if not written:
        message = "the job had already ended; its record is unchanged"
        _LOG.warning(message, extra={"event": "jobs.finish_missed", **said})
        return
    began = job.started_at or job.created_at  # an async job began when a worker claimed it
    seconds = round(max(0.0, (completed - began).total_seconds()), 3)  # a clock may be set back
    _LOG.info("job finished", extra={"event": "jobs.finished", **said, "seconds": seconds})


class Endings:
    """The writes of jobs' ends that are under way. A cancellation ends the wait for one and never the
    write, which goes on to its log line. So a clean-up asks ``written`` first: a second end written
    beside the first could be stored in its place, ``uncertain`` for a job that succeeded."""

    def __init__(self) -> None:
        self._under_way: dict[UUID, asyncio.Task[None]] = {}

    async def write(self, job_id: UUID, work: Coroutine[Any, Any, None]) -> None:
        task = spawn_shielded(work)
        self._under_way[job_id] = task
        task.add_done_callback(functools.partial(self._ended, job_id))
        await asyncio.shield(task)

    def _ended(self, job_id: UUID, task: "asyncio.Task[None]") -> None:
        if self._under_way.get(job_id) is task:
            del self._under_way[job_id]

    async def written(self, job_id: UUID, within_s: float) -> bool:
        """Whether a write under way ended the job, waiting for it up to ``within_s``. ``False`` when
        there is none, or it failed or hangs: the end is then the caller's to write."""
        task = self._under_way.get(job_id)
        if task is None:
            return False
        await asyncio.wait({task}, timeout=within_s)
        return task.done() and not task.cancelled() and task.exception() is None


def failure_kind(outcome: AttemptOutcome, status_code: int | None) -> FailureKind:
    """Attempt outcome → failure kind, for a call that failed or a stream that ended early."""
    if outcome == "http":
        status = status_code or 0
        return "runner_rejected" if 400 <= status < 500 else "runner_error"
    if outcome == "payment_unknown":
        return "payment_unknown"
    if outcome == "payment_refused":
        return "payment"
    if outcome == "not_connected":
        return "unreachable"
    if outcome in ("in_flight", "succeeded"):
        return "runner_error"
    return cast(FailureKind, outcome)


def returned_failover(
    opened: RunnerStream, runner: Runner, candidates: "Candidates"
) -> RunnerCallError | None:
    """An HTTP error the caller asked to receive (``return_http_errors``, #55) still fails over when
    another runner could do the work (D52, D55), as the runner call would have raised it. ``None``:
    the caller gets this answer, unchanged."""
    status, paid = opened.status_code, opened.payment_sent
    if status < 300:
        return None
    error = RunnerCallError(
        "refused" if status == 503 else "http",
        f"HTTP {status} from {runner.url}",
        payment_sent=paid,
        payments=opened.payments,
        status_code=status,
        timings=stream_timings(opened),
    )
    if attempt_verdict(error.kind, status, paid) != "failover" or not candidates.more_after(runner, paid):
        return None
    return error


def stream_timings(stream: object) -> CallTimings | None:
    """A stream's timings, if its transport measures. ``RunnerStream`` doesn't require them, so an
    application's own transport keeps working."""
    timings = getattr(stream, "timings", None)
    return timings if isinstance(timings, CallTimings) else None


def failure_of(
    error: RunnerCallError,
    paid: bool,
    tried: int = 1,
    *,
    attempts: Sequence[Attempt] | None = None,
) -> Failure:
    """A 404 or 409 is reported as ``refused``. ``status_code`` keeps the orchestrator's status.

    ``payment_unknown`` means the signer was asked and may have charged. It is not a retryable refusal,
    and its reason is ``signer_unknown`` (D58).
    """
    not_run = error.kind == "http" and error.status_code in NOT_RUN_STATUSES
    kind: FailureKind
    if error.payment_unknown:
        kind = "payment_unknown"
    elif not_run:
        kind = "refused"
    else:
        kind = failure_kind(error.kind, error.status_code)
    reason: FailureReason | None = "signer_unknown" if error.payment_unknown else error.reason
    # The reason means every attempt failed to connect. One that may have sent its request leaves no
    # reason, so the reference stays held (D71 Q2).
    every_connect = attempts is None or all(item.outcome == "not_connected" for item in attempts)
    if reason is None and error.kind == "not_connected" and kind == "unreachable" and every_connect:
        reason = "not_connected"
    if reason is not None and not reason_fits(kind, reason):
        reason = None  # a transport's reason that does not fit what the engine made of its error
    return Failure(
        kind=kind,
        message=str(error) if tried == 1 else f"all {tried} runners failed; last: {error}",
        status_code=error.status_code,
        body=error.body[:BODY_LIMIT] if error.body else None,
        payment_sent=paid,
        reason=reason,
    )


class Candidates:
    """Selection order, at most ``max_attempts``. ``exclude`` skips that orchestrator's later runners.

    ``max_paid_failovers`` is the operator's cap on payments a job fails over from (D55): once that many
    paid attempts have failed over, no further attempt starts, because the next could be paid too.
    """

    def __init__(
        self,
        ordered: Sequence[Runner],
        max_attempts: int,
        max_paid_failovers: int | None = None,
        job_id: UUID | None = None,
    ) -> None:
        self.ordered = tuple(ordered)
        self._job_id = job_id
        self._max_attempts = max_attempts
        self._max_paid_failovers = max_paid_failovers
        self._excluded: set[str] = set()
        self.paid_failovers = 0
        self._tried = 0
        self._at = -1  # the index of the runner yielded last

    @property
    def capped(self) -> bool:
        return self._max_paid_failovers is not None and self.paid_failovers >= self._max_paid_failovers

    def __iter__(self) -> Iterator[Runner]:
        self._tried, self._at = 0, -1
        for index, runner in enumerate(self.ordered):
            if self._tried >= self._max_attempts or self.capped:
                return
            if orchestrator_of(runner) in self._excluded:
                continue
            self._tried += 1
            self._at = index
            yield runner

    def more_after(self, runner: Runner, paid: bool) -> bool:
        """Whether another runner would be tried if ``runner``, the current one, failed over now."""
        excluded = self._excluded | ({orchestrator_of(runner)} if paid else set())
        cap = self._max_paid_failovers
        if self._tried >= self._max_attempts or (paid and cap is not None and self.paid_failovers + 1 >= cap):
            return False
        return any(orchestrator_of(later) not in excluded for later in self.ordered[self._at + 1 :])

    def exclude(self, runner: Runner) -> None:
        self._excluded.add(orchestrator_of(runner))

    def paid_failover(self, runner: Runner) -> None:
        """A paid attempt failed over: never pay that orchestrator again, and count the payment."""
        self.exclude(runner)
        self.paid_failovers += 1
        if self.capped:
            _LOG.info(
                "paid attempt cap reached",
                extra={
                    "event": "jobs.paid_attempt_cap",
                    "job_id": str(self._job_id),
                    "paid": self.paid_failovers,
                },
            )


def orchestrator_of(runner: Runner) -> str:
    url = runner.orchestrator_url or runner.url
    try:
        parts = urlsplit(url if "://" in url else f"https://{url}")
        scheme, host, port = parts.scheme.lower(), (parts.hostname or "").lower(), parts.port
    except (ValueError, UnicodeError):  # a URL that does not parse is its own orchestrator
        return url.strip().lower()
    if port is None:
        port = 443 if scheme == "https" else 80
    if scheme not in ("http", "https") or not host or not 1 <= port <= 65535:
        return url.strip().lower()
    return f"{scheme}://{host}:{port}"
