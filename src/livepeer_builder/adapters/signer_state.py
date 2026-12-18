"""What the engine learns from the signer about a payment: the charge's id, and how often it signed (ISS-49).

The signer (livepeer/node, ``signer/service.go``) answers each signing with the payment and its own signed
``state``, which the SDK hands back with the next one. ``state`` is an object of two entries, ``state`` and
``sig``, and its inner ``state`` is Base64 JSON. One field of that JSON, ``AuthID``, is the payment provider's
id of the payment session. Every charge of the session carries it, so it names the job's charges.

**The field is not promised to us.** The signer's documentation says to pass ``state`` back unchanged, and the
SDK has no public access to it. So it is read here and nowhere else: ``payment_session_id`` reads ``AuthID``,
and ``require_state`` refuses an SDK whose session does not keep the state.

**``state`` itself is never stored or logged.** While an approval is cached at the signer, it works as a
credential (livepeer/node's HTTP API documentation).
"""

import base64
import json
import re

from livepeer_gateway.remote_signer import GetPaymentResponse, LivePaymentChallenge, LivePaymentSession

from livepeer_builder.adapters.signer_failures import refused_by_signer
from livepeer_builder.contracts import PaymentReport

STORED_ID_LIMIT = 200  # ``lpb_payment_sessions``: ``manifest_id`` and ``payment_session_id``
_NOT_STORED = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")  # a control character or a lone surrogate


def storable_id(value: str) -> bool:
    """Whether the store can keep ``value`` as an id, as it is."""
    return len(value) <= STORED_ID_LIMIT and not _NOT_STORED.search(value)


def payment_session_id(state: object) -> str | None:
    """``AuthID`` in the signer's ``state``, or ``None`` when it is not there or cannot be read."""
    inner = state.get("state") if isinstance(state, dict) else None
    if not isinstance(inner, str):
        return None
    try:
        record = json.loads(base64.b64decode(inner, validate=True))
    except (ValueError, RecursionError):  # not Base64, not UTF-8, not JSON, or nested past what is decoded
        return None
    found = record.get("AuthID") if isinstance(record, dict) else None
    return found if isinstance(found, str) and found and storable_id(found) else None


def require_state() -> None:
    """Refuse an SDK whose payment session has no ``_state``: every job would be paid and none billed. It is
    ``None`` before the first payment, so this cannot look for ``AuthID``: each signing does."""
    challenge = LivePaymentChallenge(payment_params="", manifest_id="", payment_url="")
    if not hasattr(LivePaymentSession("", type="fixed", challenge=challenge), "_state"):
        raise RuntimeError(
            "the installed livepeer-gateway does not keep the signer's state where this release reads it "
            "(LivePaymentSession._state): the engine would pay for jobs and never learn their cost. Install "
            "the version this package names"
        )


class CountedPaymentSession(LivePaymentSession):  # type: ignore[misc]  # the SDK ships no types
    """The SDK's payment session, counting what the signer was asked for.

    The SDK's funding loop signs again by itself and only logs a failure, and after a lost answer it signs
    from its old ``state``, so the sequence number in there repeats and cannot be the count. Both the first
    payment and every renewal go through ``get_payment``. They do only without the SDK's ``validate_url``,
    which the engine does not pass (``tests/unit/test_sdk_contract.py`` holds both).
    """

    _state: object
    answered = 0
    unanswered = 0
    _waiting = False  # on the signer, now

    async def get_payment(self) -> GetPaymentResponse:
        self._waiting = True
        try:
            signed = await super().get_payment()
        except BaseException as error:  # a cancel too: the signer may have signed by then
            self.unanswered += not refused_by_signer(error)
            raise
        else:
            self.answered += 1
            return signed
        finally:
            self._waiting = False

    def report(self, seq: int) -> PaymentReport:
        """As of now. A signing still under way counts as ``unanswered``: it may be a charge."""
        return PaymentReport(
            manifest_id=self.manifest_id,
            payment_session_id=payment_session_id(self._state),
            answered=self.answered,
            unanswered=self.unanswered + self._waiting,
            seq=seq,
        )
