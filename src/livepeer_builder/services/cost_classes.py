"""The cost class of each of a job's attempts: a pure function of the job and its usage rows
(docs/contracts/payments.md#cost-classification). ``services/costs.py`` reads, syncs and reports."""

from collections import Counter
from collections.abc import Iterable, Sequence
from decimal import Decimal

from livepeer_builder.contracts import (
    Attempt,
    AttemptCost,
    CostClass,
    CostStatus,
    Fees,
    Job,
    JobCost,
    SignedSession,
    UsageRow,
    add_fees,
    billable_fees,
)

ENDED: frozenset[str] = frozenset({"succeeded", "failed", "uncertain"})  # store.evidence.ENDED


def classify(job: Job, rows: Sequence[UsageRow]) -> JobCost:
    """Pure classification of one job's charges. Only ``applied`` rows count as cost.

    A job that has not ended may still pay, so it is ``pending`` and so is each of its attempts, with the
    fees so far: never ``none``, never a final class. An attempt with a charge to come (``waits``) stays
    ``pending`` too, including the one that left the job uncertain.
    """
    applied = [row for row in rows if row.status == "applied"]
    running = job.state not in ENDED
    costs = (_attempt_cost(job, attempt, applied, running) for attempt in job.attempts)
    attempts = [cost for cost in costs if cost is not None]
    return JobCost(
        job_id=job.id,
        status=_status(running, attempts),
        fees=add_fees(attempt.fees for attempt in attempts),
        attempts=tuple(attempts),
        first_observed_at=None,
        updated_at=None,
        billable=billable_fees(attempts),
    )


def waits(session: SignedSession, charges: int) -> bool:
    """Whether a payment session has a charge to come, or may have, with this many stored (D88). Until none of
    an attempt's sessions waits, its cost is ``pending``.

    Each signing the signer ``answered`` is a charge: with fewer stored, one is known to be missing. Each
    ``unanswered`` one may be: those are waited for until a read of usage that began some minutes after the
    job ended has not brought them (``settled``). Unknown counts mean at least one answered signing, since
    there is an id. With no id there is nothing to wait for: the charge, if there is one, cannot be told."""
    if session.payment_state == "unpaid" or session.settled == "written_off":
        return False
    if not session.recorded:  # from before the engine recorded ids and counts
        if session.payment_session_id is None:
            return (
                session.payment_state == "paid" and session.match != "ambiguous"
            )  # only an operator can tell
        return charges == 0
    if session.payment_session_id is None:
        return False
    known = 1 if session.answered is None else session.answered
    if charges < known:
        return True
    return session.settled is None and (session.unanswered is None or charges < known + session.unanswered)


def _cannot_be_told(session: SignedSession) -> bool:
    """It may have a charge that nothing the engine recorded ties to the job: the signer's first answer was
    lost or named no payment session, or the payment is from before the ids and its manifest was not its own.

    A payment whose answer was lost (``unknown``) stays so when an operator gives it its id afterwards
    (``lpb costs settle``). The id puts its charges in the job's cost, and the books balance, but the engine
    still never saw the signer answer, and a job is billed only for what it did see. A write-off does not
    change that either: it says that no further charge is waited for, and not that the signer answered."""
    if session.payment_state == "unknown":
        return True
    named_or_settled = session.payment_session_id is not None or session.settled == "written_off"
    return session.payment_state != "unpaid" and not named_or_settled


def _attempt_cost(
    job: Job, attempt: Attempt, applied: Sequence[UsageRow], running: bool
) -> AttemptCost | None:
    """One attempt's class and its fees. ``None`` for an attempt that signed nothing."""
    # A session the signer refused is no charge (D54); a stored ``unknown`` one may be.
    sessions = tuple(session for session in attempt.sessions if session.payment_state != "unpaid")
    if not sessions and not attempt.payment_sent:
        return None
    ids = {session.payment_session_id for session in sessions if session.payment_session_id}
    mine = [row for row in applied if row.payment_session_id in ids]
    cost_class: CostClass = "pending" if running else _ended_class(job, attempt, sessions, mine)
    return AttemptCost(attempt_number=attempt.number, cost_class=cost_class, fees=fees_of(mine))


def _ended_class(
    job: Job, attempt: Attempt, sessions: Sequence[SignedSession], mine: Sequence[UsageRow]
) -> CostClass:
    """The class of an attempt of a job that has ended, from its sessions and their charges."""
    charges = Counter(row.payment_session_id for row in mine)
    # Pending wins while a sibling still waits. After that, a session whose charge cannot be told makes the
    # attempt uncertain: the charge, if there is one, stays unattributed, and a sibling's fee stays here.
    if any(waits(session, charges[session.payment_session_id]) for session in sessions):
        return "pending"
    if any(_cannot_be_told(session) for session in sessions):
        return "uncertain"
    if attempt.outcome == "succeeded":
        if _delivered(job):
            return "delivered"
        # A stored-nothing async answer is a known loss (D69 (4)). A lost final write is not: the
        # caller may never have had the answer, so it falls through and is ``uncertain`` (D71 (1)).
        if _known_async_loss(job):
            return "failed_after_payment"
    last = max((each.number for each in job.attempts), default=0)
    last_word = attempt.outcome in ("in_flight", "payment_unknown") or (
        job.state == "uncertain" and attempt.number == last
    )
    # only the last attempt can leave a job uncertain (D52)
    return "uncertain" if last_word else "failed_after_payment"


def _known_async_loss(job: Job) -> bool:
    """An async job whose succeeded attempt left no readable answer, other than a lost final write.

    ``result_not_stored`` (and any other async end that is not ``final_save_failed``) is
    ``failed_after_payment``: the runner answered and was paid, and nothing about the charge is in
    doubt (D69 (4)). ``final_save_failed`` is the exception D71 (1) names, for an async job as well as
    an immediate one, and is classified with the job's other attempts.
    """
    lost_end = job.failure is not None and job.failure.reason == "final_save_failed"
    return job.mode == "async" and not lost_end


def _delivered(job: Job) -> bool:
    """Whether the answer of the job's succeeded attempt reached its owner: only when the job succeeded.
    The cost follows the job (D71 (1), ISS-28).

    An async job's owner reads the answer from where the engine stored it, in the transaction that
    ended the job ``succeeded`` (D69 (4)). An immediate job's answer goes to its caller only after the
    write of the job's end: when that write fails, the caller gets an error, and the job is resolved
    ``interrupted`` with reason ``final_save_failed`` (G3). Either way a succeeded attempt on a job that
    did not succeed was paid for and not delivered."""
    return job.state == "succeeded"


def _status(running: bool, attempts: Sequence[AttemptCost]) -> CostStatus:
    if running:
        return "pending"
    if not attempts:
        return "none"
    return "pending" if any(attempt.cost_class == "pending" for attempt in attempts) else "observed"


def fees_of(rows: Iterable[UsageRow]) -> Fees:
    applied = [row for row in rows if row.status == "applied"]
    eth = sum((row.computed_fee_eth or Decimal(0) for row in applied), Decimal(0))
    # No applied rows means nothing was charged: a known zero. None means some charge lacks a USD price.
    usd: Decimal | None = None
    if all(row.computed_fee_usd is not None for row in applied):
        usd = sum((row.computed_fee_usd or Decimal(0) for row in applied), Decimal(0))
    return Fees(fee_eth=eth, fee_usd=usd, row_count=len(applied))
