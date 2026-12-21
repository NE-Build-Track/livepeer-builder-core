"""A job's charges are found by the id of the payment session they belong to (ISS-49, D88).

``lpb_payment_sessions``:

- ``answered`` and ``unanswered``: the session's signings, each of which is a charge or may be one. NULL is
  unknown.
- ``recorded``: false for every payment from before this revision, which has no counts, and no id unless the
  matching had found it. Such a payment has rules of its own (``services/cost_classes.py``).
- ``settled``: why no further charge is waited for.
- ``payment_session_id`` is unique: a charge belongs to one attempt. Matching never gave one id to two
  entries, so no database should hold a pair. If one does, nothing says which of the two is right, and a
  migration that refused would keep the engine from starting: both become ``ambiguous``, which is what
  matching called an id it could not place.

``lpb_jobs.cost_open``, with an index that holds only the jobs that have it: an ended job whose final cost is
not stored. Set here for every ended job with no final cost that stands, and the evidence of one whose cost
is ``pending`` goes up, so that the first sync works it out by the new rules.

``lpb_payment_answers``: what an operator said of a payment (``lpb costs settle``). The downgrade drops it:
the release before has no payment an operator settles.

``lpb_purged_sessions`` replaces ``lpb_purged_keys``: a purged job's payment sessions, by id. The indexes the
matching looked a manifest up with go.

The downgrade brings back the columns and tables of 0026. A purged key is brought back with the manifest of
its cached usage rows; one with none left is not, since nothing is left of it to match.

Revision ID: 0027
Revises: 0026
"""

import sqlalchemy as sa
from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None

_ID = sa.String(200)
_SESSION_INDEX = "lpb_payment_sessions_session"
_ENTRIES = sa.table(
    "lpb_payment_sessions",
    sa.column("job_id", sa.String),
    sa.column("payment_session_id", sa.String),
    sa.column("match_status", sa.String),
)
_JOBS = sa.table("lpb_jobs", sa.column("id", sa.String), sa.column("evidence_version", sa.Integer))


def upgrade() -> None:
    entries = "lpb_payment_sessions"
    op.add_column(entries, sa.Column("answered", sa.Integer(), nullable=True))
    op.add_column(entries, sa.Column("unanswered", sa.Integer(), nullable=True))
    # what is there is from before; what is written from now on is recorded
    op.add_column(entries, sa.Column("recorded", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column(entries, sa.Column("settled", sa.String(16), nullable=True))
    op.execute("UPDATE lpb_payment_sessions SET recorded = false")
    op.add_column("lpb_jobs", sa.Column("cost_open", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_index(
        "lpb_jobs_cost_open",
        "lpb_jobs",
        ["completed_at"],
        sqlite_where=sa.text("cost_open"),
        postgresql_where=sa.text("cost_open"),
    )
    _part_shared_ids()
    op.drop_index(_SESSION_INDEX, table_name=entries)
    op.create_index(_SESSION_INDEX, entries, ["payment_session_id"], unique=True)
    op.drop_index("lpb_payment_sessions_manifest", table_name=entries)
    op.drop_index("lpb_usage_rows_key", table_name="lpb_usage_rows")

    # the session of a usage row that is deleted from now on: an operator cannot give it to a payment
    op.add_column("lpb_purged_usage", sa.Column("payment_session_id", _ID, nullable=True))
    # whether the row's fee is in the purged total; not known of what was deleted before
    op.add_column("lpb_purged_usage", sa.Column("counted", sa.Boolean(), nullable=True))
    op.create_index("lpb_purged_usage_session", "lpb_purged_usage", ["payment_session_id"])
    op.create_table("lpb_purged_sessions", sa.Column("id", _ID, primary_key=True))
    op.execute(
        "INSERT INTO lpb_purged_sessions (id) SELECT DISTINCT payment_session_id FROM lpb_purged_keys "
        "WHERE payment_session_id IS NOT NULL"
    )
    # An allocation that lost a job or a row to a purge keeps a mark of it, at zero when it has no purged fee:
    # a key with no payment session leaves nothing else, and the downgrade has to know to refuse.
    op.execute(
        "INSERT INTO lpb_purged_fees (allocation_id, fee_eth, fee_usd, row_count) "
        "SELECT DISTINCT allocation_id, '0', '0', 0 FROM lpb_purged_keys "
        "WHERE allocation_id NOT IN (SELECT allocation_id FROM lpb_purged_fees)"
    )
    op.drop_table("lpb_purged_keys")
    op.create_table(
        "lpb_payment_answers",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("job_id", sa.String(36), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("answer", sa.String(16), nullable=False),
        sa.Column("payment_session_id", _ID, nullable=True),
        sa.Column("answered_by", _ID, nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("lpb_payment_answers_job", "lpb_payment_answers", ["job_id"])
    _open_costs()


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


def _open_costs() -> None:
    """The evidence goes up only where a stored cost would stand: one worked out by the old rules, or stored
    before 0004 with no attempts, which cost sync worked out again."""
    mine = "FROM lpb_cost_projections AS c WHERE c.job_id = lpb_jobs.id"
    stale = "(c.status = 'pending' OR (c.status <> 'none' AND json_array_length(c.attempts) = 0))"
    ended = "state IN ('succeeded', 'failed', 'uncertain')"
    op.execute(
        "UPDATE lpb_jobs SET evidence_version = evidence_version + 1 "  # noqa: S608
        f"WHERE {ended} AND EXISTS (SELECT 1 {mine} AND {stale} "
        "AND c.evidence_version >= lpb_jobs.evidence_version)"
    )
    op.execute(
        f"UPDATE lpb_jobs SET cost_open = true WHERE {ended} AND NOT EXISTS (SELECT 1 {mine} "  # noqa: S608
        "AND c.updated_at >= lpb_jobs.completed_at AND c.evidence_version >= lpb_jobs.evidence_version)"
    )


_PURGE_RECORDS = ("lpb_purged_sessions", "lpb_purged_usage", "lpb_purged_fees")


def _refuse_after_a_purge() -> None:
    """The release before would not match a manifest that had lost a row or a job to retention. This one
    keeps no such record, so none can be rebuilt, and that release could then bill a job for a charge that
    is in the purged total already. So a database that anything was ever purged from is not downgraded: it
    is restored from the backup taken before the upgrade. Asked before anything is changed."""
    config = op.get_context().config
    if config is not None and config.attributes.get("despite_purge"):  # ``migrate.downgrade``
        return
    conn = op.get_bind()
    held = [
        name
        for name in _PURGE_RECORDS
        if conn.execute(sa.select(sa.literal(1)).select_from(sa.table(name)).limit(1)).first()
    ]
    if held:
        raise RuntimeError(
            "this database cannot be downgraded below 0027: retention has purged jobs or usage rows from it "
            f"({', '.join(held)}), and revision 0026 needs records of that which 0027 does not keep. Restore "
            "the backup taken before the upgrade"
        )


def downgrade() -> None:
    _refuse_after_a_purge()
    # A cost here may stand by a rule the release before does not have: one that waits (a signing with no
    # answer, the five minutes), and one that is final though a payment has no match (a lost first answer is
    # ``uncertain`` at once here, and waits there). Its selector takes up only a cost whose evidence moved, so
    # each is marked for it to work out again, by its own rule.
    op.execute(
        "UPDATE lpb_jobs SET evidence_version = evidence_version + 1 WHERE id IN "
        "(SELECT job_id FROM lpb_cost_projections WHERE status = 'pending') OR id IN "
        "(SELECT job_id FROM lpb_payment_sessions WHERE payment_state <> 'unpaid' "
        "AND payment_session_id IS NULL)"
    )
    op.drop_table("lpb_payment_answers")
    op.create_table(
        "lpb_purged_keys",
        sa.Column("allocation_id", _ID, primary_key=True),
        sa.Column("manifest_id", _ID, primary_key=True),
        sa.Column("payment_session_id", _ID, nullable=True),
    )
    op.create_index("lpb_purged_keys_session", "lpb_purged_keys", ["payment_session_id"])
    op.execute(
        "INSERT INTO lpb_purged_keys (allocation_id, manifest_id, payment_session_id) "
        "SELECT allocation_id, manifest_id, MIN(payment_session_id) FROM lpb_usage_rows "
        "WHERE allocation_id IS NOT NULL AND manifest_id IS NOT NULL "
        "AND payment_session_id IN (SELECT id FROM lpb_purged_sessions) GROUP BY allocation_id, manifest_id"
    )
    op.drop_table("lpb_purged_sessions")
    op.drop_index("lpb_purged_usage_session", table_name="lpb_purged_usage")
    op.drop_column("lpb_purged_usage", "payment_session_id")
    op.drop_column("lpb_purged_usage", "counted")
    op.create_index("lpb_usage_rows_key", "lpb_usage_rows", ["allocation_id", "manifest_id"])
    op.create_index("lpb_payment_sessions_manifest", "lpb_payment_sessions", ["manifest_id"])
    op.drop_index(_SESSION_INDEX, table_name="lpb_payment_sessions")
    op.create_index(_SESSION_INDEX, "lpb_payment_sessions", ["payment_session_id"])
    op.drop_index("lpb_jobs_cost_open", table_name="lpb_jobs")
    op.drop_column("lpb_jobs", "cost_open")
    for name in ("settled", "recorded", "unanswered", "answered"):
        op.drop_column("lpb_payment_sessions", name)
