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
- **Every change to a job, its usage or its final cost writes an event** (`lpb_events`, ISS-46), in the same transaction and as its last write, so neither is ever there without the other. The
  number comes from the one row of `lpb_event_log`, whose lock is held until the commit: events become
  visible in the order of their numbers. Event-writing transactions therefore wait for each other for the
  length of a commit. `lpb_events.job_id` has no foreign key: an event outlives its job.
- **SQLite 3.35 or newer** (March 2021), for `UPDATE ... RETURNING`.
- **Timestamps** are UTC. Lists that are queried (payment sessions) live in child tables.
- **Payment keys** are not stored. `lpb_actors.secret_ref` holds a `SecretRef`: opaque text of any
  length, in an unbounded `text` column (#115), so a supplied secret store may return a long path. A
  reference with a NUL or a lone surrogate is never written: the engine checks it where the store
  returns it ([payments.md](payments.md#allotment), #158). The
  encrypted-database `SecretStore` keeps Fernet ciphertext in `lpb_secrets`, with the key outside the
  database.
- **Who holds a payment key** is `lpb_actors.credential_custody` (#166), beside the
  `secret_ref` it describes. `secret_store`: the configured `SecretStore` issued the reference, and
  resolves and deletes it. `work_engine`: a standalone clearinghouse handed the key to the enterprise's
  engine once and kept none, and the reference is a receipt that no store resolves. The column is never
  derived from the reference's text ([payments.md](payments.md#payment-keys)).
- **An async job's request and result** (ISS-26). `lpb_jobs` is the queue: an async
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
  write that names no claim, an immediate job's or a stream's, is guarded by the job's state alone.
  `lpb_job_requests`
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
  | `AllocationCostSnapshot` (#115, C9), on the cost snapshot | `attempt_allocations`: which allocation paid each attempt, so reconciliation counts one allocation at a time | reconciliation counts every attempt of the actor against the current allocation, and knows no earlier allocation ([payments.md](payments.md#cost-classification)) |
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

  The key write also takes `credential_custody`, a keyword the engine always passes, and
  writes it with `api_key_id` and `secret_ref` in the one statement. Every store keeps
  `ActorAllocation.credential_custody` with the rest of the actor it saves and returns: a store that
  drops it reads every key back as `secret_store`, the field's default.

## Migrations

Alembic migrations are **package data** (`store/migrations/`), so an installed wheel migrates exactly
like a source checkout. Version table: `lpb_alembic_version`.

**The first migration is `0100`** (since v0.4.3), and it is the whole schema. **A deployment starts on an
empty database.** A later release that changes the schema adds a script on top of it, `0101` and on, and
`lpb migrate` applies what a database does not have yet (D90).

**A database this package does not know is refused, and left as it is.** That is one whose revision is not
in the package: a release before v0.4.3 made it (`0001` to `0027`), or a newer one did. `lpb migrate`, an
engine that migrates on start, `lpb costs` and `lpb restore` each say so and change nothing. There is no
upgrade from a release before v0.4.3: point `LPB_DATABASE_URL` at an empty database.

**There is no downgrade (D89).** The way back from an upgrade is the backup taken before it
([below](#backup-and-restore)), with the release that made it.

- **Apply:** `lpb migrate`. Settings `auto_migrate=true` (the default) also migrate on start.
- **Refuse a mismatch:** with `auto_migrate=false`, `BuilderEngine.start()` compares the store's
  revision with the package head before anything else and raises `RuntimeError` on any mismatch,
  behind or ahead (#112, C8). The message names both revisions and the database that was checked, by
  its URL with the password hidden: `lpb migrate` migrates `LPB_DATABASE_URL`, and a supplied SQL
  store may be another database. For a database behind this package, an empty one included, it says to
  run `lpb migrate` with `LPB_DATABASE_URL` pointing at that database. For a revision this package does
  not know, it says that another release made the database. Otherwise the engine would start
  ready, pay a runner, then fail to record. It checks at start only: a replica already running keeps
  running while another one migrates. Only the packaged migrations are checked: a supplied store whose
  `maintenance` is its own reports revisions of its own schema and is not compared, and neither is one
  with no `maintenance`. A wrapper that keeps the SQL store's `maintenance` is still checked.
- **Check:** `lpb revision` (exit code 2 when the database is not at the package's revision, behind or ahead).
- **A run is one transaction** (#158), on SQLite and on PostgreSQL: the tables, columns
  and rows it changes are committed with the revision it reaches, across every revision it goes
  through, or not at all. A run that dies after any statement leaves the database as it was, at the
  revision it had, and the next `lpb migrate` starts again from there. PostgreSQL does that by itself.
  SQLite's driver opens a transaction only at the first row a run writes, so the migration environment
  opens it (`BEGIN IMMEDIATE`) before it reads the revision
  (`tests/store/test_migrations.py` kills each revision's step after each
  of its statements). That takes SQLite's one write lock for the run: a second migrate at the same
  moment waits for the first, as long as the 5 s busy timeout, and goes on from the revision it
  wrote. A database already at the revision asked for is only read, so an engine that starts on a
  migrated database takes no lock. Nothing else is run then, so the revision is not read again outside
  the lock.
- **Drift:** `tests/store/test_migrations.py::test_migrations_match_the_schema` fails if `schema.py`
  and the migrations disagree.

## Retention

| Setting | Effect | Default |
| --- | --- | --- |
| `LPB_RETENTION_JOBS_DAYS` | Deletes `succeeded`/`failed` jobs (attempts, payment sessions, projections, a session job's `lpb_sessions` row, and an async job's stored result and any request left beside it) completed before the cutoff. **`uncertain` jobs are kept** until resolved, and `queued` and `running` ones are never taken | keep forever |
| `LPB_RETENTION_USAGE_DAYS` | Deletes cached Batteries usage rows older than the cutoff, **except the rows a kept job's cost needs** (ISS-35): a row goes when no kept job has its payment session. An `uncertain` job is never purged, so its rows stay too. A charge can be stored before the id that makes it a job's, but only by seconds, and the cutoff is at least a day | keep forever |
| `LPB_RETENTION_EVENTS_DAYS` | Deletes the oldest part of the event log: everything up to the last event older than the cutoff (ISS-46). A reader whose cursor is behind it gets a 410 and resyncs ([events.md](events.md#retention)). With job retention shorter than this, a deleted job's events stay until their own time | as long as `LPB_RETENTION_JOBS_DAYS`; with neither set, keep forever |
| `LPB_RETENTION_RESULTS_DAYS` | Gives an async job's stored result an `expires_at` that many days after the job ended (ISS-26). The purge deletes the bytes once it has passed, and the result route answers 410 from that moment, purged or not. The job and its `ResultRef` stay until `LPB_RETENTION_JOBS_DAYS` takes the job. In code, `retention_results_days=None` keeps a result as long as its job | 7 days (D69 (6)) |

Neither setting deletes from `lpb_operations` (the operation ledger) or from `lpb_usage_set_aside`,
the record of usage rows cost sync left out (#114, C13;
[payments.md](payments.md#cost-classification)): each row there is an id, a reason, two fees and up to 2000 characters of the row's content.

The purge runs every `LPB_RETENTION_INTERVAL_S` (default 21600 s, 6 h) in every engine that runs jobs,
whether or not a retention setting is on, or on demand with `lpb purge` (it prints a `PurgeReport`:
`jobs_deleted`, `usage_rows_deleted`, `results_deleted` and `events_deleted`). With job, usage or event retention on, the first purge runs at start. Otherwise (results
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
| `lpb_purged_usage` | The id of each deleted usage row, its `payment_session_id` and whether its fee is `counted` in the total (only an applied charge's is) | Cost sync reads the ledger's last page again on every pass, and all of it when the provider refuses the cursor. A deleted row that is cached again is not counted again: no cost reads it, and the purge that deletes it again does not add it again |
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
job is purged the engine no longer knows whose it was, and naming it is 404; its total stays.

## Backup and restore

See [RELIABILITY.md](../RELIABILITY.md#backup-and-restore). SQLite: `lpb backup`, `lpb verify` and
`lpb restore` (online backup API, integrity check, and the schema revision read and printed; a backup at a
revision this package does not know is not restored). PostgreSQL:
`pg_dump`/`pg_restore`, then `lpb events new-epoch` before the engine starts. **Back up the `SecretStore` key separately**: the encrypted-database store
is unreadable without `LPB_SECRET_KEY`.
