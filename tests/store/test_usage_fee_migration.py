"""#158: migration 0017 sets aside the usage rows an earlier release stored with a fee no new row may
have. SQLite and PostgreSQL.

That release kept a fee when the text Python writes for it fit the column, and Python writes
``9E+999999`` in nine characters. Two such rows stored as ``applied`` cannot be added: a job's cost, the
summary and the reconciliation raised ``decimal.Overflow`` on every read. Cost sync now sets such a row
aside when it arrives, and a row already stored is never replaced, so only a migration removes the
stored copies. It holds them to the rule new rows are held to (``contracts.costs.storable_fee``), which
it states itself, as every migration states what it needs: the last tests fail when the two differ.

A projection can outlive the rows it was computed from: usage retention deletes usage rows and leaves
projections. So the migration also judges each stored projection by the fees it holds itself, its own
and each attempt's, which are the ones a summary and a reconciliation add.
"""

import asyncio
import importlib.util
import json
import logging
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import column, delete, func, insert, select, update
from sqlalchemy import table as sa_table
from sqlalchemy.ext.asyncio import AsyncEngine

from livepeer_builder import BuilderEngine, EngineSupply
from livepeer_builder.contracts import (
    ActorContext,
    AllotRequest,
    Job,
    Money,
    SetAsideUsage,
    SyncCheckpoint,
    UsageRow,
)
from livepeer_builder.contracts.costs import USAGE_ROW_LIMITS, storable_fee, unstorable_field
from livepeer_builder.services.cost_classes import classify
from livepeer_builder.store import SqlStore, create_engine, current_revision, head_revision, upgrade
from livepeer_builder.store import schema as t
from livepeer_builder.store.migrate import MIGRATIONS_DIR, downgrade
from livepeer_builder.testing import FakeUsageSource, FixedClock, make_engine
from tests.store.conftest import before_the_event_log, make_attempt, make_job, signed_session
from tests.store.test_domain_language_names import interrupted

ALLOCATION = "alloc_1"  # the first allocation the fake provider allots
PAST_ANY_AMOUNT = "9E+999999"
BEFORE = "0016"  # the revision of the release that stored such rows
SET_ASIDE = "costs.usage_set_aside"


def usage_row(row_id: str, session: str | None, eth: str, **fields: Any) -> UsageRow:
    values: dict[str, Any] = {
        "id": row_id, "event_id": f"ev-{row_id}", "status": "applied", "manifest_id": None,
        "allocation_id": ALLOCATION, "payment_session_id": session, "request_id": None, "pipeline": "live",
        "computed_fee_eth": Decimal(eth), "computed_fee_usd": None, "currency": "usd",
        "created_at": FixedClock().now(),
    }  # fmt: skip
    return UsageRow.model_validate(values | fields)


# As the earlier release stored them. Two on one matched session of a job, two that no job claims, and
# one that is no charge; the last two pass the rule, one of them in the form Python writes a small fee.
ON_THE_JOB = [
    usage_row("u1", "ps-1", PAST_ANY_AMOUNT, manifest_id="m-1"),
    usage_row("u2", "ps-1", PAST_ANY_AMOUNT, manifest_id="m-1"),
]
UNCLAIMED = [
    usage_row("u4", None, "0.1", computed_fee_usd=Decimal(PAST_ANY_AMOUNT)),
    usage_row("u5", None, "0.1", computed_fee_usd=Decimal(PAST_ANY_AMOUNT)),
]
NO_CHARGE = usage_row("u6", "ps-2", PAST_ANY_AMOUNT, manifest_id="m-2", status="ignored")
ORDINARY = [
    usage_row("u3", "ps-2", "0.5", manifest_id="m-2", computed_fee_usd=Decimal("1.5")),
    usage_row("u7", "ps-2", "3.9E-8", manifest_id="m-2", computed_fee_usd=Decimal("0")),
]
REFUSED = {
    "u1": ("unstorable_computed_fee_eth", None, None),
    "u2": ("unstorable_computed_fee_eth", None, None),
    "u4": ("unstorable_computed_fee_usd", "0.1", None),  # the fee the table keeps stays on the record
    "u5": ("unstorable_computed_fee_usd", "0.1", None),
    "u6": ("unstorable_computed_fee_eth", None, None),
}


# what a projection was at 0016 and still is at 0017: 0024 adds ``revision``
PROJECTION_COLUMNS = [name for name in t.cost_projections.c.keys() if name != "revision"]  # noqa: SIM118


async def paid_job(sql: SqlStore, clock: FixedClock, manifest: str) -> Job:
    """A job that ended, whose one attempt signed for ``manifest``."""
    job = make_job(clock)
    with before_the_event_log():
        await sql.create_job(job, None)
    await sql.start_attempt(make_attempt(job.id, clock))
    await sql.finish_attempt(
        make_attempt(job.id, clock, allocation_id=ALLOCATION).model_copy(
            update={
                "sessions": (signed_session(manifest, payment_session_id=f"p{manifest.replace('m', 's')}"),)
            }
        )
    )
    return job


async def project(sql: SqlStore, job: Job, clock: FixedClock) -> None:
    """Store the job's projection from the rows matched to it, as cost sync does."""
    found = await sql.job_for_projection(job.id)
    assert found is not None
    loaded, version = found
    sessions = [s.payment_session_id for a in loaded.attempts for s in a.sessions if s.payment_session_id]
    cost = classify(loaded, await sql.usage_for_payment_sessions(sessions))
    row = {  # as the release at 0016 stored it: the table has no ``revision`` yet
        "job_id": str(job.id),
        "status": cost.status,
        "fee_eth": str(cost.fees.fee_eth),
        "fee_usd": None if cost.fees.fee_usd is None else str(cost.fees.fee_usd),
        "row_count": cost.fees.row_count,
        "attempts": [attempt.model_dump(mode="json") for attempt in cost.attempts],
        "first_observed_at": clock.now(),
        "updated_at": clock.now(),
        "evidence_version": version,
    }
    async with sql.engine.begin() as conn:
        await conn.execute(insert(t.cost_projections).values(row))


async def as_the_earlier_release_left_it(engine: AsyncEngine, clock: FixedClock) -> tuple[Job, Job]:
    """A database at revision 0016, written at the head and taken back: a job whose session two rows with a fee past any amount are matched
    to, projected when the first of them arrived, and a job with ordinary rows and its projection."""
    await upgrade(engine)
    sql = SqlStore(engine)
    job, ordinary = await paid_job(sql, clock, "m-1"), await paid_job(sql, clock, "m-2")
    first = [ON_THE_JOB[0], *ORDINARY, NO_CHARGE]
    await sql.apply_usage(first, SyncCheckpoint(resume_cursor=None))  # the sync reads its page again
    await project(sql, job, clock)  # one such fee is a number: the projection was stored
    await project(sql, ordinary, clock)
    await sql.apply_usage([ON_THE_JOB[1], *UNCLAIMED], SyncCheckpoint(resume_cursor=None))
    await downgrade(engine, BEFORE)
    return job, ordinary  # the second row is stored: from here on the job's fees could not be added


LATER = ("revision", "content", "cost_open", "answered", "unanswered", "recorded", "settled")


async def table(engine: AsyncEngine, of: Any, *columns: Any) -> list[tuple[Any, ...]]:
    async with engine.connect() as conn:
        # without the columns of 0024, 0026 and 0027: this reads the tables before and after them. Nor a job's
        # evidence, which 0027 raises where a cost is to be worked out again
        later = {*LATER, "evidence_version"} if of is t.jobs else LATER
        every = columns or [column for column in of.c if column.name not in later]
        found = await conn.execute(select(*every).order_by(*of.primary_key.columns))
        return [tuple(row) for row in found]


async def set_aside(engine: AsyncEngine) -> dict[str, tuple[Any, ...]]:
    aside = t.usage_set_aside.c
    rows = await table(engine, t.usage_set_aside, aside.id, aside.reason, aside.computed_fee_eth, aside.computed_fee_usd)  # fmt: skip
    return {row[0]: row[1:] for row in rows}


async def projection_row(engine: AsyncEngine, job: Job) -> tuple[Any, ...] | None:
    rows = [row for row in await table(engine, t.cost_projections) if row[0] == str(job.id)]
    return rows[0] if rows else None


@pytest.fixture
async def database(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(database_url)
    yield engine
    await engine.dispose()


def over(database_url: str, clock: FixedClock, usage: FakeUsageSource) -> Any:
    return make_engine(supply=EngineSupply(usage_source=usage, clock=clock), database_url=database_url)


async def allotted(engine: BuilderEngine, admin: ActorContext) -> None:
    """Alice's allocation at the provider is the one that paid the stored attempts."""
    amount = Money(amount=Decimal(1), currency="USD")
    request = AllotRequest(operation_ref="a-1", tenant_id="default", actor_id="alice", amount=amount)
    assert (await engine.payments.allot(admin, request)).allocation_id == ALLOCATION


async def test_a_database_with_two_such_applied_rows_on_one_job_upgrades_and_every_cost_read_answers(
    database: AsyncEngine, database_url: str, clock: FixedClock, admin: ActorContext, alice: ActorContext
) -> None:
    job, ordinary = await as_the_earlier_release_left_it(database, clock)
    await upgrade(database)
    clock.advance(60)  # a summary's window ends before now
    async with over(database_url, clock, FakeUsageSource()) as engine:
        await allotted(engine, admin)
        cost = await engine.costs.for_job(alice, job.id)  # decimal.Overflow, before
        assert (cost.status, cost.fees.fee_eth, cost.fees.row_count) == ("pending", 0, 0)
        kept = await engine.costs.for_job(alice, ordinary.id)
        assert (kept.status, kept.fees.fee_eth, kept.fees.fee_usd) == ("observed", Decimal("0.500000039"), Decimal("1.5"))  # fmt: skip
        summary = await engine.costs.summary(alice)
        assert summary.by_class["delivered"].fee_eth == Decimal("0.500000039")
        assert (summary.jobs_with_cost, summary.jobs_pending) == (1, 1)
        report = await engine.costs.reconcile(admin, "default", "alice")
        assert report.by_class["delivered"].fee_eth == Decimal("0.500000039")
        assert (report.unattributed.fee_eth, report.unattributed.row_count) == (0, 0)
        assert {each.job_id for each in await engine.costs.recent(alice)} == {job.id, ordinary.id}


async def test_each_such_row_is_set_aside_once_and_an_ordinary_row_and_its_projection_are_untouched(
    database: AsyncEngine, clock: FixedClock, caplog: pytest.LogCaptureFixture
) -> None:
    job, ordinary = await as_the_earlier_release_left_it(database, clock)
    # A sync of this release read the page again before the migration ran, and recorded one row.
    replayed = SetAsideUsage(id="u2", reason="unstorable_computed_fee_eth")
    record = {"id": "u2", "reason": replayed.reason, "set_aside_at": clock.now()}
    async with database.begin() as conn:  # as that release's sync wrote it: no ``content`` yet (0026)
        columns = [t.usage_set_aside.c[name] for name in record]
        await conn.execute(insert(sa_table("lpb_usage_set_aside", *(column(c.name, c.type) for c in columns))).values(record))  # fmt: skip
    recorded_at = await table(database, t.usage_set_aside, t.usage_set_aside.c.set_aside_at)
    before = await table(database, t.usage_rows)
    untouched = await projection_row(database, ordinary), await table(database, t.jobs)
    assert await projection_row(database, job) is not None

    with caplog.at_level(logging.WARNING):
        await upgrade(database)

    assert await current_revision(database) == head_revision() == "0027"
    assert await table(database, t.usage_rows) == [row for row in before if row[0] in ("u3", "u7")]
    assert await set_aside(database) == REFUSED  # one record each, the replayed one included
    kept_record = await table(database, t.usage_set_aside, t.usage_set_aside.c.id, t.usage_set_aside.c.set_aside_at)  # fmt: skip
    assert ("u2", recorded_at[0][0]) in kept_record  # and that one is the record the replay wrote
    assert await projection_row(database, job) is None  # computed from such a row: no longer stored
    assert (await projection_row(database, ordinary), await table(database, t.jobs)) == untouched

    lines = {record.row_id: record for record in caplog.records if getattr(record, "event", "") == SET_ASIDE}
    assert sorted(lines) == sorted(REFUSED)  # the content of each row removed, the replayed one too
    for stored in (row for row in before if row[0] in REFUSED):
        line = lines[stored[0]]
        content = json.loads(line.raw)
        assert content == json.loads(json.dumps(dict(zip(t.usage_rows.c.keys(), stored, strict=True)), default=str))  # fmt: skip
        assert line.raw in line.getMessage()  # in the message too: `lpb migrate` configures no log format
        assert (line.levelno, line.reason) == (logging.WARNING, REFUSED[stored[0]][0])
    [dropped] = [record for record in caplog.records if getattr(record, "event", "") == "costs.projection_removed"]  # fmt: skip
    held = json.loads(dropped.raw)  # every column of the projection, in the message too
    assert dropped.job_id == held["job_id"] == str(job.id) and dropped.raw in dropped.getMessage()
    assert (held["status"], held["row_count"], held["attempts"][0]["cost_class"]) == (
        "observed",
        1,
        "delivered",
    )
    assert held["fee_eth"].endswith("E+999999") and held["first_observed_at"] == str(clock.now())
    assert sorted(held) == sorted(PROJECTION_COLUMNS)


async def test_a_sync_that_reads_the_page_again_after_the_upgrade_changes_nothing_the_migration_did(
    database: AsyncEngine, database_url: str, clock: FixedClock, admin: ActorContext, alice: ActorContext
) -> None:
    job, ordinary = await as_the_earlier_release_left_it(database, clock)
    await upgrade(database)
    rows, aside = await table(database, t.usage_rows), await table(database, t.usage_set_aside)
    untouched = await projection_row(database, ordinary)
    usage = FakeUsageSource([*ON_THE_JOB, *ORDINARY, NO_CHARGE, *UNCLAIMED], page_size=100)
    async with over(database_url, clock, usage) as engine:
        await allotted(engine, admin)
        report = await engine.costs.sync_once()
        assert (report.rows_seen, report.rows_new, report.rows_set_aside) == (7, 0, 0)
        assert await table(database, t.usage_rows) == rows  # no such row is applied again
        assert await table(database, t.usage_set_aside) == aside  # and none is recorded twice
        assert await projection_row(database, ordinary) == untouched
        stored = await SqlStore(database).get_projection(job.id)  # the sync projects the job again
        assert stored is not None and (stored.status, stored.fees.fee_eth, stored.fees.row_count) == ("pending", 0, 0)  # fmt: skip
        assert (await engine.costs.for_job(alice, job.id)).status == "pending"
        assert engine.costs.last_error is None


async def test_rows_past_one_page_are_all_read_and_only_the_refused_ones_are_removed(
    database: AsyncEngine,
) -> None:
    await upgrade(database, BEFORE)
    many = [usage_row(f"r{n:04}", None, PAST_ANY_AMOUNT if n % 100 == 7 else "0.25") for n in range(1100)]
    await SqlStore(database).apply_usage(many, SyncCheckpoint(resume_cursor="c1"))
    await upgrade(database)
    refused = [f"r{n:04}" for n in range(1100) if n % 100 == 7]
    assert sorted(await set_aside(database)) == refused
    async with database.connect() as conn:
        assert (await conn.execute(select(func.count()).select_from(t.usage_rows))).scalar_one() == 1089


async def test_a_downgrade_changes_no_row_and_a_second_upgrade_finds_nothing_to_do(
    database: AsyncEngine, clock: FixedClock
) -> None:
    """The rows are not brought back: their content is in the log of the upgrade, and nowhere else."""
    await as_the_earlier_release_left_it(database, clock)
    await upgrade(database)
    tables = (t.usage_rows, t.usage_set_aside, t.cost_projections, t.jobs)
    at_head = [await table(database, each) for each in tables]
    await downgrade(database, BEFORE)
    assert await current_revision(database) == BEFORE
    assert [await table(database, each) for each in tables] == at_head
    await upgrade(database)
    assert [await table(database, each) for each in tables] == at_head


async def test_a_row_an_earlier_release_stores_after_the_upgrade_stays_until_the_revision_runs_again(
    database: AsyncEngine, clock: FixedClock
) -> None:
    """Why every process of the earlier release is stopped first. The revision adds no column and no
    constraint, so the database takes the row that release's cost sync stores, and a database at 0017
    is not migrated again. The way back is one step down, which changes no row, and the upgrade again."""
    await as_the_earlier_release_left_it(database, clock)
    await upgrade(database)
    still_running = SqlStore(database)  # its rule keeps the fee: it hands the store the row
    assert (
        await still_running.apply_usage(ON_THE_JOB[:1], SyncCheckpoint(resume_cursor=None)) == ON_THE_JOB[:1]
    )
    await upgrade(database)  # at the head already: nothing runs
    assert "u1" in [row[0] for row in await table(database, t.usage_rows)]
    await downgrade(database, BEFORE)
    await upgrade(database)
    assert [row[0] for row in await table(database, t.usage_rows)] == ["u3", "u7"]
    assert await set_aside(database) == REFUSED  # and u1 is recorded once, as before


async def test_a_run_that_dies_before_its_commit_changes_nothing(
    database: AsyncEngine, clock: FixedClock
) -> None:
    """Every statement of the migration is a row write, so the run is one transaction, on SQLite too."""
    await as_the_earlier_release_left_it(database, clock)
    tables = (t.usage_rows, t.usage_set_aside, t.cost_projections, t.jobs)
    before = [await table(database, each) for each in tables]
    await interrupted(database, "up", "head")
    assert await current_revision(database) == BEFORE
    assert [await table(database, each) for each in tables] == before


SUM_OF_ONE = "9.000000000000000000000000000E+999999"  # 0 + 9E+999999, as a sum writes it: 37 characters
PROJECTED = "costs.projection_removed"


async def projected_from(sql: SqlStore, clock: FixedClock, n: int, *fees: str) -> Job:
    """A job that ended, with the projection cost sync stored from its usage rows, one for each fee."""
    job = await paid_job(sql, clock, f"m-{n}")
    rows = [usage_row(f"p{n}-{i}", f"ps-{n}", fee, manifest_id=f"m-{n}") for i, fee in enumerate(fees)]
    await sql.apply_usage(rows, SyncCheckpoint(resume_cursor=None))
    await project(sql, job, clock)
    return job


def one_attempt(fee_eth: Any, fee_usd: Any = None) -> list[dict[str, Any]]:
    """A projection's ``attempts`` as the store writes it: each attempt's class and its fees, as text."""
    fees = {"fee_eth": fee_eth, "fee_usd": fee_usd, "row_count": 1}
    return [{"attempt_number": 1, "cost_class": "delivered", "fees": fees}]


async def after_retention_took_the_usage_rows(engine: AsyncEngine, clock: FixedClock) -> dict[str, Job]:
    """A database at revision 0016 where usage retention has deleted every usage row, and four jobs
    keep the projection that was computed from theirs. Three hold a fee past any amount: as a sum
    writes it, as Python writes the fee itself, and in an attempt's fees alone. Written at the head and
    taken back."""
    await upgrade(engine)
    sql = SqlStore(engine)
    jobs = {
        "a sum": await projected_from(sql, clock, 1, PAST_ANY_AMOUNT, "1"),
        "bare": await projected_from(sql, clock, 2, PAST_ANY_AMOUNT),
        "an attempt only": await projected_from(sql, clock, 3, "0.25"),
        "ordinary": await projected_from(sql, clock, 4, "0.5"),
    }
    assert (await projection_row(engine, jobs["a sum"]))[2] == SUM_OF_ONE  # type: ignore[index]
    rewritten = {
        "bare": {"fee_eth": PAST_ANY_AMOUNT, "attempts": one_attempt(PAST_ANY_AMOUNT)},
        "an attempt only": {"attempts": one_attempt("0.25", PAST_ANY_AMOUNT)},  # its own fees stay 0.25
    }
    async with engine.begin() as conn:
        for name, values in rewritten.items():
            mine = t.cost_projections.c.job_id == str(jobs[name].id)
            await conn.execute(update(t.cost_projections).where(mine).values(values))
    async with engine.begin() as conn:  # that release's purge: a kept job's rows too (ISS-35, R4)
        assert (await conn.execute(delete(t.usage_rows))).rowcount == 5
    await downgrade(engine, BEFORE)
    return jobs


async def test_a_projection_that_outlived_its_usage_rows_with_such_a_fee_is_deleted_and_cost_reads_answer(
    database: AsyncEngine, database_url: str, clock: FixedClock, admin: ActorContext, alice: ActorContext,
    caplog: pytest.LogCaptureFixture,
) -> None:  # fmt: skip
    """The pass over usage rows finds none here, so it reaches no projection. The summary and the
    reconciliation add the fees the projections hold, and two of those could not be added."""
    jobs = await after_retention_took_the_usage_rows(database, clock)
    held = {name: await projection_row(database, job) for name, job in jobs.items()}
    untouched = held["ordinary"], await table(database, t.jobs)

    with caplog.at_level(logging.WARNING):
        await upgrade(database)
    clock.advance(60)  # a summary's window ends before now

    async with over(database_url, clock, FakeUsageSource()) as engine:
        await allotted(engine, admin)
        summary = await engine.costs.summary(alice)  # decimal.Overflow, before
        report = await engine.costs.reconcile(admin, "default", "alice")  # and here
        gone = [name for name in jobs if name != "ordinary"]
        assert [await projection_row(database, jobs[name]) for name in gone] == [None, None, None]
        assert (await projection_row(database, jobs["ordinary"]), await table(database, t.jobs)) == untouched
        assert await table(database, t.usage_set_aside) == []  # no usage row was left to set aside

        # What is left of a job whose rows are gone: paid, and no row that says what it cost.
        for name in gone:
            cost = await engine.costs.for_job(alice, jobs[name].id)
            assert (cost.status, cost.fees.fee_eth, cost.fees.row_count) == ("pending", 0, 0), name
            assert [attempt.cost_class for attempt in cost.attempts] == ["pending"]
        kept = await engine.costs.for_job(alice, jobs["ordinary"].id)
        assert (kept.status, kept.fees.fee_eth) == ("observed", Decimal("0.5"))
        assert (summary.jobs_with_cost, summary.jobs_pending) == (1, 3)
        assert summary.by_class["delivered"] == kept.fees
        assert (summary.by_class["pending"].fee_eth, summary.by_class["pending"].row_count) == (0, 0)
        assert report.by_class["delivered"].fee_eth == Decimal("0.5")
        assert (report.by_class["pending"].fee_eth, report.unattributed.row_count) == (0, 0)
        recent = {cost.job_id: cost.status for cost in await engine.costs.recent(alice)}
        assert recent == {
            job.id: "observed" if name == "ordinary" else "pending" for name, job in jobs.items()
        }

        await engine.costs.sync_once()  # the next sync stores what a read computes: pending, with no fee
        stored = await SqlStore(database).get_projection(jobs["bare"].id)
        assert stored is not None and (stored.status, stored.fees.fee_eth, stored.first_observed_at) == ("pending", 0, None)  # fmt: skip
        assert await projection_row(database, jobs["ordinary"]) == untouched[0]

    lines = {record.job_id: record for record in caplog.records if getattr(record, "event", "") == PROJECTED}
    assert sorted(lines) == sorted(str(jobs[name].id) for name in gone)
    for name in gone:  # every column of what was deleted, in the message too: nothing else keeps it
        line, columns = lines[str(jobs[name].id)], PROJECTION_COLUMNS
        assert json.loads(line.raw) == json.loads(json.dumps(dict(zip(columns, held[name], strict=True)), default=str))  # type: ignore[arg-type]  # fmt: skip
        assert line.raw in line.getMessage() and line.levelno == logging.WARNING
        # The line says what a read does in each case, since it is all that is left of these projections.
        assert "is pending with no fee" in line.getMessage()
        assert "computed again from its usage rows:" not in line.getMessage()


async def test_projections_past_one_page_are_all_read_and_only_the_refused_ones_are_removed(
    database: AsyncEngine, clock: FixedClock
) -> None:
    await upgrade(database, BEFORE)
    jobs = [make_job(clock) for _ in range(1100)]
    ids = sorted(str(job.id) for job in jobs)
    refused = {job_id for n, job_id in enumerate(ids) if n % 100 == 7}
    now = clock.now()
    stored_jobs = [
        {"id": job_id, "tenant_id": "default", "actor_id": "alice", "mode": "immediate", "app": "a/b",
         "state": "succeeded", "created_at": now, "completed_at": now}
        for job_id in ids
    ]  # fmt: skip
    projections = [
        {"job_id": job_id, "status": "observed", "fee_eth": SUM_OF_ONE if job_id in refused else "0.25",
         "fee_usd": None, "row_count": 1, "attempts": one_attempt("0.25"), "updated_at": now}
        for job_id in ids
    ]  # fmt: skip
    async with database.begin() as conn:
        await conn.execute(insert(t.jobs), stored_jobs)
        await conn.execute(insert(t.cost_projections), projections)
    await upgrade(database)
    left = [row[0] for row in await table(database, t.cost_projections, t.cost_projections.c.job_id)]
    assert sorted(left) == [job_id for job_id in ids if job_id not in refused] and len(left) == 1089


def stored_projection(fee_eth: Any, fee_usd: Any, attempts: Any) -> dict[str, Any]:
    return {"job_id": "j", "fee_eth": fee_eth, "fee_usd": fee_usd, "attempts": attempts}


STORED_PROJECTIONS: dict[str, tuple[dict[str, Any], bool]] = {
    "ordinary": (stored_projection("0.5", "1.5", one_attempt("0.5", "1.5")), True),
    "with no USD price": (stored_projection("0.5", None, one_attempt("0.5")), True),
    "of a job that paid nothing": (stored_projection("0", "0", []), True),
    "a fee Python writes with an exponent": (stored_projection("3.9E-8", None, one_attempt("3.9E-8")), True),
    "an attempt's fee as a JSON number": (stored_projection("0.5", None, one_attempt(0.5, 2)), True),
    "its fee_eth": (stored_projection(PAST_ANY_AMOUNT, None, []), False),
    "its fee_usd": (stored_projection("0.5", PAST_ANY_AMOUNT, one_attempt("0.5")), False),
    "the sum of one such fee": (stored_projection(SUM_OF_ONE, None, one_attempt("0.5")), False),
    "an attempt's fee_eth": (stored_projection("0", "0", one_attempt("0.5") + one_attempt(PAST_ANY_AMOUNT)), False),
    "an attempt's fee_usd": (stored_projection("0.5", None, one_attempt("0.5", PAST_ANY_AMOUNT)), False),
    "an attempt's fee as a number past any float": (stored_projection("0", "0", one_attempt(float("inf"))), False),
    "an attempt's fee that is no number": (stored_projection("0", "0", one_attempt("abc")), False),
    # No release wrote these. They hold no fee to judge, so the migration leaves them as they are.
    "an attempt with no fees": (stored_projection("0.5", None, [{"attempt_number": 1}]), True),
    "attempts that are no list": (stored_projection("0.5", None, {"1": "x"}), True),
}  # fmt: skip


@pytest.mark.parametrize("which", STORED_PROJECTIONS)
def test_a_stored_projection_is_judged_by_each_fee_it_holds(which: str) -> None:
    """Its own two fees and each attempt's two: ``projection()`` adds the attempts' on load
    (``billable_fees``), and a summary and a reconciliation add them across jobs."""
    stored, kept = STORED_PROJECTIONS[which]
    assert migration()._projection_kept(stored) is kept


async def stored_at_0016(url: str) -> None:
    engine = create_engine(url)
    await upgrade(engine, BEFORE)
    await SqlStore(engine).apply_usage(ON_THE_JOB, SyncCheckpoint(resume_cursor=None))
    await engine.dispose()


def test_lpb_migrate_prints_the_content_of_each_row_it_removes(tmp_path: Path) -> None:
    """The command configures no log format, and Python then prints a warning's message alone. So the
    row is in the message: that output is the only copy of a row the migration deletes."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'engine.db'}"
    asyncio.run(stored_at_0016(url))
    command = [sys.executable, "-m", "livepeer_builder.cli", "migrate"]
    done = subprocess.run(  # noqa: S603 - this interpreter, a module of this repository
        command, env=os.environ | {"LPB_DATABASE_URL": url}, capture_output=True, text=True, check=True
    )
    assert json.loads(done.stdout) == {"revision": "0027"}
    printed = [line.split(": ", 2)[2] for line in done.stderr.splitlines() if "set aside and deleted" in line]
    assert [json.loads(content)["id"] for content in printed] == ["u1", "u2"]
    assert json.loads(printed[0]) | {"synced_at": None} == {
        "id": "u1", "event_id": "ev-u1", "status": "applied", "manifest_id": "m-1", "allocation_id": ALLOCATION,
        "payment_session_id": "ps-1", "request_id": None, "pipeline": "live", "currency": "usd",
        "computed_fee_eth": PAST_ANY_AMOUNT, "computed_fee_usd": None, "synced_at": None,
        "created_at": str(FixedClock().now()),
    }  # fmt: skip


def migration() -> ModuleType:
    [path] = Path(MIGRATIONS_DIR, "versions").glob("0017_*.py")
    spec = importlib.util.spec_from_file_location("migration_0017", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FEES = [
    PAST_ANY_AMOUNT, "-9E+999999", "1E-7", "3.9E-8", "0.000000039", "1E-18", "1E-62", "1E-63", "1E-999999",
    "1E+63", "1E+64", "9" * 64, "9" * 65, "-" + "9" * 63, "-" + "9" * 64, "0." + "1" * 62, "0." + "1" * 63,
    "0", "-0", "0E+5", "0E-3", "0E-70", "7", "-0.25", "1.50", "12345678901234567890E+1",
    "NaN", "-NaN", "sNaN", "Infinity", "-Infinity",
]  # fmt: skip


@pytest.mark.parametrize("fee", FEES)
def test_the_migration_holds_a_stored_fee_to_the_rule_a_new_row_is_held_to(fee: str) -> None:
    """The migration restates the rule, as a migration states everything it needs. They may not differ:
    a stored row would be kept that a new one is not, or removed where a new one is stored."""
    assert migration()._kept(fee) is storable_fee(Decimal(fee)), (
        "migration 0017 and contracts.costs.storable_fee disagree: a migration that has run is not "
        "changed, so a new rule for fees needs a new migration that applies it to the rows stored"
    )


@given(
    st.tuples(st.integers(0, 1), st.lists(st.integers(0, 9), min_size=1, max_size=70), st.integers(-140, 140))
)
def test_the_two_agree_on_any_fee(parts: tuple[int, list[int], int]) -> None:
    fee = Decimal((parts[0], tuple(parts[1]), parts[2]))
    assert migration()._kept(str(fee)) is storable_fee(fee)


def test_the_migration_names_the_fee_columns_and_their_length_as_the_rule_for_new_rows_does() -> None:
    module = migration()
    fees = {name: limit for name, limit in USAGE_ROW_LIMITS.items() if name.startswith("computed_fee_")}
    assert dict.fromkeys(module._FEES, module._AMOUNT) == fees and list(module._FEES) == list(fees)
    both = usage_row("u", None, PAST_ANY_AMOUNT, computed_fee_usd=Decimal(PAST_ANY_AMOUNT))
    assert module._refused_fee(PAST_ANY_AMOUNT, PAST_ANY_AMOUNT) == unstorable_field(both)  # the first
    assert module._refused_fee("0.5", None) is None is unstorable_field(usage_row("u", None, "0.5"))


@pytest.mark.parametrize("text", ["", "abc", "1,5", "0x10", "1E", "--1"])
def test_a_stored_fee_no_decimal_reads_is_not_kept(text: str) -> None:
    """No release wrote one. A row with one could not be read at all, so it is set aside too."""
    assert migration()._kept(text) is False and migration()._kept(None) is True
