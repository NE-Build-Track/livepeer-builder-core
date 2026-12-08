"""ISS-28, the persistent rows (D71, ISS-27): what each way a session ends leaves on its job's ``category``
and ``recovery``.

A session that was open ends its job ``succeeded`` whatever ended it, released by the orchestrator
included: its ``ending`` says why, and there is nothing to recover. One that never opened is classified as
any job that failed so: no persistent runner is ``capacity`` / ``retry``; a reserve every orchestrator
refused after payment is ``final``. A session a restart found is ``interrupted`` / ``restart``,
``uncertain`` when it paid, so ``check``. Never ``resume``: funding lives in the engine process.
"""

import asyncio

import pytest

from livepeer_builder.contracts import SecretRef, SessionRequest
from livepeer_builder.errors import JobFailed, RunnerCallError
from livepeer_builder.testing import MemorySecretStore, ScriptedReservation
from tests.conftest import EngineFactory
from tests.unit.test_sessions import ALICE, APP, persistent, session_engine, watcher_of


@pytest.mark.parametrize("end", ["close", "release", "stop_funding"])
async def test_a_session_that_was_open_leaves_nothing_to_recover(
    make_engine: EngineFactory, end: str
) -> None:
    held = ScriptedReservation()
    engine, _ = await session_engine(make_engine, [held])
    session = await engine.sessions.open(ALICE, SessionRequest(app=APP))
    if end == "close":
        await engine.sessions.close(ALICE, session.id)
    else:
        watcher = watcher_of(engine.sessions, session.id)
        getattr(held, end)()
        await asyncio.wait_for(watcher, 2)
    job = await engine.jobs.get(ALICE, session.job_id)
    assert (job.state, job.category, job.recovery) == ("succeeded", None, None)


async def test_a_session_no_persistent_runner_serves_can_be_opened_again(make_engine: EngineFactory) -> None:
    engine, _ = await session_engine(make_engine, [], persistent("other"))
    with pytest.raises(JobFailed) as failed:
        await engine.sessions.open(ALICE, SessionRequest(app="example/none"))
    assert (failed.value.job.category, failed.value.job.recovery) == ("capacity", "retry")


async def test_a_reserve_refused_after_payment_is_final(make_engine: EngineFactory) -> None:
    refused = RunnerCallError(
        "refused", "HTTP 503", payment_sent=True, manifest_ids=("m-1",), status_code=503
    )
    engine, _ = await session_engine(make_engine, [refused])
    with pytest.raises(JobFailed) as failed:
        await engine.sessions.open(ALICE, SessionRequest(app=APP))
    assert (failed.value.job.category, failed.value.job.recovery) == ("capacity", "final")


async def test_a_session_a_restart_found_is_checked_never_resumed(make_engine: EngineFactory) -> None:
    secrets = MemorySecretStore()
    engine, _ = await session_engine(make_engine, [ScriptedReservation()], secrets=secrets)
    session = await engine.sessions.open(ALICE, SessionRequest(app=APP))
    later, _ = await session_engine(make_engine, [], secrets=secrets)  # as after a crash
    await later.jobs.recover_interrupted()
    await later.sessions.recover()  # type: ignore[attr-defined]
    job = await later.jobs.get(ALICE, session.job_id)
    assert job.failure is not None
    assert (job.state, job.failure.reason, job.category, job.recovery) == (
        "uncertain", "restart", "execution", "check",
    )  # fmt: skip


class LosesStopAddresses(MemorySecretStore):
    """A SecretStore that keeps every secret but a session's stop address: that write fails."""

    async def put(self, name: str, secret: str) -> SecretRef:
        if name.startswith("session:"):
            raise OSError("the secret store is down")
        return await super().put(name, secret)


async def test_an_engine_error_after_the_reserve_is_no_lost_answer(make_engine: EngineFactory) -> None:
    """#218's G3 end (``final_save_failed``) is for a runner's answer the engine lost. A session's reserve
    that returned is in flight while the session opens, not an answer: an engine error after it is
    ``runner_error``, ``uncertain`` since the reservation was paid, and what it held is stopped."""
    held = ScriptedReservation()
    engine, _ = await session_engine(make_engine, [held], secrets=LosesStopAddresses())
    with pytest.raises(OSError, match="secret store is down"):
        await engine.sessions.open(ALICE, SessionRequest(app=APP))
    (listed,) = await engine.sessions.list_sessions(ALICE)
    job = await engine.jobs.get(ALICE, listed.job_id)
    assert job.failure is not None
    assert (job.state, job.failure.kind, job.failure.reason, held.stops) == (
        "uncertain",
        "runner_error",
        None,
        1,
    )
