# Portions of this file are adapted from livepeer-python-gateway (src/livepeer_gateway/live_runner.py,
# ``call_runner``, at 2017a80), https://github.com/livepeer/livepeer-python-gateway, under this license:
#
# MIT License
#
# Copyright (c) 2026 Livepeer Foundation
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""What one paid call has signed, and its failures in the engine's words (D53, D54, D58).

``PaymentEvents`` holds the payment sessions a call signed or may have paid, and tells the recorder before
and after signing, and once no more will be signed. ``translated`` turns the SDK's signer failures and the
network's into ``RunnerCallError``.
Split from ``runner_call.py``, which keeps the call itself.
"""

import contextlib
from collections.abc import Iterator
from typing import Protocol, runtime_checkable

import aiohttp
from livepeer_gateway.errors import LivepeerGatewayError

from livepeer_builder.adapters.call_timer import CallTimer
from livepeer_builder.adapters.signer_failures import classify, refused_by_signer, runner_network_kind
from livepeer_builder.adapters.signer_state import CountedPaymentSession
from livepeer_builder.contracts import AttemptOutcome, PaymentReason, PaymentReport
from livepeer_builder.errors import RunnerCallError
from livepeer_builder.protocols import OnSigned


@runtime_checkable
class RemembersPayment(Protocol):
    async def remember(self, payment: PaymentReport) -> None: ...


@runtime_checkable
class RefusesPayment(Protocol):
    async def refused(self, payment: PaymentReport) -> None: ...


@runtime_checkable
class EndsPayments(Protocol):
    def ended(self, payments: tuple[PaymentReport, ...]) -> None: ...


class PaymentEvents:
    """Sessions of one call. ``unknown`` is ``payment_unknown``: the signer was asked and may have charged."""

    def __init__(self, on_signed: OnSigned | None = None) -> None:
        self.signed = False
        self.unknown = False
        self.manifest_ids: list[str] = []  # one for each first payment the signer signed
        self._sessions: list[CountedPaymentSession] = []
        self.timer = CallTimer()
        self._on_signed = on_signed

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(self.manifest_ids)

    @property
    def payments(self) -> tuple[PaymentReport, ...]:
        """Each payment session of the call, as of now: renewals go on counting while the call runs."""
        return tuple(session.report(seq) for seq, session in enumerate(self._sessions))

    async def remember(self, session: CountedPaymentSession) -> None:
        """Before the signer is asked: the recorder stores the session as ``unknown`` (D54). Its failure
        propagates, and nothing is signed."""
        callback = self._on_signed
        if isinstance(callback, RemembersPayment):
            await callback.remember(session.report(len(self._sessions)))
        self._sessions.append(session)

    async def confirmed(self) -> None:
        """The last session's first payment was signed."""
        self.signed = True
        signed = self.payments[-1]
        self.manifest_ids.append(signed.manifest_id)
        if self._on_signed is not None:
            await self._on_signed(signed)

    def ended(self) -> None:
        """The call's paying is over: its funding has stopped, however the call ended. The recorder takes the
        final counts here, so a cancel, which returns no reply and no error of ours, has them too."""
        if isinstance(self._on_signed, EndsPayments):
            self._on_signed.ended(self.payments)

    async def note_failure(self, error: Exception) -> None:
        """A refusal, or a request that never reached the signer (Q3), makes the stored session
        ``unpaid``. Anything else leaves it ``unknown``: the signer may have charged."""
        if not refused_by_signer(error):
            self.unknown = True
            return
        callback = self._on_signed
        if isinstance(callback, RefusesPayment):
            await callback.refused(self.payments[-1])

    def error(
        self,
        kind: AttemptOutcome,
        message: str,
        *,
        status_code: int | None = None,
        body: str | None = None,
        reason: PaymentReason | None = None,
    ) -> RunnerCallError:
        return RunnerCallError(
            kind,
            message,
            payment_sent=self.signed,
            payments=self.payments,
            status_code=status_code,
            body=body,
            payment_unknown=self.unknown,
            reason=reason,
            timings=self.timer.timings,
        )


@contextlib.contextmanager
def translated(events: PaymentEvents, prefix: str = "") -> Iterator[None]:
    """Signer and network failures become ``RunnerCallError``. ``TimeoutError`` is an ``OSError``."""
    try:
        yield
    except LivepeerGatewayError as error:
        raise signer_error(error, events) from error
    except (aiohttp.ClientError, OSError) as error:
        raise events.error(runner_network_kind(error), f"{prefix}{error}") from error


def signer_error(error: LivepeerGatewayError, events: PaymentEvents) -> RunnerCallError:
    """The engine's account of a signer failure (``signer_failures.classify``, D58)."""
    kind, message, status, reason = classify(error, unknown=events.unknown)
    return events.error(kind, message, status_code=status, reason=reason)
