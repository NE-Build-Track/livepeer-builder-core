"""Tenant delivery decisions and replayable allocation credit batches.

Revision ID: 0017
Revises: 0016
"""

import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DELETE FROM lpb_jobs WHERE 1 = 0")
    op.create_table(
        "lpb_delivery_requests",
        sa.Column("job_id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(200), nullable=False),
        sa.Column("actor_id", sa.String(200), nullable=False),
        sa.Column("streamed", sa.Boolean, nullable=False),
    )
    op.create_table(
        "lpb_delivery_windows",
        sa.Column("job_id", sa.String(36), primary_key=True),
        sa.Column("window", sa.String(200), primary_key=True),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("outcome", sa.String(12), nullable=True),
    )
    op.create_table(
        "lpb_delivery_charges",
        sa.Column("usage_id", sa.String(200), primary_key=True),
        sa.Column("job_id", sa.String(36), nullable=False),
        sa.Column("window", sa.String(200), nullable=False),
        sa.Column("allocation_id", sa.String(200), nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("fee_usd", sa.String(64)),
        sa.Column("fee_eth", sa.String(64)),
        sa.Column("batch", sa.String(36)),
    )
    op.create_index("lpb_delivery_pending", "lpb_delivery_charges", ["allocation_id", "batch"])
    op.create_table(
        "lpb_credit_accounts",
        sa.Column("allocation_id", sa.String(200), primary_key=True),
        sa.Column("watermark", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("credited_at", sa.DateTime(timezone=True)),
        sa.Column("batch", sa.String(36)),
        sa.Column("amount", sa.String(64)),
        sa.Column("currency", sa.String(3)),
        sa.Column("authorized", sa.Boolean, nullable=False, server_default=sa.text("false")),
    )


def downgrade() -> None:
    op.execute("DELETE FROM lpb_jobs WHERE 1 = 0")
    op.drop_table("lpb_credit_accounts")
    op.drop_table("lpb_delivery_charges")
    op.drop_table("lpb_delivery_windows")
    op.drop_table("lpb_delivery_requests")
