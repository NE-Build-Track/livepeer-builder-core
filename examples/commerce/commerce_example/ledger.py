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
    "INSERT INTO invoice_lines (tenant_id, actor_id, order_id, retail, network, cost_class, pending, corrected,"
    " revision, epoch, version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)"
)
# A cost event written over a line; the retail price is never written again. Its revision counts only in the log
# it came from (``epoch``): a restored log issues the same revisions again, so an event of another log always
# replaces the line, and one of the same log only when it is newer (review of #342). ``version`` counts the
# writes to the line, for a resync that must not write over one made since it began.
_NEWER = (
    _INSERT + " ON CONFLICT(tenant_id, actor_id, order_id) DO UPDATE SET network = excluded.network,"
    " cost_class = excluded.cost_class, pending = excluded.pending, corrected = excluded.corrected,"
    " revision = excluded.revision, epoch = excluded.epoch, version = invoice_lines.version + 1"
    " WHERE excluded.epoch IS NOT invoice_lines.epoch OR excluded.revision > invoice_lines.revision"
)
# A cost read in a resync, written over a line only when nobody wrote the line since the resync began.
_REREAD = (
    "UPDATE invoice_lines SET network = ?, cost_class = ?, pending = ?, corrected = ?, revision = ?, epoch = ?,"
    " version = version + 1 WHERE tenant_id = ? AND actor_id = ? AND order_id = ? AND version = ?"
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
                epoch TEXT,
                version INTEGER NOT NULL,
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
            self._db.execute(_INSERT + " ON CONFLICT DO NOTHING", _values(line, None))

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
            written = sum(self._newer(line, epoch) for line in costs)
            self._save_cursor(tenant_id, actor_id, cursor, epoch, tenant_wide)
        return written

    def versions(self, tenant_id: str, actor_id: str | None) -> dict[tuple[str, str], int]:
        """How often each line of a reader's scope was written, by actor and order: one actor's lines, or the
        tenant's for ``actor_id`` None. A resync takes them before it reads, and gives them to ``rebuild``."""
        if actor_id is None:
            rows = self._db.execute(
                "SELECT actor_id, order_id, version FROM invoice_lines WHERE tenant_id = ?", (tenant_id,)
            )
        else:
            rows = self._db.execute(
                "SELECT actor_id, order_id, version FROM invoice_lines WHERE tenant_id = ? AND actor_id = ?",
                (tenant_id, actor_id),
            )
        return {(str(actor), str(order)): int(version) for actor, order, version in rows}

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
        versions: dict[tuple[str, str], int] | None = None,
    ) -> int | None:
        """A resync, in one transaction. A line's revision counts only in its own log, so a restored log's events
        replace it (step 1). ``versions`` are the lines' write counts taken before the costs were read: a line
        another reader wrote since keeps what it holds, which is newer than the read (review of #342). Without
        them a line is written as it stands. ``tenant_wide`` keeps the cursor of a reader whose feed holds every
        actor's events, an admin's or an auditor's. As ``apply``, nothing is written and ``None`` is returned when
        the reader moved on since ``read_at``. Each line read replaces the one held; when its cost is final (the ``bool``) it
        is written where the ledger has none, as a cost event's is (step 2). The events of jobs no longer
        listed apply as a page's do (step 3), and the reader goes on from ``cursor`` (step 4). Counts the
        lines written."""
        with self._db:
            if not self._still_at(tenant_id, actor_id, read_at, tenant_wide):
                return None
            written = sum(self._reread(line, final, epoch, versions) for line, final in read)
            written += sum(self._newer(line, epoch) for line in costs)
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

    def _newer(self, line: InvoiceLine, epoch: str | None) -> bool:
        return self._db.execute(_NEWER, _values(line, epoch)).rowcount > 0

    def _reread(
        self, line: InvoiceLine, final: bool, epoch: str, versions: dict[tuple[str, str], int] | None
    ) -> bool:
        """A cost read in a resync. A final one is written where the ledger had no line; any one replaces a line
        nobody wrote since ``versions`` were taken."""
        key = (line.actor_id, line.order_id)
        if versions is None:
            row = self._db.execute(
                "SELECT version FROM invoice_lines WHERE tenant_id = ? AND actor_id = ? AND order_id = ?",
                (line.tenant_id, *key),
            ).fetchone()
            expected = None if row is None else int(row[0])
        else:
            expected = versions.get(key)
        if expected is None:
            if not final:
                return False
            return self._db.execute(_INSERT + " ON CONFLICT DO NOTHING", _values(line, epoch)).rowcount > 0
        cost = _values(line, epoch)[4:]  # network, cost_class, pending, corrected, revision, epoch
        where = (line.tenant_id, line.actor_id, line.order_id, expected)
        return self._db.execute(_REREAD, (*cost, *where)).rowcount > 0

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


def _values(line: InvoiceLine, epoch: str | None) -> tuple[str | int | None, ...]:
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
        epoch,
    )
