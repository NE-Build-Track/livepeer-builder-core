"""An index on a usage row's key (A4).

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-08

Adds ``lpb_usage_rows_key`` on (``allocation_id``, ``manifest_id``), the key cost sync matches a usage row
to a session-log entry on. Every sync looks each unmatched and ambiguous key up again, inside its write
transaction, and the only index there was on ``allocation_id`` alone. No table, no column and no row
changes. The index is built over the rows already stored, and writes to ``lpb_usage_rows`` wait while it
is built. A downgrade drops it.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("lpb_usage_rows_key", "lpb_usage_rows", ["allocation_id", "manifest_id"])


def downgrade() -> None:
    op.drop_index("lpb_usage_rows_key", table_name="lpb_usage_rows")
