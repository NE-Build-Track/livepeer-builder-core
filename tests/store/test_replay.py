"""ISS-35: the costs rebuilt from nothing equal the ones the engine kept as it went (``lpb costs verify``).
SQLite and PostgreSQL.

The engine's own records (jobs, attempts, session log) and the provider's ledger decide every cost. The
matches, the cached rows and the stored costs are derived from the two, a page at a time, over months. The
check derives them again in a copy, in one pass, and compares. It never writes to the live database.
"""

import contextlib
import os
import sqlite3
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from livepeer_builder.contracts import (
    CostVerification,
    SetAsideUsage,
    SyncCheckpoint,
    UsagePage,
)
from livepeer_builder.errors import InvalidRequest, ProviderUnavailable, UnsupportedForBackend
from livepeer_builder.runtime.cost_verification import verify_books
from livepeer_builder.store import SqlStore, create_engine, upgrade
from livepeer_builder.store import schema as t
from livepeer_builder.store.replay import open_read_only
from livepeer_builder.testing import FixedClock, payment_session_of
from tests.store.books import ALLOCATION, Books, open_books
from tests.store.conftest import make_attempt, make_job


@pytest.fixture
async def books(database_url: str, clock: FixedClock) -> AsyncIterator[Books]:
    async with open_books(database_url, clock, page_size=2) as opened:
        yield opened


async def verified(books: Books) -> CostVerification:
    url = books.store.engine.url.render_as_string(hide_password=False)
    return await verify_books(url, books.ledger, books.clock)


async def everything(books: Books) -> dict[str, Any]:
    """Every row of every table, to show that nothing was written."""
    async with books.store.engine.connect() as conn:
        return {
            table.name: sorted(map(repr, (await conn.execute(select(table))).all()))
            for table in t.metadata.sorted_tables
        }


async def test_one_delivered_job_rebuilds_to_what_the_engine_stored(books: Books) -> None:
    job = await books.job("s1")
    books.ledger.charge("u1", "m1", "s1", "0.5", books.clock.now())
    await books.sync()
    report = await verified(books)
    assert report.ok and report.differences == ()
    assert (report.jobs, report.usage_rows, report.rows_not_synced) == (1, 1, 0)
    assert await books.fee(job) == Decimal("0.5")


async def several_kinds_of_job(books: Books) -> None:
    """Failed over, two sessions under one manifest, refused, with a lost first answer, waiting, waiting for a
    charge that may never have been made, waited for long enough, written off, from before the ids, left
    uncertain by a crash, free, running, charged with no job, and a row that is no charge."""
    now, ledger = books.clock.now, books.ledger
    await books.job("waited", answered=1, unanswered=1)
    ledger.charge("waited", "m", "waited", "1", now())
    await books.job("crashed", state="uncertain", answered=None, unanswered=None)
    ledger.charge("crashed", "m", "crashed", "1", now())
    books.clock.advance(301)
    failed_over = make_job(books.clock)
    await books.store.create_job(failed_over, None)
    for number, outcome in ((1, "refused"), (2, "succeeded")):
        attempt = make_attempt(failed_over.id, books.clock, number, (f"fo{number}",), ALLOCATION)
        await books.store.start_attempt(attempt)
        await books.store.finish_attempt(attempt.model_copy(update={"outcome": outcome}))
        ledger.charge(f"fo{number}", f"fo{number}", payment_session_of(f"fo{number}"), "1", now())
    await books.job("ts1", "ts2")
    ledger.charge("ts1", "m", "ts1", "2", now())
    ledger.charge("ts2", "m", "ts2", "3", now())
    await books.job("refused", payment="unpaid", state="failed")
    await books.job("lost", payment="unknown", state="uncertain")
    ledger.charge("lost", "m", "lost", "6", now())
    await books.job("waiting")
    await books.job("may-come", answered=1, unanswered=1)
    ledger.charge("may-come", "m", "may-come", "1", now())
    await books.job("written-off", answered=2, settled="written_off")
    ledger.charge("written-off", "m", "written-off", "1", now())
    await books.job("cut-off", answered=None, unanswered=None)  # the engine stopped during the call
    ledger.charge("cut-off", "m", "cut-off", "1", now())
    await books.job()  # free
    running = make_job(books.clock, state="running")
    await books.store.create_job(running, None)
    open_attempt = make_attempt(running.id, books.clock, 1, ("running",), ALLOCATION)
    await books.store.start_attempt(open_attempt)
    await books.store.record_payment_evidence(open_attempt)
    ledger.charge("running", "running", payment_session_of("running"), "7", now())
    ledger.charge("forged", "nobody", "s-nobody", "8", now(), usd=None)
    ledger.charge("ignored", "m", "ts1", "9", now(), status="ignored")


async def test_every_kind_of_job_rebuilds_to_what_the_engine_stored(books: Books) -> None:
    await several_kinds_of_job(books)
    await books.sync()
    books.ledger.charge(
        "late", "fo2", payment_session_of("fo2"), "0.1", books.clock.now()
    )  # fo2's cost is corrected
    await books.sync()
    async with books.store.engine.connect() as conn:
        assert "corrected" in (await conn.execute(select(t.cost_projections.c.status))).scalars().all()
    report = await verified(books)
    assert report.differences == ()  # the label is history's, and is not compared
    assert (report.ok, report.jobs, report.usage_rows) == (True, 11, 14)


async def test_the_check_writes_nothing_to_the_live_database(books: Books) -> None:
    await several_kinds_of_job(books)
    await books.sync()
    books.ledger.charge("newer", "m", "waiting", "1", books.clock.now())
    before = await everything(books)
    await verified(books)
    assert await everything(books) == before


async def test_the_live_database_is_opened_so_that_a_write_fails(books: Books) -> None:
    async with open_read_only(books.store.engine.url.render_as_string(hide_password=False)) as engine:
        with pytest.raises(DBAPIError, match=r"readonly|read-only"):
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE lpb_jobs SET app = 'x'"))


async def test_rows_the_engine_has_not_synced_yet_are_no_difference(books: Books) -> None:
    """The provider is always ahead of the last sync. Those rows are given to both sides, and counted."""
    await books.job("s1")
    await books.job("s2")
    books.ledger.charge("u1", "m1", "s1", "1", books.clock.now())
    await books.sync()
    books.ledger.charge("u2", "m2", "s2", "1", books.clock.now())
    books.ledger.charge("u3", "m1", "s1", "1", books.clock.now())
    report = await verified(books)
    assert (report.ok, report.rows_not_synced, report.usage_rows) == (True, 2, 3)


async def test_a_sync_that_died_between_its_commits_is_no_difference(books: Books) -> None:
    """The next sync finishes it, and so does the check, in its copy."""
    await books.job("s1")
    row = books.ledger.charge("u1", "m1", "s1", "1", books.clock.now())
    await books.store.apply_usage([row], SyncCheckpoint(resume_cursor=None))
    assert (await verified(books)).ok
    assert await books.store.settle_waited(books.clock.now()) == 0
    assert (await verified(books)).ok


async def test_a_database_that_never_synced_is_no_difference(books: Books) -> None:
    await several_kinds_of_job(books)
    report = await verified(books)
    assert (report.ok, report.rows_not_synced) == (True, 13)


async def test_purged_books_rebuild_too(books: Books) -> None:
    """The provider still lists every row retention deleted, so the rebuild holds them again. What each
    allocation was charged beyond the jobs the engine keeps must be what the engine still says it was."""
    await several_kinds_of_job(books)
    await books.sync()
    books.days(40)
    later = await books.job("later")
    books.ledger.charge("later", "m", "later", "1", books.clock.now())
    await books.sync()
    await books.purge(jobs=30)
    assert (await verified(books)).differences == ()
    await books.purge(jobs=30, usage=30)
    assert (await verified(books)).differences == ()
    await books.sync()
    assert (await verified(books)).differences == ()
    assert await books.fee(later) == 1


async def test_the_decisions_on_a_payment_are_records_and_not_worked_out_again(books: Books) -> None:
    """A rebuild has no way to know that a charge was waited for, or what an operator said."""
    waited = await books.job("s1", answered=1, unanswered=1)
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    await books.sync()
    books.clock.advance(300)
    assert (await verified(books)).ok  # the check itself decides nothing it would then call a difference
    await books.sync()
    cost = await books.store.get_projection(waited)
    assert cost is not None and cost.status == "observed"
    assert (await verified(books)).ok


# -- what it finds -----------------------------------------------------------------------------------------


async def one_job(books: Books) -> str:
    job = await books.job("s1")
    books.ledger.charge("u1", "m1", "s1", "1", books.clock.now())
    books.ledger.charge("u2", "m1", "s1", "2", books.clock.now())
    books.ledger.charge("u3", "m1", "s1", "3", books.clock.now())
    await books.sync()
    return str(job)


async def change(books: Books, statement: Any) -> None:
    async with books.store.engine.begin() as conn:
        await conn.execute(statement)


async def test_a_stored_cost_that_is_wrong_is_found(books: Books) -> None:
    job = await one_job(books)
    cost = await books.store.get_projection((await books.store.list_jobs("default", None))[0].id)
    assert cost is not None
    wrong = [a.model_copy(update={"fees": a.fees.model_copy(update={"fee_eth": Decimal(9)})}) for a in cost.attempts]  # fmt: skip
    values = {"fee_eth": "9", "attempts": [a.model_dump(mode="json") for a in wrong]}
    await change(books, update(t.cost_projections).values(values))
    report = await verified(books)
    assert not report.ok
    [found] = report.differences
    assert (found.kind, found.id) == ("job_cost", job)
    assert found.stored is not None and found.stored["fees"]["fee_eth"] == "9"
    assert found.rebuilt is not None and found.rebuilt["fees"]["fee_eth"] == "6"


async def test_a_row_the_sync_skipped_is_found_by_what_it_cost(books: Books) -> None:
    await one_job(books)
    late = books.ledger.charge("u0", "m1", "s1", "5", books.clock.now())
    books.ledger.rows.insert(0, books.ledger.rows.pop())  # committed at the provider behind the cursor
    assert books.ledger.rows[0] == late
    report = await verified(books)
    assert [found.kind for found in report.differences] == ["job_cost"]
    assert report.rows_not_synced == 0


async def test_a_row_the_provider_changed_after_it_was_synced_is_found(books: Books) -> None:
    """T6: the engine takes a row id to mean one content for ever."""
    await one_job(books)
    books.ledger.rows[0] = books.ledger.rows[0].model_copy(update={"computed_fee_eth": Decimal(7)})
    report = await verified(books)
    assert sorted((found.kind, found.id) for found in report.differences if found.kind == "usage_row") == [
        ("usage_row", "u1")
    ]


async def test_a_difference_in_the_last_digit_of_a_long_amount_is_found(books: Books) -> None:
    await one_job(books)
    changed = {"computed_fee_eth": Decimal("1.0000000000000000000000000001")}  # 29 digits
    books.ledger.rows[0] = books.ledger.rows[0].model_copy(update=changed)
    [found] = [each for each in (await verified(books)).differences if each.kind == "usage_row"]
    assert found.stored is not None and found.rebuilt is not None
    assert (found.stored["fee_eth"], found.rebuilt["fee_eth"]) == ("1", "1.0000000000000000000000000001")


async def test_a_cached_row_the_provider_does_not_list_is_found(books: Books) -> None:
    await one_job(books)
    books.ledger.rows.pop(0)
    report = await verified(books)
    row = next(found for found in report.differences if found.kind == "usage_row")
    assert (row.id, row.rebuilt) == ("u1", None)


async def test_a_wrong_total_of_purged_fees_is_found(books: Books) -> None:
    await one_job(books)
    books.days(40)
    await books.purge(jobs=30, usage=30)
    assert (await verified(books)).ok
    await change(books, update(t.purged_fees).values(fee_eth="12"))  # as if each row had counted twice
    [found] = (await verified(books)).differences
    assert (found.kind, found.id) == ("allocation", ALLOCATION)
    assert found.stored is not None and found.rebuilt is not None
    assert (found.stored["fee_eth"], found.rebuilt["fee_eth"]) == ("12", "6")


async def test_what_was_deleted_without_a_record_of_it_is_found(books: Books) -> None:
    """A charge that is counted nowhere, and no later purge can bring it back, only a sync from the first page.
    The cursor is past that page, so no other sync reads those rows again: they are no row "not synced yet",
    whether or not a newer row was synced since."""
    await one_job(books)
    for table in (t.payment_sessions, t.cost_projections, t.attempts, t.jobs, t.usage_rows):
        await change(books, delete(table))
    report = await verified(books)
    found = [each for each in report.differences if each.kind == "allocation"]
    assert [each.id for each in found] == [ALLOCATION]
    assert found[0].stored is not None and found[0].rebuilt is not None
    assert (found[0].stored["fee_eth"], found[0].rebuilt["fee_eth"]) == ("3", "6")  # u3 is on the last page
    assert (report.ok, report.rows_not_synced) == (False, 1)
    books.ledger.charge("u4", None, None, "1", books.clock.now())
    await books.sync()
    found = [each for each in (await verified(books)).differences if each.kind == "allocation"]
    assert [each.id for each in found] == [ALLOCATION]


async def test_rows_from_the_engine_s_cursor_on_are_the_ones_not_synced_yet(books: Books) -> None:
    """An engine behind its provider, with its cursor part way along the ledger: what the next sync would
    read from there is no difference."""
    await one_job(books)
    await books.sync()  # the cursor is now on the second page, of two rows each
    for number in (4, 5, 6):
        books.ledger.charge(f"u{number}", "m1", "s1", "1", books.clock.now())
    report = await verified(books)
    assert (report.ok, report.rows_not_synced, report.usage_rows) == (True, 3, 6)


async def test_a_row_the_provider_adds_during_the_check_is_in_neither_side(books: Books) -> None:
    """The whole ledger is read first, and its tail again from the engine's cursor. A row that comes between
    the two reads would be in one side only, and read as a difference."""
    await one_job(books)
    served, added = books.ledger.page, []

    async def and_then_one_more(cursor: str | None, limit: int = 1000) -> UsagePage:
        page = await served(cursor, limit)
        if not page.next_cursor and not added:  # the rebuild has read the last page
            added.append(books.ledger.charge("u4", "m1", "s1", "4", books.clock.now()))
        return page

    books.ledger.page = and_then_one_more  # type: ignore[method-assign]
    report = await verified(books)
    assert added and (report.ok, report.rows_not_synced, report.usage_rows) == (True, 0, 3)


async def test_a_cursor_the_provider_refuses_is_read_from_the_start_as_the_next_sync_would(
    books: Books,
) -> None:
    """The next sync reads the whole ledger again, so every row the engine lacks is one it would take up."""
    await one_job(books)
    for table in (t.payment_sessions, t.cost_projections, t.attempts, t.jobs, t.usage_rows):
        await change(books, delete(table))
    await change(books, update(t.cost_cursor).values(resume_cursor="no longer taken"))
    before = await everything(books)
    report = await verified(books)
    assert (report.ok, report.rows_not_synced) == (True, 3)
    assert await everything(books) == before


async def test_each_set_aside_row_is_named_with_its_content_and_is_no_difference(books: Books) -> None:
    await one_job(books)
    content = '{"id": "odd", "status": "mystery"}'
    aside = SetAsideUsage(id="odd", reason="unknown_status", computed_fee_eth=Decimal("0.3"), raw=content)
    await books.store.set_aside_usage([aside])
    report = await verified(books)
    assert report.ok
    [named] = report.set_aside
    assert (named.id, named.reason, named.computed_fee_eth, named.content) == (
        "odd", "unknown_status", Decimal("0.3"), content,
    )  # fmt: skip


async def test_a_set_aside_row_behind_the_cursor_is_named_too(
    books: Books, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine has no record of it and never reads it again, so only the rebuild meets it."""
    await one_job(books)
    page, odd = books.ledger.page, SetAsideUsage(id="odd", reason="unknown_status", raw="{}")

    async def first_page_has_one(cursor: str | None, limit: int = 1000) -> UsagePage:
        found = await page(cursor, limit)
        return found.model_copy(update={"set_aside": (odd,)}) if cursor is None else found

    monkeypatch.setattr(books.ledger, "page", first_page_has_one)
    report = await verified(books)
    assert (report.ok, [row.id for row in report.set_aside]) == (True, ["odd"])


async def test_a_row_set_aside_once_and_readable_now_is_found(books: Books) -> None:
    """A later release may read what an earlier one could not. The row is recorded, so no sync takes it up."""
    await one_job(books)
    await books.store.set_aside_usage([SetAsideUsage(id="u0", reason="unknown_status")])
    books.ledger.charge("u0", "m1", "s1", "5", books.clock.now())
    books.ledger.rows.insert(0, books.ledger.rows.pop())
    assert [found.kind for found in (await verified(books)).differences] == ["job_cost"]


# -- when it cannot say ------------------------------------------------------------------------------------


async def test_a_provider_that_does_not_answer_fails_the_check_and_is_no_difference(books: Books) -> None:
    await one_job(books)

    async def away(cursor: str | None, limit: int = 1000) -> Any:
        raise ProviderUnavailable("the usage feed is away")

    books.ledger.page = away  # type: ignore[method-assign]
    with pytest.raises(ProviderUnavailable):
        await verified(books)


async def test_a_database_at_another_revision_is_refused_and_not_migrated(
    database_url: str, clock: FixedClock
) -> None:
    engine = create_engine(database_url)
    await upgrade(engine)
    async with engine.begin() as conn:  # as another release left it
        await conn.execute(text("UPDATE lpb_alembic_version SET version_num = '0024'"))
    with pytest.raises(InvalidRequest, match="revision 0024, which this package"):
        await verify_books(database_url, Books(SqlStore(engine), clock, None).ledger, clock)  # type: ignore[arg-type]
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT version_num FROM lpb_alembic_version"))).scalar() == "0024"
    await engine.dispose()


async def test_there_must_be_a_database_file(tmp_path: Path, clock: FixedClock) -> None:
    with pytest.raises(InvalidRequest, match="does not exist"):
        await verify_books(f"sqlite+aiosqlite:///{tmp_path / 'absent.db'}", None, clock)  # type: ignore[arg-type]
    assert not (tmp_path / "absent.db").exists()
    with pytest.raises(UnsupportedForBackend, match="in-memory"):
        await verify_books("sqlite+aiosqlite:///:memory:", None, clock)  # type: ignore[arg-type]


def beside(directory: Path) -> dict[str, bytes]:
    """Every file in the database's directory, by name, with its bytes: SQLite's ``-wal`` and ``-shm`` too."""
    return {path.name: path.read_bytes() for path in sorted(directory.iterdir())}


async def test_the_database_file_of_a_stopped_engine_stays_as_it_is(
    tmp_path: Path, clock: FixedClock
) -> None:
    """Not a byte, and no file beside it. A ``-shm`` left by another user is one the engine cannot write, and
    it then fails to start."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'an engine #1.db'}"
    async with open_books(url, clock) as books:
        await one_job(books)
        ledger = books.ledger
    path = Path(str(make_url(url).database))
    with contextlib.closing(sqlite3.connect(path)) as conn:  # the last to close removes its -wal and -shm
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    before = beside(tmp_path)
    assert list(before) == ["an engine #1.db"]
    assert (await verify_books(url, ledger, clock)).ok
    assert beside(tmp_path) == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes any file")
async def test_a_database_file_this_user_cannot_write_is_refused_and_nothing_is_left_beside_it(
    tmp_path: Path, clock: FixedClock
) -> None:
    """A reader that cannot write the file cannot remove the ``-wal`` and ``-shm`` it makes either, and the
    engine's own user could not write them. Run as the engine's user, the check leaves nothing."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'engine.db'}"
    async with open_books(url, clock) as books:
        await one_job(books)
        ledger = books.ledger
    (tmp_path / "engine.db").chmod(0o444)
    before = beside(tmp_path)
    with pytest.raises(InvalidRequest, match="as the user the engine runs as"):
        await verify_books(url, ledger, clock)
    assert beside(tmp_path) == before
