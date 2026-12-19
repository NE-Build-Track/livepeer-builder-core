"""The event log (ISS-46, D75).

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-15

Adds ``lpb_events``, the two one-row tables beside it and ``lpb_cost_projections.revision``.

- ``lpb_event_log`` holds the next sequence number and the log's ``epoch``, and ``lpb_event_floor`` the
  highest sequence retention has deleted. Both rows are inserted here: a write that finds no counter row
  fails, so a job can never be stored without its event.
- ``revision`` counts the times a job's final cost was said. A cost that is final now was final before
  there was a log, so it starts at 1 with no event, and its next change is a correction. There is no
  backfill (D75 point 7): jobs stored before this revision get events for what happens to them from now on.

A downgrade drops the tables and the column. The release at 0023 writes no events, so an upgrade after it
starts a new log, with another epoch.
"""

from collections.abc import Sequence
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "lpb_events",
        sa.Column("sequence", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("id", sa.String(200), nullable=False, unique=True),
        sa.Column("type", sa.String(32), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("tenant_id", sa.String(200), nullable=False),
        sa.Column("actor_id", sa.String(200), nullable=False),
        sa.Column("job_id", sa.String(36), nullable=False),
        sa.Column("operation_ref", sa.String(200), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=False),
    )
    op.create_index("lpb_events_tenant", "lpb_events", ["tenant_id", "sequence"])
    op.create_index("lpb_events_actor", "lpb_events", ["tenant_id", "actor_id", "sequence"])
    log = op.create_table(
        "lpb_event_log",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("next_sequence", sa.BigInteger(), nullable=False),
        sa.Column("epoch", sa.String(36), nullable=False),
    )
    floor = op.create_table(
        "lpb_event_floor",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("floor", sa.BigInteger(), nullable=False),
    )
    op.bulk_insert(log, [{"id": 1, "next_sequence": 1, "epoch": str(uuid4())}])
    op.bulk_insert(floor, [{"id": 1, "floor": 0}])
    op.add_column(
        "lpb_cost_projections",
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.execute("UPDATE lpb_cost_projections SET revision = 1 WHERE status IN ('observed', 'corrected')")


def downgrade() -> None:
    op.drop_column("lpb_cost_projections", "revision")
    op.drop_table("lpb_event_floor")
    op.drop_table("lpb_event_log")
    op.drop_table("lpb_events")
