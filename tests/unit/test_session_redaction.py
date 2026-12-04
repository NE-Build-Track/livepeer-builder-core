"""ISS-27, defect P2 (D70 point 6, Q6): a reader who is not an admin sees a keyed hash for a session job's
``manifest_id`` (``services/redaction.py``).

The session's manifest is a handle on a session that runs, so the job's own actor does not read it raw; the
credentials that read every actor's records (the admins and an auditor) do, to reconcile costs. Every path that hands a
session job to a caller is covered: the job reads, and the errors that carry the job into a problem body.
"""

import pytest

from livepeer_builder.contracts import ActorContext, JobRequest, SessionRequest
from livepeer_builder.errors import (
    JobFailed,
    JobNotFinished,
    JobNotQueued,
    OperationConflict,
    RunnerCallError,
)
from livepeer_builder.runtime import BuilderEngine
from livepeer_builder.services.redaction import HASHED, ManifestRedaction
from livepeer_builder.testing import FixedClock, ScriptedReservation
from tests.conftest import EngineFactory
from tests.store.conftest import make_attempt, make_job
from tests.unit.test_sessions import ADMIN, ALICE, APP, session_engine

AUDITOR = ActorContext(actor_id="books", credential_kind="auditor")
RAW = "manifest-1"


def manifests(job_attempts: object) -> list[str]:
    return [signed.manifest_id for attempt in job_attempts for signed in attempt.sessions]  # type: ignore[attr-defined]


async def opened(make_engine: EngineFactory, **settings: object) -> tuple[BuilderEngine, object]:
    engine, _ = await session_engine(make_engine, [ScriptedReservation()], **settings)
    assert engine.session_service is not None
    return engine, await engine.session_service.open(ALICE, SessionRequest(app=APP, operation_ref="live"))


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
    with pytest.raises(JobNotQueued) as admins:
        await engine.jobs.cancel(ADMIN, job_id)
    assert manifests(admins.value.job.attempts) == [RAW]


async def test_a_session_that_fails_after_payment_raises_its_job_redacted(make_engine: EngineFactory) -> None:
    refused = RunnerCallError("refused", "HTTP 503", payment_sent=True, manifest_ids=(RAW,), status_code=503)
    engine, _ = await session_engine(make_engine, [refused])
    assert engine.session_service is not None
    with pytest.raises(JobFailed) as failed:
        await engine.session_service.open(ALICE, SessionRequest(app=APP))
    assert RAW not in failed.value.job.model_dump_json()
    assert manifests(failed.value.job.attempts)[0].startswith(HASHED)


def chain(error: BaseException) -> list[BaseException]:
    """``error`` and every error behind it, as a caller who catches it can walk them."""
    found: list[BaseException] = []
    while error is not None and error not in found:
        found.append(error)
        error = error.__cause__ or error.__context__  # type: ignore[assignment]
    return found


async def test_the_error_behind_a_failed_session_names_its_manifest_hashed(
    make_engine: EngineFactory,
) -> None:
    """The ``JobFailed`` an actor catches keeps the ``RunnerCallError`` behind it, whose ``manifest_ids`` name
    the session the orchestrator may still hold after payment: hashed there too, as on the job (P2)."""
    # a paid refusal that fails over to no other runner: the JobFailed is raised from it
    refused = RunnerCallError("http", "HTTP 400", payment_sent=True, manifest_ids=(RAW,), status_code=400)
    engine, _ = await session_engine(make_engine, [refused])
    assert engine.session_service is not None
    with pytest.raises(JobFailed) as failed:
        await engine.session_service.open(ALICE, SessionRequest(app=APP))
    behind = chain(failed.value)
    assert any(isinstance(error, RunnerCallError) for error in behind)
    named = [name for error in behind for name in getattr(error, "manifest_ids", ())]
    assert named and all(name.startswith(HASHED) for name in named)
    assert RAW not in " ".join(str(error) for error in behind)
