"""ISS-28, T17: a metered stream whose paying session the orchestrator released while it ran.

The SDK's payment loop returns ``True`` when a renewal answers 404: the orchestrator released the session
(livepeer-python-gateway#83). The SDK stream reads that result (``RunnerStream.released``), and a stream
that then ends, however cleanly, ends its job ``uncertain``: ``abandoned``, reason ``released``,
``execution`` / ``check``. The work may not have run to its end, and it was paid. A stream with no release
ends as before.
"""

import asyncio

import pytest
from livepeer_gateway import remote_signer

from livepeer_builder.adapters.sdk import SdkRunnerTransport
from livepeer_builder.contracts import ActorContext, JobRequest
from livepeer_builder.testing import ScriptedStreamTransport, StreamScript
from tests.conftest import EngineFactory
from tests.unit.livepeer_net import Net, Reply
from tests.unit.test_reservation import net  # noqa: F401 - net: a fixture
from tests.unit.test_streaming import APP, CHUNKS, allotted, read_all


async def test_a_stream_ended_after_a_release_is_uncertain_and_says_so(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, transport: ScriptedStreamTransport
) -> None:
    engine = await allotted(make_engine, admin)
    transport.opens = [StreamScript(events=list(CHUNKS), released=True)]
    stream = await engine.jobs.streaming.stream(alice, JobRequest(app=APP))
    assert await read_all(stream) == b"".join(CHUNKS)  # the caller got every byte the runner sent
    stored = await engine.jobs.get(alice, stream.job.id)
    assert stored.failure is not None
    assert (stored.state, stored.failure.kind, stored.failure.reason) == (
        "uncertain",
        "abandoned",
        "released",
    )
    assert (stored.category, stored.recovery, stored.failure.payment_sent) == ("execution", "check", True)
    assert stored.attempts[0].outcome == "abandoned" and stored.result is None


async def test_a_stream_with_no_release_ends_as_before(
    make_engine: EngineFactory, admin: ActorContext, alice: ActorContext, transport: ScriptedStreamTransport
) -> None:
    engine = await allotted(make_engine, admin)
    transport.opens = [StreamScript(events=list(CHUNKS))]
    stream = await engine.jobs.streaming.stream(alice, JobRequest(app=APP))
    await read_all(stream)
    assert (await engine.jobs.get(alice, stream.job.id)).state == "succeeded"


async def test_the_sdk_stream_reads_a_release_from_its_payment_loop(
    net: Net,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(remote_signer, "PAYMENT_INTERVAL_S", 0.02)
    net.replies = [Reply(content_type="text/event-stream", chunks=(b"a",))]
    funded = await SdkRunnerTransport(net.url).open(net.runner(unit="seconds"), JobRequest(app=APP), "lpg_k")
    await asyncio.sleep(0.1)
    assert not funded.released  # renewals answered 200: funded and running
    await funded.aclose()
    assert not funded.released  # the engine's own stop is no release

    net.renewal_status = 404  # the orchestrator released the session
    net.replies = [Reply(content_type="text/event-stream", chunks=(b"a",))]
    released = await SdkRunnerTransport(net.url).open(
        net.runner(unit="seconds"), JobRequest(app=APP), "lpg_k"
    )
    await asyncio.sleep(0.1)
    assert released.released
    await released.aclose()
