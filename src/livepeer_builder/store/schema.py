"""Engine-owned tables (prefix ``lpb_``), vendor-neutral across SQLite and PostgreSQL.

Conventions (docs/contracts/persistence.md):
- Money and fees are exact decimal strings, summed in Python. Never floats.
- Timestamps are timezone-aware UTC (``UTCDateTime`` restores the zone SQLite drops).
- Lists live in child tables when they are queried (payment sessions), JSON otherwise.
- Every change to this file needs an Alembic migration; tests/store/test_migrations.py checks drift.
"""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Dialect,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    Text,
    false,
    text,
    true,
)
from sqlalchemy.types import TypeDecorator

from livepeer_builder.contracts.costs import SET_ASIDE_RAW_LIMIT
from livepeer_builder.utils import utc


class UTCDateTime(TypeDecorator[datetime]):
    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        del dialect
        return None if value is None else utc(value)

    def process_result_value(self, value: Any, dialect: Dialect) -> datetime | None:
        del dialect
        return None if value is None else utc(value)


metadata = MetaData()
ID = 200  # length for opaque external identifiers
AMOUNT = 64  # length for decimal strings

# -- 0001: access and execution records --------------------------------------------------------------

access_keys = Table(
    "lpb_access_keys",
    metadata,
    Column("key_id", String(64), primary_key=True),
    Column("token_hash", String(64), nullable=False, unique=True),
    Column("kind", String(32), nullable=False),  # a credential kind; 32 since 0014: clearinghouse_admin
    Column("actor_id", String(ID), nullable=False),
    Column("tenant_id", String(ID), nullable=False),
    Column("permissions", JSON, nullable=False),
    Column("label", String(ID), nullable=False, server_default=""),
    Column("created_at", UTCDateTime, nullable=False),
    Column("revoked_at", UTCDateTime, nullable=True),
)

jobs = Table(
    "lpb_jobs",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("tenant_id", String(ID), nullable=False),
    Column("actor_id", String(ID), nullable=False),
    Column("operation_ref", String(ID), nullable=True),
    Column("request_fingerprint", String(64), nullable=True),
    Column("mode", String(16), nullable=False),
    Column("app", String(ID), nullable=False),
    Column("capability", String(ID), nullable=True),
    Column("model", String(ID), nullable=True),
    Column("state", String(16), nullable=False),
    Column("failure", JSON, nullable=True),
    Column("result", JSON, nullable=True),
    Column("usage", JSON, nullable=True),
    Column("created_at", UTCDateTime, nullable=False),
    Column("completed_at", UTCDateTime, nullable=True),
    Column("evidence_version", Integer, nullable=False, server_default=text("0")),  # +1 per evidence change
    # 0009 (D57): a job re-dispatched under its reference after it never reached a runner
    Column("retry_of", String(36), nullable=True),  # the failed job this one retries
    Column("superseded_by", String(36), nullable=True),  # the job that retried this one
    # 0016 (ISS-26): an async job's claim by a worker
    Column("started_at", UTCDateTime, nullable=True),  # when it was claimed; None while it is queued
    # Times a worker claimed it, which is also the number of its latest claim: it only ever grows.
    Column("claims", Integer, nullable=False, server_default=text("0")),
    # How many of those claims were given back by a job that only had to wait: not counted toward the three
    Column("claims_given_back", Integer, nullable=False, server_default=text("0")),
    # 0027 (ISS-49): the job has ended and its final cost is not stored yet
    Column("cost_open", Boolean, nullable=False, server_default=false()),
)
Index(  # the job holding a reference is the one not superseded; superseded ones keep theirs for history
    "lpb_jobs_operation_ref",
    jobs.c.tenant_id,
    jobs.c.actor_id,
    jobs.c.operation_ref,
    unique=True,
    sqlite_where=text("operation_ref IS NOT NULL AND superseded_by IS NULL"),
    postgresql_where=text("operation_ref IS NOT NULL AND superseded_by IS NULL"),
)
Index("lpb_jobs_owner_created", jobs.c.tenant_id, jobs.c.actor_id, jobs.c.created_at)
Index("lpb_jobs_state", jobs.c.state)
Index(  # 0027: the jobs whose cost is open, however long the history
    "lpb_jobs_cost_open",
    jobs.c.completed_at,
    sqlite_where=text("cost_open"),
    postgresql_where=text("cost_open"),
)

JOB_ID = "lpb_jobs.id"  # what every table of a job's own rows points at, and goes with

attempts = Table(
    "lpb_attempts",
    metadata,
    Column("job_id", String(36), ForeignKey(JOB_ID, ondelete="CASCADE"), primary_key=True),
    Column("number", Integer, primary_key=True),
    Column("runner_url", Text, nullable=True),
    Column("orchestrator_url", Text, nullable=True),
    Column("allocation_id", String(ID), nullable=True),
    Column("payment_sent", Boolean, nullable=False),
    Column("outcome", String(16), nullable=False),
    Column("status_code", Integer, nullable=True),
    Column("started_at", UTCDateTime, nullable=False),
    Column("ended_at", UTCDateTime, nullable=True),
    Column("challenge_ms", Integer, nullable=True),
    Column("signing_ms", Integer, nullable=True),
    Column("response_ms", Integer, nullable=True),
)

payment_sessions = Table(
    "lpb_payment_sessions",
    metadata,
    Column("job_id", String(36), primary_key=True),
    Column("attempt_number", Integer, primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("manifest_id", String(ID), nullable=False),
    Column("payment_session_id", String(ID), nullable=True),
    Column("match_status", String(16), nullable=False),
    Column("payment_state", String(16), nullable=False, server_default="paid"),  # D54
    # 0027 (ISS-49): the session's signings, each of which is a charge, or may be one. NULL is unknown.
    Column("answered", Integer, nullable=True),
    Column("unanswered", Integer, nullable=True),
    # 0027: false for a payment from before the engine recorded ids and counts, which has rules of its own
    Column("recorded", Boolean, nullable=False, server_default=true()),
    # 0027: why no further charge is waited for: "waited" or "written_off". NULL: what is stored decides
    Column("settled", String(16), nullable=True),
    ForeignKeyConstraint(
        ["job_id", "attempt_number"], ["lpb_attempts.job_id", "lpb_attempts.number"], ondelete="CASCADE"
    ),
)
Index("lpb_payment_sessions_session", payment_sessions.c.payment_session_id, unique=True)  # unique: 0027

# -- 0002: payments and cost projections --------------------------------------------------------------

actors = Table(
    "lpb_actors",
    metadata,
    Column("tenant_id", String(ID), primary_key=True),
    Column("actor_id", String(ID), primary_key=True),
    Column("grant_id", String(ID), nullable=False),
    Column("allocation_id", String(ID), nullable=False, unique=True),
    Column("api_key_id", String(ID), nullable=False),
    # A SecretRef, never the key itself. Opaque text of any length since 0013 (#115): a vault's path.
    Column("secret_ref", Text, nullable=False),
    Column("currency", String(3), nullable=False),
    Column("status", String(16), nullable=False),
    Column("created_at", UTCDateTime, nullable=False),
    Column("updated_at", UTCDateTime, nullable=False),
    Column("label", String(ID), nullable=False, server_default=""),  # readable beside an opaque actor_id
    # Who holds the credential secret_ref names (0015): the configured store, or the work engine.
    Column("credential_custody", String(16), nullable=False, server_default="secret_store"),
)

# People an identity provider signed in as actors, before or after an allocation (#52, D48).
actor_sightings = Table(
    "lpb_actor_sightings",
    metadata,
    Column("tenant_id", String(ID), primary_key=True),
    Column("actor_id", String(ID), primary_key=True),
    Column("name", String(ID), nullable=False, server_default=""),
    Column("first_seen_at", UTCDateTime, nullable=False),
    Column("last_seen_at", UTCDateTime, nullable=False),
)

secrets = Table(
    "lpb_secrets",
    metadata,
    Column("ref", String(64), primary_key=True),
    Column("ciphertext", Text, nullable=False),  # Fernet token; the key lives outside the database
    Column("created_at", UTCDateTime, nullable=False),
)

usage_rows = Table(
    "lpb_usage_rows",
    metadata,
    Column("id", String(ID), primary_key=True),
    Column("event_id", String(ID), nullable=True),
    Column("status", String(16), nullable=False),
    Column("manifest_id", String(ID), nullable=True),
    Column("allocation_id", String(ID), nullable=True),
    Column("payment_session_id", String(ID), nullable=True),
    Column("request_id", String(ID), nullable=True),
    Column("pipeline", String(ID), nullable=True),
    Column("computed_fee_eth", String(AMOUNT), nullable=True),
    Column("computed_fee_usd", String(AMOUNT), nullable=True),
    Column("currency", String(8), nullable=True),
    Column("created_at", UTCDateTime, nullable=False),
    Column("synced_at", UTCDateTime, nullable=False),
)
Index("lpb_usage_rows_allocation", usage_rows.c.allocation_id)
Index("lpb_usage_rows_session", usage_rows.c.payment_session_id)

cost_cursor = Table(
    "lpb_cost_cursor",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),  # always 1
    Column("resume_cursor", Text, nullable=True),
    Column("filters", JSON, nullable=False),
)

cost_projections = Table(
    "lpb_cost_projections",
    metadata,
    Column("job_id", String(36), ForeignKey(JOB_ID, ondelete="CASCADE"), primary_key=True),
    Column("status", String(16), nullable=False),
    Column("fee_eth", String(AMOUNT), nullable=False),
    Column("fee_usd", String(AMOUNT), nullable=True),
    Column("row_count", Integer, nullable=False),
    Column("attempts", JSON, nullable=False, server_default=text("'[]'")),
    Column("first_observed_at", UTCDateTime, nullable=True),
    Column("updated_at", UTCDateTime, nullable=False),
    Column("evidence_version", Integer, nullable=False, server_default=text("0")),  # the job's, when computed
    # 0024: how many times this cost was said final, and the last cost event's: 0 until the first
    Column("revision", Integer, nullable=False, server_default=text("0")),
)

# -- 0010: the operation ledger (D57, ISS-11) ----------------------------------------------------------

# One repeat-safe admin command per caller scope and reference: the primary key is the unique
# constraint the reference is stored under. Never a secret in context or result.
operations = Table(
    "lpb_operations",
    metadata,
    Column("tenant_id", String(ID), primary_key=True),
    Column("actor_id", String(ID), primary_key=True),
    Column("operation_ref", String(ID), primary_key=True),
    Column("command", String(32), nullable=False),
    Column("fingerprint", String(64), nullable=False),
    Column("state", String(16), nullable=False),  # started -> done
    Column("fencing_token", Integer, nullable=False),  # +1 per resume; every later write checks it
    Column("context", JSON, nullable=False),
    Column("result", JSON, nullable=True),
    Column("started_at", UTCDateTime, nullable=False),
    Column("completed_at", UTCDateTime, nullable=True),
)

# -- 0012: usage rows cost sync set aside (#114, C13) ----------------------------------------------------

# A provider usage row the sync could not read or store, left out of every cost: its id, why, the fee it
# stated and what it held (``lpb costs verify`` names it). No purge.
usage_set_aside = Table(
    "lpb_usage_set_aside",
    metadata,
    # the provider's row id; "sha256:" and a digest of the content when it has none this column can keep
    Column("id", String(ID), primary_key=True),
    Column("reason", String(64), nullable=False),
    Column("computed_fee_eth", String(AMOUNT), nullable=True),
    Column("computed_fee_usd", String(AMOUNT), nullable=True),
    Column("set_aside_at", UTCDateTime, nullable=False),
    # 0026: up to 2000 characters of the row as received; null for a record from before that revision
    Column("content", String(SET_ASIDE_RAW_LIMIT), nullable=True),
)

# -- 0016: async jobs (D69, ISS-26) -----------------------------------------------------------------------

# What a queued job runs with: its request, and the actor it was authorized for at submit. Kept only
# while the job waits or runs: the transaction that ends the job deletes the row. Not encrypted.
job_requests = Table(
    "lpb_job_requests",
    metadata,
    Column("job_id", String(36), ForeignKey(JOB_ID, ondelete="CASCADE"), primary_key=True),
    Column("request", JSON, nullable=False),  # the JobRequest without its raw body
    Column("raw_body", LargeBinary, nullable=True),
    Column("actor", JSON, nullable=False),  # who it runs as: never a credential, never a display name
)

# The bytes a succeeded async job returned, written in the transaction that ends the job. They expire
# before the job does (LPB_RETENTION_RESULTS_DAYS); the job keeps its ResultRef. Not encrypted.
job_results = Table(
    "lpb_job_results",
    metadata,
    Column("job_id", String(36), ForeignKey(JOB_ID, ondelete="CASCADE"), primary_key=True),
    Column("content", LargeBinary, nullable=False),
    Column("content_type", Text, nullable=False),
    Column("size_bytes", Integer, nullable=False),
    Column("sha256", String(64), nullable=False),
    Column("expires_at", UTCDateTime, nullable=True),  # None: kept until the job is purged
)
Index("lpb_job_results_expires", job_results.c.expires_at)

# -- 0020: persistent sessions (ISS-27, D70) -------------------------------------------------------------
# ``relay`` (0021) is how the session's relayed WebSocket carries its start and end.

# One row per session; its job is the job row with mode "session". ``control_secret_ref`` names the
# SecretStore entry that holds the session's stop address (P2: never on a record), for a stop after a
# restart, and is cleared when the session ends.
sessions = Table(
    "lpb_sessions",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("job_id", String(36), ForeignKey(JOB_ID, ondelete="CASCADE"), nullable=False),
    Column("tenant_id", String(ID), nullable=False),
    Column("actor_id", String(ID), nullable=False),
    Column("app", String(ID), nullable=False),
    Column("state", String(16), nullable=False),
    Column("ending", String(16), nullable=True),
    Column("max_duration_s", Integer, nullable=False),
    Column("idle_timeout_s", Integer, nullable=False),
    Column("keepalive_path", Text, nullable=True),
    Column("relay", String(16), nullable=False, server_default="verbatim"),
    Column("control_secret_ref", Text, nullable=True),
    Column("created_at", UTCDateTime, nullable=False),
    Column("opened_at", UTCDateTime, nullable=True),
    Column("closed_at", UTCDateTime, nullable=True),
)
Index("lpb_sessions_owner", sessions.c.tenant_id, sessions.c.actor_id, sessions.c.created_at)
Index("lpb_sessions_state", sessions.c.state)

# -- 0024: the event log (ISS-46, D75) --------------------------------------------------------------------

# One row per change to a job, its usage or its final cost, written in the change's own transaction
# (store/events.py) and never updated. No foreign key on ``job_id``: an event outlives its job.
events = Table(
    "lpb_events",
    metadata,
    Column(
        "sequence", BigInteger, primary_key=True, autoincrement=False
    ),  # from lpb_event_log, not an identity
    Column("id", String(ID), nullable=False, unique=True),
    Column("type", String(32), nullable=False),
    Column("schema_version", Integer, nullable=False),
    Column("occurred_at", UTCDateTime, nullable=False),
    Column("tenant_id", String(ID), nullable=False),
    Column("actor_id", String(ID), nullable=False),
    Column("job_id", String(36), nullable=False),
    Column("operation_ref", String(ID), nullable=True),
    Column("payload", JSON, nullable=False),
)
Index("lpb_events_tenant", events.c.tenant_id, events.c.sequence)
Index("lpb_events_actor", events.c.tenant_id, events.c.actor_id, events.c.sequence)

# One row each, which the migration inserts. ``epoch`` names this log: a restored database is another one.
event_log = Table(
    "lpb_event_log",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("next_sequence", BigInteger, nullable=False),
    Column("epoch", String(36), nullable=False),
)
# Apart from the counter, so deleting old events never makes a writer wait.
event_floor = Table(
    "lpb_event_floor",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("floor", BigInteger, nullable=False),  # the highest sequence deleted; 0: none was
)

# -- 0025: what retention removed from the books (ISS-35, D79) ---------------------------------------------
# Written by a purge, in the transaction of each chunk it deletes (store/purged.py). Never purged.

# The running total of the fees of deleted usage rows, for each allocation.
purged_fees = Table(
    "lpb_purged_fees",
    metadata,
    Column("allocation_id", String(ID), primary_key=True),
    Column("fee_eth", String(AMOUNT), nullable=False),
    Column("fee_usd", String(AMOUNT), nullable=True),  # null once any of them had no USD price
    Column("row_count", BigInteger, nullable=False),
)
# The provider's id of each deleted usage row: one that is cached again is in the total already.
# Its payment session too (0027; unknown for a row deleted before): an operator cannot give it to a payment.
purged_usage = Table(
    "lpb_purged_usage",
    metadata,
    Column("id", String(ID), primary_key=True),
    Column("payment_session_id", String(ID), nullable=True),
    # Whether its fee is in the purged total: an applied row's is, a quarantined one's is not. ``null`` for a
    # row deleted before 0027, until the provider's usage says (``lpb costs settle``).
    Column("counted", Boolean, nullable=True),
)
Index("lpb_purged_usage_session", purged_usage.c.payment_session_id)
# The payment sessions of purged jobs (0027; since 0025 under their manifests): their charges, still cached or
# still to come, are those jobs' fees.
purged_sessions = Table("lpb_purged_sessions", metadata, Column("id", String(ID), primary_key=True))

# -- 0027: what an operator said of a payment (ISS-49, D88) -----------------------------------------------
# Kept for good, also after the payment's job is purged: who settled a cost by hand, how and why.
payment_answers = Table(
    "lpb_payment_answers",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("job_id", String(36), nullable=False),
    Column("attempt_number", Integer, nullable=False),
    Column("seq", Integer, nullable=False),
    Column("answer", String(16), nullable=False),  # "payment_session" or "written_off"
    Column("payment_session_id", String(ID), nullable=True),
    Column("answered_by", String(ID), nullable=False),
    Column("reason", Text, nullable=False),
    Column("answered_at", UTCDateTime, nullable=False),
)
Index("lpb_payment_answers_job", payment_answers.c.job_id)

VERSION_TABLE = "lpb_alembic_version"
