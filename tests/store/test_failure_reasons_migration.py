"""ISS-28: migration 0018, for the three failure reasons this release writes (D71). SQLite and PostgreSQL.

The upgrade changes no row. The downgrade has to leave every job readable by the release at revision
0017, whose ``Failure.reason`` is a closed set without ``restart``, ``final_save_failed`` and
``queue_expired``: it clears those three and nothing else.
"""

import json
from importlib import import_module
from typing import Any, get_args
from uuid import UUID

from sqlalchemy import text

from livepeer_builder.contracts import Failure, FailureReason
from livepeer_builder.store import SqlStore, create_engine, current_revision, head_revision, upgrade
from livepeer_builder.store.migrate import downgrade
from livepeer_builder.testing import FixedClock
from tests.store.conftest import make_attempt, make_job

# Revision 0017's reasons, copied from its contracts/jobs.py: that type cannot be imported beside this one.
REASONS_AT_0017 = {
    "not_authorized",
    "allowance_exhausted",
    "signer_unavailable",
    "signer_unknown",
    "cancelled",
}
ENDED = {
    "restart": Failure(kind="interrupted", message="stopped", payment_sent=True, reason="restart"),
    "final_save_failed": Failure(
        kind="interrupted", message="answered, then lost", payment_sent=True, reason="final_save_failed"
    ),
    "queue_expired": Failure(kind="no_capacity", message="waited", reason="queue_expired"),
    "cancelled": Failure(kind="abandoned", message="cancelled", reason="cancelled"),
    "no reason": Failure(kind="refused", message="refused"),
}


async def stored_failure(store: SqlStore, job_id: UUID) -> dict[str, Any]:
    async with store.engine.connect() as conn:
        found = await conn.execute(text("SELECT failure FROM lpb_jobs WHERE id = :id"), {"id": str(job_id)})
        stored = found.scalar_one()
    return stored if isinstance(stored, dict) else json.loads(stored)


async def test_the_downgrade_clears_only_the_reasons_revision_0017_cannot_read(
    database_url: str, clock: FixedClock
) -> None:
    engine = create_engine(database_url)
    try:
        await upgrade(engine)
        assert await current_revision(engine) == head_revision()
        store = SqlStore(engine)
        ids: dict[str, UUID] = {}
        for name, failure in ENDED.items():
            job = make_job(clock, ref=name, state="running")
            await store.create_job(job, None)
            await store.start_attempt(make_attempt(job.id, clock))
            await store.finish_job(job.id, "uncertain", failure, None, clock.now())
            ids[name] = job.id

        await downgrade(engine, "0017")
        assert await current_revision(engine) == "0017"
        after = {name: await stored_failure(store, job_id) for name, job_id in ids.items()}
        for name in ("restart", "final_save_failed", "queue_expired"):
            # the kind, the message and payment_sent, which say what happened, stay
            assert after[name] == ENDED[name].model_dump(mode="json") | {"reason": None}
        assert (after["cancelled"]["reason"], after["no reason"]["reason"]) == ("cancelled", None)
        assert {failure["reason"] for failure in after.values()} - {None} <= REASONS_AT_0017

        await upgrade(engine)
        reread = await store.get_job(ids["final_save_failed"])
        assert reread is not None and reread.failure is not None
        assert (reread.failure.kind, reread.failure.reason, reread.recovery) == ("interrupted", None, "check")
    finally:
        await engine.dispose()


def test_a_downgrade_to_0017_clears_every_reason_added_since() -> None:
    """A reason added to ``FailureReason`` later needs a revision whose downgrade clears it: 0018 clears
    three, 0019 ``not_connected`` and 0021 ``released``."""
    since_0017 = import_module("livepeer_builder.store.migrations.versions.0018_failure_reasons")
    since_0018 = import_module("livepeer_builder.store.migrations.versions.0019_not_connected")
    since_0020 = import_module("livepeer_builder.store.migrations.versions.0021_released")
    cleared = since_0017.REASONS_SINCE_0017 | since_0018.REASONS_SINCE_0018 | since_0020.REASONS_SINCE_0020
    assert set(get_args(FailureReason)) - REASONS_AT_0017 == cleared
