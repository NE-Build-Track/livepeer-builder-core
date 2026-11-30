"""Name the persisted confirmation policy for the tenant's required delivery mark.

Revision ID: 0019
Revises: 0018
"""

from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DELETE FROM lpb_jobs WHERE 1 = 0")
    op.alter_column(
        "lpb_delivery_requests", "application_confirmation", new_column_name="requires_delivery_mark"
    )


def downgrade() -> None:
    op.execute("DELETE FROM lpb_jobs WHERE 1 = 0")
    op.alter_column(
        "lpb_delivery_requests", "requires_delivery_mark", new_column_name="application_confirmation"
    )
