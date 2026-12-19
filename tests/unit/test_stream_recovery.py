"""ISS-28, the stream rows (D71, D34 to D40): what each way a stream ends leaves on its job's ``category`` and
``recovery``, as docs/contracts/engine.md documents it ("How a stream ends" for the state and kind,
"Category and recovery" for the two fields).

Every end here comes after the stream opened. A stream the runner finished, or the caller completed, has
nothing to recover. Any other such end is ``execution``: ``check`` when anything was paid, since the
runner may have run, and for an unpaid timeout or reset too; ``final`` for an unpaid stream the caller
gave up or the runner failed with a 5xx. A deadline that fires while the stream opens (``not_connected``,
or the signer's) and the orchestrator's release (T17) are tested where those are
(tests/unit/test_connect_phase.py, tests/unit/test_payment_failures.py, tests/unit/test_released_streams.py).
"""

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from livepeer_builder.contracts import ActorContext, JobRequest
from livepeer_builder.errors import JobFailed, RunnerCallError
from livepeer_builder.runtime import BuilderEngine, JobStream
from livepeer_builder.testing import ScriptedStreamTransport, StreamScript
from tests.conftest import EngineFactory
from tests.unit.test_stream_lifecycle import ended
from tests.unit.test_streaming import APP, allotted, read_all

End = Callable[[BuilderEngine, JobStream], Awaitable[None]]
UNPAID: dict[str, Any] = {"manifest_ids": (), "payment_sent": False}


def reset(paid: bool) -> RunnerCallError:
    return RunnerCallError("unreachable", "connection reset", payment_sent=paid)


def trailer(paid: bool) -> RunnerCallError:
    return RunnerCallError("http", "bad trailer", payment_sent=paid, status_code=502)


async def read(_: BuilderEngine, stream: JobStream) -> None:
    with contextlib.suppress(JobFailed):  # to its end, or to the failure that ends it
        await read_all(stream)


async def complete(_: BuilderEngine, stream: JobStream) -> None:
    await anext(aiter(stream))
    await stream.complete()


async def aclose(_: BuilderEngine, stream: JobStream) -> None:
    await anext(aiter(stream))
    await stream.aclose()


async def leave(_: BuilderEngine, stream: JobStream) -> None:
    async for _chunk in stream:  # break: the app just stops
        break


async def cancel(_: BuilderEngine, stream: JobStream) -> None:
    reading = asyncio.create_task(read_all(stream))
    await asyncio.sleep(0.02)
    reading.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await reading


async def disconnect(_: BuilderEngine, stream: JobStream) -> None:
    async with stream:
        async for _chunk in stream:
            await stream.disconnected()  # an app's own HTTP layer: its client went away
            break


async def stop(engine: BuilderEngine, _: JobStream) -> None:
    await engine.jobs.close_streams()


async def restart(engine: BuilderEngine, stream: JobStream) -> None:
    await engine.jobs.recover_interrupted()  # as a fresh process would on start
    await stream.aclose()


SUCCEEDED = ("succeeded", None, None)
CHECK = ("uncertain", "execution", "check")
ENDS = [
    pytest.param(StreamScript(events=[b"a", b"b"]), {}, {}, read, SUCCEEDED, id="runner ends"),
    pytest.param(StreamScript(events=[b"a", b"b"]), {}, {}, complete, SUCCEEDED, id="complete() (D38)"),
    pytest.param(StreamScript(events=[b"a", reset(True)]), {}, {}, read, CHECK, id="reset, paid"),
    pytest.param(
        StreamScript(events=[b"a", reset(False)], **UNPAID), {}, {}, read,
        ("failed", "execution", "check"), id="reset, unpaid",
    ),
    pytest.param(StreamScript(events=[b"a", trailer(True)]), {}, {}, read, CHECK, id="5xx trailer, paid"),
    pytest.param(
        StreamScript(events=[b"a", trailer(False)], **UNPAID), {}, {}, read,
        ("failed", "execution", "final"), id="5xx trailer, unpaid",
    ),
    pytest.param(
        StreamScript(events=[b"a", 0.2, b"b"]), {}, {"idle_timeout_s": 0.02}, read, CHECK,
        id="deadline, paid (D35)",
    ),
    pytest.param(
        StreamScript(events=[b"a", 0.2, b"b"], **UNPAID), {}, {"idle_timeout_s": 0.02}, read,
        ("failed", "execution", "check"), id="deadline, unpaid (D35)",
    ),
    pytest.param(StreamScript(events=[b"a", b"b"]), {}, {}, aclose, CHECK, id="aclose(), paid (D30)"),
    pytest.param(
        StreamScript(events=[b"a", b"b"], **UNPAID), {}, {}, aclose,
        ("failed", "execution", "final"), id="aclose(), unpaid (D30)",
    ),
    pytest.param(
        StreamScript(events=[b"a", b"b", 0.05]), {"stream_settle_s": 1.0}, {}, leave, CHECK,
        id="break, at once (D40)",
    ),
    pytest.param(
        StreamScript(events=[b"a", b"b", 0.05]), {"stream_settle_s": 1.0}, {}, cancel, SUCCEEDED,
        id="cancelled, the runner ends inside the settle window (D38)",
    ),
    pytest.param(
        StreamScript(events=[b"a", 0.05, reset(True)]), {"stream_settle_s": 1.0}, {}, cancel, CHECK,
        id="cancelled, the runner fails inside the settle window (D38)",
    ),
    pytest.param(
        StreamScript(events=[b"a", 5.0, b"b"]), {"stream_settle_s": 0.05}, {}, cancel, CHECK,
        id="cancelled, the runner keeps going, paid (D38)",
    ),
    pytest.param(
        StreamScript(events=[b"a", 5.0, b"b"], **UNPAID), {"stream_settle_s": 0.05}, {}, cancel,
        ("failed", "execution", "final"), id="cancelled, the runner keeps going, unpaid (D38)",
    ),
    pytest.param(
        StreamScript(events=[b"a", b"b", 0.05]), {"stream_settle_s": 1.0}, {}, disconnect, SUCCEEDED,
        id="disconnected(), the runner ends inside the settle window (D40)",
    ),
    pytest.param(
        StreamScript(events=[b"a", 5.0, b"b"]), {"stream_drain_timeout_s": 0.05}, {}, stop, CHECK,
        id="engine.stop() past the drain (D36)",
    ),
    pytest.param(StreamScript(events=[b"a", 5.0, b"b"]), {}, {}, restart, CHECK, id="the engine dies"),
]  # fmt: skip


@pytest.mark.parametrize(("script", "settings", "request_fields", "end", "expected"), ENDS)
async def test_each_stream_end_reads_its_category_and_recovery(
    make_engine: EngineFactory,
    admin: ActorContext,
    alice: ActorContext,
    transport: ScriptedStreamTransport,
    script: StreamScript,
    settings: dict[str, Any],
    request_fields: dict[str, Any],
    end: End,
    expected: tuple[str, str | None, str | None],
) -> None:
    engine = await allotted(make_engine, admin, **settings)
    transport.opens = [script]
    assert engine.jobs.streaming is not None
    stream = await engine.jobs.streaming.stream(alice, JobRequest(app=APP, **request_fields))
    await end(engine, stream)
    await ended(engine)
    job = await engine.jobs.get(alice, stream.job.id)
    assert (job.state, job.category, job.recovery) == expected
