"""``verify_costs``: the costs the engine keeps, checked against a rebuild from nothing (ISS-35, D79).

``lpb costs verify`` prints what this returns. It copies the books twice (``store/replay.py``), runs this
release's own cost sync over both, and compares them:

- **stored**: the copy as the engine left it, given only the rows the provider listed after the last one
  the engine has. That is what the engine's next sync would make of its database.
- **rebuilt**: the copy with everything derived deleted, given the whole ledger from its first page.

The ledger is read once, page by page, so both sides see the same one. No row is written to the live
database, and the provider is only asked to list its usage.
"""

import contextlib
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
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

            ledger = _Ledger(source, stored)
            await _sync(rebuilt, ledger, clock)
            newer = await _sync(stored, _Pages(ledger.newer), clock)
            differences = await replay.compare(stored.engine, rebuilt.engine)
            return CostVerification(
                ok=not differences,
                jobs=await replay.count(rebuilt.engine, t.cost_projections),
                usage_rows=await replay.count(rebuilt.engine, t.usage_rows),
                rows_not_synced=newer,
                differences=tuple(differences),
                set_aside=tuple(await replay.set_aside(stored.engine)),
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


class _Ledger:
    """The provider's pages as they come, remembering the rows after the last one the engine has taken up.

    A row the engine does not have **before** one it has is not new: the sync's cursor passed it, so no
    later sync reads it. It is left to show as a difference in what it cost."""

    def __init__(self, source: UsageSource, stored: "SqlStore") -> None:
        self._source, self._stored = source, stored
        self.newer: list[UsagePage] = []

    async def page(self, cursor: str | None, limit: int = 1000) -> UsagePage:
        from livepeer_builder.store.replay import known_usage

        page = await self._source.page(cursor, limit)
        if cursor is None:  # the first page, or the first again after a cursor the provider refused
            self.newer = []
        known = await known_usage(
            self._stored.engine, [*(row.id for row in page.items), *(row.id for row in page.set_aside)]
        )
        taken = [place for place, row in enumerate(page.items, start=1) if row.id in known]
        if taken:
            self.newer = []
        items = page.items[taken[-1] :] if taken else page.items
        aside = tuple(row for row in page.set_aside if row.id not in known)
        if items or aside:
            self.newer.append(UsagePage(items=items, set_aside=aside))
        return page


class _Pages:
    """The pages given, in order, whatever cursor the first is asked with."""

    def __init__(self, pages: list[UsagePage]) -> None:
        self._pages = pages or [UsagePage(items=())]
        self._served = 0

    async def page(  # NOSONAR - async by protocol (UsageSource); nothing to await here
        self, cursor: str | None, limit: int = 1000
    ) -> UsagePage:
        del cursor, limit
        page = self._pages[self._served]
        self._served += 1
        more = f"page-{self._served}" if self._served < len(self._pages) else ""
        return page.model_copy(update={"next_cursor": more})
