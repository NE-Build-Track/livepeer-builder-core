"""The whole schema of the engine's database.

Revision ID: 0100
Revises: none
Create Date: 2026-12-22

The first revision. A database starts here, empty: nothing made by a release before v0.4.3 is read or
converted, and there is no downgrade (docs/contracts/persistence.md#migrations). The next revision is 0101
and upgrades a database this one made. This script never changes once it is released: a later change to the
schema is a revision of its own.

It creates the tables of ``livepeer_builder/store/schema.py``, which says what each column holds, and the
event log's two rows: its counter, with the ``epoch`` that names this log, and its floor.
"""

from collections.abc import Sequence
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision: str = "0100"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # -- access keys and jobs --
    op.create_table(
        "lpb_access_keys",
        sa.Column("key_id", sa.String(64), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("actor_id", sa.String(200), nullable=False),
        sa.Column("tenant_id", sa.String(200), nullable=False),
        sa.Column("permissions", sa.JSON(), nullable=False),
        sa.Column("label", sa.String(200), server_default="", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("key_id"),
        sa.UniqueConstraint("token_hash"),
    )
    op.create_table(
        "lpb_jobs",
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("tenant_id", sa.String(200), nullable=False),
        sa.Column("actor_id", sa.String(200), nullable=False),
        sa.Column("operation_ref", sa.String(200), nullable=True),
        sa.Column("request_fingerprint", sa.String(64), nullable=True),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("app", sa.String(200), nullable=False),
        sa.Column("capability", sa.String(200), nullable=True),
        sa.Column("model", sa.String(200), nullable=True),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("failure", sa.JSON(), nullable=True),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("usage", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("evidence_version", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("retry_of", sa.String(36), nullable=True),
        sa.Column("superseded_by", sa.String(36), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claims", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("claims_given_back", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("cost_open", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "lpb_jobs_cost_open",
        "lpb_jobs",
        ["completed_at"],
        sqlite_where=sa.text("cost_open"),
        postgresql_where=sa.text("cost_open"),
    )
    op.create_index(
        "lpb_jobs_operation_ref",
        "lpb_jobs",
        ["tenant_id", "actor_id", "operation_ref"],
        unique=True,
        sqlite_where=sa.text("operation_ref IS NOT NULL AND superseded_by IS NULL"),
        postgresql_where=sa.text("operation_ref IS NOT NULL AND superseded_by IS NULL"),
    )
    op.create_index("lpb_jobs_owner_created", "lpb_jobs", ["tenant_id", "actor_id", "created_at"])
    op.create_index("lpb_jobs_state", "lpb_jobs", ["state"])
    op.create_table(
        "lpb_attempts",
        sa.Column("job_id", sa.String(36), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("runner_url", sa.Text(), nullable=True),
        sa.Column("orchestrator_url", sa.Text(), nullable=True),
        sa.Column("allocation_id", sa.String(200), nullable=True),
        sa.Column("payment_sent", sa.Boolean(), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("challenge_ms", sa.Integer(), nullable=True),
        sa.Column("signing_ms", sa.Integer(), nullable=True),
        sa.Column("response_ms", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(["job_id"], ["lpb_jobs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("job_id", "number"),
    )
    op.create_table(
        "lpb_payment_sessions",
        sa.Column("job_id", sa.String(36), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("manifest_id", sa.String(200), nullable=False),
        sa.Column("payment_session_id", sa.String(200), nullable=True),
        sa.Column("match_status", sa.String(16), nullable=False),
        sa.Column("payment_state", sa.String(16), server_default="paid", nullable=False),
        sa.Column("answered", sa.Integer(), nullable=True),
        sa.Column("unanswered", sa.Integer(), nullable=True),
        sa.Column("settled", sa.String(16), nullable=True),
        sa.ForeignKeyConstraint(
            ["job_id", "attempt_number"], ["lpb_attempts.job_id", "lpb_attempts.number"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("job_id", "attempt_number", "seq"),
    )
    op.create_index(
        "lpb_payment_sessions_session", "lpb_payment_sessions", ["payment_session_id"], unique=True
    )
    # -- allocations, people and secrets --
    op.create_table(
        "lpb_actors",
        sa.Column("tenant_id", sa.String(200), nullable=False),
        sa.Column("actor_id", sa.String(200), nullable=False),
        sa.Column("grant_id", sa.String(200), nullable=False),
        sa.Column("allocation_id", sa.String(200), nullable=False),
        sa.Column("api_key_id", sa.String(200), nullable=False),
        sa.Column("secret_ref", sa.Text(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("label", sa.String(200), server_default="", nullable=False),
        sa.Column("credential_custody", sa.String(16), server_default="secret_store", nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "actor_id"),
        sa.UniqueConstraint("allocation_id"),
    )
    op.create_table(
        "lpb_actor_sightings",
        sa.Column("tenant_id", sa.String(200), nullable=False),
        sa.Column("actor_id", sa.String(200), nullable=False),
        sa.Column("name", sa.String(200), server_default="", nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "actor_id"),
    )
    op.create_table(
        "lpb_secrets",
        sa.Column("ref", sa.String(64), nullable=False),
        sa.Column("ciphertext", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("ref"),
    )
    # -- the provider's usage and each job's cost --
    op.create_table(
        "lpb_usage_rows",
        sa.Column("id", sa.String(200), nullable=False),
        sa.Column("event_id", sa.String(200), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("manifest_id", sa.String(200), nullable=True),
        sa.Column("allocation_id", sa.String(200), nullable=True),
        sa.Column("payment_session_id", sa.String(200), nullable=True),
        sa.Column("request_id", sa.String(200), nullable=True),
        sa.Column("pipeline", sa.String(200), nullable=True),
        sa.Column("computed_fee_eth", sa.String(64), nullable=True),
        sa.Column("computed_fee_usd", sa.String(64), nullable=True),
        sa.Column("currency", sa.String(8), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("lpb_usage_rows_allocation", "lpb_usage_rows", ["allocation_id"])
    op.create_index("lpb_usage_rows_session", "lpb_usage_rows", ["payment_session_id"])
    op.create_table(
        "lpb_usage_set_aside",
        sa.Column("id", sa.String(200), nullable=False),
        sa.Column("reason", sa.String(64), nullable=False),
        sa.Column("computed_fee_eth", sa.String(64), nullable=True),
        sa.Column("computed_fee_usd", sa.String(64), nullable=True),
        sa.Column("set_aside_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("content", sa.String(2000), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "lpb_cost_cursor",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("resume_cursor", sa.Text(), nullable=True),
        sa.Column("filters", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "lpb_cost_projections",
        sa.Column("job_id", sa.String(36), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("fee_eth", sa.String(64), nullable=False),
        sa.Column("fee_usd", sa.String(64), nullable=True),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("attempts", sa.JSON(), server_default=sa.text("'[]'"), nullable=False),
        sa.Column("first_observed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("evidence_version", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("revision", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.ForeignKeyConstraint(["job_id"], ["lpb_jobs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("job_id"),
    )
    # -- the operation ledger --
    op.create_table(
        "lpb_operations",
        sa.Column("tenant_id", sa.String(200), nullable=False),
        sa.Column("actor_id", sa.String(200), nullable=False),
        sa.Column("operation_ref", sa.String(200), nullable=False),
        sa.Column("command", sa.String(32), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("fencing_token", sa.Integer(), nullable=False),
        sa.Column("context", sa.JSON(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("tenant_id", "actor_id", "operation_ref"),
    )
    # -- async jobs and sessions --
    op.create_table(
        "lpb_job_requests",
        sa.Column("job_id", sa.String(36), nullable=False),
        sa.Column("request", sa.JSON(), nullable=False),
        sa.Column("raw_body", sa.LargeBinary(), nullable=True),
        sa.Column("actor", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["job_id"], ["lpb_jobs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("job_id"),
    )
    op.create_table(
        "lpb_job_results",
        sa.Column("job_id", sa.String(36), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column("content_type", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["job_id"], ["lpb_jobs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("job_id"),
    )
    op.create_index("lpb_job_results_expires", "lpb_job_results", ["expires_at"])
    op.create_table(
        "lpb_sessions",
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("job_id", sa.String(36), nullable=False),
        sa.Column("tenant_id", sa.String(200), nullable=False),
        sa.Column("actor_id", sa.String(200), nullable=False),
        sa.Column("app", sa.String(200), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("ending", sa.String(16), nullable=True),
        sa.Column("max_duration_s", sa.Integer(), nullable=False),
        sa.Column("idle_timeout_s", sa.Integer(), nullable=False),
        sa.Column("keepalive_path", sa.Text(), nullable=True),
        sa.Column("relay", sa.String(16), server_default="verbatim", nullable=False),
        sa.Column("control_secret_ref", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["job_id"], ["lpb_jobs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("lpb_sessions_owner", "lpb_sessions", ["tenant_id", "actor_id", "created_at"])
    op.create_index("lpb_sessions_state", "lpb_sessions", ["state"])
    # -- the event log --
    op.create_table(
        "lpb_events",
        sa.Column("sequence", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("id", sa.String(200), nullable=False),
        sa.Column("type", sa.String(32), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("tenant_id", sa.String(200), nullable=False),
        sa.Column("actor_id", sa.String(200), nullable=False),
        sa.Column("job_id", sa.String(36), nullable=False),
        sa.Column("operation_ref", sa.String(200), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("sequence"),
        sa.UniqueConstraint("id"),
    )
    op.create_index("lpb_events_actor", "lpb_events", ["tenant_id", "actor_id", "sequence"])
    op.create_index("lpb_events_tenant", "lpb_events", ["tenant_id", "sequence"])
    log = op.create_table(
        "lpb_event_log",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("next_sequence", sa.BigInteger(), nullable=False),
        sa.Column("epoch", sa.String(36), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    floor = op.create_table(
        "lpb_event_floor",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("floor", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    # one row each: a write that finds no counter row fails, so no job is stored without its event
    op.bulk_insert(log, [{"id": 1, "next_sequence": 1, "epoch": str(uuid4())}])
    op.bulk_insert(floor, [{"id": 1, "floor": 0}])
    # -- what retention removed, and an operator's answers --
    op.create_table(
        "lpb_purged_fees",
        sa.Column("allocation_id", sa.String(200), nullable=False),
        sa.Column("fee_eth", sa.String(64), nullable=False),
        sa.Column("fee_usd", sa.String(64), nullable=True),
        sa.Column("row_count", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("allocation_id"),
    )
    op.create_table(
        "lpb_purged_usage",
        sa.Column("id", sa.String(200), nullable=False),
        sa.Column("payment_session_id", sa.String(200), nullable=True),
        sa.Column("counted", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("lpb_purged_usage_session", "lpb_purged_usage", ["payment_session_id"])
    op.create_table(
        "lpb_purged_sessions",
        sa.Column("id", sa.String(200), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "lpb_payment_answers",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("job_id", sa.String(36), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("answer", sa.String(16), nullable=False),
        sa.Column("payment_session_id", sa.String(200), nullable=True),
        sa.Column("answered_by", sa.String(200), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("lpb_payment_answers_job", "lpb_payment_answers", ["job_id"])
