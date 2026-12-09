"""The fixture's own SQLite. It is not the engine's database."""

import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path


@dataclass(frozen=True)
class InvoiceLine:
    """Retail is the fixture's price. Network cost stays absent while the engine still says pending."""

    order_id: str
    actor_id: str
    retail: Decimal
    network: Decimal | None
    cost_class: str
    pending: bool

    def __post_init__(self) -> None:
        if self.pending and self.network is not None:
            raise ValueError("a pending cost is not an amount")

    def as_json(self) -> dict[str, str | bool | None]:
        return {
            "order_id": self.order_id,
            "actor_id": self.actor_id,
            "retail": str(self.retail),
            "network": None if self.network is None else str(self.network),
            "cost_class": self.cost_class,
            "pending": self.pending,
        }


class Ledger:
    """``orders``, ``invoice_lines`` and the change cursor. ``path`` is this app's file, never the engine's."""

    def __init__(
        self,
        path: Path,
    ) -> None:
        self._path = path
        self._db = sqlite3.connect(path)
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                actor_id TEXT NOT NULL,
                job_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS invoice_lines (
                order_id TEXT PRIMARY KEY,
                actor_id TEXT NOT NULL,
                retail TEXT NOT NULL,
                network TEXT,
                cost_class TEXT NOT NULL,
                pending INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS seen_jobs (
                job_id TEXT PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS cursor (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                job_id TEXT NOT NULL
            );
            """
        )

    def close(self) -> None:
        self._db.close()

    def order_job(self, order_id: str, actor_id: str, job_id: str) -> None:
        self._db.execute(
            "INSERT INTO orders (order_id, actor_id, job_id) VALUES (?, ?, ?)"
            " ON CONFLICT(order_id) DO UPDATE SET job_id = excluded.job_id",
            (order_id, actor_id, job_id),
        )
        self._db.commit()

    def job_id(self, order_id: str) -> str | None:
        row = self._db.execute("SELECT job_id FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        return None if row is None else str(row[0])

    def order_for_job(self, job_id: str) -> tuple[str, str] | None:
        row = self._db.execute("SELECT order_id, actor_id FROM orders WHERE job_id = ?", (job_id,)).fetchone()
        return None if row is None else (str(row[0]), str(row[1]))

    def write_invoice(self, line: InvoiceLine) -> None:
        self._db.execute(
            """
            INSERT INTO invoice_lines (order_id, actor_id, retail, network, cost_class, pending)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(order_id) DO UPDATE SET
                network = excluded.network,
                cost_class = excluded.cost_class,
                pending = excluded.pending
            """,
            (
                line.order_id,
                line.actor_id,
                str(line.retail),
                None if line.network is None else str(line.network),
                line.cost_class,
                int(line.pending),
            ),
        )
        self._db.commit()

    def invoice(self, order_id: str, actor_id: str) -> InvoiceLine | None:
        row = self._db.execute(
            "SELECT retail, network, cost_class, pending FROM invoice_lines WHERE order_id = ? AND actor_id = ?",
            (order_id, actor_id),
        ).fetchone()
        if row is None:
            return None
        network = None if row[1] is None else Decimal(row[1])
        return InvoiceLine(
            order_id=order_id,
            actor_id=actor_id,
            retail=Decimal(row[0]),
            network=network,
            cost_class=str(row[2]),
            pending=bool(row[3]),
        )

    def invoice_count(self) -> int:
        row = self._db.execute("SELECT COUNT(*) FROM invoice_lines").fetchone()
        return int(row[0])

    def mark_seen(self, job_id: str) -> bool:
        """True the first time ``job_id`` is applied. A repeat changes nothing."""
        cursor = self._db.execute("INSERT OR IGNORE INTO seen_jobs (job_id) VALUES (?)", (job_id,))
        self._db.execute(
            "INSERT INTO cursor (id, job_id) VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET job_id = excluded.job_id",
            (job_id,),
        )
        self._db.commit()
        return cursor.rowcount == 1

    def cursor(self) -> str | None:
        row = self._db.execute("SELECT job_id FROM cursor WHERE id = 1").fetchone()
        return None if row is None else str(row[0])
