"""ISS-27, defect P1: a job is never sent to a persistent runner.

A persistent runner's discovery URL is its orchestrator's reserve route (livepeer/node
``/apps/{runner_id}/session``). The job path never read a runner's ``mode``, so a job for an app that a
persistent runner serves could be sent there: the paid request reserved a session, the caller got the
session's ``app_url`` and ``control_url`` in the reply (which D9 keeps from callers), and funding stopped
when the reply ended. Now every job, immediate, streamed or queued, leaves persistent runners out before
its first attempt. An app that only persistent runners serve fails ``no_offering``, unpaid, with a message
that says to open a session, and a queued job for it waits as one whose app no runner serves does
(``test_async_waiting.py``). The catalog and an actor's runner list still show persistent runners: a
session (ISS-27) is opened on them.
"""

from collections.abc import Sequence

import pytest

from livepeer_builder.contracts import JobRequest, Runner
from livepeer_builder.errors import JobFailed
from livepeer_builder.services.discovery import job_runners
from livepeer_builder.testing import FakeEngine, ScriptedStreamTransport, ScriptedTransport
from tests.unit.discovery_wire import ALICE, document
from tests.unit.test_zero_capacity import APP, PRICED, engine_offering, refusal

ORCHESTRATOR = "https://orch.example"
SINGLE_SHOT_URL = f"{ORCHESTRATOR}/apps/batch/app"
PERSISTENT_URL = f"{ORCHESTRATOR}/apps/live/session"  # the reserve route, as livepeer/node advertises it


def runner(url: str, mode: str | None, **fields: object) -> dict[str, object]:
    record: dict[str, object] = {"url": url, "app": APP, "observed_at": "2026-10-22T17:05:00Z", **fields}
    if mode is not None:
        record["mode"] = mode
    return record


# A persistent runner with more room than the single-shot one, so selection would try it first.
PERSISTENT = runner(PERSISTENT_URL, "persistent", capacity_available=8, price_info=PRICED)
SINGLE_SHOT = runner(SINGLE_SHOT_URL, "single-shot", capacity_available=1, price_info=PRICED)
PERSISTENT_ONLY = document(PERSISTENT, address=ORCHESTRATOR)
BOTH = document(PERSISTENT, SINGLE_SHOT, address=ORCHESTRATOR)


def sent_to(transport: ScriptedTransport) -> list[str]:
    return [url for url, _ in transport.calls]


# The same reserve route listed again by a record that names no mode (discovery keeps every record).
UNMARKED_COPY = runner(PERSISTENT_URL, None, capacity_available=8, price_info=PRICED)


async def test_a_job_for_an_app_only_persistent_runners_serve_fails_no_offering_and_nothing_is_sent() -> None:
    transport = ScriptedTransport()
    async with engine_offering(PERSISTENT_ONLY, transport) as engine:
        with pytest.raises(JobFailed, match="not served yet") as failed:
            await engine.jobs.run(ALICE, JobRequest(app=APP))
    job = failed.value.job
    assert job.failure is not None
    assert (job.failure.kind, job.failure.payment_sent, job.attempts) == ("no_offering", False, ())
    assert transport.calls == []  # no reserve request, so nothing was signed


async def test_a_job_for_an_app_with_both_kinds_of_runner_goes_to_the_single_shot_one() -> None:
    transport = ScriptedTransport(steps=[ScriptedTransport.ok()])
    async with engine_offering(BOTH, transport) as engine:
        result = await engine.jobs.run(ALICE, JobRequest(app=APP))
    assert result.job.state == "succeeded"
    assert sent_to(transport) == [SINGLE_SHOT_URL]
    assert [attempt.runner_url for attempt in result.job.attempts] == [SINGLE_SHOT_URL]


async def test_failover_never_reaches_a_persistent_runner() -> None:
    transport = ScriptedTransport(steps=[refusal(), ScriptedTransport.ok()])
    async with engine_offering(BOTH, transport) as engine:
        with pytest.raises(JobFailed) as failed:
            await engine.jobs.run(ALICE, JobRequest(app=APP, max_attempts=2))
    assert failed.value.job.failure is not None and failed.value.job.failure.kind == "refused"
    assert sent_to(transport) == [SINGLE_SHOT_URL]


async def test_a_stream_for_an_app_only_persistent_runners_serve_fails_no_offering() -> None:
    transport = ScriptedStreamTransport()
    async with engine_offering(PERSISTENT_ONLY, transport) as engine:
        streaming = engine.jobs.streaming
        assert streaming is not None
        with pytest.raises(JobFailed, match="not served yet") as failed:
            await streaming.stream(ALICE, JobRequest(app=APP))
    assert failed.value.job.failure is not None and failed.value.job.failure.kind == "no_offering"
    assert transport.calls == []


@pytest.mark.parametrize("mode", [None, "single-shot", "batch"], ids=["no mode", "single-shot", "unknown"])
async def test_a_runner_of_any_other_mode_runs_jobs_as_before(mode: str | None) -> None:
    """Only ``persistent`` is left out: a mode the engine does not know is forwarded unchanged (D63)."""
    transport = ScriptedTransport(steps=[ScriptedTransport.ok()])
    inventory = document(runner(SINGLE_SHOT_URL, mode, price_info=PRICED), address=ORCHESTRATOR)
    async with engine_offering(inventory, transport) as engine:
        result = await engine.jobs.run(ALICE, JobRequest(app=APP))
    assert (result.job.state, sent_to(transport)) == ("succeeded", [SINGLE_SHOT_URL])


async def test_the_catalog_and_the_runner_list_still_show_persistent_runners() -> None:
    async with engine_offering(BOTH, ScriptedTransport()) as engine:
        listed = engine.discovery.runners(ALICE, APP)
        (offering,) = engine.discovery.offerings(app=APP)
    assert sorted(item.url for item in listed) == sorted([PERSISTENT_URL, SINGLE_SHOT_URL])
    assert offering.modes == ("persistent", "single-shot")


async def test_the_fake_engine_records_its_attempt_on_a_runner_that_takes_jobs() -> None:
    engine = FakeEngine(
        runners=[
            Runner(url=PERSISTENT_URL, app=APP, mode="persistent"),
            Runner(url=SINGLE_SHOT_URL, app=APP, mode="single-shot"),
        ]
    )
    result = await engine.jobs.run(ALICE, JobRequest(app=APP))
    assert [attempt.runner_url for attempt in result.job.attempts] == [SINGLE_SHOT_URL]


async def test_a_url_marked_persistent_on_any_record_takes_no_job() -> None:
    """Review of #216: a second record for a persistent runner's URL that names no mode is the same reserve
    route. Every record for that URL is left out, so the job goes only to the single-shot runner."""
    transport = ScriptedTransport(steps=[ScriptedTransport.ok()])
    async with engine_offering(
        document(PERSISTENT, UNMARKED_COPY, SINGLE_SHOT, address=ORCHESTRATOR), transport
    ) as engine:
        result = await engine.jobs.run(ALICE, JobRequest(app=APP, max_attempts=3))
    assert sent_to(transport) == [SINGLE_SHOT_URL]
    assert [attempt.runner_url for attempt in result.job.attempts] == [SINGLE_SHOT_URL]


async def test_an_unmarked_copy_of_a_persistent_url_alone_fails_no_offering() -> None:
    transport = ScriptedTransport()
    async with engine_offering(
        document(PERSISTENT, UNMARKED_COPY, address=ORCHESTRATOR), transport
    ) as engine:
        with pytest.raises(JobFailed) as failed:
            await engine.jobs.run(ALICE, JobRequest(app=APP))
    assert failed.value.job.failure is not None and failed.value.job.failure.kind == "no_offering"
    assert transport.calls == []


@pytest.mark.parametrize(
    "copy_url",
    [
        f"{PERSISTENT_URL}/",
        "HTTPS://Orch.Example:443/apps/live/session",
        f"{ORCHESTRATOR}/apps/live/%73ession",
    ],
    ids=["trailing slash", "case and default port", "percent-encoded"],
)
async def test_another_spelling_of_a_persistent_url_takes_no_job(copy_url: str) -> None:
    """Review of #216: the call strips a trailing ``/``, reads the scheme and the host in any case and a
    default port as none, and the node's mux unescapes each path element, so an unmarked copy spelled any
    of those ways is the same reserve route and takes no job."""
    transport = ScriptedTransport(steps=[ScriptedTransport.ok()])
    copy = runner(copy_url, None, capacity_available=8, price_info=PRICED)
    async with engine_offering(
        document(PERSISTENT, copy, SINGLE_SHOT, address=ORCHESTRATOR), transport
    ) as engine:
        await engine.jobs.run(ALICE, JobRequest(app=APP, max_attempts=3))
    assert sent_to(transport) == [SINGLE_SHOT_URL]


class Cached:
    """A SelectionPolicy that returns runners it kept, whatever it was given (the contract allows a runner
    discovery did not list)."""

    def __init__(self, *runners: Runner) -> None:
        self.runners = runners

    def order(self, candidates: Sequence[Runner], request: JobRequest) -> Sequence[Runner]:
        del candidates, request
        return self.runners


CACHED_PERSISTENT = Runner(url=PERSISTENT_URL, app=APP, mode="persistent", orchestrator_url=ORCHESTRATOR)
CACHED_UNMARKED = Runner(url=PERSISTENT_URL, app=APP, orchestrator_url=ORCHESTRATOR)


@pytest.mark.parametrize("cached", [CACHED_PERSISTENT, CACHED_UNMARKED], ids=["persistent", "known url"])
async def test_a_policy_never_puts_a_persistent_runner_back_on_the_job_path(cached: Runner) -> None:
    """Review of #216: what a SelectionPolicy returns is checked again. A persistent runner, or a runner at
    a URL discovery marks persistent, is never tried; a policy left with nothing fails ``no_offering``."""
    transport = ScriptedTransport()
    async with engine_offering(BOTH, transport, selection=Cached(cached)) as engine:
        with pytest.raises(JobFailed) as failed:
            await engine.jobs.run(ALICE, JobRequest(app=APP))
    assert failed.value.job.failure is not None
    assert (failed.value.job.failure.kind, failed.value.job.failure.payment_sent) == ("no_offering", False)
    assert transport.calls == []


async def test_a_policy_s_other_runners_are_still_tried() -> None:
    transport = ScriptedTransport(steps=[ScriptedTransport.ok()])
    single = Runner(url=SINGLE_SHOT_URL, app=APP, mode="single-shot", orchestrator_url=ORCHESTRATOR)
    async with engine_offering(BOTH, transport, selection=Cached(CACHED_PERSISTENT, single)) as engine:
        result = await engine.jobs.run(ALICE, JobRequest(app=APP))
    assert (result.job.state, sent_to(transport)) == ("succeeded", [SINGLE_SHOT_URL])


async def test_the_fake_engine_fails_a_job_only_persistent_runners_serve_as_the_engine_does() -> None:
    engine = FakeEngine(runners=[Runner(url=PERSISTENT_URL, app=APP, mode="persistent")])
    with pytest.raises(JobFailed, match="not served yet") as failed:
        await engine.jobs.run(ALICE, JobRequest(app=APP))
    job = failed.value.job
    assert job.failure is not None
    assert (job.state, job.failure.kind, job.failure.payment_sent, job.attempts) == (
        "failed",
        "no_offering",
        False,
        (),
    )


def test_only_the_same_address_is_the_reserve_route() -> None:
    """Another port is another server, and a URL whose port cannot be read is compared as written, less a
    trailing ``/``: neither is taken for the reserve route."""
    reserved = Runner(url="https://orch.example/apps/live/session", app=APP, mode="persistent")
    other_port = Runner(url="https://orch.example:8443/apps/live/session", app=APP)
    bad_port = Runner(url="https://orch.example:x/apps/live/session/", app=APP)
    assert job_runners([reserved, other_port, bad_port]) == [other_port, bad_port]
    assert job_runners([bad_port], [bad_port.model_copy(update={"mode": "persistent"})]) == []


@pytest.mark.parametrize(
    ("listed_at", "returned_at"),
    [
        ("https://xn--mnchen-3ya.example/apps/live/session", "https://münchen.example/apps/live/session"),
        ("https://127.0.0.1/apps/live/session", "https://①27.0.0.1/apps/live/session"),
        ("https://orch.example/apps/liv%C3%A9/session", "https://orch.example/apps/liv%c3%a9/session"),
        ("https://orch.example/apps/live/session", "https://orch.example/apps/live/session?x=1"),
    ],
    ids=["unicode host", "folded host", "escape case", "query"],
)
def test_a_policy_s_other_spelling_of_a_persistent_url_takes_no_job(listed_at: str, returned_at: str) -> None:
    """Review of #216: a policy's runner skips discovery's URL check. The host a call dials (its IDNA name),
    an escape in either case and a query the mux does not match all name the listed reserve route."""
    listed = [Runner(url=listed_at, app=APP, mode="persistent")]
    assert job_runners([Runner(url=returned_at, app=APP)], listed) == []
