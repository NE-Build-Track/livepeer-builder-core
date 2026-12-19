"""What retention removed from the books (ISS-35, D79 points 3 and 4).

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-15

A purge deletes jobs and cached usage rows, and the provider still reports their fees as spent. Three
tables keep what reconciliation and matching need of them (``store/purged.py``):

- ``lpb_purged_fees``: one row for each allocation, the running total of the fees removed.
- ``lpb_purged_usage``: the id of each usage row in that total, so a row cost sync reads again is not
  counted a second time.
- ``lpb_purged_keys``: each (allocation, manifest) that lost a ledger row or a log entry to a purge, which
  is never matched again, and the provider's session when it was a purged job's.

**The sync cursor is cleared, so the next cost sync reads the provider's ledger once from its first page.** An
earlier release deleted usage rows and kept no record of them. They are cached again: a kept job has all of
its rows, and the fees of a purged one are counted again, as unattributed. No stored cost is deleted. A
downgrade drops the three tables, and the fees they hold are then counted nowhere, as they were
at 0024.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "lpb_purged_fees",
        sa.Column("allocation_id", sa.String(200), primary_key=True),
        sa.Column("fee_eth", sa.String(64), nullable=False),
        sa.Column("fee_usd", sa.String(64), nullable=True),
        sa.Column("row_count", sa.BigInteger(), nullable=False),
    )
    op.create_table("lpb_purged_usage", sa.Column("id", sa.String(200), primary_key=True))
    op.create_table(
        "lpb_purged_keys",
        sa.Column("allocation_id", sa.String(200), primary_key=True),
        sa.Column("manifest_id", sa.String(200), primary_key=True),
        sa.Column("payment_session_id", sa.String(200), nullable=True),
    )
    op.create_index("lpb_purged_keys_session", "lpb_purged_keys", ["payment_session_id"])
    op.execute("UPDATE lpb_cost_cursor SET resume_cursor = NULL")


def downgrade() -> None:
    op.drop_table("lpb_purged_keys")
    op.drop_table("lpb_purged_usage")
    op.drop_table("lpb_purged_fees")
