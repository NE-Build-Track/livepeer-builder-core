"""Each payment session has its provider's id, its count of signings, and a job says that its cost is open
(ISS-49).

- ``lpb_payment_sessions.answered`` and ``unanswered``: the session's signings, each of which is a charge or
  may be one. NULL is unknown: every payment from before this revision, and one whose engine stopped.
- ``payment_session_id`` is unique: a charge belongs to one attempt. Cost sync never gave one id to two
  entries, so no database should hold a pair. If one does, nothing says which of the two is right, and a
  migration that refused would keep the engine from starting: both become ``ambiguous``, which is what
  matching called an id it could not place.
- ``lpb_jobs.cost_open``, with an index that holds only the jobs that have it.

Revision ID: 0027
Revises: 0026
"""

import sqlalchemy as sa
from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None

_SESSION_INDEX = "lpb_payment_sessions_session"
_ENTRIES = sa.table(
    "lpb_payment_sessions",
    sa.column("job_id", sa.String),
    sa.column("payment_session_id", sa.String),
    sa.column("match_status", sa.String),
)
_JOBS = sa.table("lpb_jobs", sa.column("id", sa.String), sa.column("evidence_version", sa.Integer))


def upgrade() -> None:
    op.add_column("lpb_payment_sessions", sa.Column("answered", sa.Integer(), nullable=True))
    op.add_column("lpb_payment_sessions", sa.Column("unanswered", sa.Integer(), nullable=True))
    op.add_column("lpb_jobs", sa.Column("cost_open", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_index(
        "lpb_jobs_cost_open",
        "lpb_jobs",
        ["completed_at"],
        sqlite_where=sa.text("cost_open"),
        postgresql_where=sa.text("cost_open"),
    )
    _part_shared_ids()
    op.drop_index(_SESSION_INDEX, table_name="lpb_payment_sessions")
    op.create_index(_SESSION_INDEX, "lpb_payment_sessions", ["payment_session_id"], unique=True)


def _part_shared_ids() -> None:
    conn = op.get_bind()
    entry = _ENTRIES.c
    shared = (
        sa.select(entry.payment_session_id)
        .where(entry.payment_session_id.is_not(None))
        .group_by(entry.payment_session_id)
        .having(sa.func.count() > 1)
    )
    for session_id in list(conn.execute(shared).scalars()):
        mine = entry.payment_session_id == session_id
        jobs = list(conn.execute(sa.select(entry.job_id).where(mine).distinct()).scalars())
        conn.execute(
            sa.update(_ENTRIES).where(mine).values(match_status="ambiguous", payment_session_id=None)
        )
        conn.execute(
            sa.update(_JOBS).where(_JOBS.c.id.in_(jobs)).values(evidence_version=_JOBS.c.evidence_version + 1)
        )


def downgrade() -> None:
    op.drop_index(_SESSION_INDEX, table_name="lpb_payment_sessions")
    op.create_index(_SESSION_INDEX, "lpb_payment_sessions", ["payment_session_id"])
    op.drop_index("lpb_jobs_cost_open", table_name="lpb_jobs")
    op.drop_column("lpb_jobs", "cost_open")
    op.drop_column("lpb_payment_sessions", "unanswered")
    op.drop_column("lpb_payment_sessions", "answered")
