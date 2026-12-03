"""Persistent sessions (ISS-27, D70).

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-02

Adds ``lpb_sessions``: one row per session, whose job is the ``lpb_jobs`` row with mode ``session``. The
session's stop address is never in it (P2): ``control_secret_ref`` names the SecretStore entry that holds
it, for a stop after a restart, and is cleared when the session ends. The upgrade changes no row.

A downgrade drops the table. The release at 0019 reads a job's mode from a closed set without
``session``, so one session job left as it is would fail to load there, and with it every page of the job
list that holds it: the downgrade writes each such job's mode as ``immediate``. Its attempts, its payment
evidence and its cost are kept. A session job still ``running``, which the next start of this release
would have resolved, is resolved now: ``uncertain``, ``interrupted``, with a payment assumed, since that
release cannot read the attempt rows that would say.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INTERRUPTED = {
    "kind": "interrupted",
    "message": "the engine stopped while this job was running",
    "status_code": None,
    "body": None,
    "payment_sent": False,
    "reason": None,
}


def upgrade() -> None:
    op.create_table(
        "lpb_sessions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("job_id", sa.String(36), sa.ForeignKey("lpb_jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("tenant_id", sa.String(200), nullable=False),
        sa.Column("actor_id", sa.String(200), nullable=False),
        sa.Column("app", sa.String(200), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("ending", sa.String(16), nullable=True),
        sa.Column("max_duration_s", sa.Integer(), nullable=False),
        sa.Column("idle_timeout_s", sa.Integer(), nullable=False),
        sa.Column("keepalive_path", sa.Text(), nullable=True),
        sa.Column("relay", sa.String(16), nullable=False, server_default="verbatim"),
        sa.Column("control_secret_ref", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("lpb_sessions_owner", "lpb_sessions", ["tenant_id", "actor_id", "created_at"])
    op.create_index("lpb_sessions_state", "lpb_sessions", ["state"])


def downgrade() -> None:
    jobs = sa.table(
        "lpb_jobs",
        sa.column("mode", sa.String),
        sa.column("state", sa.String),
        sa.column("failure", sa.JSON),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("completed_at", sa.DateTime(timezone=True)),
    )
    session_jobs = jobs.c.mode == "session"
    # first: on SQLite this write opens the transaction the whole run is in
    op.execute(
        sa.update(jobs)
        .where(session_jobs, jobs.c.state == "running")
        .values(
            state="uncertain", failure=_INTERRUPTED | {"payment_sent": True}, completed_at=jobs.c.created_at
        )
    )
    op.execute(sa.update(jobs).where(session_jobs).values(mode="immediate"))
    op.drop_index("lpb_sessions_state", table_name="lpb_sessions")
    op.drop_index("lpb_sessions_owner", table_name="lpb_sessions")
    op.drop_table("lpb_sessions")
