"""The fixture's own SQLite. It is not the engine's database."""

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path


@dataclass(frozen=True)
class InvoiceLine:
    """Retail is the fixture's price. Network cost stays absent while it is pending, and only then.

    ``corrected`` says the network cost replaced an earlier final one.
    """

    tenant_id: str
    order_id: str
    actor_id: str
    retail: Decimal
    network: Decimal | None
    cost_class: str
    pending: bool
    corrected: bool = False

    def __post_init__(self) -> None:
        if self.pending and self.network is not None:
            raise ValueError("a pending cost is not an amount")
        if not self.pending and self.network is None:
            raise ValueError("a final cost is an amount")

    def as_json(self) -> dict[str, str | bool | None]:
        return {
            "tenant_id": self.tenant_id,
            "order_id": self.order_id,
            "actor_id": self.actor_id,
            "retail": str(self.retail),
            "network": None if self.network is None else str(self.network),
            "cost_class": self.cost_class,
            "pending": self.pending,
            "corrected": self.corrected,
        }


# A cost taken at a place in the feed: the line, and the position of the event it came from, or the place a resync
# read it at. The tenant's reader is the only writer of a line's cost (``Shop.apply_changes``).
Taken = tuple[InvoiceLine, int]

_INSERT = (
    "INSERT INTO invoice_lines (tenant_id, actor_id, order_id, retail, network, cost_class, pending, corrected,"
    " epoch, position) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
# A cost is taken only from later in the feed than the one the line holds: a later position in the same log, or
# another log, since a restored log counts its positions again (``epoch``). So an event read twice, or one older
# than what a resync read, changes nothing. The retail price is never written again.
_LATER = "(excluded.epoch IS NOT invoice_lines.epoch OR excluded.position > invoice_lines.position)"
_TAKE = (
    _INSERT + " ON CONFLICT(tenant_id, actor_id, order_id) DO UPDATE SET network = excluded.network,"
    " cost_class = excluded.cost_class, pending = excluded.pending, corrected = excluded.corrected,"
    " epoch = excluded.epoch, position = excluded.position WHERE " + _LATER
)
# The same, for a cost read in a resync that is not final: it changes a line the ledger holds, and opens none.
_TAKE_HELD = (
    "UPDATE invoice_lines SET network = ?, cost_class = ?, pending = ?, corrected = ?, epoch = ?, position = ?"
    " WHERE tenant_id = ? AND actor_id = ? AND order_id = ? AND (epoch IS NOT ? OR position < ?)"
)


class Ledger:
    """``orders`` and ``invoice_lines``, keyed by tenant, actor and order: an actor id is unique only inside its
    tenant. ``cursors`` holds each tenant's place in the events feed, with its epoch. ``path`` is this app's
    file, never the engine's."""

    def __init__(
        self,
        path: Path,
    ) -> None:
        self._path = path
        self._db = sqlite3.connect(path)
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS orders (
                tenant_id TEXT NOT NULL,
                actor_id TEXT NOT NULL,
                order_id TEXT NOT NULL,
                job_id TEXT NOT NULL UNIQUE,
                PRIMARY KEY (tenant_id, actor_id, order_id)
            );
            CREATE TABLE IF NOT EXISTS invoice_lines (
                tenant_id TEXT NOT NULL,
                actor_id TEXT NOT NULL,
                order_id TEXT NOT NULL,
                retail TEXT NOT NULL,
                network TEXT,
                cost_class TEXT NOT NULL,
                pending INTEGER NOT NULL,
                corrected INTEGER NOT NULL,
                epoch TEXT,
                position INTEGER NOT NULL,
                PRIMARY KEY (tenant_id, actor_id, order_id)
            );
            CREATE TABLE IF NOT EXISTS cursors (
                tenant_id TEXT PRIMARY KEY,
                cursor INTEGER NOT NULL,
                epoch TEXT
            );
            """
        )

    def close(self) -> None:
        self._db.close()

    def record_order(self, job_id: str, line: InvoiceLine) -> None:
        """The order's job and its pending line, in one transaction: a recorded order always has its line, also
        when its job never pays and no cost event comes. A repeat leaves a line it has as it is. The pending line
        holds no place in the feed, so any cost the reader takes replaces it."""
        with self._db:
            self._db.execute(
                "INSERT INTO orders (tenant_id, actor_id, order_id, job_id) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(tenant_id, actor_id, order_id) DO UPDATE SET job_id = excluded.job_id",
                (line.tenant_id, line.actor_id, line.order_id, job_id),
            )
            self._db.execute(_INSERT + " ON CONFLICT DO NOTHING", _values(line, None, 0))

    def order_of(self, job_id: str) -> tuple[str, str, str] | None:
        """``(tenant_id, actor_id, order_id)`` of the order ``job_id`` ran."""
        row = self._db.execute(
            "SELECT tenant_id, actor_id, order_id FROM orders WHERE job_id = ?", (job_id,)
        ).fetchone()
        return None if row is None else (str(row[0]), str(row[1]), str(row[2]))

    def cursor(self, tenant_id: str) -> tuple[int, str | None]:
        """Where the tenant's reader is in the feed, and the epoch of its log: ``(0, None)`` before its first page."""
        row = self._db.execute(
            "SELECT cursor, epoch FROM cursors WHERE tenant_id = ?", (tenant_id,)
        ).fetchone()
        return (0, None) if row is None else (int(row[0]), None if row[1] is None else str(row[1]))

    def apply(
        self,
        tenant_id: str,
        costs: Sequence[Taken],
        cursor: int,
        epoch: str | None,
        *,
        read_at: tuple[int, str | None] | None = None,
    ) -> int | None:
        """One page: the costs its events carry, and the tenant's cursor, in one transaction. Counts the lines
        written. ``read_at`` is the cursor and epoch the page was asked from: when the reader has moved on since
        (another call saved a page meanwhile), nothing is written and ``None`` is returned, so a late answer never
        takes the cursor back. ``None`` writes wherever the reader is."""
        with self._db:
            if not self._still_at(tenant_id, read_at):
                return None
            written = sum(self._take(line, epoch, position) for line, position in costs)
            self._save_cursor(tenant_id, cursor, epoch)
        return written

    def rebuild(
        self,
        tenant_id: str,
        read: Sequence[tuple[InvoiceLine, bool]],
        costs: Sequence[Taken],
        cursor: int,
        epoch: str,
        *,
        read_at: tuple[int, str | None] | None = None,
    ) -> int | None:
        """A resync of events.md, in one transaction. Each cost read (step 2) is taken at ``cursor``, the
        ``resume_after`` it reads up to: a final one opens a line the ledger lacks, and one that is not final only
        changes a line it holds. The events of jobs the list no longer has (step 3) are taken as a page's are, and
        the reader goes on from ``cursor`` with ``epoch`` (step 4). Counts the lines written; ``None``, with nothing
        written, when the reader moved on since ``read_at``."""
        with self._db:
            if not self._still_at(tenant_id, read_at):
                return None
            written = sum(self._take_read(line, final, epoch, cursor) for line, final in read)
            written += sum(self._take(line, epoch, position) for line, position in costs)
            self._save_cursor(tenant_id, cursor, epoch)
        return written

    def invoice(self, tenant_id: str, actor_id: str, order_id: str) -> InvoiceLine | None:
        row = self._db.execute(
            "SELECT retail, network, cost_class, pending, corrected FROM invoice_lines"
            " WHERE tenant_id = ? AND actor_id = ? AND order_id = ?",
            (tenant_id, actor_id, order_id),
        ).fetchone()
        if row is None:
            return None
        return InvoiceLine(
            tenant_id=tenant_id,
            order_id=order_id,
            actor_id=actor_id,
            retail=Decimal(row[0]),
            network=None if row[1] is None else Decimal(row[1]),
            cost_class=str(row[2]),
            pending=bool(row[3]),
            corrected=bool(row[4]),
        )

    def invoice_count(self) -> int:
        row = self._db.execute("SELECT COUNT(*) FROM invoice_lines").fetchone()
        return int(row[0])

    def _still_at(self, tenant_id: str, read_at: tuple[int, str | None] | None) -> bool:
        """Begins the write, holding SQLite's write lock (against another process too), and says whether the
        tenant's reader is still where it was read from."""
        self._db.execute("BEGIN IMMEDIATE")
        return read_at is None or self.cursor(tenant_id) == read_at

    def _take(self, line: InvoiceLine, epoch: str | None, position: int) -> bool:
        return self._db.execute(_TAKE, _values(line, epoch, position)).rowcount > 0

    def _take_read(self, line: InvoiceLine, final: bool, epoch: str, position: int) -> bool:
        if final:
            return self._take(line, epoch, position)
        cost = _values(line, epoch, position)[4:]  # network, cost_class, pending, corrected, epoch, position
        where = (line.tenant_id, line.actor_id, line.order_id, epoch, position)
        return self._db.execute(_TAKE_HELD, (*cost, *where)).rowcount > 0

    def _save_cursor(self, tenant_id: str, cursor: int, epoch: str | None) -> None:
        self._db.execute(
            "INSERT INTO cursors (tenant_id, cursor, epoch) VALUES (?, ?, ?)"
            " ON CONFLICT(tenant_id) DO UPDATE SET cursor = excluded.cursor, epoch = excluded.epoch",
            (tenant_id, cursor, epoch),
        )


def _values(line: InvoiceLine, epoch: str | None, position: int) -> tuple[str | int | None, ...]:
    return (
        line.tenant_id,
        line.actor_id,
        line.order_id,
        str(line.retail),
        None if line.network is None else str(line.network),
        line.cost_class,
        int(line.pending),
        int(line.corrected),
        epoch,
        position,
    )
