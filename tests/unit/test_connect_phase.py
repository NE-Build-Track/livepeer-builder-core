"""ISS-28, D71 Q2: a runner the engine could not connect to, with nothing paid, is ``retry``.

The engine could not open a connection to the runner: its name did not resolve, the connection was
refused, the TLS handshake failed, or the connect timed out where the call bounds the connect on its own
(a stream). Nothing was sent, so nothing ran. The attempt's outcome is ``not_connected``, it fails over
as ``unreachable`` does, and the job fails ``unreachable`` with reason ``not_connected``: ``execution`` /
``retry``, on D57's closed list, so the same ``operation_ref`` dispatches again.

A closed list: only an error the engine positively identifies as one of these is ``not_connected``, as
``never_reached_signer`` reads the signer's (ISS-12, Q3), plus aiohttp's own connect timeout. A
connection lost after the request went out stays ``unreachable`` and a timeout of the whole call stays
``timeout``, both ``check``, because a free runner may have run the work. A paid attempt (the signer
signed, then the paid request could not connect) is as a paid ``unreachable`` is: ``uncertain``.
"""

import aiohttp
import pytest
from aiohttp.client_reqrep import ConnectionKey

from livepeer_builder.adapters.signer_failures import runner_network_kind
from livepeer_builder.contracts import JobRequest
from livepeer_builder.errors import JobFailed, OperationExists, RunnerCallError
from livepeer_builder.testing import Fails, FakeEngine, ScriptedTransport
from tests.unit.discovery_wire import ALICE
from tests.unit.test_zero_capacity import APP, answer, engine_offering, runner_record

KEY = ConnectionKey("runner.example", 443, True, True, None, None, None, None)


def wrapped(error: BaseException) -> RuntimeError:
    outer = RuntimeError("the call failed")
    outer.__cause__ = error
    return outer


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (aiohttp.ClientConnectorError(KEY, OSError(111, "Connection refused")), "not_connected"),
        (aiohttp.ClientConnectorDNSError(KEY, OSError(-2, "Name or service not known")), "not_connected"),
        (aiohttp.ClientSSLError(KEY, OSError(1, "handshake failed")), "not_connected"),
        (
            aiohttp.ClientConnectorCertificateError(KEY, Exception("certificate verify failed")),
            "not_connected",
        ),
        (aiohttp.ConnectionTimeoutError("connect timed out"), "not_connected"),
        (wrapped(aiohttp.ClientConnectorError(KEY, OSError(111, "refused"))), "not_connected"),
        (aiohttp.ServerDisconnectedError(), "unreachable"),  # after the request went out
        (aiohttp.ClientOSError(104, "Connection reset by peer"), "unreachable"),
        (ConnectionRefusedError(), "not_connected"),  # as the signer's rule reads it (ISS-12, Q3)
        (aiohttp.SocketTimeoutError("read timed out"), "timeout"),
        (TimeoutError(), "timeout"),  # the whole call's deadline: it may have connected and sent
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, BaseException) else value,
)
def test_only_an_error_positively_identified_as_a_connect_failure_is_not_connected(
    error: BaseException, kind: str
) -> None:
    assert runner_network_kind(error) == kind


def not_connected(*, paid: bool = False) -> RunnerCallError:
    return RunnerCallError("not_connected", "Cannot connect to host", payment_sent=paid)


def lost() -> RunnerCallError:
    return RunnerCallError("unreachable", "Server disconnected", payment_sent=False)


TWO_RUNNERS = answer(runner_record("a", capacity_available=2), runner_record("b", capacity_available=1))
ONE_RUNNER = answer(runner_record("a", capacity_available=1))


async def test_a_runner_the_engine_could_not_connect_to_is_failed_over() -> None:
    transport = ScriptedTransport(steps=[not_connected(), ScriptedTransport.ok()])
    async with engine_offering(TWO_RUNNERS, transport) as engine:
        result = await engine.jobs.run(ALICE, JobRequest(app=APP, max_attempts=2))
    assert [attempt.outcome for attempt in result.job.attempts] == ["not_connected", "succeeded"]


async def test_a_job_no_runner_could_be_connected_to_is_retry_and_its_reference_dispatches_again() -> None:
    transport = ScriptedTransport(steps=[not_connected(), not_connected(), ScriptedTransport.ok()])
    request = JobRequest(app=APP, max_attempts=2, operation_ref="order-1")
    async with engine_offering(TWO_RUNNERS, transport) as engine:
        with pytest.raises(JobFailed) as failed:
            await engine.jobs.run(ALICE, request)
        job = failed.value.job
        assert job.failure is not None
        assert (job.state, job.failure.kind, job.failure.reason) == ("failed", "unreachable", "not_connected")
        assert (job.category, job.recovery) == ("execution", "retry")

        again = await engine.jobs.run(ALICE, request)  # D57: it never reached a runner
    assert again.job.state == "succeeded" and again.job.id != job.id
    assert len(transport.calls) == 3


async def test_not_connected_after_an_attempt_that_may_have_sent_has_no_reason() -> None:
    """The reason means every attempt failed to connect. An earlier ``unreachable`` may have sent its
    request, so a later ``not_connected`` does not publish the reason or free the reference (D71 Q2)."""
    transport = ScriptedTransport(steps=[lost(), not_connected()])
    request = JobRequest(app=APP, max_attempts=2, operation_ref="order-3")
    async with engine_offering(TWO_RUNNERS, transport) as engine:
        with pytest.raises(JobFailed) as failed:
            await engine.jobs.run(ALICE, request)
        job = failed.value.job
        assert job.failure is not None
        assert (job.failure.kind, job.failure.reason, job.recovery) == ("unreachable", None, "check")
        with pytest.raises(OperationExists):
            await engine.jobs.run(ALICE, request)


async def test_a_job_whose_request_may_have_gone_out_stays_check_and_its_reference_is_held() -> None:
    transport = ScriptedTransport(steps=[not_connected(), lost()])
    request = JobRequest(app=APP, max_attempts=2, operation_ref="order-2")
    async with engine_offering(TWO_RUNNERS, transport) as engine:
        with pytest.raises(JobFailed) as failed:
            await engine.jobs.run(ALICE, request)
        job = failed.value.job
        assert job.failure is not None
        assert (job.failure.kind, job.failure.reason, job.recovery) == ("unreachable", None, "check")
        with pytest.raises(OperationExists):
            await engine.jobs.run(ALICE, request)


async def test_a_paid_attempt_that_could_not_connect_is_uncertain_as_a_paid_unreachable_one_is() -> None:
    transport = ScriptedTransport(steps=[not_connected(paid=True)])
    async with engine_offering(ONE_RUNNER, transport) as engine:
        with pytest.raises(JobFailed) as failed:
            await engine.jobs.run(ALICE, JobRequest(app=APP))
    job = failed.value.job
    assert job.failure is not None
    assert (job.state, job.failure.kind, job.failure.reason) == ("uncertain", "unreachable", "not_connected")
    assert job.recovery == "check"


async def test_the_fake_engine_scripts_a_job_no_runner_could_be_connected_to() -> None:
    engine = FakeEngine(replies={(APP, ""): Fails(kind="unreachable", reason="not_connected")})
    request = JobRequest(app=APP, operation_ref="order-3")
    with pytest.raises(JobFailed) as failed:
        await engine.jobs.run(ALICE, request)
    job = failed.value.job
    assert [attempt.outcome for attempt in job.attempts] in ([], ["not_connected"])
    assert (job.failure is not None and job.failure.reason, job.recovery) == ("not_connected", "retry")
    with pytest.raises(JobFailed):  # dispatched again, as the engine does, and scripted to fail again
        await engine.jobs.run(ALICE, request)
