"""What a scripted transport says its signer signed (``PaymentReport``, ISS-49)."""

import hashlib
from collections import Counter
from collections.abc import Sequence

from livepeer_builder.contracts import PaymentReport, SignedSession
from livepeer_builder.errors import RunnerCallError
from livepeer_builder.protocols import OnSigned


def payment_session_of(manifest_id: str, use: int = 1) -> str:
    """The payment provider's id of the session a script pays under ``manifest_id``: the one to put on a usage
    row of that job. A manifest used again, by another call of the same transport, has another session: say
    which ``use`` of it. The id does not contain the manifest, as a provider's does not."""
    return "ps-" + hashlib.sha256(f"{manifest_id}/{use}".encode()).hexdigest()[:16]


def paid(*manifest_ids: str, answered: int = 1) -> tuple[PaymentReport, ...]:
    """What a transport reports of sessions the signer signed, ``answered`` times each."""
    return tuple(
        PaymentReport(
            manifest_id=name,
            payment_session_id=payment_session_of(name),
            answered=answered,
            unanswered=0,
            seq=seq,
        )
        for seq, name in enumerate(manifest_ids)
    )


def signed_once(manifest_id: str) -> SignedSession:
    """How the engine records such a session: signed once, with its charge still to come."""
    return SignedSession(
        manifest_id=manifest_id, payment_session_id=payment_session_of(manifest_id), match="matched",
        answered=1, unanswered=0,
    )  # fmt: skip


def signed_as(scripted: RunnerCallError, payments: tuple[PaymentReport, ...]) -> RunnerCallError:
    """The scripted error as one call raises it: with that call's payments. The script's own is left as it
    was written, so one error scripted for several calls gives each its own sessions."""
    return RunnerCallError(
        scripted.kind, str(scripted), payment_sent=scripted.payment_sent, payments=payments,
        status_code=scripted.status_code, body=scripted.body, payment_unknown=scripted.payment_unknown,
        timings=scripted.timings, reason=scripted.reason,
    )  # fmt: skip


class Signer:
    """Reports the sessions a scripted call signed, each with an id of its own (``payment_session_of``)."""

    def __init__(self) -> None:
        self._uses: Counter[str] = Counter()

    async def report(
        self, on_signed: OnSigned | None, payments: Sequence[PaymentReport], payment_sent: bool
    ) -> tuple[PaymentReport, ...]:
        """Tell ``on_signed`` of each, and return them as told, for the reply or the error to carry."""
        if not payment_sent:
            return tuple(payments)
        signed = tuple(self._signed(payment) for payment in payments)
        if on_signed is not None:
            # as a real transport does: only a session the signer signed is told, the others are in the result
            for payment in (signed and [each for each in signed if each.payment_state == "paid"]) or (
                () if signed else (PaymentReport(manifest_id=""),)
            ):
                await on_signed(payment)
        return signed

    def _signed(self, payment: PaymentReport) -> PaymentReport:
        if payment.payment_session_id != payment_session_of(payment.manifest_id):
            return payment  # the script named the session itself, or said that none was named
        self._uses[payment.manifest_id] += 1
        session = payment_session_of(payment.manifest_id, self._uses[payment.manifest_id])
        return payment.model_copy(update={"payment_session_id": session})
