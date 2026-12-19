"""``verify_costs``: the costs the engine keeps, checked against a rebuild from nothing (ISS-35, D79).

``lpb costs verify`` prints what this returns. It copies the books twice (``store/replay.py``), runs this
release's own cost sync over both, and compares them:

- **rebuilt**: the copy with everything derived deleted, given the whole ledger from its first page.
- **stored**: the copy as the engine left it, synced from its own cursor, as the engine's next sync would be.
  What that sync takes up is "not synced yet" (``rows_not_synced``). A row before the cursor that the engine
  no longer holds is not: no sync reads it again, so it shows in what it cost. A cursor the provider
  refuses starts that sync over from the first page, as it would the engine's.

The stored copy is given only the rows the whole read listed, so both sides see the same ledger: a row the
provider added between the two reads is in neither. No row is written to the live database, and the
provider is only asked to list its usage.
"""

import contextlib
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from livepeer_builder.config import EngineSettings
from livepeer_builder.contracts import CostVerification, UsagePage
from livepeer_builder.errors import InvalidRequest, ProviderUnavailable
from livepeer_builder.protocols import Clock, UsageSource
from livepeer_builder.runtime.payment_defaults import payment_defaults
from livepeer_builder.services.costs import CostService, CostSyncWorker
from livepeer_builder.services.policy import DefaultPolicy

if TYPE_CHECKING:
    from livepeer_builder.store import SqlStore


async def verify_costs(settings: EngineSettings) -> CostVerification:
    """Check the database and the usage source these settings name. No engine is built."""
    from livepeer_builder.adapters.clock import SystemClock  # here: importing the package loads no adapter
    from livepeer_builder.adapters.secrets import RoutingSecretStore
    from livepeer_builder.store import SqlStore

    if not settings.runs_jobs:
        raise InvalidRequest("an engine in its clearinghouse role runs no job and keeps no cost to verify")
    async with contextlib.AsyncExitStack() as stack:
        # A usage source reads neither the actors nor the secrets. It is handed an empty store to prove it.
        nothing = await SqlStore.connect("sqlite+aiosqlite:///:memory:", migrate=False)
        stack.push_async_callback(nothing.close)

        def keep(_: object, close: Callable[[], Awaitable[None]]) -> None:
            stack.push_async_callback(close)

        source = payment_defaults(settings, keep, nothing, RoutingSecretStore(None)).usage_source()
        if source is None:
            raise ProviderUnavailable("no usage source is configured: there is no ledger to verify against")
        return await verify_books(settings.database_url, source, SystemClock())


async def verify_books(database_url: str, source: UsageSource, clock: Clock) -> CostVerification:
    from livepeer_builder.store import replay
    from livepeer_builder.store import schema as t

    with tempfile.TemporaryDirectory(prefix="lpb-costs-verify-") as directory:
        copies = Path(directory)
        async with _copy(copies / "stored.db") as stored, _copy(copies / "rebuilt.db") as rebuilt:
            async with replay.open_read_only(database_url) as live:
                await replay.copy_books(live, stored.engine)
            await replay.copy_books(stored.engine, rebuilt.engine)
            await replay.reset_derived(rebuilt.engine)

            whole = _Whole(source)
            now = _Moment(clock.now())  # one for both, or a payment could be waited for in one copy only
            await _sync(rebuilt, whole, now)
            newer = await _sync(stored, _Listed(source, whole.listed), now)
            differences = await replay.compare(stored.engine, rebuilt.engine)
            # the engine's own record of a row first; only the rebuild meets one that is behind the cursor
            aside = {row.id: row for side in (rebuilt, stored) for row in await replay.set_aside(side.engine)}
            return CostVerification(
                ok=not differences,
                jobs=await replay.count(rebuilt.engine, t.cost_projections),
                usage_rows=await replay.count(rebuilt.engine, t.usage_rows),
                rows_not_synced=newer,
                differences=tuple(differences),
                set_aside=tuple(sorted(aside.values(), key=lambda row: (row.set_aside_at, row.id))),
            )


@asynccontextmanager
async def _copy(path: Path) -> AsyncIterator["SqlStore"]:
    """An empty database at this release's revision, in a directory that is deleted with it."""
    from livepeer_builder.store import SqlStore

    store = await SqlStore.connect(f"sqlite+aiosqlite:///{path}")
    try:
        yield store
    finally:
        await store.close()


async def _sync(store: "SqlStore", source: UsageSource, clock: Clock) -> int:
    """One cost sync of this release over ``store``. How many rows were new to it."""
    costs = CostService(store, DefaultPolicy(), clock, CostSyncWorker(source, store))
    return (await costs.sync_once()).rows_new


class _Moment:
    def __init__(self, at: datetime) -> None:
        self._at = at

    def now(self) -> datetime:
        return self._at


class _Whole:
    """The provider's pages as they come, remembering every row they list."""

    def __init__(self, source: UsageSource) -> None:
        self._source = source
        self.listed: set[str] = set()

    async def page(self, cursor: str | None, limit: int = 1000) -> UsagePage:
        page = await self._source.page(cursor, limit)
        self.listed.update(row.id for row in page.items)
        self.listed.update(row.id for row in page.set_aside)
        return page


class _Listed:
    """The provider's pages from any cursor, less the rows the whole read did not list."""

    def __init__(self, source: UsageSource, listed: set[str]) -> None:
        self._source, self._listed = source, listed

    async def page(self, cursor: str | None, limit: int = 1000) -> UsagePage:
        page = await self._source.page(cursor, limit)
        return page.model_copy(
            update={
                "items": tuple(row for row in page.items if row.id in self._listed),
                "set_aside": tuple(row for row in page.set_aside if row.id in self._listed),
            }
        )
