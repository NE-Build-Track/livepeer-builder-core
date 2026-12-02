"""Persistent sessions (D70, ISS-27).

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-02

``lpb_sessions`` holds one row per persistent session, keyed by the session's job, whose ``mode`` is the
new value ``session``: its state, its limits, how it ended, and ``control_ref``, the name of the secret
that holds the session's stop address while it may be open. No runner address is stored in the table.
The upgrade adds the table and changes no existing row.

**The downgrade rewrites what the earlier release cannot read.** Revision 0017's contracts hold
``mode`` to ``immediate`` or ``async``, and a job that fails to load fails every page of the job list
that holds it. A session's job becomes ``immediate``, the mode of one paid call whose caller waited,
which is what 0017 would have made of the reserve. A session job still ``running`` stays running, and
0017's start resolves it as it resolves any job a restart left running: ``uncertain`` when it may have
paid. Its stop address is not used by 0017; the secret stays in the secret store until it is purged
with the actor's secrets. Then the table is dropped.

A run is one transaction, in both directions, as revision 0016's is: the downgrade starts with the
``UPDATE`` that rewrites the mode.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ID = 200  # store.schema.ID, stated here as every revision since 0013 states what it needs


def upgrade() -> None:
    op.execute(sa.text("DELETE FROM lpb_jobs WHERE 1 = 0"))  # opens SQLite's transaction before the DDL
    op.create_table(
        "lpb_sessions",
        sa.Column(
            "job_id", sa.String(36), sa.ForeignKey("lpb_jobs.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("tenant_id", sa.String(_ID), nullable=False),
        sa.Column("actor_id", sa.String(_ID), nullable=False),
        sa.Column("app", sa.String(_ID), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("ending", sa.String(32), nullable=True),
        sa.Column("max_duration_s", sa.Integer(), nullable=False),
        sa.Column("idle_timeout_s", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("control_ref", sa.Text(), nullable=True),
    )
    op.create_index("lpb_sessions_owner_created", "lpb_sessions", ["tenant_id", "actor_id", "created_at"])
    op.create_index("lpb_sessions_state", "lpb_sessions", ["state"])


def downgrade() -> None:
    jobs = sa.table("lpb_jobs", sa.column("mode", sa.String))
    op.execute(sa.update(jobs).where(jobs.c.mode == "session").values(mode="immediate"))
    op.drop_index("lpb_sessions_state", table_name="lpb_sessions")
    op.drop_index("lpb_sessions_owner_created", table_name="lpb_sessions")
    op.drop_table("lpb_sessions")
