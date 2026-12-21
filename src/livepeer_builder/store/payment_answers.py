"""The payments an operator has to look at, and what the operator said (ISS-49, D88; ``lpb costs open`` and
``lpb costs settle``).

An answer is a record, like the payment it is about: who gave it, why and when stay in ``lpb_payment_answers``
for good, and ``lpb costs verify`` takes them as given. It changes the job's evidence, so its cost is worked
out again by the next sync, and a final cost that changes is a ``cost.corrected``.

**An id is taken only with its charge.** A payment session with no stored charge is a typing error, or a
charge that retention deleted, and no later read would bring it. One of which retention has counted a charge
already is refused too, whether that charge is cached again or not (``lpb_purged_usage`` keeps the payment
session of each row it deletes): the job would count it a second time once the provider's usage is read from
the start. So is one that another payment has, one of a job that was purged, and one on another allocation
than the attempt's.

**It says whose the charges are, and not that the signer answered.** A payment whose answer was lost stays
``unknown``, so its cost stays ``uncertain`` and is billed to nobody: the id only puts its charges in the
right place in the books.
"""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, exists, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from livepeer_builder.contracts.settlement import (
    AnswerKind,
    OpenFor,
    OpenPayment,
    OpenPayments,
    PaymentAnswer,
)
from livepeer_builder.errors import InvalidRequest, NotFound
from livepeer_builder.store import schema as t
from livepeer_builder.store.charges import arrived, waiting
from livepeer_builder.store.evidence import ENDED, bump_evidence, open_and_ended
from livepeer_builder.store.migrate import current_revision, head_revision
from livepeer_builder.store.purged import in_the_total
from livepeer_builder.utils import utc

Key = tuple[UUID, int, int]  # a payment: its job, the attempt's number, and its place in the attempt


def _open_for(row: Any) -> OpenFor:
    if row["payment_session_id"] is None:
        return "operator"
    known = 1 if row["answered"] is None else row["answered"]
    return "charge" if row["charges"] < known or not row["recorded"] else "wait"


def _open() -> Any:
    entry, attempt, job = t.payment_sessions.c, t.attempts.c, t.jobs.c
    on_attempt = and_(attempt.job_id == entry.job_id, attempt.number == entry.attempt_number)
    return (
        select(
            entry.job_id, entry.attempt_number, entry.seq, entry.manifest_id, entry.payment_session_id,
            entry.answered, entry.unanswered, entry.recorded, attempt.allocation_id, job.tenant_id,
            job.actor_id, job.completed_at, arrived().label("charges"),
        )
        .select_from(t.payment_sessions.join(t.attempts, on_attempt).join(t.jobs, job.id == entry.job_id))
        .where(open_and_ended(), waiting())
        .order_by(job.completed_at, entry.job_id, entry.attempt_number, entry.seq)
    )  # fmt: skip


def _payment(row: Any) -> OpenPayment:
    return OpenPayment(
        job_id=UUID(row["job_id"]), attempt_number=row["attempt_number"], seq=row["seq"],
        tenant_id=row["tenant_id"], actor_id=row["actor_id"], allocation_id=row["allocation_id"],
        manifest_id=row["manifest_id"], payment_session_id=row["payment_session_id"],
        ended_at=row["completed_at"], answered=row["answered"], unanswered=row["unanswered"],
        charges=row["charges"], open_for=_open_for(row),
    )  # fmt: skip


async def open_payments(conn: AsyncConnection) -> list[OpenPayment]:
    """Every payment session of an ended job that still has a charge to come, or may have, oldest first."""
    return [_payment(row) for row in (await conn.execute(_open())).mappings()]


async def open_on(
    conn: AsyncConnection, allocation_id: str, ended_from: datetime, ended_before: datetime
) -> list[OpenPayment]:
    """Those an allocation paid, of jobs that ended in ``[ended_from, ended_before)``."""
    job, attempt = t.jobs.c, t.attempts.c
    scope = _open().where(
        attempt.allocation_id == allocation_id,
        job.completed_at >= ended_from,
        job.completed_at < ended_before,
    )
    return [_payment(row) for row in (await conn.execute(scope)).mappings()]


async def _held(conn: AsyncConnection, key: Key) -> Any:
    """The payment and its attempt, the attempt locked first, as every writer of evidence does (D54)."""
    job_id, number, seq = key
    attempt, entry = t.attempts.c, t.payment_sessions.c
    mine = and_(attempt.job_id == str(job_id), attempt.number == number)
    held = (await conn.execute(select(t.attempts).where(mine).with_for_update())).mappings().first()
    row = (
        (
            await conn.execute(
                select(t.payment_sessions).where(
                    entry.job_id == str(job_id), entry.attempt_number == number, entry.seq == seq
                )
            )
        )
        .mappings()
        .first()
    )
    if held is None or row is None:
        raise NotFound(f"job {job_id} has no payment {seq} on attempt {number}")
    state = (await conn.execute(select(t.jobs.c.state).where(t.jobs.c.id == str(job_id)))).scalar_one()
    if state not in ENDED:
        raise InvalidRequest(f"job {job_id} has not ended: its payments are not final yet")
    if row["payment_state"] == "unpaid":
        raise InvalidRequest("the signer refused this payment: there is no charge to settle")
    return held, row


def _mine(key: Key) -> Any:
    entry = t.payment_sessions.c
    return and_(entry.job_id == str(key[0]), entry.attempt_number == key[1], entry.seq == key[2])


async def _answered(
    conn: AsyncConnection,
    key: Key,
    answer: AnswerKind,
    session: str | None,
    by: str,
    reason: str,
    at: datetime,
) -> PaymentAnswer:
    said = PaymentAnswer(
        job_id=key[0], attempt_number=key[1], seq=key[2], answer=answer,
        payment_session_id=session, answered_by=by, reason=reason, answered_at=at,
    )  # fmt: skip
    await conn.execute(insert(t.payment_answers).values(said.model_dump() | {"job_id": str(key[0])}))
    await bump_evidence(conn, [str(key[0])])
    return said


async def check(conn: AsyncConnection, key: Key, *, wants_id: bool) -> None:
    """Refuse what can be refused before usage is read: a payment that is not there, one of a job that has not
    ended, one the signer refused, and an id for one that has its own. It locks nothing and writes nothing."""
    job_id, number, seq = key
    entry, attempt = t.payment_sessions.c, t.attempts.c
    paid_by = and_(attempt.job_id == entry.job_id, attempt.number == entry.attempt_number)
    found = (
        await conn.execute(
            select(
                entry.payment_state, entry.payment_session_id, entry.match_status, t.jobs.c.state,
                attempt.allocation_id,
            )
            .join(t.jobs, t.jobs.c.id == entry.job_id)
            .join(t.attempts, paid_by)
            .where(_mine(key))
        )
    ).first()  # fmt: skip
    if found is None:
        raise NotFound(f"job {job_id} has no payment {seq} on attempt {number}")
    if found.state not in ENDED:
        raise InvalidRequest(f"job {job_id} has not ended: its payments are not final yet")
    if found.payment_state == "unpaid":
        raise InvalidRequest("the signer refused this payment: there is no charge to settle")
    if wants_id:
        _takes_an_id(found.payment_session_id, found.match_status, found.allocation_id)


def _takes_an_id(has: str | None, match: str, allocation_id: str | None) -> None:
    if allocation_id is None:
        # The charge would leave the unattributed usage of the allocation it was made to, and be in no
        # allocation's books: an attempt with none is in nobody's reconciliation. Nothing says which
        # allocation paid, so nothing can check that the charge is this payment's either.
        raise InvalidRequest(
            "this payment's attempt records no allocation, so no charge can be shown to be its own and it "
            "would be counted in no allocation's books: it takes no payment session. Write it off"
        )
    if has is not None:
        raise InvalidRequest(f"this payment has its payment session already: {has}")
    if match == "ambiguous":
        # two payments had one id, or one manifest, and nothing said whose a charge was. That is not known
        # any better now, and its cost is ``uncertain`` for good: an id would make it billable
        raise InvalidRequest(
            "this payment was ambiguous before the engine recorded ids, and its cost is uncertain for good: "
            "it takes no payment session"
        )


async def purged_unnamed(conn: AsyncConnection) -> set[str]:
    """The usage rows that were deleted before 0027, which kept no payment session of them. Until each has
    one, nothing says whether a payment session lost a charge to retention."""
    record = t.purged_usage.c
    unnamed = select(record.id).where(record.payment_session_id.is_(None), record.counted.is_(None))
    return set((await conn.execute(unnamed)).scalars())


async def name_purged(conn: AsyncConnection, listed: Mapping[str, tuple[str | None, bool]]) -> None:
    """Say of deleted usage rows what the provider lists: the payment session, and whether the row is a
    charge that was applied, which is what went into the purged total. One that is known keeps what it has."""
    record = t.purged_usage.c
    for row_id in sorted(listed):  # one lock order
        session, applied = listed[row_id]
        mine = and_(record.id == row_id, record.payment_session_id.is_(None), record.counted.is_(None))
        said = {"payment_session_id": session, "counted": applied}
        await conn.execute(update(t.purged_usage).where(mine).values(said))


async def give_id(
    conn: AsyncConnection, key: Key, payment_session_id: str, by: str, reason: str, at: datetime
) -> PaymentAnswer:
    """Say which payment session at the provider a payment is. Its charges are the job's from then on."""
    attempt, row = await _held(conn, key)
    _takes_an_id(row["payment_session_id"], row["match_status"], attempt["allocation_id"])
    await _check_charge(conn, payment_session_id, attempt["allocation_id"])
    # ``payment_state`` is left as it is. One that is ``unknown`` lost its answer, and its job's cost is
    # ``uncertain`` whatever is found later: with ``paid``, a job that succeeded would be billed for it
    known = {"payment_session_id": payment_session_id, "match_status": "matched"}
    await conn.execute(update(t.payment_sessions).where(_mine(key)).values(known))
    if row["payment_state"] == "paid":
        paid = and_(t.attempts.c.job_id == str(key[0]), t.attempts.c.number == key[1])
        await conn.execute(update(t.attempts).where(paid).values(payment_sent=True))  # a charge proves it
    return await _answered(conn, key, "payment_session", payment_session_id, by, reason, at)


async def _check_charge(conn: AsyncConnection, session: str, allocation_id: str) -> None:
    usage, entry = t.usage_rows.c, t.payment_sessions.c
    taken = (await conn.execute(select(entry.job_id).where(entry.payment_session_id == session))).first()
    if taken is not None:
        raise InvalidRequest(f"payment session {session} is the payment of job {taken[0]} already")
    purged = select(t.purged_sessions.c.id).where(t.purged_sessions.c.id == session)
    if (await conn.execute(purged)).first() is not None:
        raise InvalidRequest(f"payment session {session} was paid by a job that retention has deleted")
    # only a charge that went into the total: a quarantined row that was deleted was never counted
    gone = select(t.purged_usage.c.id).where(t.purged_usage.c.payment_session_id == session, in_the_total())
    gone = gone.limit(1)
    if (await conn.execute(gone)).first() is not None:
        raise InvalidRequest(
            f"a charge of payment session {session} was deleted by retention and is in the purged total "
            "already: it would be counted twice. Write the payment off"
        )
    # one deleted before 0027 and cached again
    counted = exists().where(t.purged_usage.c.id == usage.id, in_the_total())
    charges = select(usage.allocation_id, counted.label("counted")).where(
        usage.payment_session_id == session, usage.status == "applied"
    )
    found = (await conn.execute(charges)).all()
    if not found:
        raise InvalidRequest(
            f"the engine holds no charge of payment session {session}, after reading usage again: check the "
            "id, or write the payment off if its charge is older than LPB_RETENTION_USAGE_DAYS"
        )
    if any(row.counted for row in found):
        raise InvalidRequest(
            f"a charge of payment session {session} was deleted by retention and is in the purged total "
            "already: it would be counted twice. Write the payment off"
        )
    others = {row.allocation_id for row in found} - {allocation_id}
    if others:
        raise InvalidRequest(
            f"payment session {session} was charged to allocation {sorted(map(str, others))[0]}, and this "
            f"payment was made from {allocation_id}"
        )


async def write_off(
    conn: AsyncConnection, keys: Sequence[Key], by: str, reason: str, at: datetime
) -> list[PaymentAnswer]:
    """Say that no further charge of these payments is to be waited for: each cost is final with the charges
    that are there. One that waits for nothing is left as it is."""
    said = []
    for key in sorted(keys, key=lambda each: (str(each[0]), each[1], each[2])):  # one lock order
        _, row = await _held(conn, key)
        still = (await conn.execute(select(waiting().label("waits")).where(_mine(key)))).scalar_one()
        if row["settled"] == "written_off" or not still:
            continue
        await conn.execute(update(t.payment_sessions).where(_mine(key)).values(settled="written_off"))
        said.append(await _answered(conn, key, "written_off", row["payment_session_id"], by, reason, at))
    return said


# -- the report, also of a database that is not upgraded yet ----------------------------------------------

OLDEST = "0014"  # the revision that named a tenant a tenant: nothing older is read here
# Every payment that has no payment session and that the signer did not refuse, at a revision before 0027.
_BEFORE = """
SELECT s.job_id, s.attempt_number, s.seq, s.manifest_id, s.payment_state, s.match_status, a.allocation_id,
       j.tenant_id, j.actor_id, j.completed_at
FROM lpb_payment_sessions s
JOIN lpb_attempts a ON a.job_id = s.job_id AND a.number = s.attempt_number
JOIN lpb_jobs j ON j.id = s.job_id
WHERE j.state IN ('succeeded', 'failed', 'uncertain') AND s.payment_state <> 'unpaid'
  AND s.payment_session_id IS NULL
ORDER BY j.completed_at, s.job_id, s.attempt_number, s.seq
"""


# Those whose payment session another payment has too. The upgrade takes it from each of them (``ambiguous``),
# since nothing says whose it is.
_SHARED = """
SELECT count(*) FROM lpb_payment_sessions s JOIN lpb_jobs j ON j.id = s.job_id
WHERE j.state IN ('succeeded', 'failed', 'uncertain') AND s.payment_state <> 'unpaid'
  AND s.payment_session_id IN (
    SELECT payment_session_id FROM lpb_payment_sessions WHERE payment_session_id IS NOT NULL
    GROUP BY payment_session_id HAVING count(*) > 1)
"""


# Those that have a payment session of their own and no charge of it, on a job whose cost is not final. The
# upgrade keeps the id, and such a payment waits for its first charge.
_NAMED = """
SELECT s.job_id, s.attempt_number, s.seq, s.manifest_id, s.payment_session_id, a.allocation_id,
       j.tenant_id, j.actor_id, j.completed_at
FROM lpb_payment_sessions s
JOIN lpb_attempts a ON a.job_id = s.job_id AND a.number = s.attempt_number
JOIN lpb_jobs j ON j.id = s.job_id
WHERE j.state IN ('succeeded', 'failed', 'uncertain') AND s.payment_state <> 'unpaid'
  AND s.payment_session_id IS NOT NULL
  AND s.payment_session_id NOT IN (
    SELECT payment_session_id FROM lpb_payment_sessions WHERE payment_session_id IS NOT NULL
    GROUP BY payment_session_id HAVING count(*) > 1)
  AND NOT EXISTS (
    SELECT 1 FROM lpb_usage_rows u
    WHERE u.payment_session_id = s.payment_session_id AND u.status = 'applied')
  AND NOT EXISTS (
    SELECT 1 FROM lpb_cost_projections p
    WHERE p.job_id = s.job_id AND p.status <> 'pending' AND p.evidence_version = j.evidence_version)
ORDER BY j.completed_at, s.job_id, s.attempt_number, s.seq
"""


async def report(engine: AsyncEngine) -> OpenPayments:
    """What is open, read and nothing else. Of a database before 0027: what that migration will leave open."""
    revision, head = await current_revision(engine), head_revision()
    if revision is None or revision < OLDEST or revision > head:
        raise InvalidRequest(
            f"the database is at schema revision {revision or 'none'}: this release reads the open costs of "
            f"one between {OLDEST} and {head}"
        )
    async with engine.connect() as conn:
        if revision == head:
            return OpenPayments(revision=revision, payments=tuple(await open_payments(conn)))
        rows = (await conn.execute(text(_BEFORE))).mappings().all()
        shared = (await conn.execute(text(_SHARED))).scalar_one()
        named = (await conn.execute(text(_NAMED))).mappings().all()
    confirmed = [row for row in rows if row["payment_state"] == "paid" and row["match_status"] == "unmatched"]
    found = [(row, None, "operator") for row in confirmed]
    found += [(row, row["payment_session_id"], "charge") for row in named]
    payments = [
        OpenPayment(
            job_id=UUID(row["job_id"]), attempt_number=row["attempt_number"], seq=row["seq"],
            tenant_id=row["tenant_id"], actor_id=row["actor_id"], allocation_id=row["allocation_id"],
            manifest_id=row["manifest_id"], payment_session_id=session, ended_at=_time(row["completed_at"]),
            answered=None, unanswered=None, charges=0, open_for=open_for,
        )
        for row, session, open_for in found
    ]  # fmt: skip
    # the oldest first, as the report after the upgrade has them
    payments.sort(key=lambda each: (str(each.ended_at), str(each.job_id), each.attempt_number, each.seq))
    uncertain = len(rows) - len(confirmed) + shared
    return OpenPayments(revision=revision, payments=tuple(payments), becomes_uncertain=uncertain)


def _time(stored: object) -> datetime | None:
    """SQLite gives a time back as it stored it, as text."""
    if stored is None:
        return None
    return utc(stored if isinstance(stored, datetime) else datetime.fromisoformat(str(stored)))


async def require_head(engine: AsyncEngine) -> None:
    found, head = await current_revision(engine), head_revision()
    if found != head:
        raise InvalidRequest(
            f"the database is at schema revision {found or 'none'} and this release settles costs at "
            f"{head}: run `lpb migrate` first"
        )
