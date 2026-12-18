"""Payment evidence on an attempt: stored when the signer signs, and never shrunk (ISS-16, D42).

A transport calls ``on_signed(payment)`` for each session the signer signs, before the paid request
goes out. ``SignedSessionRecorder`` is that callback for one runner call. It puts the session on the
in-memory attempt first, so the engine's error path has it too, then writes it with
``record_payment_evidence`` in a task the caller cannot cancel (D34): a disconnect never cuts the write
off half way. A failed write is logged, not raised: the signer has already charged, so the call goes
on, and the write after the call (``finish_attempt``), the close after an error or cancel
(``record_payment_evidence`` again) and the write of the job's end store the same sessions.

Before ``get_payment``, the transport calls ``remember`` with the session it is about to pay (D54).
The recorder stores it on the attempt as ``unknown`` before the signer is asked, in a write
the caller cannot cancel. That write is strict: if it fails, the transport signs nothing, because a
charge the engine could not attribute must not happen. A crash during signing then leaves the
``unknown`` session for cost sync, so the cost stays ``pending`` instead of ``none`` at 0.
``on_signed`` makes it ``paid`` and marks the attempt paid; a refusal makes it ``unpaid``, which has no
charge. Any other signing error leaves it ``unknown``. A cancel during the intent write
(the caller left, or the open deadline passed) stores it ``unpaid`` once that write ends: the signer
was never asked.

**The payment session's id and its counts (ISS-49).** ``on_signed`` brings the provider's id of the session,
which names its charges. The counts of signings are final only when the funding has stopped, so they stay
unknown (``None``, never 0) until the transport says so: to ``ended``, on its reply, or on its error. They
are stored as each attempt ends and again with the job's end.
"""

import asyncio
import contextlib
import logging
from collections.abc import Callable, Coroutine, Sequence
from typing import Any, Protocol

from livepeer_builder.contracts import Attempt, PaymentReport, PaymentState, SignedSession
from livepeer_builder.protocols import JobRepo
from livepeer_builder.utils import run_shielded, spawn_shielded

_LOG = logging.getLogger(__name__)


class Pays(Protocol):
    """A runner's reply, its stream, a reservation, or the error of a call: each says what was paid."""

    @property
    def payments(self) -> tuple[PaymentReport, ...]: ...

    @property
    def payment_sent(self) -> bool: ...


class Recorders:
    """Makes the recorder of each runner call, and counts the payments whose charges cannot be found."""

    def __init__(self, store: JobRepo) -> None:
        self._store = store
        self.without_id = 0  # payments signed since the engine started that named no payment session

    def recorder(self, attempts: list[Attempt]) -> "SignedSessionRecorder":
        return SignedSessionRecorder(self._store, attempts, self._no_id)

    def _no_id(self, attempt: Attempt) -> None:
        """The job runs. Its cost will be ``uncertain``: whoever runs the engine has to know (ISS-49)."""
        self.without_id += 1
        _LOG.error(
            "a payment does not name its payment session: its charges cannot be told from others, and the "
            "job's cost will be uncertain",
            extra={
                "event": "jobs.payment_without_id",
                "job_id": str(attempt.job_id),
                "attempt": attempt.number,
            },
        )


class SignedSessionRecorder:
    """The ``on_signed`` callback for one runner call. It records on the attempt current when it was
    made, never "the last one", so a report that arrives late cannot land on the next runner's attempt."""

    def __init__(
        self, store: JobRepo, attempts: list[Attempt], without_id: Callable[[Attempt], None]
    ) -> None:
        self._store = store
        self._attempts = attempts
        self._index = len(attempts) - 1
        self._without_id = without_id

    async def __call__(self, payment: PaymentReport) -> None:
        if payment.payment_session_id is None:
            self._without_id(self._attempts[self._index])
        await self._record(payment, payment_sent=True, state="paid")

    async def remember(self, payment: PaymentReport) -> None:
        """Before ``get_payment``: store the session as ``unknown`` (D54). Raises when the write fails,
        so the transport signs nothing."""
        attempt = _with_session(self._attempts[self._index], payment, "unknown")
        write = spawn_shielded(self._store.record_payment_evidence(attempt))
        try:
            await asyncio.shield(write)  # a failure propagates: nothing stored and nothing signed
        except asyncio.CancelledError:
            # The write may still land, but the signer was never asked: once it ends, store the
            # session ``unpaid``, so a cancel or an open deadline never leaves a cost pending forever.
            unasked = _with_session(attempt, payment, "unpaid")
            self._attempts[self._index] = unasked
            spawn_shielded(_after(write, _write(self._store, unasked)))
            raise
        self._attempts[self._index] = attempt

    async def refused(self, payment: PaymentReport) -> None:
        """The signer refused this session: ``unpaid``. Logged, never raised: the stored row stays
        ``unknown`` if this write fails, which keeps the cost ``pending``, never 0."""
        await self._record(payment, payment_sent=False, state="unpaid")

    def ended(self, payments: Sequence[PaymentReport]) -> None:
        """Nothing more will be signed for this call: its counts are final. In memory only, so a transport
        that is being cancelled can say it. The writes that end the attempt and the job store them."""
        attempt = self._attempts[self._index]
        self._attempts[self._index] = _merged(attempt, payments, final=True, paid=attempt.payment_sent)

    async def _record(self, payment: PaymentReport, *, payment_sent: bool, state: PaymentState) -> None:
        attempt = _with_session(self._attempts[self._index], payment, state)
        attempt = attempt.model_copy(update={"payment_sent": attempt.payment_sent or payment_sent})
        self._attempts[self._index] = attempt
        await run_shielded(_write(self._store, attempt))


async def store_evidence(store: JobRepo, attempts: Sequence[Attempt]) -> None:
    """Store every attempt's evidence again, for the close after an error or cancel. Appending is
    idempotent, so this is harmless when the write at signing worked."""
    for attempt in attempts:
        if attempt.payment_sent or attempt.sessions:
            await _write(store, attempt)


async def _after(first: "asyncio.Future[None]", then: Coroutine[Any, Any, None]) -> None:
    """Run ``then`` once ``first`` has ended, however it ended (``first``'s failure is the caller's)."""
    with contextlib.suppress(Exception):
        await first
    await then


async def _write(store: JobRepo, attempt: Attempt) -> None:
    """Logged, never raised: the signer has already charged, and a later write stores it again."""
    try:
        await store.record_payment_evidence(attempt)
    except Exception as exc:
        _LOG.warning(
            "could not store payment evidence",
            extra={"event": "jobs.evidence_write_failed", "job_id": str(attempt.job_id), "error": str(exc)},
        )


def with_payments(attempt: Attempt, source: Pays, *, final: bool, **fields: object) -> Attempt:
    """The attempt with what its transport says it paid, and ``fields`` set. ``final`` says the paying is
    over, so the counts are the last: until then they are left unknown. ``payment_sent`` never goes back to
    ``False``: a transport that reports otherwise after the signer signed does not unpay the call."""
    paid = fields["payment_sent"] = attempt.payment_sent or source.payment_sent
    return _merged(attempt, source.payments, final=final, paid=paid).model_copy(update=fields)


def _merged(attempt: Attempt, payments: Sequence[PaymentReport], *, final: bool, paid: bool) -> Attempt:
    """``paid`` says whether the call paid at all. A report that names nothing and counts nothing says "paid"
    by what it leaves out, which holds only for a call that did pay."""
    for payment in payments:
        if _says_nothing(payment) and not paid:
            continue
        if final or payment.payment_state == "paid":
            attempt = _with_session(attempt, payment, _state(attempt, payment), final=final)
    return attempt


def _says_nothing(payment: PaymentReport) -> bool:
    named = payment.manifest_id or payment.payment_session_id
    return not named and payment.answered is None and payment.unanswered is None


def _state(attempt: Attempt, payment: PaymentReport) -> PaymentState:
    """What the report says of the session's state. One that gives no counts says that the call paid it, and
    that is not enough to take back a refusal the signer gave: a session stored ``unpaid`` stays so (#320).
    A place that was only kept for a later session (``_PLACE``) holds no refusal."""
    counted = payment.answered is not None or payment.unanswered is not None
    if counted or payment.seq >= len(attempt.sessions):
        return payment.payment_state
    stored = attempt.sessions[payment.seq]
    return "unpaid" if stored.payment_state == "unpaid" and stored != _PLACE else payment.payment_state


def _counted(known: int | None, said: int | None) -> int | None:
    """A count never goes down, and one that was not said changes nothing: unknown stays unknown."""
    if said is None:
        return known
    return max(known or 0, said)


def _counts(session: SignedSession, payment: PaymentReport) -> tuple[int | None, int | None]:
    """The session's counts with those of a report of the end of its call.

    Two such reports of one call can differ: the error of a paid call is made while a renewal is still on its
    way, which counts as one that may be a charge, and the report made once the call is closed has it as
    answered. Each counter's greatest value would keep both, one signing counted twice, and the cost would
    wait five minutes for a charge that is there. So when both give both counts, the later one stands whole.
    Signings are only ever added and an answered one stays answered, so the later is the one with more
    signings, and of two with as many the one with more answered. Either may be read first."""
    known = (session.answered, session.unanswered)
    said = (payment.answered, payment.unanswered)
    if None in known or None in said:
        return _counted(known[0], said[0]), _counted(known[1], said[1])
    return max(known, said, key=lambda each: (each[0] + each[1], each[0]))  # type: ignore[operator]


_PLACE = SignedSession(manifest_id="", payment_state="unpaid")  # a session nothing was said of yet


def _with_session(
    attempt: Attempt, payment: PaymentReport, state: PaymentState, *, final: bool = False
) -> Attempt:
    """The attempt with one payment session as reported. Its place is its ``seq``: two sessions of a call may
    share a manifest. A known one's state moves on unless it is ``paid``, which is final (D54), its id stays
    once it has one, and its counts never go down: a report made earlier may be read later."""
    sessions = list(attempt.sessions)
    known = payment.seq < len(sessions)
    said = payment.manifest_id or payment.payment_session_id or payment.answered or payment.unanswered
    # half of the counts, and no signing answered: a charge there may be, though nothing names it
    half = (payment.answered is None) != (payment.unanswered is None)
    if not known and not said and not half and state != "paid":
        return attempt  # it names nothing and counts nothing, and no later session needs its place kept
    # One that names nothing and is ``paid`` is kept: the signer signed, or the call paid and its transport
    # said no more. With no session the attempt would look paid for with nothing to be uncertain about, and a
    # job that succeeded would be delivered at no cost.
    # A session's place is its ``seq``, so one that was not kept still has its place once a later one is
    # recorded: without it the later one would move, and be recorded twice when it is reported again.
    sessions += [_PLACE] * (payment.seq - len(sessions))
    session = sessions[payment.seq] if known else SignedSession(manifest_id=payment.manifest_id)
    session = session.model_copy(
        update={
            "payment_state": "paid" if known and session.payment_state == "paid" else state,
            "manifest_id": session.manifest_id or payment.manifest_id,
            "payment_session_id": session.payment_session_id or payment.payment_session_id,
        }
    )
    if session.payment_session_id is not None:
        session = session.model_copy(update={"match": "matched"})
    if final:
        answered, unanswered = _counts(session, payment)
        session = session.model_copy(update={"answered": answered, "unanswered": unanswered})
    sessions[payment.seq : payment.seq + 1] = [session]
    return attempt.model_copy(update={"sessions": tuple(sessions)})
