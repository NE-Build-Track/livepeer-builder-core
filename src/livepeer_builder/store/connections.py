"""How the store reaches PostgreSQL in as few round trips as it can.

Every trip to the database costs the distance to it, and a request that an application waits for makes
several. SQLAlchemy's defaults cost six for one read: ``pool_pre_ping`` asks the server whether the connection
still works (``BEGIN``, an empty query, ``ROLLBACK``), and the read runs in a transaction of its own
(``BEGIN``, the query, ``ROLLBACK``). With the database 140 ms away, that made one key lookup 0.85 s and one
request through an open session 1.7 s. Here a read is one trip.

- A pooled connection is judged by what the driver already knows: one the server closed is replaced, for no
  trip. Only one that has been idle for ``IDLE_CHECK_S`` is asked over the network, in one trip.
- One statement needs no transaction around it: PostgreSQL runs it in its own. ``one_statement`` is the same
  pool in autocommit, for the store's reads and for its writes of one statement. A read of several
  statements loses nothing there: in ``READ COMMITTED``, the default, each of them sees its own snapshot
  inside a transaction too. What needs one snapshot, or several writes together, uses the engine itself.

SQLite is a file: its engine is used as it is.
"""

import time
from typing import Any, Final

from sqlalchemy import event
from sqlalchemy.exc import DisconnectionError, InvalidatePoolError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import ConnectionPoolEntry

# A network may drop a connection that carries nothing for a while and tell neither end. One used more
# recently than this is taken as it is.
IDLE_CHECK_S: Final = 30.0
CHECK_TIMEOUT_S: Final = 5.0  # a connection that does not answer a check in this time is replaced
_RETURNED: Final = "lpb_returned_at"


def postgres_engine(url: str) -> AsyncEngine:
    """An engine whose pooled connections are checked before use without a trip to the server, when they were
    used a moment ago. A driver other than asyncpg keeps SQLAlchemy's own check."""
    engine = create_async_engine(url)
    if engine.dialect.driver != "asyncpg":
        return create_async_engine(url, pool_pre_ping=True)
    event.listen(engine.sync_engine, "checkin", _returned)
    event.listen(engine.sync_engine, "checkout", _still_works)
    return engine


def one_statement(engine: AsyncEngine) -> AsyncEngine:
    """The same pool, where each statement stands by itself: no ``BEGIN`` before it and nothing after it. Use
    it for reads, and for a write that is one statement. ``begin()`` works on both databases: on SQLite it
    is the transaction it always was."""
    if engine.dialect.name != "postgresql":
        return engine
    return engine.execution_options(isolation_level="AUTOCOMMIT")


def _returned(connection: Any, entry: ConnectionPoolEntry) -> None:
    entry.info[_RETURNED] = time.monotonic()


def _still_works(connection: Any, entry: ConnectionPoolEntry, _: Any) -> None:
    """Raises for a connection that must not be used; the pool then opens another in its place."""
    if connection.driver_connection.is_closed():  # the server ended it: a restart, or its own idle limit
        raise DisconnectionError("the database closed this connection")
    returned = entry.info.get(_RETURNED)  # none for a new connection
    if returned is None or time.monotonic() - returned < IDLE_CHECK_S:
        return
    try:
        connection.run_async(lambda driver: driver.execute("SELECT 1", timeout=CHECK_TIMEOUT_S))
    except Exception as error:  # whatever it was, this connection did not answer
        # as pool_pre_ping does: the others are as old, so each is opened again before its next use
        raise InvalidatePoolError("the database did not answer on this connection") from error
