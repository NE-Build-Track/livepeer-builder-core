"""ISS-35, D79: the day an ambiguous key may still become a match, and a purge that runs meanwhile. SQLite and
PostgreSQL.

A signer's refusal of one of two entries on a key lets the other match (D54), and every sync looks at an
ambiguous key again for a day after its attempt. Rows are dated when they are charged, up to a whole session
before the attempt ends, so a purge inside that day can find them old. It leaves them, and takes them once the
day is over: no key keeps its rows for ever.

A purge and a sync's matching take turns. Neither can commit between what the other read and what it wrote,
so no purge ever leaves a match on a key it has recorded as purged.
"""

import contextlib
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import and_, event, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from livepeer_builder.contracts import PurgeReport, SignedSession, SyncCheckpoint
from livepeer_builder.store import SqlStore, create_engine, matching, purge
from livepeer_builder.store import schema as t
from livepeer_builder.testing import FixedClock
from tests.store.books import ALLOCATION, Books, open_books
from tests.store.conftest import make_attempt


@pytest.fixture
async def books(database_url: str, clock: FixedClock) -> AsyncIterator[Books]:
    async with open_books(database_url, clock) as opened:
        yield opened


async def refuse(books: Books, job_id: UUID, manifest: str = "m") -> None:
    """The signer says it refused the manifest: the entry is ``unpaid`` and takes no part in a match (D54)."""
    attempt = make_attempt(job_id, books.clock, allocation_id=ALLOCATION).model_copy(
        update={
            "payment_sent": False,
            "sessions": (SignedSession(manifest_id=manifest, payment_state="unpaid"),),
        }
    )
    await books.store.record_payment_evidence(attempt)


async def matched_on_a_purged_key(store: SqlStore) -> list[str]:
    entry, attempt, keys = t.payment_sessions.c, t.attempts.c, t.purged_keys.c
    query = (
        select(entry.job_id)
        .join(t.attempts, and_(attempt.job_id == entry.job_id, attempt.number == entry.attempt_number))
        .join(
            t.purged_keys,
            and_(keys.allocation_id == attempt.allocation_id, keys.manifest_id == entry.manifest_id),
        )
        .where(entry.match_status == "matched")
    )
    async with store.engine.connect() as conn:
        return list((await conn.execute(query)).scalars())


@contextlib.asynccontextmanager
async def impatient(store: SqlStore) -> AsyncIterator[AsyncEngine]:
    """Another engine on the same database, whose statements give up at once where they would wait for a lock.
    What it could not do shows what it would have waited for."""
    url = store.engine.url.render_as_string(hide_password=False)
    if store.engine.dialect.name == "sqlite":
        engine = create_engine(url)

        @event.listens_for(engine.sync_engine, "connect")
        def _no_wait(dbapi_connection: Any, _: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA busy_timeout=0")
            cursor.close()

    else:
        engine = create_async_engine(url, connect_args={"server_settings": {"lock_timeout": "1"}})
    try:
        yield engine
    finally:
        await engine.dispose()


# -- the day, at its edge --------------------------------------------------------------------------------


async def test_the_day_ends_exactly_a_day_after_the_attempt(books: Books) -> None:
    """At exactly a day a refusal still lets the other entry match; a second more, and it does not."""
    later = await books.job("late", payment="unknown")
    late = await books.job("late")
    books.clock.advance(1)
    first = await books.job("edge", payment="unknown")
    edge = await books.job("edge")
    books.ledger.charge("u-late", "late", "s-late", "1", books.clock.now())
    books.ledger.charge("u-edge", "edge", "s-edge", "2", books.clock.now())
    await books.sync()
    assert await books.match(edge) == await books.match(late) == [("ambiguous", None)]
    await refuse(books, later, "late")
    await refuse(books, first, "edge")
    books.days(1)  # a day after the edge's attempt, and a day and a second after the late one's
    await books.sync()
    assert await books.match(edge) == [("matched", "s-edge")]
    assert await books.match(late) == [("ambiguous", None)]
    assert (await books.reconcile()).balanced is True


async def test_an_ambiguous_key_keeps_its_rows_for_its_day_and_no_longer(books: Books) -> None:
    """The row was charged two days before the attempts ended. A purge at exactly a day leaves it; a second
    later the day is over, nothing can make the key a match, and the row goes like any other."""
    await books.job("m")
    await books.job("m")
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now() - timedelta(days=2))
    await books.sync()
    books.days(1)
    assert await books.purge(usage=1) == (0, 0)
    books.clock.advance(1)
    assert await books.purge(usage=1) == (0, 1)
    await books.sync()
    report = await books.reconcile()
    assert report.purged is not None and report.purged.fee_eth == 1
    assert report.balanced is True


async def test_a_row_matching_never_counts_is_not_kept_for_an_entry_that_waits(books: Books) -> None:
    """An entry whose charge never comes waits for good. A row on its key that is no charge, or names no
    session, cannot make it a match, so it does not keep that row either."""
    job = await books.job("m", payment="unknown")
    books.ledger.charge("ignored", "m", "s1", "1", books.clock.now(), status="ignored")
    books.ledger.charge("no-session", "m", None, "1", books.clock.now())
    await books.sync()
    books.days(40)
    assert await books.purge(usage=30) == (0, 2)
    assert await books.match(job) == [("unmatched", None)]


# -- a usage purge inside the day (review finding 3) ------------------------------------------------------


async def test_a_usage_purge_inside_the_day_leaves_the_match_a_refusal_allows(books: Books) -> None:
    """The plan said a day was enough because no row of the key could be that old yet. A row is dated when it
    is charged, so it can: the purge took it, recorded the key, and the refusal could no longer match it."""
    refused = await books.job("m", payment="unknown")
    other = await books.job("m")
    books.ledger.charge("u1", "m", "s1", "1", books.clock.now() - timedelta(days=2))
    await books.sync()
    assert await books.match(other) == [("ambiguous", None)]
    await refuse(books, refused)
    books.days(0.5)
    assert await books.purge(usage=1) == (0, 0)
    await books.sync()
    assert await books.match(other) == [("matched", "s1")]
    assert await books.fee(other) == 1
    assert (await books.reconcile()).balanced is True


# -- a purge while a sync matches (review finding 2) ------------------------------------------------------


async def test_a_purge_that_comes_while_a_sync_matches_cannot_commit_in_between(
    books: Books, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two entries, one session, both ambiguous; the signer refuses one. A sync reads the key and is about to
    match the other. A purge then deletes the row, records the key, and commits, and the sync writes its
    match on the key the purge recorded. Its row comes back with the ledger's last page, and its fee is then
    in the job's cost and in ``purged`` both, for good: no later sync looks at a matched key again.

    The two engines' clocks put the attempt inside its day for the sync and past it for the purge. The
    purge runs on an engine that gives up where it would wait, so what it does at that moment shows whether
    it could have committed between the sync's reads and its write."""
    refused = await books.job("m", payment="unknown")
    other = await books.job("m")
    row = books.ledger.charge("u1", "m", "s1", "1", books.clock.now())
    await books.sync()
    await refuse(books, refused)
    ended = books.clock.now()
    for_the_sync, for_the_purge = ended + timedelta(hours=23), ended + timedelta(hours=25)
    tried: list[PurgeReport | DBAPIError] = []

    async with impatient(books.store) as elsewhere:
        read = matching.key_was_purged

        async def then_a_purge(conn: AsyncConnection, allocation_id: str, manifest_id: str) -> bool:
            said = await read(conn, allocation_id, manifest_id)  # the last of the sync's reads of the key
            if not tried:
                try:
                    tried.append(await purge(elsewhere, for_the_purge, jobs_days=None, usage_days=1))
                except DBAPIError as error:
                    tried.append(error)
            return said

        monkeypatch.setattr(matching, "key_was_purged", then_a_purge)
        await books.store.match_sessions([], now=for_the_sync)
        monkeypatch.undo()

    await purge(books.store.engine, for_the_purge, jobs_days=None, usage_days=1)  # one that waits its turn
    await books.store.apply_usage([row], SyncCheckpoint(resume_cursor=None))  # the last page, read again
    assert await matched_on_a_purged_key(books.store) == []
    assert (await books.reconcile()).balanced is True
    await books.sync()
    assert (await books.reconcile()).balanced is True
    assert await books.match(other) == [("matched", "s1")]
    assert tried, (
        "the sync no longer reads lpb_purged_keys between its reads of a key and its match: move the hook"
    )
    [attempt] = tried
    assert isinstance(attempt, DBAPIError)  # it would have waited for the sync
    assert any(word in str(attempt) for word in ("database is locked", "lock timeout"))
