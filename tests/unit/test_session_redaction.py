"""ISS-27, defect P2 (D70 point 6, Q6): a reader who is not an admin sees a keyed hash for a session job's
``manifest_id`` (``services/redaction.py``).

The session's manifest is a handle on a session that runs, so the job's own actor does not read it raw; the
credentials that read every actor's records (the admins and an auditor) do, to reconcile costs. Every path that hands a
session job to a caller is covered: the job reads, and the errors that carry the job into a problem body.
"""

from datetime import timedelta
from typing import Any

import pytest

from livepeer_builder.contracts import ActorContext, Job, JobRequest, SessionRequest
from livepeer_builder.errors import (
    CursorExpired,
    JobFailed,
    JobNotFinished,
    JobNotQueued,
    OperationConflict,
    RunnerCallError,
)
from livepeer_builder.problems import describe
from livepeer_builder.runtime import BuilderEngine
from livepeer_builder.services.redaction import HASHED, ManifestRedaction
from livepeer_builder.services.sessions import SessionService
from livepeer_builder.testing import FixedClock, ScriptedReservation, paid
from tests.conftest import EngineFactory, allot
from tests.store.conftest import make_attempt, make_job
from tests.unit.livepeer_net import signed
from tests.unit.test_sessions import ADMIN, ALICE, APP, session_engine

AUDITOR = ActorContext(actor_id="books", credential_kind="auditor")
RAW = "manifest-1"


def manifests(job_attempts: object) -> list[str]:
    return [signed.manifest_id for attempt in job_attempts for signed in attempt.sessions]  # type: ignore[attr-defined]


class _StopAddress(Exception):
    """A malformed reserve's transport exception: the stop address is an attribute, not the message."""

    def __init__(
        self,
        control_url: str,
    ) -> None:
        super().__init__("unusable reserve")
        self.control_url = control_url


def _refused(control_url: str, raw: str) -> RunnerCallError:
    """A paid reserve error whose context is the transport exception, as ``raise ... from None`` leaves it."""
    try:
        try:
            raise _StopAddress(control_url)
        except _StopAddress:
            raise RunnerCallError(
                "http",
                f"reserve failed for {raw}",
                payment_sent=True,
                payments=paid(raw),
                status_code=400,
                body=f"runner diagnostic for {raw}",
            ) from None
    except RunnerCallError as error:
        return error


def _jobs_in(locals_: dict[str, Any]) -> list[Job]:
    found: list[Job] = []
    for value in locals_.values():
        if isinstance(value, Job):
            found.append(value)
        held = getattr(value, "job", None)
        if isinstance(held, Job):
            found.append(held)
    return found


def _traceback_hides(error: BaseException, secret: str, control_url: str | None = None) -> None:
    """Every engine frame on the traceback the caller catches holds no job naming ``secret`` and no stop
    address; the redaction wrapper is the innermost frame, so no service frame is there at all. The first
    frame is the test's own, which caught it."""
    assert error.__traceback__ is not None
    frame = error.__traceback__.tb_next
    names: list[str] = []
    while frame is not None:
        values = frame.tb_frame.f_locals
        names.append(frame.tb_frame.f_code.co_name)
        assert all(secret not in job.model_dump_json() for job in _jobs_in(values))
        assert control_url is None or all(
            getattr(value, "control_url", None) != control_url for value in values.values()
        )
        frame = frame.tb_next
    assert names and names[-1] == "shown", names
    assert error.__context__ is None


async def opened(make_engine: EngineFactory, **settings: object) -> tuple[BuilderEngine, object]:
    engine, _ = await session_engine(make_engine, [ScriptedReservation()], **settings)
    return engine, await engine.sessions.open(ALICE, SessionRequest(app=APP, operation_ref="live"))


@pytest.mark.parametrize("why", ["the floor", "the epoch"])
async def test_an_expired_cursor_does_not_carry_the_page_it_was_refused_with(
    make_engine: EngineFactory, clock: FixedClock, why: str
) -> None:
    """The store reads the page and the floor in one statement, so a refusal has read the events, as stored."""
    engine, session = await opened(make_engine)
    clock.advance(timedelta(days=2).total_seconds())
    await engine.sessions.close(ALICE, session.id)  # type: ignore[union-attr, attr-defined]
    if why == "the floor":
        assert await engine.store.purge_events(clock.now() - timedelta(days=1)) == 1  # type: ignore[attr-defined]
    page = await engine.store.events_after("default", "alice", 0, 10)  # type: ignore[attr-defined]
    assert RAW in repr(page.events)  # what the refusal must not hold
    reader = ALICE.model_copy(update={"permissions": ALICE.permissions | {"events.read"}})
    with pytest.raises(CursorExpired) as expired:
        await engine.events.after(reader, 0, epoch="another" if why == "the epoch" else None)
    assert expired.value.__traceback__ is not None
    frame = expired.value.__traceback__.tb_next
    names = []
    while frame is not None:
        names.append(frame.tb_frame.f_code.co_name)
        assert [name for name, value in frame.tb_frame.f_locals.items() if RAW in repr(value)] == []
        frame = frame.tb_next
    assert names == ["after"]
    assert (expired.value.__context__, expired.value.__cause__) == (None, None)
    assert RAW not in repr(vars(expired.value))


async def test_the_owner_reads_a_keyed_hash_and_an_admin_or_an_auditor_the_manifest(
    make_engine: EngineFactory,
) -> None:
    engine, session = await opened(make_engine)
    job_id = session.job_id  # type: ignore[attr-defined]
    mine = await engine.jobs.get(ALICE, job_id)
    (shown,) = manifests(mine.attempts)
    assert shown.startswith(HASHED) and RAW not in mine.model_dump_json()
    assert manifests((await engine.jobs.list_jobs(ALICE))[0].attempts) == [shown]  # the same in a list
    assert manifests((await engine.jobs.get(AUDITOR, job_id)).attempts) == [RAW]
    assert manifests((await engine.jobs.get(ADMIN, job_id)).attempts) == [RAW]
    stored = await engine.store.get_job(job_id)  # the store keeps it raw, for cost sync
    assert stored is not None and manifests(stored.attempts) == [RAW]


def test_a_job_that_is_not_a_session_is_shown_as_stored() -> None:
    clock = FixedClock()
    plain = make_job(clock)
    plain = plain.model_copy(update={"attempts": (make_attempt(plain.id, clock),)})
    assert ManifestRedaction().job(ALICE, plain) == plain


def test_the_hash_is_keyed_and_stable_for_one_key() -> None:
    one, again = ManifestRedaction.keyed_by("key-one"), ManifestRedaction.keyed_by("key-one")
    other, random_key = ManifestRedaction.keyed_by("key-two"), ManifestRedaction.keyed_by(None)
    assert one.hashed(RAW) == again.hashed(RAW) != other.hashed(RAW)
    assert one.hashed(RAW) != one.hashed("manifest-2")
    assert random_key.hashed(RAW) != ManifestRedaction.keyed_by(None).hashed(RAW)  # per process, unkeyed
    assert "key-one" not in one.hashed(RAW)


async def test_errors_that_carry_a_session_job_carry_it_redacted(make_engine: EngineFactory) -> None:
    engine, session = await opened(make_engine)
    job_id = session.job_id  # type: ignore[attr-defined]
    with pytest.raises(JobNotQueued) as not_queued:
        await engine.jobs.cancel(ALICE, job_id)
    with pytest.raises(JobNotFinished) as not_finished:
        await engine.jobs.result(ALICE, job_id)
    with pytest.raises(OperationConflict) as conflict:  # a job under the session's reference
        await engine.jobs.run(ALICE, JobRequest(app=APP, operation_ref="live"))
    for carried in (not_queued.value.job, not_finished.value.job, conflict.value.job):
        assert carried is not None and RAW not in carried.model_dump_json()
    for raised in (not_queued.value, not_finished.value, conflict.value):
        _traceback_hides(raised, RAW)
    assert (not_queued.value.args, not_finished.value.retry_after_s) == (
        (f"job {job_id} is running: only a queued job can be cancelled",),
        1,
    )
    with pytest.raises(JobNotQueued) as admins:
        await engine.jobs.cancel(ADMIN, job_id)
    assert manifests(admins.value.job.attempts) == [RAW]


async def test_a_session_that_fails_after_payment_raises_its_job_redacted(make_engine: EngineFactory) -> None:
    refused = RunnerCallError("refused", "HTTP 503", payment_sent=True, payments=paid(RAW), status_code=503)
    engine, _ = await session_engine(make_engine, [refused])
    with pytest.raises(JobFailed) as failed:
        await engine.sessions.open(ALICE, SessionRequest(app=APP))
    assert RAW not in failed.value.job.model_dump_json()
    assert manifests(failed.value.job.attempts)[0].startswith(HASHED)


@pytest.mark.parametrize("raw", [RAW, HASHED + "a" * 32])
async def test_a_failed_reserve_exposes_only_structured_evidence_to_the_actor(
    make_engine: EngineFactory, raw: str
) -> None:
    refused = RunnerCallError(
        "http",
        f"reserve failed for {raw}",
        payment_sent=True,
        payments=paid(raw),
        status_code=400,
        body=f"runner diagnostic for {raw}",
    )
    engine, _ = await session_engine(make_engine, [refused])
    assert isinstance(engine.sessions, SessionService)
    with pytest.raises(JobFailed) as failed:
        await engine.sessions.open(ALICE, SessionRequest(app=APP))

    job = await engine.jobs.get(ALICE, failed.value.job.id)
    assert job == failed.value.job
    assert job.failure is not None and job.failure.body is None
    assert raw not in job.model_dump_json()
    assert raw not in str(describe(failed.value).body)
    with pytest.raises(JobFailed) as replayed:
        await engine.jobs.result(ALICE, job.id)
    assert describe(replayed.value).body == describe(failed.value).body

    cause = failed.value.__cause__
    assert isinstance(cause, RunnerCallError)
    assert signed(cause) == (engine.sessions.redaction.hashed(raw),)
    assert list(signed(cause)) == manifests(job.attempts)
    assert (cause.status_code, cause.payment_sent, cause.body) == (400, True, None)
    assert raw not in str(cause)
    assert failed.value.__context__ is None and cause.__context__ is None and cause.__cause__ is None
    _traceback_hides(failed.value, raw)

    for reader in (ADMIN, AUDITOR):
        evidence = await engine.jobs.get(reader, job.id)
        assert evidence.failure is not None
        assert (evidence.failure.message, evidence.failure.body) == (
            str(refused),
            f"runner diagnostic for {raw}",
        )
        assert manifests(evidence.attempts) == [raw]
    assert signed(refused) == (raw,)


@pytest.mark.parametrize(
    "reader",
    [
        ADMIN,
        ActorContext(actor_id="tenant-operator", credential_kind="tenant_admin"),
    ],
)
async def test_an_admin_open_keeps_the_failure_text_and_drops_the_stop_address(
    make_engine: EngineFactory,
    reader: ActorContext,
) -> None:
    """An admin who opens a session sees the stored failure, and not the transport exception.

    An auditor sees every actor too, so the same branch applies, but an auditor credential cannot open
    a session: that is a read-only credential and the policy refuses ``jobs.run`` before a reserve.
    """
    control = "https://orch.example/session/s-1/control"
    refused = _refused(control, RAW)
    engine, _ = await session_engine(make_engine, [refused])
    await allot(engine, reader)
    assert engine.sessions is not None
    with pytest.raises(JobFailed) as failed:
        await engine.sessions.open(reader, SessionRequest(app=APP))

    job = failed.value.job
    assert job.failure is not None
    assert (job.failure.message, job.failure.body) == (
        str(refused),
        f"runner diagnostic for {RAW}",
    )
    assert manifests(job.attempts) == [RAW]
    stored = await engine.store.get_job(job.id)
    assert stored is not None and stored.failure == job.failure
    cause = failed.value.__cause__
    assert isinstance(cause, RunnerCallError) and cause is not refused
    assert signed(cause) == (RAW,)
    assert (cause.status_code, cause.payment_sent, cause.body) == (400, True, None)
    assert failed.value.__context__ is None and cause.__context__ is None and cause.__cause__ is None
    assert control not in job.model_dump_json() and control not in str(cause)
    _traceback_hides(failed.value, "never-on-a-job", control)
