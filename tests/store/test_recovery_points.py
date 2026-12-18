"""ISS-35: the engine dies at each point of a paid job, in each mode, and the next one starts on the same
database. SQLite and PostgreSQL. Every fault here is injected (docs/product-specs/m4-traceability.md).

What holds at every point: nothing that may have reached a runner runs again, a job the signer may have
charged for ends ``uncertain``, and its cost is ``pending`` until its usage arrives, never ``none``. The
process dies inside a store call (``tests/faults.py``): the call before it committed, and nothing after it
was written, by any cleanup of the dying engine either.
"""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from decimal import Decimal

import pytest

from livepeer_builder import BuilderEngine, EngineSupply
from livepeer_builder.contracts import (
    Job,
    JobRequest,
    PaymentReport,
    Runner,
    RunnerReply,
    SessionRequest,
)
from livepeer_builder.protocols import OnSigned
from livepeer_builder.store import SqlStore
from livepeer_builder.testing import (
    FakeUsageSource,
    FixedClock,
    ScriptedReservation,
    ScriptedReservations,
    ScriptedStream,
    ScriptedTransport,
    StreamScript,
    make_engine,
    paid,
    runner,
)
from tests.faults import Death, Killed, once, watch
from tests.store.test_async_restart import ALICE, SECRET_KEY, allot
from tests.unit.test_costs import row

APP, LIVE = "example/echo", "example/live"
RUNNERS = (
    runner(app=APP),
    runner(app=LIVE, url="https://live.example/apps/live/session").model_copy(update={"mode": "persistent"}),
)


@dataclass
class PayingTransport(ScriptedReservations):
    """Stores the manifest before the signer is asked, as the engine's own transport does (D54)."""

    signed: list[str] = field(default_factory=list)  # the manifests the signer charged for

    async def _sign(self, on_signed: OnSigned | None) -> None:
        manifest = f"m-{len(self.calls) + 1}"
        assert on_signed is not None
        await on_signed.remember(PaymentReport(manifest_id=manifest))  # type: ignore[attr-defined]
        self.signed.append(manifest)
        await on_signed(*paid(manifest))

    async def call(
        self, runner: Runner, request: JobRequest, credential: str | None, on_signed: OnSigned | None = None
    ) -> RunnerReply:
        await self._sign(on_signed)
        self.steps = [
            ScriptedTransport.ok(json.dumps(request.payload).encode(), (f"m-{len(self.calls) + 1}",))
        ]
        return await super().call(runner, request, credential, None)

    async def open(
        self, runner: Runner, request: JobRequest, credential: str | None, on_signed: OnSigned | None = None
    ) -> ScriptedStream:
        await self._sign(on_signed)
        self.opens = [StreamScript(events=[b"one"], manifest_ids=(f"m-{len(self.calls) + 1}",))]
        return await super().open(runner, request, credential, None)

    async def reserve(
        self,
        runner: Runner,
        credential: str | None,
        on_signed: OnSigned | None = None,
        *,
        timeout_s: float = 30,
    ) -> ScriptedReservation:
        await self._sign(on_signed)
        self.reservations = [ScriptedReservation(manifest_ids=(f"m-{len(self.calls) + 1}",))]
        return await super().reserve(runner, credential, None, timeout_s=timeout_s)


async def immediate(engine: BuilderEngine) -> None:
    await engine.jobs.run(ALICE, JobRequest(app=APP))


async def streamed(engine: BuilderEngine) -> None:
    assert engine.jobs.streaming is not None
    async with await engine.jobs.streaming.stream(ALICE, JobRequest(app=APP)) as stream:
        async for _ in stream:
            pass


async def queued(engine: BuilderEngine) -> None:
    await engine.jobs.submit(ALICE, JobRequest(app=APP, mode="async"))
    await engine.jobs.worker.run_once()


async def session(engine: BuilderEngine) -> None:
    opened = await engine.sessions.open(ALICE, SessionRequest(app=LIVE))
    await engine.sessions.close(ALICE, opened.id)


MODES: dict[str, Callable[[BuilderEngine], Awaitable[None]]] = {
    "immediate": immediate, "streamed": streamed, "async": queued, "session": session,
}  # fmt: skip
ENDS = ("finish_job", "finish_job_with_result")


@dataclass(frozen=True)
class Point:
    """Where the process dies, and what the next engine finds."""

    names: tuple[str, ...]
    number: int = 0
    written: bool = False  # after that write committed
    state: str = "uncertain"
    reason: str | None = "restart"
    payment: tuple[str, ...] = ("paid",)  # the stored state of each manifest
    cost: str = "pending"


POINTS = {
    # the job is stored, and no attempt of it: nothing can have gone out
    "before-dispatch": Point(("start_attempt",), state="failed", payment=(), cost="none"),
    # an attempt is under way as far as the records say, so it may have run; the signer was not asked
    "attempt-written": Point(("start_attempt",), written=True, payment=(), cost="none"),
    # D54: the signer may or may not have charged
    "intent-written": Point(
        ("record_payment_evidence",), written=True, payment=("unknown",), cost="observed"
    ),
    "signed": Point(("record_payment_evidence",), 1, written=True),
    "answered-not-recorded": Point(("finish_attempt",)),
    # the answer may never have reached its caller (D71, G3)
    "end-not-written": Point(ENDS, reason="final_save_failed"),
}


@asynccontextmanager
async def engine_over(
    store: SqlStore, clock: FixedClock, transport: PayingTransport, usage: FakeUsageSource | None = None
) -> AsyncIterator[BuilderEngine]:
    supply = EngineSupply(
        store=store, clock=clock, transport=transport, usage_source=usage or FakeUsageSource(),
    )  # fmt: skip
    async with make_engine(
        runners=RUNNERS, supply=supply, secret_key=SECRET_KEY, async_poll_s=0.01
    ) as engine:
        await allot(engine)
        yield engine


async def dies(
    database_url: str, clock: FixedClock, mode: str, point: Point, transport: PayingTransport
) -> None:
    """Run one job in ``mode`` on an engine that dies at ``point``."""
    store = await SqlStore.connect(database_url)
    death = Death(*point.names, number=point.number)
    with contextlib.suppress(Killed):
        async with engine_over(store, clock, transport) as engine:
            if point.written:
                watch(store, before=death.gone, after=death)
            else:
                watch(store, before=death)
            with contextlib.suppress(Killed):
                await MODES[mode](engine)
            assert death.came, f"{mode} never reached {point.names}"
    await SqlStore.close(store)


async def the_job(engine: BuilderEngine) -> Job:
    [job] = await engine.jobs.list_jobs(ALICE)
    return job


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", POINTS)
async def test_a_job_the_engine_died_in_is_never_run_again_and_its_cost_is_never_lost(
    database_url: str, clock: FixedClock, mode: str, name: str
) -> None:
    point = POINTS[name]
    first, second = PayingTransport(), PayingTransport()
    await dies(database_url, clock, mode, point, first)
    ran_before = len(first.calls)

    store = await SqlStore.connect(database_url)
    usage = FakeUsageSource()
    async with engine_over(store, clock, second, usage) as engine:
        await engine.start()
        if mode == "async" and name == "before-dispatch":  # nothing went out: it is the one that runs, once
            for _ in range(500):
                if (await the_job(engine)).state == "succeeded":
                    break
                await asyncio.sleep(0.01)
            job = await the_job(engine)
            assert (job.state, len(first.calls), len(second.calls)) == ("succeeded", 0, 1)
            return
        job = await the_job(engine)
        assert job.failure is not None
        assert (job.state, job.failure.kind, job.failure.reason) == (point.state, "interrupted", point.reason)
        assert [s.payment_state for a in job.attempts for s in a.sessions] == list(point.payment)
        cost = await engine.costs.for_job(ALICE, job.id)
        assert cost.status == point.cost
        if point.payment == ("unknown",):  # final at once: with no id, no charge can ever be told to be its
            assert [a.cost_class for a in cost.attempts] == ["uncertain"] and cost.billable.fee_eth == 0
        if mode == "session":
            for listed in await engine.sessions.list_sessions(ALICE):
                assert listed.state in ("closed", "failed")

        # The signer's charge arrives. The job keeps its end, and the fee is its own.
        allocation = (await engine.store.list_actors("default"))[0].allocation_id
        # Also when the engine died as it stored the intent, before the signer was asked in this test: the
        # signer may have been asked all the same, and its charge is under the manifest that was stored.
        lost = [s.manifest_id for a in job.attempts for s in a.sessions if s.payment_state == "unknown"]
        charged = first.signed or lost
        usage.rows = [row("u", "s", "0.5", manifest=m, allocation=allocation) for m in charged]
        await engine.costs.sync_once()
        clock.advance(300)  # the counts of a call that was cut off are unknown: another charge may come
        await engine.costs.sync_once()
        cost = await engine.costs.for_job(ALICE, job.id)
        if charged:
            # with no id stored, nothing says whose the charge is
            told = any(s.payment_session_id for a in job.attempts for s in a.sessions)
            assert (cost.status, cost.fees.fee_eth) == ("observed", Decimal("0.5") if told else 0)
            assert [a.cost_class for a in cost.attempts] == ["uncertain"]
            assert cost.billable.fee_eth == 0
            # a charge that is no job's is not lost: it is kept as unattributed, for the books to count
            left = await engine.store.unattributed_usage(allocation)
            assert [each.computed_fee_eth for each in left] == (
                [] if told else [Decimal("0.5")] * len(charged)
            )
            assert not (point.payment == ("unknown",) and told)  # that case is the one with no id
        await asyncio.sleep(0.05)  # several turns of the worker's loop
        assert (len(first.calls), second.calls) == (ran_before, [])
    await store.close()


@pytest.mark.parametrize("mode", MODES)
async def test_an_end_the_store_refused_once_is_never_a_second_run(
    database_url: str, clock: FixedClock, mode: str
) -> None:
    """The engine lives and only the write of the job's end fails. Whether it writes the end again or the next
    start does, the job was run once, and its paid answer is never called delivered unless it was."""
    store = await SqlStore.connect(database_url)
    transport = PayingTransport()
    async with engine_over(store, clock, transport) as engine:
        name = "finish_job_with_result" if mode == "async" else "finish_job"
        watch(store, before=once(name, OSError("the disk is full")))
        with contextlib.suppress(OSError):
            await MODES[mode](engine)
        await engine.jobs.worker.run_once()
    await SqlStore.close(store)

    store, again = await SqlStore.connect(database_url), PayingTransport()
    async with engine_over(store, clock, again) as engine:
        await engine.start()
        job = await the_job(engine)
        assert job.state in ("uncertain", "failed"), job
        assert job.failure is not None and job.failure.reason == "final_save_failed"
        assert (await engine.costs.for_job(ALICE, job.id)).status == "pending"
        assert (len(transport.calls), again.calls) == (1, [])
    await store.close()
