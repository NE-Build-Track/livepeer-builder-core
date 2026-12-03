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

``PaymentEvents`` holds the manifests a call signed or may have paid, and tells the recorder before and
after signing. ``translated`` turns the SDK's signer failures and the network's into ``RunnerCallError``.
Split from ``runner_call.py``, which keeps the call itself.
"""

import contextlib
from collections.abc import Iterator
from typing import Protocol, runtime_checkable

import aiohttp
from livepeer_gateway.errors import LivepeerGatewayError

from livepeer_builder.adapters.call_timer import CallTimer
from livepeer_builder.adapters.signer_failures import classify, refused_by_signer, runner_network_kind
from livepeer_builder.contracts import AttemptOutcome, PaymentReason
from livepeer_builder.errors import RunnerCallError
from livepeer_builder.protocols import OnSigned


@runtime_checkable
class RemembersManifest(Protocol):
    async def remember(self, manifest_id: str) -> None: ...


@runtime_checkable
class RefusesManifest(Protocol):
    async def refused(self, manifest_id: str) -> None: ...


class PaymentEvents:
    """Sessions of one call. ``unknown`` is ``payment_unknown``: the signer was asked and may have charged."""

    def __init__(self, on_signed: OnSigned | None = None) -> None:
        self.signed = False
        self.unknown = False
        self.manifest_ids: list[str] = []
        self.timer = CallTimer()
        self._on_signed = on_signed

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(self.manifest_ids)

    async def remember(self, manifest_id: str) -> None:
        """Before the signer is asked: the recorder stores the manifest as ``unknown`` (D54). Its failure
        propagates, and nothing is signed."""
        callback = self._on_signed
        if isinstance(callback, RemembersManifest):
            await callback.remember(manifest_id)

    async def confirmed(self, manifest_id: str) -> None:
        self.signed = True
        self.manifest_ids.append(manifest_id)
        if self._on_signed is not None:
            await self._on_signed(manifest_id)

    async def note_failure(self, manifest_id: str, error: Exception) -> None:
        """A refusal, or a request that never reached the signer (Q3), makes the stored manifest
        ``unpaid``. Anything else leaves it ``unknown``: the signer may have charged."""
        if not refused_by_signer(error):
            self.unknown = True
            return
        callback = self._on_signed
        if isinstance(callback, RefusesManifest):
            await callback.refused(manifest_id)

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
            manifest_ids=self.ids,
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
