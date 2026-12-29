"""Which pooled PostgreSQL connections are used, asked first or replaced (``store/connections.py``), with a
driver connection made here. ``tests/store/test_connections.py`` asks a real server the same."""

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.exc import DisconnectionError, InvalidatePoolError

from livepeer_builder.store import connections

URL = "postgresql+asyncpg://lpb@127.0.0.1:1/none"  # never dialed: an engine opens nothing by itself


class Driver:
    """What asyncpg's connection is asked: whether it knows it is closed, and one statement."""

    def __init__(self, closed: bool = False, error: Exception | None = None) -> None:
        self.closed, self.error = closed, error
        self.asked: list[tuple[str, float]] = []

    def is_closed(self) -> bool:
        return self.closed

    def execute(self, query: str, timeout: float) -> None:
        self.asked.append((query, timeout))
        if self.error is not None:
            raise self.error


def _pooled(driver: Driver) -> Any:
    def run_async(call: Callable[[Driver], None]) -> None:
        call(driver)

    return SimpleNamespace(driver_connection=driver, run_async=run_async)


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The clock the checks read, as a list of its one time."""
    at = [100.0]
    monkeypatch.setattr(connections, "time", SimpleNamespace(monotonic=lambda: at[0]))
    return at


def _taken_after(idle_s: float, driver: Driver, now: list[float]) -> None:
    """``driver`` is given back to the pool and taken again ``idle_s`` later."""
    entry: Any = SimpleNamespace(info={})
    connections._returned(_pooled(driver), entry)
    now[0] += idle_s
    connections._still_works(_pooled(driver), entry, None)


def test_a_new_connection_and_one_used_a_moment_ago_are_not_asked(now: list[float]) -> None:
    driver = Driver()
    connections._still_works(_pooled(driver), SimpleNamespace(info={}), None)  # type: ignore[arg-type]
    _taken_after(connections.IDLE_CHECK_S - 1, driver, now)
    assert driver.asked == []


def test_a_connection_left_idle_is_asked_once(now: list[float]) -> None:
    driver = Driver()
    _taken_after(connections.IDLE_CHECK_S, driver, now)
    assert driver.asked == [("SELECT 1", connections.CHECK_TIMEOUT_S)]


def test_a_closed_connection_is_replaced_without_being_asked(now: list[float]) -> None:
    driver = Driver(closed=True)
    with pytest.raises(DisconnectionError):
        _taken_after(0, driver, now)
    assert driver.asked == []


def test_one_that_does_not_answer_replaces_the_pool(now: list[float]) -> None:
    """The others are as old, so each is opened again before its next use, as ``pool_pre_ping`` does."""
    with pytest.raises(InvalidatePoolError):
        _taken_after(connections.IDLE_CHECK_S, Driver(error=TimeoutError()), now)


async def test_one_statement_shares_the_pool_and_opens_no_transaction() -> None:
    engine = connections.postgres_engine(URL)
    single = connections.one_statement(engine)
    assert single.pool is engine.pool
    assert single.get_execution_options()["isolation_level"] == "AUTOCOMMIT"
    assert "isolation_level" not in engine.get_execution_options()
    await engine.dispose()
