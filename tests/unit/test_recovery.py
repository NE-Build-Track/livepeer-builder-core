"""ISS-28 (D71): every job that did not succeed says what its failure is about and what is safe next.

``Job.category`` and ``Job.recovery`` are computed from the job's own record, never stored, so they read
the same in-process, over REST and from the FakeEngine, and a rule corrected later corrects old jobs too.
``Failure.kind`` and ``reason`` stay the facts that decide failover and cost.

The table below is the guide's classification, one row each (docs/design-docs/m4-guides/
iss-28-failure-recovery.md, as amended on 18 November 2026: ``operator`` is ``admin``). The properties
hold for any job: a job anything was paid for is never ``retry``, an ``uncertain`` job is always ``check``,
and a ``retry`` job never reached a runner, so a repeat under its ``operation_ref`` dispatches again (D57).
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, get_args
from uuid import uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st

from livepeer_builder.contracts import (
    Attempt,
    AttemptOutcome,
    Failure,
    FailureKind,
    FailureReason,
    Job,
    JobState,
    SignedSession,
    UsageRow,
    reason_fits,
)
from livepeer_builder.contracts.recovery import never_reached_a_runner
from livepeer_builder.services.cost_classes import classify as cost_of
from livepeer_builder.services.failover import error_end, interrupted_end

NOW = datetime(2026, 12, 2, tzinfo=UTC)


def attempt(
    number: int, outcome: AttemptOutcome, *, paid: bool = False, status: int | None = None
) -> Attempt:
    sessions = (
        SignedSession(manifest_id=f"m{number}", payment_session_id=f"ps{number}", answered=1, unanswered=0),
    )
    return Attempt(
        job_id=uuid4(), number=number, runner_url=f"https://r{number}", orchestrator_url=f"https://o{number}",
        allocation_id="alloc-1" if paid else None, sessions=sessions if paid else (), payment_sent=paid,
        outcome=outcome, status_code=status, started_at=NOW, ended_at=NOW,
    )  # fmt: skip


def job(
    state: JobState,
    kind: FailureKind | None = None,
    *attempts: Attempt,
    reason: FailureReason | None = None,
    mode: str = "immediate",
) -> Job:
    paid = any(item.payment_sent for item in attempts)
    failure = None if kind is None else Failure(kind=kind, message="m", payment_sent=paid, reason=reason)
    return Job.model_validate(
        {
            "id": uuid4(), "actor_id": "alice", "tenant_id": "default", "operation_ref": "op-1", "mode": mode,
            "app": "a/b", "capability": None, "model": None, "state": state, "attempts": attempts,
            "failure": failure, "result": None, "usage": None, "created_at": NOW,
            "completed_at": None if state in ("queued", "running") else NOW,
        }
    )  # fmt: skip


REFUSED, PAID_REFUSED = attempt(1, "refused", status=503), attempt(1, "refused", paid=True, status=503)
CLASSIFICATION: list[tuple[str, Job, str | None, str | None]] = [
    ("no offering", job("failed", "no_offering"), "capacity", "retry"),
    ("no capacity", job("failed", "no_capacity"), "capacity", "retry"),
    ("queue expired", job("failed", "no_capacity", reason="queue_expired", mode="async"), "capacity", "retry"),
    ("every runner refused, unpaid", job("failed", "refused", REFUSED, attempt(2, "refused", status=503)), "capacity", "retry"),
    ("refused after a paid failover", job("failed", "refused", PAID_REFUSED, attempt(2, "refused", status=503)), "capacity", "final"),
    ("refused after an unpaid unreachable", job("failed", "refused", attempt(1, "unreachable"), attempt(2, "refused")), "capacity", "check"),
    ("unreachable, unpaid", job("failed", "unreachable", attempt(1, "unreachable")), "execution", "check"),
    ("no runner connected (Q2)", job("failed", "unreachable", attempt(1, "not_connected"), attempt(2, "not_connected"), reason="not_connected"), "execution", "retry"),
    ("not connected, then lost", job("failed", "unreachable", attempt(1, "not_connected"), attempt(2, "unreachable")), "execution", "check"),
    ("timeout, unpaid", job("failed", "timeout", attempt(1, "timeout")), "execution", "check"),
    ("timeout, paid", job("uncertain", "timeout", attempt(1, "timeout", paid=True)), "execution", "check"),
    ("runner 4xx", job("failed", "runner_rejected", attempt(1, "http", status=422)), "validation", "fix_request"),
    ("runner 401 after payment (Q3)", job("failed", "runner_rejected", attempt(1, "http", paid=True, status=401)), "validation", "fix_request"),
    ("runner 5xx", job("failed", "runner_error", attempt(1, "http", paid=True, status=500)), "execution", "final"),
    ("engine error, paid", job("uncertain", "runner_error", attempt(1, "in_flight", paid=True)), "execution", "check"),
    ("stream abandoned, unpaid", job("failed", "abandoned", attempt(1, "abandoned")), "execution", "final"),
    ("stream abandoned, paid", job("uncertain", "abandoned", attempt(1, "abandoned", paid=True)), "execution", "check"),
    ("stream released by the orchestrator (T17)", job("uncertain", "abandoned", attempt(1, "abandoned", paid=True), reason="released"), "execution", "check"),
    ("cancelled while queued", job("failed", "abandoned", reason="cancelled", mode="async"), "execution", "final"),
    ("restart, unpaid", job("failed", "interrupted", attempt(1, "in_flight"), reason="restart"), "execution", "final"),
    ("restart, paid", job("uncertain", "interrupted", attempt(1, "in_flight", paid=True), reason="restart"), "execution", "check"),
    ("restart before D71 (no reason)", job("uncertain", "interrupted", attempt(1, "in_flight", paid=True)), "execution", "check"),
    ("final save failed", job("uncertain", "interrupted", attempt(1, "succeeded", paid=True, status=200), reason="final_save_failed"), "reporting", "check"),
    ("result not stored", job("failed", "result_not_stored", attempt(1, "succeeded", paid=True, status=200), mode="async"), "reporting", "check"),
    ("not provisioned", job("failed", "not_provisioned"), "payment", "admin"),
    ("payer refused", job("failed", "payment", attempt(1, "payment", status=403), reason="not_authorized"), "payment", "admin"),
    ("allowance spent", job("failed", "payment", attempt(1, "payment", status=402), reason="allowance_exhausted"), "payment", "admin"),
    ("signer unavailable", job("failed", "payment", attempt(1, "payment"), reason="signer_unavailable"), "payment", "retry"),
    ("signer refused every orchestrator", job("failed", "payment", attempt(1, "payment_refused", status=481)), "payment", "retry"),
    ("signer gave no answer", job("uncertain", "payment_unknown", attempt(1, "payment_unknown"), reason="signer_unknown"), "payment", "check"),
    ("succeeded", job("succeeded", None, attempt(1, "succeeded", paid=True, status=200)), None, None),
    ("running", job("running", None, attempt(1, "in_flight")), None, None),
    ("queued", job("queued", mode="async"), None, "resume"),
]  # fmt: skip


@pytest.mark.parametrize(
    ("name", "subject", "category", "recovery"), CLASSIFICATION, ids=[row[0] for row in CLASSIFICATION]
)
def test_each_failure_reads_its_category_and_recovery(
    name: str, subject: Job, category: str | None, recovery: str | None
) -> None:
    del name
    assert (subject.category, subject.recovery) == (category, recovery)


def test_the_table_has_a_row_for_every_kind_and_reason() -> None:
    kinds = {row[1].failure.kind for row in CLASSIFICATION if row[1].failure is not None}
    reasons = {row[1].failure.reason for row in CLASSIFICATION if row[1].failure is not None}
    assert kinds == set(get_args(FailureKind))
    assert reasons - {None} == set(get_args(FailureReason))


@st.composite
def ended_jobs(draw: st.DrawFn) -> Job:
    """Any job that ended without succeeding: a kind, a reason that fits it or none, and attempts of any
    outcome, paid or not."""
    kind = draw(st.sampled_from(get_args(FailureKind)))
    fitting = [reason for reason in get_args(FailureReason) if reason_fits(kind, reason)]
    reason = draw(st.sampled_from([None, *fitting]))
    outcomes = draw(st.lists(st.sampled_from(get_args(AttemptOutcome)), max_size=3))
    attempts = [
        attempt(
            number,
            outcome,
            paid=draw(st.booleans()),
            status=draw(st.sampled_from([None, 404, 422, 500, 503])),
        )
        for number, outcome in enumerate(outcomes, start=1)
    ]
    return job(draw(st.sampled_from(["failed", "uncertain"])), kind, *attempts, reason=reason)


@given(ended_jobs())
def test_a_job_that_did_not_succeed_always_has_a_category_and_a_recovery(subject: Job) -> None:
    assert subject.category is not None and subject.recovery is not None


@given(ended_jobs())
def test_a_job_anything_was_paid_for_is_never_retry(subject: Job) -> None:
    if any(item.payment_sent for item in subject.attempts):
        assert subject.recovery != "retry"


@given(ended_jobs())
def test_an_uncertain_job_is_always_check(subject: Job) -> None:
    if subject.state == "uncertain":
        assert subject.recovery == "check"


@given(ended_jobs())
def test_a_retry_job_never_reached_a_runner_so_its_reference_dispatches_again(subject: Job) -> None:
    if subject.recovery == "retry":
        assert never_reached_a_runner(subject)


def test_category_and_recovery_are_in_the_job_json_and_it_reads_back() -> None:
    subject = job("failed", "no_offering")
    dumped: dict[str, Any] = subject.model_dump(mode="json")
    assert (dumped["category"], dumped["recovery"]) == ("capacity", "retry")
    assert Job.model_validate(dumped) == subject  # derived, so not input: read back, they are computed again
    assert Job.model_validate_json(subject.model_dump_json()) == subject


def test_a_restart_names_its_reason_and_a_job_the_runner_answered_is_a_failed_final_save() -> None:
    """G3: the runner answered and the engine lost the job's end. The next start says so: never
    ``succeeded``, since the caller may never have had the answer, and ``reporting`` / ``check``."""
    state, failure = interrupted_end([attempt(1, "in_flight", paid=True)])
    assert (state, failure.kind, failure.reason) == ("uncertain", "interrupted", "restart")

    answered = [attempt(1, "refused", status=503), attempt(2, "succeeded", paid=True, status=200)]
    state, failure = interrupted_end(answered)
    assert (state, failure.kind, failure.reason) == ("uncertain", "interrupted", "final_save_failed")
    ended = job(state, failure.kind, *answered, reason=failure.reason)
    assert (ended.category, ended.recovery) == ("reporting", "check")


def usage(payment_session_id: str) -> UsageRow:
    return UsageRow(
        id=f"u-{payment_session_id}", event_id=None, status="applied", manifest_id="m1", allocation_id="alloc-1",
        payment_session_id=payment_session_id, request_id=None, pipeline=None,
        computed_fee_eth=Decimal("0.001"), computed_fee_usd=Decimal("0.01"), currency="usd", created_at=NOW,
    )  # fmt: skip


def test_an_engine_error_after_a_succeeded_attempt_is_a_failed_final_save() -> None:
    """A final write that fails while the process is still up is the same end as a restart that finds
    the attempt already ``succeeded`` (G3): ``uncertain`` even when the runner was free. An engine
    error before that answer stays ``runner_error``."""
    state, failure = error_end([attempt(1, "succeeded", status=200)], "OSError")
    assert (state, failure.kind, failure.reason) == ("uncertain", "interrupted", "final_save_failed")
    ended = job(state, failure.kind, attempt(1, "succeeded", status=200), reason=failure.reason)
    assert (ended.category, ended.recovery) == ("reporting", "check")

    state, failure = error_end([attempt(1, "in_flight", paid=True)], "OSError")
    assert (state, failure.kind, failure.reason) == ("uncertain", "runner_error", None)


def test_a_failed_final_save_costs_uncertain_not_delivered() -> None:
    """Q1 (D71 (1)): the cost class follows the job. A succeeded attempt is ``delivered`` only when its job
    succeeded. A lost final write is ``uncertain`` for an async job as well as an immediate one; an
    answer too large to store stays ``failed_after_payment``."""
    answered = attempt(1, "succeeded", paid=True, status=200)
    lost = job("uncertain", "interrupted", answered, reason="final_save_failed")
    lost_async = job("uncertain", "interrupted", answered, reason="final_save_failed", mode="async")
    kept = job("succeeded", None, answered)
    too_large = job("failed", "result_not_stored", answered, mode="async")
    assert [item.cost_class for item in cost_of(lost, [usage("ps1")]).attempts] == ["uncertain"]
    assert [item.cost_class for item in cost_of(lost_async, [usage("ps1")]).attempts] == ["uncertain"]
    assert [item.cost_class for item in cost_of(kept, [usage("ps1")]).attempts] == ["delivered"]
    assert [item.cost_class for item in cost_of(too_large, [usage("ps1")]).attempts] == [
        "failed_after_payment"
    ]
