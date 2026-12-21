"""``FakeUsageSource``: the payment provider's usage feed, in memory."""

import hashlib
from collections.abc import Mapping, Sequence

from livepeer_builder.contracts import UsagePage, UsageRow
from livepeer_builder.errors import CursorMismatch


class FakeUsageSource:
    """Pages a fixed row list like Batteries: opaque cursors, empty cursor on the last page.

    ``grant_of`` says which grant each allocation was allotted from, as Batteries knows it: a tenant's
    id is its grant's id (D83), so ``tenant_page`` returns the rows of the allocations it maps to that
    tenant, and no row of an allocation it does not name. Its cursor is bound to the tenant, as
    Batteries binds a cursor to its filters, by a digest of the tenant's id: a cursor is as long for a
    tenant whose id is 200 characters, which a clearinghouse's usage route still takes back (at most
    200)."""

    def __init__(
        self, rows: Sequence[UsageRow] = (), page_size: int = 2, grant_of: Mapping[str, str] | None = None
    ) -> None:
        self.rows = list(rows)
        self.page_size = page_size
        self.grant_of = dict(grant_of or {})

    async def page(  # NOSONAR - async by protocol (UsageSource); the fake awaits nothing
        self, cursor: str | None, limit: int = 1000
    ) -> UsagePage:
        return self._paged(self.rows, "c", cursor, limit)

    async def tenant_page(  # NOSONAR - async by protocol (TenantUsageSource)
        self, tenant_id: str, cursor: str | None, limit: int = 1000
    ) -> UsagePage:
        rows = [row for row in self.rows if self.grant_of.get(row.allocation_id or "") == tenant_id]
        tenant = hashlib.sha256(tenant_id.encode()).hexdigest()[:16]
        return self._paged(rows, f"t:{tenant}:", cursor, limit)

    def _paged(self, rows: Sequence[UsageRow], bound_to: str, cursor: str | None, limit: int) -> UsagePage:
        start = 0
        if cursor:
            offset = cursor[len(bound_to) :]
            # ``isdigit`` alone takes a superscript or another script's digit, which ``int`` refuses
            if not cursor.startswith(bound_to) or not (offset.isascii() and offset.isdigit()):
                raise CursorMismatch("invalid cursor")
            try:
                start = int(offset)
            except ValueError:  # more digits than ``int`` reads (4300): no cursor this source wrote
                raise CursorMismatch("invalid cursor") from None
        end = start + min(limit, self.page_size)
        return UsagePage(
            items=tuple(rows[start:end]), next_cursor=f"{bound_to}{end}" if end < len(rows) else ""
        )
