"""The fixture's own SQLite. It is not the engine's database."""

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path


@dataclass(frozen=True)
class InvoiceLine:
    """Retail is the fixture's price. Network cost stays absent while it is pending, and only then.

    ``corrected`` says the network cost replaced an earlier final one. ``revision`` is the ``r{n}`` of the
    cost event the line was last written from, and 0 when it was written from a read, which carries none.
    """

    tenant_id: str
    order_id: str
    actor_id: str
    retail: Decimal
    network: Decimal | None
    cost_class: str
    pending: bool
    corrected: bool = False
    revision: int = 0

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


_INSERT = (
    "INSERT INTO invoice_lines"
    " (tenant_id, actor_id, order_id, retail, network, cost_class, pending, corrected, revision)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
# A cost written over a line: the retail price is never written again.
_REPLACE = (
    _INSERT + " ON CONFLICT(tenant_id, actor_id, order_id) DO UPDATE SET network = excluded.network,"
    " cost_class = excluded.cost_class, pending = excluded.pending, corrected = excluded.corrected,"
    " revision = excluded.revision"
)
_NEWER = _REPLACE + " WHERE excluded.revision > invoice_lines.revision"
_UPDATE = (
    "UPDATE invoice_lines SET network = ?, cost_class = ?, pending = ?, corrected = ?, revision = ?"
    " WHERE tenant_id = ? AND actor_id = ? AND order_id = ?"
)


class Ledger:
    """``orders`` and ``invoice_lines``, both keyed by tenant, actor and order: an actor id is unique only
    inside its tenant. ``cursors`` holds each reader's place in the events feed, with its epoch. ``path`` is
    this app's file, never the engine's."""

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
                revision INTEGER NOT NULL,
                PRIMARY KEY (tenant_id, actor_id, order_id)
            );
            CREATE TABLE IF NOT EXISTS cursors (
                tenant_id TEXT NOT NULL,
                actor_id TEXT NOT NULL,
                scope TEXT NOT NULL,
                cursor INTEGER NOT NULL,
                epoch TEXT,
                PRIMARY KEY (tenant_id, actor_id, scope)
            );
            """
        )

    def close(self) -> None:
        self._db.close()

    def record_order(self, job_id: str, line: InvoiceLine) -> None:
        """The order's job and its line, in one transaction: a recorded order always has its line, also when its
        job never pays and no cost event comes (review of #342). A repeat leaves a line it has as it is."""
        with self._db:
            self._db.execute(
                "INSERT INTO orders (tenant_id, actor_id, order_id, job_id) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(tenant_id, actor_id, order_id) DO UPDATE SET job_id = excluded.job_id",
                (line.tenant_id, line.actor_id, line.order_id, job_id),
            )
            self._db.execute(_INSERT + " ON CONFLICT DO NOTHING", _values(line))

    def order_of(self, job_id: str) -> tuple[str, str, str] | None:
        """``(tenant_id, actor_id, order_id)`` of the order ``job_id`` ran."""
        row = self._db.execute(
            "SELECT tenant_id, actor_id, order_id FROM orders WHERE job_id = ?", (job_id,)
        ).fetchone()
        return None if row is None else (str(row[0]), str(row[1]), str(row[2]))

    def cursor(self, tenant_id: str, actor_id: str, *, tenant_wide: bool = False) -> tuple[int, str | None]:
        """Where this reader is in the feed, and the epoch of its log: ``(0, None)`` before its first page. A
        reader's place is kept for its scope too: one actor read as an admin or an auditor (``tenant_wide``)
        reads the whole tenant's events, a feed of its own, and never takes up its own-events place (#342)."""
        row = self._db.execute(
            "SELECT cursor, epoch FROM cursors WHERE tenant_id = ? AND actor_id = ? AND scope = ?",
            (tenant_id, actor_id, _scope(tenant_wide)),
        ).fetchone()
        return (0, None) if row is None else (int(row[0]), None if row[1] is None else str(row[1]))

    def apply(
        self,
        tenant_id: str,
        actor_id: str,
        costs: Sequence[InvoiceLine],
        cursor: int,
        epoch: str | None,
        *,
        tenant_wide: bool = False,
        read_at: tuple[int, str | None] | None = None,
    ) -> int | None:
        """One page: the lines its cost events write, and the reader's cursor, in one transaction. A line takes
        an event's cost only when its revision is newer, so a repeat changes nothing. Counts the lines written.

        ``read_at`` is the cursor and epoch the page was asked from. When the reader has moved on since (another
        call saved a page meanwhile), nothing is written and ``None`` is returned: the page is read again from
        where the reader is, and a late answer never takes its cursor back (review of #342)."""
        with self._db:
            if not self._still_at(tenant_id, actor_id, read_at, tenant_wide):
                return None
            written = sum(self._newer(line) for line in costs)
            self._save_cursor(tenant_id, actor_id, cursor, epoch, tenant_wide)
        return written

    def rebuild(
        self,
        tenant_id: str,
        actor_id: str,
        read: Sequence[tuple[InvoiceLine, bool]],
        costs: Sequence[InvoiceLine],
        cursor: int,
        epoch: str,
        *,
        tenant_wide: bool = False,
        read_at: tuple[int, str | None] | None = None,
    ) -> int | None:
        """A resync, in one transaction. The lines of the reader's scope forget their revisions: a restored log
        issues them again (step 1). That scope is the reader's own lines, or every line of the tenant for a
        reader whose feed holds every actor's events (``tenant_wide``: an admin or an auditor, review of #342).
        As ``apply``, nothing is written and ``None`` is returned when the reader moved on since ``read_at``. Each line read replaces the one held; when its cost is final (the ``bool``) it
        is written where the ledger has none, as a cost event's is (step 2). The events of jobs no longer
        listed apply as a page's do (step 3), and the reader goes on from ``cursor`` (step 4). Counts the
        lines written."""
        with self._db:
            if not self._still_at(tenant_id, actor_id, read_at, tenant_wide):
                return None
            if tenant_wide:
                self._db.execute("UPDATE invoice_lines SET revision = 0 WHERE tenant_id = ?", (tenant_id,))
            else:
                self._db.execute(
                    "UPDATE invoice_lines SET revision = 0 WHERE tenant_id = ? AND actor_id = ?",
                    (tenant_id, actor_id),
                )
            written = sum(self._replace(line, final) for line, final in read)
            written += sum(self._newer(line) for line in costs)
            self._save_cursor(tenant_id, actor_id, cursor, epoch, tenant_wide)
        return written

    def invoice(self, tenant_id: str, actor_id: str, order_id: str) -> InvoiceLine | None:
        row = self._db.execute(
            "SELECT retail, network, cost_class, pending, corrected, revision FROM invoice_lines"
            " WHERE tenant_id = ? AND actor_id = ? AND order_id = ?",
            (tenant_id, actor_id, order_id),
        ).fetchone()
        if row is None:
            return None
        network = None if row[1] is None else Decimal(row[1])
        return InvoiceLine(
            tenant_id=tenant_id,
            order_id=order_id,
            actor_id=actor_id,
            retail=Decimal(row[0]),
            network=network,
            cost_class=str(row[2]),
            pending=bool(row[3]),
            corrected=bool(row[4]),
            revision=int(row[5]),
        )

    def invoice_count(self) -> int:
        row = self._db.execute("SELECT COUNT(*) FROM invoice_lines").fetchone()
        return int(row[0])

    def _still_at(
        self, tenant_id: str, actor_id: str, read_at: tuple[int, str | None] | None, tenant_wide: bool
    ) -> bool:
        """Begins the write, holding SQLite's write lock (another process too), and says whether the reader is
        still where it was read from. ``None`` writes whatever the reader's place."""
        self._db.execute("BEGIN IMMEDIATE")
        return read_at is None or self.cursor(tenant_id, actor_id, tenant_wide=tenant_wide) == read_at

    def _newer(self, line: InvoiceLine) -> bool:
        return self._db.execute(_NEWER, _values(line)).rowcount > 0

    def _replace(self, line: InvoiceLine, final: bool) -> bool:
        if final:
            return self._db.execute(_REPLACE, _values(line)).rowcount > 0
        cost = _values(line)[4:]  # network, cost_class, pending, corrected, revision
        return self._db.execute(_UPDATE, (*cost, line.tenant_id, line.actor_id, line.order_id)).rowcount > 0

    def _save_cursor(
        self, tenant_id: str, actor_id: str, cursor: int, epoch: str | None, tenant_wide: bool
    ) -> None:
        self._db.execute(
            "INSERT INTO cursors (tenant_id, actor_id, scope, cursor, epoch) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(tenant_id, actor_id, scope) DO UPDATE SET cursor = excluded.cursor,"
            " epoch = excluded.epoch",
            (tenant_id, actor_id, _scope(tenant_wide), cursor, epoch),
        )


def _scope(tenant_wide: bool) -> str:
    return "tenant" if tenant_wide else "own"


def _values(line: InvoiceLine) -> tuple[str | int | None, ...]:
    return (
        line.tenant_id,
        line.actor_id,
        line.order_id,
        str(line.retail),
        None if line.network is None else str(line.network),
        line.cost_class,
        int(line.pending),
        int(line.corrected),
        line.revision,
    )
