"""Store fixtures: every store test runs on a SQLite file and, when configured, on PostgreSQL.

Set LPB_TEST_POSTGRES_URL to a *throwaway* database (CI uses a service container). Under pytest-xdist
each worker gets its own database derived from that URL, and the public schema is dropped and
recreated for every test within it, so workers never share a schema and the suite runs with -n auto.
"""

import asyncio
import contextlib
import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import pytest
from sqlalchemy import Table, column, table, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.sql.expression import TableClause

from livepeer_builder.contracts import Attempt, Job, SignedSession
from livepeer_builder.store import events
from livepeer_builder.testing import FixedClock, payment_session_of


def _worker_database(url: str, worker_id: str) -> str:
    """The worker's own database: the configured URL with its database name replaced."""
    parsed = make_url(url)
    return parsed.set(database=f"lpb_test_{worker_id}").render_as_string(hide_password=False)


def _maintenance_url(url: str) -> str:
    """The same server's ``postgres`` database, to connect to while creating or dropping a database."""
    return make_url(url).set(database="postgres").render_as_string(hide_password=False)


def _asyncpg_url(url: str) -> str:
    """asyncpg speaks the plain scheme; SQLAlchemy's ``postgresql+asyncpg`` is its dialect name."""
    return url.replace("postgresql+asyncpg://", "postgresql://", 1)


async def _create_worker_database(url: str) -> None:
    """Drop and recreate the worker's database, so a crashed earlier run cannot leave one behind."""
    name = make_url(url).database or ""
    maintenance = await asyncpg.connect(_asyncpg_url(_maintenance_url(url)), timeout=10)
    try:
        await maintenance.execute(f'DROP DATABASE IF EXISTS "{name}"')
        await maintenance.execute(f'CREATE DATABASE "{name}"')
    finally:
        await maintenance.close()


async def _drop_worker_database(url: str) -> None:
    """Drop the worker's database at session end, so repeated runs do not accumulate them. ``FORCE``
    ends the connections this run's tests left open."""
    name = make_url(url).database or ""
    maintenance = await asyncpg.connect(_asyncpg_url(_maintenance_url(url)), timeout=10)
    try:
        await maintenance.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        await maintenance.close()


@pytest.fixture(scope="session")
def worker_database(request: pytest.FixtureRequest) -> Iterator[str] | None:
    """This xdist worker's own PostgreSQL database, created once and dropped after; None with no Postgres.

    Sync on purpose: a session-scoped async fixture is bound to one event loop by pytest-asyncio, which
    would fight the ``asyncio.run`` calls. Setup drops and recreates the database, so a crashed earlier
    run cannot leave one behind; the teardown drop is best effort, for servers that are not throwaway.
    It yields on both paths: a generator fixture that returns without yielding is an error to
    pytest-asyncio, and ``database_url`` requests it on every store test, Postgres configured or not.
    """
    url = os.environ.get("LPB_TEST_POSTGRES_URL")
    if not url:
        yield None
        return
    worker_id = getattr(request.config, "workerinput", {}).get("workerid", "master")
    url = _worker_database(url, worker_id)
    asyncio.run(_create_worker_database(url))
    try:
        yield url
    finally:
        with contextlib.suppress(Exception):  # the server may already be gone (CI's service container)
            asyncio.run(_drop_worker_database(url))


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
async def database_url(
    request: pytest.FixtureRequest, tmp_path: Path, worker_database: str | None
) -> AsyncIterator[str]:
    if request.param == "sqlite":
        yield f"sqlite+aiosqlite:///{tmp_path / 'engine.db'}"
        return
    if worker_database is None:
        pytest.skip("LPB_TEST_POSTGRES_URL is not set")
    engine = create_async_engine(worker_database)
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    await engine.dispose()
    yield worker_database


# Columns a revision after 0014 added, which neither 0014 nor any revision before it has: 0015 records an
# actor's credential custody (#186 review), 0016 an async job's claim (ISS-26), and 0027 that a job's cost is
# open (ISS-49).
ADDED_SINCE_0014 = {
    "lpb_actors": {"credential_custody"},
    "lpb_jobs": {"started_at", "claims", "claims_given_back", "cost_open"},
}


def as_before_0014(current: Table) -> TableClause:
    """``current`` under the column names it had at every revision before 0014, where a tenant was an
    application (#163), and without the columns added since: for a row a test writes while the database
    is at one of those revisions."""
    old = {"tenant_id": "application_id"}
    added = ADDED_SINCE_0014.get(current.name, set())
    kept = [c for c in current.columns if c.name not in added]
    return table(current.name, *(column(old.get(c.name, c.name), c.type) for c in kept))


def make_job(
    clock: FixedClock, *, actor: str = "alice", ref: str | None = None, state: str = "succeeded"
) -> Job:
    return Job(
        id=uuid4(), actor_id=actor, tenant_id="default", operation_ref=ref, mode="immediate", app="a/b",
        capability="cap", model=None, state=state, attempts=(), failure=None, result=None, usage=None,  # type: ignore[arg-type]
        created_at=clock.now(), completed_at=clock.now() if state != "running" else None,
    )  # fmt: skip


def signed_session(manifest_id: str, **fields: Any) -> SignedSession:
    """A payment session the signer signed once, under the id a script would give it."""
    known = {
        "payment_session_id": payment_session_of(manifest_id),
        "match": "matched",
        "answered": 1,
        "unanswered": 0,
    }
    return SignedSession(manifest_id=manifest_id, **(known | fields))


def make_attempt(
    job_id: UUID,
    clock: FixedClock,
    number: int = 1,
    manifest_ids: tuple[str, ...] = (),
    allocation_id: str | None = None,
) -> Attempt:
    return Attempt(
        job_id=job_id,
        number=number,
        runner_url="https://r",
        orchestrator_url="https://o",
        allocation_id=allocation_id,
        sessions=tuple(signed_session(manifest_id) for manifest_id in manifest_ids),
        payment_sent=bool(manifest_ids),
        outcome="succeeded",
        status_code=200,
        started_at=clock.now(),
        ended_at=clock.now(),
    )


@contextlib.contextmanager
def before_the_event_log() -> Iterator[None]:
    """Write jobs through this release's store to a database that has no ``lpb_events`` yet (before 0024), as
    the release that had that schema did: with no event."""

    async def nothing(*_: object) -> None:
        return None

    written, events._append = events._append, nothing
    try:
        yield
    finally:
        events._append = written
