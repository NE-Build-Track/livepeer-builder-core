"""ISS-27, delta (a): every ending stops a reservation's payment loop for good (pending Mike).

While the session's credit covers the next interval the signer answers 482 and the SDK skips the cycle
without asking the orchestrator, so the loop never learns by itself that a session ended: the engine's
``stop`` is the only thing that ends it. These show that ``stop`` does, also for a caller cancelled while
it stops (the engine's drain, a finishing deadline) and for two endings at once, and that a stop answered
404, a session the orchestrator already released, is not a warning.
"""

import asyncio
import logging
from collections.abc import AsyncIterator

import pytest
from livepeer_gateway import remote_signer

from livepeer_builder.adapters.sdk import SdkRunnerTransport
from livepeer_builder.protocols import Reservation
from tests.unit.session_net import SessionNet, start

SKIP = 482  # the signer: the credit still covers the next interval, so the SDK skips the cycle


@pytest.fixture
async def net(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SessionNet]:
    monkeypatch.setattr(remote_signer, "PAYMENT_INTERVAL_S", 0.02)
    async for value in start():
        yield value


async def _reserved(net: SessionNet) -> Reservation:
    reservation = await SdkRunnerTransport(net.url).reserve(net.runner(), "lpg_k", timeout_s=5)
    signed = net.signer_calls
    net.sign = [SKIP] * 1000
    for _ in range(200):  # the loop is asking the signer, and skipping
        if net.signer_calls >= signed + 3:
            break
        await asyncio.sleep(0.01)
    assert net.signer_calls >= signed + 3
    assert net.renewals() == []  # a skipped cycle never reaches the orchestrator
    return reservation


async def _quiet(net: SessionNet) -> None:
    counted = net.signer_calls
    await asyncio.sleep(0.1)
    assert net.signer_calls == counted, "the signer was called after the session ended"


async def test_a_stop_ends_a_loop_that_only_skips(net: SessionNet) -> None:
    reservation = await _reserved(net)
    await reservation.stop()
    await _quiet(net)
    assert net.stops() == ["stop session_1"]


async def test_a_second_ending_waits_for_the_first_ones_stop(net: SessionNet) -> None:
    reservation = await _reserved(net)
    first = asyncio.ensure_future(reservation.stop())
    await asyncio.sleep(0)
    await reservation.stop()  # returns once the session is stopped, not before
    assert net.stops() == ["stop session_1"]
    await first
    await _quiet(net)
    assert net.stops() == ["stop session_1"]


async def test_a_caller_cancelled_while_it_stops_still_stops_the_loop_and_the_session(
    net: SessionNet,
) -> None:
    reservation = await _reserved(net)
    stopping = asyncio.ensure_future(reservation.stop())
    await asyncio.sleep(0)
    stopping.cancel()
    await asyncio.gather(stopping, return_exceptions=True)
    for _ in range(100):
        if net.stops():
            break
        await asyncio.sleep(0.01)
    await _quiet(net)
    assert net.stops() == ["stop session_1"]


async def test_a_stop_answered_404_is_a_session_already_released(
    net: SessionNet, caplog: pytest.LogCaptureFixture
) -> None:
    reservation = await _reserved(net)
    net.released.add("session_1")
    with caplog.at_level(logging.INFO, logger="livepeer_builder"):
        await reservation.stop()
    assert net.stops() == ["stop session_1"]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
