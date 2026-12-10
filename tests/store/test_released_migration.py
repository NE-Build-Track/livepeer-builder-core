"""ISS-28, T17: migration 0022, for the failure reason ``released``. SQLite and PostgreSQL.

The upgrade changes no row. The downgrade leaves every job readable by the release at 0021, whose
``FailureReason`` is a closed set without ``released``: the reason is cleared, and the kind, the state and
``payment_sent`` stay.
"""

import json

from sqlalchemy import text

from livepeer_builder.contracts import Failure
from livepeer_builder.store import SqlStore, create_engine, current_revision, head_revision, upgrade
from livepeer_builder.store.migrate import downgrade
from livepeer_builder.testing import FixedClock
from tests.store.conftest import make_attempt, make_job


async def test_the_downgrade_clears_the_released_reason(database_url: str, clock: FixedClock) -> None:
    engine = create_engine(database_url)
    try:
        await upgrade(engine)
        assert await current_revision(engine) == head_revision() == "0022"
        store = SqlStore(engine)
        job = make_job(clock, state="running")
        await store.create_job(job, None)
        await store.start_attempt(make_attempt(job.id, clock).model_copy(update={"outcome": "in_flight"}))
        failure = Failure(kind="abandoned", message="released", payment_sent=True, reason="released")
        await store.finish_job(job.id, "uncertain", failure, None, clock.now())

        await downgrade(engine, "0021")
        async with engine.connect() as conn:
            kept = (
                await conn.execute(text("SELECT failure FROM lpb_jobs WHERE id = :id"), {"id": str(job.id)})
            ).scalar_one()
        kept = kept if isinstance(kept, dict) else json.loads(kept)
        assert kept == failure.model_dump(mode="json") | {"reason": None}

        await upgrade(engine)
        again = await store.get_job(job.id)
        assert again is not None and again.failure is not None
        assert (again.state, again.failure.kind, again.failure.reason, again.recovery) == (
            "uncertain", "abandoned", None, "check",
        )  # fmt: skip
    finally:
        await engine.dispose()
