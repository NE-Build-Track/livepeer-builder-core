"""How many trips to PostgreSQL the store makes, and which pooled connections it uses without asking
(``store/connections.py``).

A trip is counted where it is asked for: each statement SQLAlchemy sends, and what the driver runs by itself
(``BEGIN``, ``COMMIT``, ``ROLLBACK``, a check), which it reports a moment later, so no test looks at the order.
The first use of a statement on a connection also prepares it, one trip more, so every call runs once
before it is counted.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

import asyncpg
import pytest
from sqlalchemy import event, text

from livepeer_builder.store import SqlStore, connections, create_engine
from livepeer_builder.testing import FixedClock
from tests.store.conftest import make_job


@dataclass
class Trips:
    store: SqlStore
    asked: list[str] = field(default_factory=list)
    drivers: list[Any] = field(default_factory=list)  # each connection opened, in order

    async def of(self, call: Callable[[], Awaitable[object]]) -> list[str]:
        """What ``call`` asks the server, once it has run before."""
        await call()
        await asyncio.sleep(0)  # the driver reports a statement on the loop's next turn
        self.asked.clear()
        await call()
        await asyncio.sleep(0)
        return list(self.asked)

    async def read(self) -> None:
        assert await self.store.access_key_by_hash("no such key") is None


@pytest.fixture
async def trips(database_url: str) -> AsyncIterator[Trips]:
    if database_url.startswith("sqlite"):
        pytest.skip("SQLite is a file: there is no trip to count")
    await (await SqlStore.connect(database_url)).close()  # migrated
    counted = Trips(SqlStore(create_engine(database_url)))
    engine = counted.store.engine.sync_engine

    @event.listens_for(engine, "connect")
    def _opened(connection: Any, _: Any) -> None:
        connection.driver_connection.add_query_logger(lambda sent: counted.asked.append(sent.query))
        counted.drivers.append(connection.driver_connection)

    @event.listens_for(engine, "before_cursor_execute")
    def _sent(_: Any, __: Any, statement: str, *___: Any) -> None:
        counted.asked.append(statement)

    yield counted
    await counted.store.close()


async def test_a_read_is_one_trip(trips: Trips) -> None:
    """It was six: a ping of three, ``BEGIN``, the read and ``ROLLBACK``. The first is the read every request
    makes: whose key this is."""
    store = trips.store
    reads: dict[str, Callable[[], Awaitable[object]]] = {
        "key": trips.read,
        "session": lambda: store.get_session(uuid4()),
        "secret": lambda: store.get_secret("no such secret"),
        "actor": lambda: store.get_actor("default", "nobody"),
        "job": lambda: store.get_job(uuid4()),
    }
    assert {name: len(await trips.of(read)) for name, read in reads.items()} == dict.fromkeys(reads, 1)


async def test_a_write_of_one_statement_is_one_trip_and_is_committed(
    trips: Trips, database_url: str, clock: FixedClock
) -> None:
    refs = iter(["first", "second"])
    asked = await trips.of(lambda: trips.store.put_secret(next(refs), "sealed", clock.now()))
    assert len(asked) == 1, asked
    other = await SqlStore.connect(database_url, migrate=False)
    kept = [await other.get_secret(ref) for ref in ("first", "second")]
    await other.close()
    assert kept == ["sealed", "sealed"]  # another connection reads both


async def test_writes_that_belong_together_are_still_one_transaction(trips: Trips, clock: FixedClock) -> None:
    """A job and its event: both are stored, or neither."""
    asked = await trips.of(lambda: trips.store.create_job(make_job(clock, state="running"), None))
    ends = [sent.rstrip(";") for sent in asked if sent.startswith(("BEGIN", "COMMIT", "ROLLBACK"))]
    assert sorted(ends) == ["BEGIN", "COMMIT"] and len(asked) > 3, asked


async def test_a_connection_the_server_closed_is_replaced_before_it_is_used(
    trips: Trips, database_url: str
) -> None:
    """A database that restarts closes every connection. The driver knows at once, so no trip finds it out
    and no caller sees an error."""
    await trips.read()
    [closed] = trips.drivers
    gone = asyncio.Event()
    closed.add_termination_listener(lambda _: gone.set())
    other = create_engine(database_url)
    async with other.connect() as conn:
        await conn.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": closed.get_server_pid()})
    await other.dispose()
    async with asyncio.timeout(5):
        await gone.wait()
    await trips.read()
    assert len(trips.drivers) == 2


async def test_only_a_connection_left_idle_is_asked_whether_it_still_works(
    trips: Trips, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "SELECT 1" not in await trips.of(trips.read)
    monkeypatch.setattr(connections, "IDLE_CHECK_S", 0.0)
    asked = await trips.of(trips.read)
    assert (asked.count("SELECT 1"), len(asked)) == (1, 2), asked


async def test_an_idle_connection_that_does_not_answer_is_replaced(
    trips: Trips, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A network that dropped the connection and told neither end: the check waits for its timeout."""
    await trips.read()
    [dropped] = trips.drivers
    execute = asyncpg.Connection.execute

    async def answers(self: Any, query: str, *args: Any, **options: Any) -> Any:
        if self is dropped:
            assert options == {"timeout": connections.CHECK_TIMEOUT_S}
            raise TimeoutError
        return await execute(self, query, *args, **options)

    monkeypatch.setattr(asyncpg.Connection, "execute", answers)
    monkeypatch.setattr(connections, "IDLE_CHECK_S", 0.0)
    await trips.read()
    assert len(trips.drivers) == 2
