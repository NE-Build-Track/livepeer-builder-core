"""What a job's failure is about, and what is safe next (ISS-28, D71): pure rules over the job's record.

``classify`` gives ``Job.category`` and ``Job.recovery``. They are computed, never stored, so they read the
same in-process, over REST and from the FakeEngine, and a rule corrected later corrects every job read
after it. ``Failure.kind`` and ``reason`` stay the facts: they decide failover and cost
(docs/contracts/engine.md#category-and-recovery).

``never_reached_a_runner`` is D57's closed list: the rule for a repeated ``operation_ref``. A ``retry`` job
never reached a runner, so its reference dispatches again. The converse does not hold: a job an admin
must act on first (``not_provisioned``, a refused payer) never reached one either, and its reference
dispatches again once the admin has acted.
"""

from livepeer_builder.contracts.jobs import Attempt, Failure, FailureCategory, FailureKind, Job, Recovery

# The job failed before it chose a runner: nothing was dispatched.
BEFORE_DISPATCH: frozenset[FailureKind] = frozenset({"no_offering", "no_capacity", "not_provisioned"})
# 404 and 409: the orchestrator refused before the app ran (a runner stop, gateway #83).
NOT_RUN_STATUSES = frozenset({404, 409})

_CATEGORY: dict[FailureKind, FailureCategory] = {
    "no_offering": "capacity",
    "no_capacity": "capacity",
    "refused": "capacity",
    "unreachable": "execution",
    "timeout": "execution",
    "runner_error": "execution",
    "abandoned": "execution",
    "interrupted": "execution",
    "runner_rejected": "validation",  # Q3: revisited when the runner standard is complete (ISS-48)
    "not_provisioned": "payment",
    "payment": "payment",
    "payment_unknown": "payment",
    "result_not_stored": "reporting",
}
# The runner may have done the work, or the engine lost what it did: read the job before anything else.
_MAY_HAVE_RUN: frozenset[FailureKind] = frozenset({"unreachable", "timeout", "result_not_stored"})
_ADMIN_REASONS = frozenset({"not_authorized", "allowance_exhausted"})


def classify(job: Job) -> tuple[FailureCategory | None, Recovery | None]:
    """The job's category and recovery. A queued job is the engine's to run (``resume``); a running or a
    succeeded job has neither."""
    if job.state == "queued":
        return None, "resume"
    failure = job.failure
    if job.state not in ("failed", "uncertain") or failure is None:
        return None, None
    if failure.reason == "final_save_failed":  # the runner answered; the engine lost the job's end (G3)
        return "reporting", "check"
    return _CATEGORY[failure.kind], _recovery(job, failure)


def _recovery(job: Job, failure: Failure) -> Recovery:
    paid = failure.payment_sent or any(attempt.payment_sent for attempt in job.attempts)
    kind = failure.kind
    if job.state == "uncertain" or kind == "payment_unknown":
        return "check"
    if kind == "unreachable" and never_reached_a_runner(job):
        return "retry"  # no runner could be connected to, and nothing was paid (D71 Q2)
    if kind in _MAY_HAVE_RUN:
        return "check"
    if kind == "not_provisioned" or failure.reason in _ADMIN_REASONS:
        return "admin"
    if kind == "runner_rejected":
        return "fix_request"
    if kind == "runner_error":
        return "final"  # the runner ran and failed (a 5xx), or the engine failed with nothing in doubt
    if kind in ("abandoned", "interrupted"):
        return "check" if paid else "final"
    if never_reached_a_runner(job):
        return "retry"
    # A capacity or payment failure after an attempt that may have reached a runner: paid, it is spent;
    # unpaid, a free runner may have run it (an earlier unreachable or timeout attempt).
    return "final" if paid else "check"


def never_reached_a_runner(job: Job) -> bool:
    """A failed job that provably never had a runner accept the work, so a repeat may dispatch it again.

    A closed list (D57): the job failed before dispatch or ended before its first attempt (whatever its
    failure), or every attempt was refused before the app ran (``refused``, or a 404 or 409 from the
    orchestrator) or by the signer (``payment``, ``payment_refused``), or never connected to
    (``not_connected``, D71 Q2), and nothing was paid. ``unreachable`` and an unpaid ``timeout`` are not
    on it: a disconnect after the request went out is ``unreachable``, and a free runner may have run the
    work.
    """
    if job.state != "failed" or job.failure is None:
        return False
    if job.failure.payment_sent or any(a.payment_sent for a in job.attempts):
        return False
    if job.failure.kind in BEFORE_DISPATCH or not job.attempts:
        return True  # no attempt: it ended before its first one, which is written before any runner call
    return all(_refused_before_the_app_ran(a) for a in job.attempts)


def _refused_before_the_app_ran(attempt: Attempt) -> bool:
    if attempt.outcome in ("refused", "not_connected", "payment", "payment_refused"):
        return True
    return attempt.outcome == "http" and attempt.status_code in NOT_RUN_STATUSES
