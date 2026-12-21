# Persistence contract

**Ticket:** ISS-06 · **Decision:** D5 · **Code:** `store/` · **Schema:**
[generated/db-schema.md](../generated/db-schema.md)

## Store

`EngineStore` (in `protocols/`) is the only persistence interface services see. Its optional
`maintenance` (`StoreMaintenance`: `purge`, `schema_revision`) is the store's housekeeping; `None`
means no purge and no reported schema revision. `SqlStore`
implements it with SQLAlchemy Core (async) for **SQLite (default)** and **PostgreSQL (optional,
`[postgres]` extra)**. Both run the same store test suite in CI.

- **Tables** are prefixed `lpb_`, so they can share a database with application tables.
  Applications never write them.
- **Money and fees** are exact decimal strings, summed in Python.
- **Every change to a job, its usage or its final cost writes an event** (`lpb_events`, ISS-46, migration
  0024), in the same transaction and as its last write, so neither is ever there without the other. The
  number comes from the one row of `lpb_event_log`, whose lock is held until the commit: events become
  visible in the order of their numbers. Event-writing transactions therefore wait for each other for the
  length of a commit. `lpb_events.job_id` has no foreign key: an event outlives its job.
- **SQLite 3.35 or newer** (March 2021), for `UPDATE ... RETURNING`.
- **Timestamps** are UTC. Lists that are queried (payment sessions) live in child tables.
- **Payment keys** are not stored. `lpb_actors.secret_ref` holds a `SecretRef`: opaque text of any
  length, in an unbounded `text` column (migration 0013, #115; it was `varchar(200)`, which PostgreSQL
  enforced after the provider key was funded), so a supplied secret store may return a long path. A
  reference with a NUL or a lone surrogate is never written: the engine checks it where the store
  returns it ([payments.md](payments.md#allotment), #158). The
  encrypted-database `SecretStore` keeps Fernet ciphertext in `lpb_secrets`, with the key outside the
  database.
- **Who holds a payment key** is `lpb_actors.credential_custody` (migration 0015, #166), beside the
  `secret_ref` it describes. `secret_store`: the configured `SecretStore` issued the reference, and
  resolves and deletes it. `work_engine`: a standalone clearinghouse handed the key to the enterprise's
  engine once and kept none, and the reference is a receipt that no store resolves. The column is never
  derived from the reference's text ([payments.md](payments.md#payment-keys)).
- **An async job's request and result** (ISS-26, migration 0016). `lpb_jobs` is the queue: an async
  job waits there `queued`, and `started_at`, `claims` and `claims_given_back` record a worker's
  claim. `claims` after a claim is that claim's number: `claim_job` answers with it, and the writes
  the worker makes for the job afterwards (`start_attempt`, `requeue_unstarted`, `finish_job`,
  `finish_job_with_result`, each with `claim=`) apply only while the job is `running` with that
  count, in the same statement or transaction. A worker that lost the job to a requeue or to another
  writer's end therefore writes nothing, and is told so. **`claims` only ever grows, so a claim's
  number is issued once**: no later claim of the job has the number of an earlier one, whatever
  became of that one. A claim given back for a job that only has to wait
  (`requeue_unstarted(..., counted=False)`) adds one to `claims_given_back` and leaves `claims` as
  it is. The three claims a job has are the ones that were not given back
  (`claims - claims_given_back`), so waiting never uses them up ([engine.md](engine.md#running)). A
  write that names no claim, an immediate job's or a stream's, is guarded by the job's state alone,
  as before. `lpb_job_requests`
  holds what a queued job will run with: its request (a raw body as its bytes) and the actor it was
  authorized for (id, tenant, permissions, credential kind and attributes; never the credential's
  provenance or a display name). The transaction that ends the job deletes the row. `lpb_job_results`
  holds the answer of a succeeded async job, its content type, size and SHA-256, and when it expires,
  written in the transaction that ends the job. **Neither table is encrypted by the engine** (D69
  (5)): a request or an answer may hold anything the caller or the runner put in it, a URL that grants
  access included, so protect the database, its backups and its replicas as you would those requests
  and answers themselves. How long each is kept is under [Retention](#retention); the worst case for
  stored requests is `LPB_ASYNC_MAX_QUEUED` requests at the request limit, about 16 GiB at the defaults.
- **Default URL:** `sqlite+aiosqlite:///./livepeer-builder.db`. There is no silent in-memory store.
- **Optional store protocols.** A store may also implement these; the engine asks with `isinstance`
  and falls back for a supplied store that does not. `SqlStore` implements all of them.

  | Protocol | Adds | Without it |
  | --- | --- | --- |
  | `UsageSetAsideRepo` (#114, C13) | the record of usage rows cost sync left out | the row is left out and logged once per process ([payments.md](payments.md#cost-classification)) |
  | `AllocationCostSnapshot` (#115, C9), on the cost snapshot | `attempt_allocations`: which allocation paid each attempt, so reconciliation counts one allocation at a time | reconciliation counts every attempt of the actor against the current allocation, as before, and knows no earlier allocation ([payments.md](payments.md#cost-classification)) |
  | `PurgedFeesSnapshot` (ISS-35), on the cost snapshot | `purged_fees`: the fees of one allocation that retention removed from the books | a reconciliation's `purged` is `null`, and an allocation the store purged jobs or usage rows of no longer balances ([Retention](#retention)) |
  | `UsageOnceRepo` (#115, C20) | `set_usage_once`: a job's usage is written only where it has none and is `succeeded`, in one statement | the engine checks the job it read and calls `set_usage` (unconditional); two usage reports at the same moment can still both succeed ([engine.md](engine.md#measured-usage)) |
  | `ActorByAllocation` (A12) | `actor_by_allocation`: the actor of a tenant that holds one allocation, one row by the allocation id's unique index | an engine that uses a payment clearinghouse finds the actor whose allowance it reads among every actor of the tenant (`list_actors`) ([payments.md](payments.md#the-remote-adapters)) |
  | `ActorCommandRepo` (#115, C4) | `set_actor_status`, `set_actor_key`: each admin command writes only its own actor columns, with its condition in the statement | the engine reads the actor again, checks the condition itself and saves the whole row with `save_actor`; two commands on one actor at the same moment can still overwrite each other ([payments.md](payments.md#allotment)) |

  The engine asks for `PendingCostReads` and `PendingCostSnapshot` (costs pending too long), `EventRepo`
  ([events.md](events.md)) and `SessionRepo` ([engine.md](engine.md#persistent-sessions)) the same way.

  `ActorCommandRepo` has a third write, `allot_actor`, and its key write takes the key the rotation
  began from (`only_from`). A rotation writes only over that key, and allotment writes its row only
  where the actor has none or still has the revoked row it read. A store has all three writes or is
  treated as having none.

  Since #166 the key write also takes `credential_custody`, a keyword the engine always passes, and
  writes it with `api_key_id` and `secret_ref` in the one statement. Every store keeps
  `ActorAllocation.credential_custody` with the rest of the actor it saves and returns: a store that
  drops it reads every key back as `secret_store`, the field's default.

## Migrations

Alembic migrations are **package data** (`store/migrations/`), so an installed wheel migrates exactly
like a source checkout. Version table: `lpb_alembic_version`.

**Downgrades are not supported (D89).** The way back from an upgrade is the backup taken before it
([below](#backup-and-restore)). `lpb` has no downgrade command. `migrate.downgrade` is a function for tests
and development: what the notes below say a downgrade does is what that function does, and no path an
operator is promised. Two of them are known to lose or misread data (review of #106): one below 0015
drops `credential_custody`, and the guard of one below 0014 does not see a tenant onboarded with API keys
off. Until M5 is released a deployment starts on an empty database; when the M4 work is done the revisions
become one script for a new database, and the downgrade functions and these notes go.

- **Apply:** `lpb migrate`. Settings `auto_migrate=true` (the default) also migrate on start.
- **Refuse a mismatch:** with `auto_migrate=false`, `BuilderEngine.start()` compares the store's
  revision with the package head before anything else and raises `RuntimeError` on any mismatch,
  behind or ahead (#112, C8). The message names both revisions and the database that was checked, by
  its URL with the password hidden: `lpb migrate` migrates `LPB_DATABASE_URL`, and a supplied SQL
  store may be another database. For a database behind this package it says to run `lpb migrate`
  with `LPB_DATABASE_URL` pointing at that database. For a revision this package does not know, it
  says another release migrated the database and that release should be started: `lpb migrate`
  from this package cannot change it. Otherwise the engine would start
  ready, pay a runner, then fail to record. It checks at start only: a replica already running keeps
  running while another one migrates. Revisions 0017 and 0027 are not applied that way: every process of
  the earlier release is stopped first (below). Only the packaged migrations are checked: a supplied store whose
  `maintenance` is its own reports revisions of its own schema and is not compared, and neither is one
  with no `maintenance`. A wrapper that keeps the SQL store's `maintenance` is still checked.
- **Check:** `lpb revision` (exit code 2 when the database is not at the package's revision, behind or ahead).
- **A run is one transaction** (#158), on SQLite and on PostgreSQL, up and down: the tables, columns
  and rows it changes are committed with the revision it reaches, across every revision it goes
  through, or not at all. A run that dies after any statement leaves the database as it was, at the
  revision it had, and the next `lpb migrate` starts again from there. PostgreSQL does that by itself.
  SQLite's driver opens a transaction only at the first row a run writes, so the migration environment
  opens it (`BEGIN IMMEDIATE`) before it reads the revision
  (`tests/store/test_interrupted_migrations.py` kills each revision's step, up and down, after each
  of its statements). That takes SQLite's one write lock for the run: a second migrate at the same
  moment waits for the first, as long as the 5 s busy timeout, and goes on from the revision it
  wrote. A database already at the revision asked for is only read, so an engine that starts on a
  migrated database takes no lock. Nothing else is run then, so the revision is not read again outside
  the lock, where a downgrade committed in between would have been migrated without it.
- **A SQLite database that an interrupted run of an earlier release left half-migrated** is not
  repaired. Those releases committed a migration's `CREATE TABLE` and `ALTER TABLE` statements one by
  one on SQLite, so a run that died could leave tables or columns of the next revision under the old
  one: 0011's `challenge_ms`, `signing_ms` and `response_ms` on `lpb_attempts` at revision 0010, or
  `_alembic_tmp_lpb_attempts`, the copy its step down makes. `lpb migrate` fails on such a database
  with the name that is in its way ("duplicate column name: challenge_ms", "table
  _alembic_tmp_lpb_attempts already exists") and changes nothing. Restore the backup taken before the
  upgrade, or drop what the dead run left and migrate again: `ALTER TABLE lpb_attempts DROP COLUMN
  challenge_ms` for each column it added (SQLite 3.35 or later), `DROP TABLE
  _alembic_tmp_lpb_attempts` for the copy. Neither holds anything: the release that writes those
  columns never started on that database, and the copy's rows were rolled back with the run. Drop a
  copy only while the table it copies is there.
- **A copy an interrupted 0013 left** is the one leftover a migration removes itself. 0013 copies the
  actors into `_alembic_tmp_lpb_actors` on SQLite, and drops a copy an earlier run left when it
  starts, up or down, and only while `lpb_actors` itself exists, so the next `lpb migrate` goes
  through (#115).
- **0014, the domain-language names (#163):** it renames the tenant column to `tenant_id` in the
  five tables that have it, in place; the kind of every stored admin key, to `clearinghouse_admin`,
  with `lpb_access_keys.kind` grown to 32 characters to hold it; three of the ledger's commands; and
  the same names inside the result each ledger record holds. The names are listed under
  [Upgrading to the domain-language names](index.md#upgrading-to-the-domain-language-names). Every row
  is kept, and a downgrade puts the old names back. A downgrade refuses, changing nothing, while a key
  of a kind 0013 does not have is stored, active or revoked: `tenant_admin` (#165 added it with no
  revision). 0013 reads no such key, and `admin` would make a tenant's admin the deployment's, so restore
  the backup taken before the upgrade. The run is one transaction on SQLite and on PostgreSQL: one that
  dies before its commit changes nothing (`tests/store/test_domain_language_names.py`).
- **0015, credential custody (#166):** it adds `lpb_actors.credential_custody` (16 characters, not
  null) and changes nothing else. Every existing row becomes `secret_store`, whatever its `secret_ref`
  reads: each was written through the configured store, and a supplied store may issue any handle. A
  downgrade drops the column and keeps every row
  (`tests/store/test_credential_custody_migration.py`). No revision creates `lpb_payment_keys`: the
  migration that did was never released, and it is deleted, not undone by a later revision (Mike, 23
  November 2026). A database that ran it is recreated, and the revision check does not find it. The
  withdrawn migration was numbered 0015 too, so a database that stopped there records 0015 as a sound
  one does: `lpb migrate` takes it on to the head and the engine starts without a refusal, yet it has
  `lpb_payment_keys` and no `lpb_actors.credential_custody`. Look at the tables, not the revision: a
  database that has `lpb_payment_keys` is recreated. One that also ran the withdrawn 0016, which
  dropped that table again, records 0016, the number async jobs have now (below): `lpb migrate` takes it
  on to the head as it would a sound one, and the engine then starts without a refusal, yet it has no
  `lpb_actors.credential_custody` and neither of the async jobs' tables. It is recreated too. A
  database at 0014 or earlier has neither the table nor the column, and is migrated as usual.
- **0016, async jobs (ISS-26):** it adds `lpb_jobs.started_at`, `lpb_jobs.claims` and
  `lpb_jobs.claims_given_back` (both counts 0 for every job already stored) and the tables
  `lpb_job_requests` and `lpb_job_results`, and changes no existing row. A downgrade drops both
  tables and the three columns. A job still `queued` then could never run, since its request goes
  with its table and the earlier release has no worker: the downgrade ends it `failed`,
  `interrupted`, so its `operation_ref` may run again. Stored results are deleted; the jobs keep
  their record.

  The downgrade also rewrites each kept job's `result` and `failure` into what the release at 0015
  reads. That release refuses an unknown field or value, so a job left as this one wrote it would
  fail to load there, with every page of `GET /v1/jobs` that holds it:

  | Written since 0016 | After the downgrade | Why |
  | --- | --- | --- |
  | `ResultRef.expires_at`, on every reference, an immediate job's too | Removed | 0015 has no such field |
  | `ResultRef.location` of a stored result | `null`; `storage` stays `stored` | The bytes went with their table, and 0015 answers the path with 501. The reference still says the engine kept the result, and its type, size and hash. A later upgrade reads it as a result that expired (410) |
  | Failure kind `result_not_stored` | `runner_error`; the message, `payment_sent` and the job's reference are kept | The kind this release gives a paid answer it could not store when the finishing write failed. The message says the answer was over the size the engine stores |
  | Failure reason `cancelled` | `null`; the kind stays `abandoned` and the message ("cancelled before it ran") is kept | 0015 allows a reason only on a payment failure. `abandoned` is the caller giving the job up |

  Nothing else a job of this release holds is new to 0015: `mode="async"` and the state `queued`
  were in its contracts already. The run is one transaction on SQLite and on PostgreSQL, in both
  directions, so a run that dies changes no table, no column and no document
  (`tests/store/test_async_migration.py`).
- **0017, usage fees set aside (#158):** it adds no table and no column. It deletes from
  `lpb_usage_rows` every row with a fee a new row may not have (a `computed_fee_eth` or
  `computed_fee_usd` whose digits written out with no exponent are more than 64 characters, such as
  `9E+999999`), whatever the row's status, records each in `lpb_usage_set_aside` unless a record for
  its id is there, and deletes from `lpb_cost_projections` the projection of each job that had a
  payment session matched to such an `applied` row. It then deletes every projection that holds
  such a fee itself, in its own `fee_eth` or `fee_usd` or in the fees of an attempt inside
  `attempts`, judged in Python from the JSON as the driver decodes it: usage retention deletes usage
  rows and leaves projections, so one can hold the fee with no row left to find it by. Two such
  applied rows, or two such projections, could not be added, and every cost read that summed them
  answered 500; after the migration each of those reads answers
  ([payments.md](payments.md#rows-an-earlier-release-stored)). A job whose usage rows retention
  deleted cannot be computed again: with its projection deleted it reads `pending`, with no fee. Each
  deleted row and projection is logged at WARNING with all it held (`costs.usage_set_aside`,
  `costs.projection_removed`), in the message itself, which is what `lpb migrate` prints on standard error:
  the table keeps a row's id, reason and fees and not its content, so that output is the content's only
  copy. Every other row is kept as it is. The migration states the rule itself, as each one states what it
  needs, and `tests/store/test_usage_fee_migration.py` fails when it and `contracts.costs.storable_fee` give
  different answers. Usage rows, and then projections, are read 500 at a time by id and judged in Python, so
  the run takes one pass over each of the two tables. The run is one transaction on SQLite and on
  PostgreSQL: one that dies before its commit changes nothing, and has logged rows it did not remove. A
  downgrade changes nothing and brings no row back; the release at 0016 reads the database as it is, and its
  cost sync stores such a row again when it reads the row's page again.

  **Every process of the release at 0016 is stopped before 0017 is applied.** The revision adds no
  column and no constraint, so the database refuses nothing that release writes, and the revision
  runs once: a row its cost sync stores afterwards stays `applied`. A process of that release
  cannot start against a database at 0017: with `auto_migrate=false` it refuses the revision, and
  with `auto_migrate=true` its own migration fails on a revision it does not know. One that was
  started before the migration keeps running, with its cost sync every `LPB_COST_SYNC_INTERVAL_S`:
  that is the process to stop. If one stored such a row after the migration, stop it, step the
  database back to 0016 and migrate again: the step back changes no row, and the revision then runs
  again (`lpb` has no command for the step back;
  `livepeer_builder.store.migrate.downgrade(engine, "0016")` makes it).
- **0018, failure reasons (ISS-28, D71):** it adds no table and no column and changes no row.
  `Failure.reason` in `lpb_jobs.failure` gains three values this release writes: `restart` and
  `final_save_failed` on an `interrupted` job, and `queue_expired` on an async job that failed
  `no_capacity` because it was never dispatched. A job stored earlier keeps no reason
  ([engine.md](engine.md#category-and-recovery)). The revision exists for the step back: the release at
  0017 reads a reason only from its closed set, so a downgrade sets these three to `null`, a page of
  jobs at a time, and keeps the kind, the message and `payment_sent`, which say what happened. Any
  other reason, `cancelled` included, is left as it is (`tests/store/test_failure_reasons_migration.py`).
  It can be applied under running replicas of the release at 0017: they keep reading every job until
  one of them reads a job this release ended with a new reason, so upgrade them before long.
- **0019, a runner the engine could not connect to (ISS-28, D71 Q2):** it adds no table and no column and
  changes no row. `lpb_attempts.outcome` gains `not_connected`, for an attempt whose request never went
  out because the engine could not connect to the runner, and `Failure.reason` gains `not_connected`, for
  the `unreachable` job such attempts end. An attempt stored earlier keeps `unreachable`. A downgrade
  writes `not_connected` attempts as `unreachable`, the outcome the release at 0018 gave them, and sets
  that reason to `null`; the kind, the message and `payment_sent` stay
  (`tests/store/test_not_connected_migration.py`). It can be applied under running replicas as 0018 can.
- **Drift:** `tests/store/test_durability.py::test_migrations_match_the_schema` fails if `schema.py`
  and the migrations disagree.
- **Retained records:** `test_upgrade_preserves_records_written_at_each_revision` writes rows at
  revision 0001 and upgrades.
- **0020, persistent sessions (ISS-27, D70):** it adds `lpb_sessions`, one row per session, whose job is
  the `lpb_jobs` row with mode `session`. The session's stop address is never in it (P2):
  `control_secret_ref` names where it is kept, and is cleared when the session ends. The upgrade changes
  no row. A downgrade drops the table and writes each session job's mode as `immediate`, which the release
  at 0019 reads; one still `running` is resolved `uncertain`, `interrupted`, with a payment assumed.
- **0021, the session's relay (ISS-27, D70):** it adds `lpb_sessions.relay`, `VARCHAR(16) NOT NULL` with
  a server default of `verbatim`, so every row stored before it reads `verbatim` and the upgrade changes
  no row. The column is not inside 0020: a database already stamped `0020` never runs that file again
  (Cursor, #227). A downgrade drops the column.
- **0022, a metered stream the orchestrator released (ISS-28, T17):** no table and no column. The failure
  reason `released` is written from now on, on a streamed job that ended `uncertain` / `abandoned` after a
  release. The upgrade changes no row; a downgrade to 0021 sets that reason to `null`.
- **0023, the usage key index:** no table, no column, no row. It adds `lpb_usage_rows_key` on
  `lpb_usage_rows` (`allocation_id`, `manifest_id`), the key cost sync looks up for each unmatched and
  ambiguous session-log entry on every sync, until 0027 dropped it. The upgrade builds it over the rows already stored. On
  PostgreSQL, writes to the table wait while it does. On SQLite, any other writer gives up after
  `busy_timeout` (5 seconds), so run `lpb migrate` while no engine is writing. A downgrade drops it.
- **0024, the event log (ISS-46, D75):** it adds `lpb_events`, the one-row tables `lpb_event_log` (the next
  sequence number and the log's epoch) and `lpb_event_floor`, and `lpb_cost_projections.revision`. It sets
  `revision` to 1 on every cost that is already final and changes no other row: there is no backfill, so a
  job stored before it gets events only for what happens to it afterwards, and a final cost's next change
  is a correction. A downgrade drops all of it, and an upgrade after that starts a new log with another
  epoch.
- **0025, what retention removed (ISS-35, D79):** it adds `lpb_purged_fees`, `lpb_purged_usage` and
  `lpb_purged_keys` ([below](#what-a-purge-keeps-of-the-books)), all empty. 0027 replaces
  `lpb_purged_keys` with `lpb_purged_sessions`. It also clears the sync
  cursor, so **the first cost sync after the upgrade reads the provider's whole ledger once**. An earlier
  release purged usage rows and left no record of them: they are cached again, so a kept job has all of its
  rows, and the fees of a purged job are in `unattributed` and no longer missing. A downgrade drops the
  three tables and the totals in them.
- **0026, the content of a set-aside usage row (ISS-35, #158):** it adds `lpb_usage_set_aside.content`, null
  for every record already there. A downgrade drops the column.
- **0027, costs by payment id (ISS-49, D88):** `lpb_payment_sessions` gains `answered` and `unanswered` (the
  session's signings; `null` is unknown), `recorded` (`false` for every payment from before it) and `settled`
  (why no further charge is waited for). `payment_session_id` becomes unique. No database should hold one id
  twice; if one does, nothing says which is right, so both entries become `ambiguous` and the engine still
  starts. `lpb_jobs` gains `cost_open`, with an index that holds only the jobs that have it: the ended ones
  whose final cost is not stored. The first sync works out again every cost that was `pending`.
  `lpb_purged_sessions` replaces `lpb_purged_keys`, and the two indexes that looked a manifest up go.
  `lpb_payment_answers` is new, and empty: what an operator said of a payment. `lpb_purged_usage` gains
  `payment_session_id`, written for each usage row that is deleted from then on, and `null` for those deleted
  before. `lpb costs settle` fills those in from the provider's usage before it takes an id. It gains
  `counted` too: whether the row's fee is in the purged total, which only an applied charge's is. **Stop every
  process of the earlier release first,** as for 0017: one that still runs ends paid jobs with no counts. A
  downgrade brings 0026's tables and columns back, and a payment the newer release recorded keeps its id as a
  match. Each cost that is `pending`, and each whose payment has no match, is marked for the release before to
  work out again by its own rules. An allocation that lost a job or a row to a purge has a row in
  `lpb_purged_fees`, at zero when it has no purged fee: the upgrade writes one for each key it drops, and a
  purge of a job writes one from then on. **A database that retention has purged jobs or usage rows from is not
  downgraded:** `migrate.downgrade` raises before it changes anything, and says so (`lpb` has no downgrade
  command). The release before refused to match
  a manifest that had lost a row or a job to retention, this release keeps no record that could tell it which,
  and without one it could bill a job for a charge that is in the purged total already. Go back by restoring
  the backup taken before the upgrade. (`migrate.downgrade(engine, "0026", despite_purge=True)` takes the step
  anyway. It is for a test that builds an older schema, and never for a database the earlier release will work
  out costs on.)

## Retention

| Setting | Effect | Default |
| --- | --- | --- |
| `LPB_RETENTION_JOBS_DAYS` | Deletes `succeeded`/`failed` jobs (attempts, payment sessions, projections, a session job's `lpb_sessions` row, and an async job's stored result and any request left beside it) completed before the cutoff. **`uncertain` jobs are kept** until resolved, and `queued` and `running` ones are never taken | keep forever |
| `LPB_RETENTION_USAGE_DAYS` | Deletes cached Batteries usage rows older than the cutoff, **except the rows a kept job's cost needs** (ISS-35): a row goes when no kept job has its payment session. An `uncertain` job is never purged, so its rows stay too. A charge can be stored before the id that makes it a job's, but only by seconds, and the cutoff is at least a day | keep forever |
| `LPB_RETENTION_EVENTS_DAYS` | Deletes the oldest part of the event log: everything up to the last event older than the cutoff (ISS-46). A reader whose cursor is behind it gets a 410 and resyncs ([events.md](events.md#retention)). With job retention shorter than this, a deleted job's events stay until their own time | as long as `LPB_RETENTION_JOBS_DAYS`; with neither set, keep forever |
| `LPB_RETENTION_RESULTS_DAYS` | Gives an async job's stored result an `expires_at` that many days after the job ended (ISS-26). The purge deletes the bytes once it has passed, and the result route answers 410 from that moment, purged or not. The job and its `ResultRef` stay until `LPB_RETENTION_JOBS_DAYS` takes the job. In code, `retention_results_days=None` keeps a result as long as its job | 7 days (D69 (6)) |

Neither setting deletes from `lpb_operations` (the operation ledger) or from `lpb_usage_set_aside`,
the record of usage rows cost sync left out (#114, C13; migration 0012;
[payments.md](payments.md#cost-classification)): each row there is an id, a reason, two fees and up to 2000 characters of the row's content.

The purge runs every `LPB_RETENTION_INTERVAL_S` (default 21600 s, 6 h) in every engine that runs jobs,
whether or not a retention setting is on, or on demand with `lpb purge` (it prints a `PurgeReport`:
`jobs_deleted`, `usage_rows_deleted` and, since ISS-26, `results_deleted`, and since ISS-46
`events_deleted`). With job, usage or event retention on, the first purge runs at start. Otherwise (results
retention alone, the default, or no retention setting at all) it runs one interval after start, so an engine
with the default settings writes nothing at start beside its caller's own first writes; an expired result is
never served meanwhile. With no setting on, a purge deletes only the results whose time has passed: a result
stored while `LPB_RETENTION_RESULTS_DAYS` was set keeps its `expires_at` after the setting is turned off,
and is deleted when that time comes. Every purge deletes the results whose time has passed: a result keeps
the `expires_at` it was given when its job ended, whatever the setting is now, and `lpb purge` deletes them
whatever the settings. It runs through the store's `maintenance` capability, which `SqlStore` provides, and
for events its optional `EventRepo`; a store without one purges nothing of it. `SqlStore` commits the purge
a step at a time: the expired results, then the jobs, then the usage rows, then the events, each in chunks
of 500 and each chunk in its own transaction, so a write waits for one chunk at most. A purge cut off part
way has deleted whole jobs only, each with its own rows, and the next purge goes on from there. Batteries
stays the authority for network accounting. Purging the engine cache never changes provider balances.

### What a purge keeps of the books

The provider goes on reporting what a purged job spent, so each chunk's transaction also writes what
reconciliation needs of the rows it deletes (ISS-35, D79; `store/purged.py`):

| Table | Holds | Why |
| --- | --- | --- |
| `lpb_purged_fees` | For each allocation, the running total of the fees of deleted usage rows | Reconciliation adds it as `purged`, and still balances |
| `lpb_purged_usage` | The id of each deleted usage row and, since 0027, its `payment_session_id` and whether its fee is `counted` in the total (only an applied charge's is) | Cost sync reads the ledger's last page again on every pass, and all of it when the provider refuses the cursor. A deleted row that is cached again is not counted again: no cost reads it, and the purge that deletes it again does not add it again |
| `lpb_purged_sessions` | The payment session of each payment of a purged job | Its charges are a purged job's fees while they are cached, also one that comes after the purge, and not `unattributed` |

`lpb_payment_answers`, what an operator said of a payment
([payments.md](payments.md#settling-what-stays-open)), is kept too, also after its job is purged, and is
never purged. It records who answered and why (`answered_by`, `reason`), and `lpb costs settle` writes it
under any settings. The three `lpb_purged_*` tables are never purged either. They hold ids and one total,
not what was run or by whom: one short row for each deleted usage row and each payment session of a purged
job. With both settings off, nothing is written to them.

**A purge and cost sync take turns.** Each chunk of a purge and each write of a page of usage take one lock
before anything else: an advisory lock on PostgreSQL, the database's one write lock on SQLite. They wait for
each other at most one transaction.

An earlier allocation of an actor can be reconciled while a kept job has an attempt it paid. Once every such
job is purged the engine no longer knows whose it was, and naming it is 404, as before; its total stays.

## Backup and restore

See [RELIABILITY.md](../RELIABILITY.md#backup-and-restore). SQLite: `lpb backup`, `lpb verify` and
`lpb restore` (online backup API, integrity check, and the schema revision read and printed). PostgreSQL:
`pg_dump`/`pg_restore`, then `lpb events new-epoch` before the engine starts. **Back up the `SecretStore` key separately**: the encrypted-database store
is unreadable without `LPB_SECRET_KEY`.
