"""ISS-28, D71 Q2: migration 0019, for the attempt outcome and the failure reason ``not_connected``.
SQLite and PostgreSQL.

The upgrade changes no row. The downgrade leaves every attempt and job readable by the release at 0018,
whose ``AttemptOutcome`` and ``FailureReason`` are closed sets without ``not_connected``: such an attempt
reads ``unreachable``, as that release recorded it, and the reason is cleared.
"""

import json
from importlib import import_module
from typing import Any, get_args

from sqlalchemy import text

from livepeer_builder.contracts import AttemptOutcome, Failure
from livepeer_builder.store import SqlStore, create_engine, current_revision, head_revision, upgrade
from livepeer_builder.store.migrate import downgrade
from livepeer_builder.testing import FixedClock
from tests.store.conftest import make_attempt, make_job

# Revision 0018's outcomes, copied from its contracts/jobs.py: that type cannot be imported beside this one.
OUTCOMES_AT_0018 = {
    "in_flight",
    "succeeded",
    "refused",
    "unreachable",
    "payment_refused",
    "payment",
    "timeout",
    "http",
    "abandoned",
    "payment_unknown",
}
MIGRATION = import_module("livepeer_builder.store.migrations.versions.0019_not_connected")


async def stored(store: SqlStore, sql: str, job_id: str) -> Any:
    async with store.engine.connect() as conn:
        return (await conn.execute(text(sql), {"id": job_id})).scalar_one()


async def test_the_downgrade_reads_not_connected_as_unreachable_and_clears_the_reason(
    database_url: str, clock: FixedClock
) -> None:
    engine = create_engine(database_url)
    try:
        await upgrade(engine)
        assert await current_revision(engine) == head_revision() == "0021"
        store = SqlStore(engine)
        job = make_job(clock, ref="order-1", state="running")
        await store.create_job(job, None)
        await store.start_attempt(make_attempt(job.id, clock).model_copy(update={"outcome": "in_flight"}))
        await store.finish_attempt(
            make_attempt(job.id, clock).model_copy(update={"outcome": "not_connected"})
        )
        failure = Failure(kind="unreachable", message="Cannot connect to host", reason="not_connected")
        await store.finish_job(job.id, "failed", failure, None, clock.now())
        ended = await store.get_job(job.id)
        assert ended is not None and ended.recovery == "retry"

        await downgrade(engine, "0018")
        outcome = await stored(store, "SELECT outcome FROM lpb_attempts WHERE job_id = :id", str(job.id))
        kept = await stored(store, "SELECT failure FROM lpb_jobs WHERE id = :id", str(job.id))
        kept = kept if isinstance(kept, dict) else json.loads(kept)
        assert outcome == "unreachable"
        assert kept == failure.model_dump(mode="json") | {"reason": None}

        await upgrade(engine)
        again = await store.get_job(job.id)
        assert again is not None and again.failure is not None
        # read as the release at 0018 recorded it: a job that may have reached a runner
        assert (again.attempts[0].outcome, again.failure.reason, again.recovery) == (
            "unreachable",
            None,
            "check",
        )
    finally:
        await engine.dispose()


def test_a_downgrade_to_0018_rewrites_every_outcome_added_since() -> None:
    assert set(get_args(AttemptOutcome)) - OUTCOMES_AT_0018 == MIGRATION.OUTCOMES_SINCE_0018
