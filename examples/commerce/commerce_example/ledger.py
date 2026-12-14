"""The fixture's own SQLite. It is not the engine's database."""

import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path


@dataclass(frozen=True)
class InvoiceLine:
    """Retail is the fixture's price. Network cost stays absent while it is pending, and only then."""

    tenant_id: str
    order_id: str
    actor_id: str
    retail: Decimal
    network: Decimal | None
    cost_class: str
    pending: bool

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
        }


class Ledger:
    """``orders`` and ``invoice_lines``, both keyed by tenant, actor and
    order: an actor id is unique only inside its tenant. ``path`` is this app's file, never the engine's. A job is settled once its order's line is final; until then each poll reads its cost again."""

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
                PRIMARY KEY (tenant_id, actor_id, order_id)
            );
            """
        )

    def close(self) -> None:
        self._db.close()

    def order_job(self, tenant_id: str, actor_id: str, order_id: str, job_id: str) -> None:
        self._db.execute(
            "INSERT INTO orders (tenant_id, actor_id, order_id, job_id) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(tenant_id, actor_id, order_id) DO UPDATE SET job_id = excluded.job_id",
            (tenant_id, actor_id, order_id, job_id),
        )
        self._db.commit()

    def unsettled_order(self, job_id: str) -> tuple[str, str, str] | None:
        """``(tenant_id, actor_id, order_id)`` of the order ``job_id`` ran, while its line is missing or pending."""
        row = self._db.execute(
            "SELECT o.tenant_id, o.actor_id, o.order_id FROM orders o LEFT JOIN invoice_lines l"
            " ON l.tenant_id = o.tenant_id AND l.actor_id = o.actor_id AND l.order_id = o.order_id"
            " WHERE o.job_id = ? AND (l.pending IS NULL OR l.pending = 1)",
            (job_id,),
        ).fetchone()
        return None if row is None else (str(row[0]), str(row[1]), str(row[2]))

    def write_invoice(self, line: InvoiceLine) -> None:
        self._db.execute(
            """
            INSERT INTO invoice_lines (tenant_id, actor_id, order_id, retail, network, cost_class, pending)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tenant_id, actor_id, order_id) DO UPDATE SET
                network = excluded.network,
                cost_class = excluded.cost_class,
                pending = excluded.pending
            """,
            (
                line.tenant_id,
                line.actor_id,
                line.order_id,
                str(line.retail),
                None if line.network is None else str(line.network),
                line.cost_class,
                int(line.pending),
            ),
        )
        self._db.commit()

    def invoice(self, tenant_id: str, actor_id: str, order_id: str) -> InvoiceLine | None:
        row = self._db.execute(
            "SELECT retail, network, cost_class, pending FROM invoice_lines"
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
        )

    def invoice_count(self) -> int:
        row = self._db.execute("SELECT COUNT(*) FROM invoice_lines").fetchone()
        return int(row[0])
