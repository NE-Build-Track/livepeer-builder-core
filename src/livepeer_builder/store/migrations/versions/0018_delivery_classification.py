"""Save each charged attempt's execution class and the tenant's final-delivery authority.

Revision ID: 0018
Revises: 0017
"""

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Recompute classified charges on the next sync; any frozen or settled batch keeps its reference.
    op.execute("DELETE FROM lpb_cost_projections WHERE job_id IN (SELECT job_id FROM lpb_delivery_requests)")
    op.add_column("lpb_delivery_charges", sa.Column("cost_class", sa.String(24)))
    # Existing enrollments used application confirmation. New enrollments explicitly store their mode.
    op.add_column(
        "lpb_delivery_requests",
        sa.Column("application_confirmation", sa.Boolean, nullable=False, server_default=sa.text("true")),
    )


def downgrade() -> None:
    op.execute("DELETE FROM lpb_jobs WHERE 1 = 0")
    op.drop_column("lpb_delivery_requests", "application_confirmation")
    op.drop_column("lpb_delivery_charges", "cost_class")
