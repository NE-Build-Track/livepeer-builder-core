# ISS-35: Isolation, recovery and accounting replay

> **Questions locked on 12 and 13 November 2026.** Mike answered every open question; see [Questions
> locked](#questions-locked). Where an answer differs from the proposal below, the answer wins, and that
> section says which part it replaces. The answers are decision D79 in
> [m4-decisions.md](../m4-decisions.md).
>
> **Amended on 18 November 2026** by the payment clearinghouse (D82 to D86). See [Amended on 18
> November 2026](#amended-on-18-november-2026).

**Status:** proposal for discussion, 29 October 2026. Nothing here is decided until it is locked.\
**Tracker:** ISS-35 ([Network-Engineering-SPE#49](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/49)),
source task V3. Extends ISS-23 ([guide](../m3-guides/iss-23-verification.md)).\
**Owner:** John (engine). **Reviewers:** Mike, John.\
**Verified against:** builder-core `releases/m3` at `d3df806`; Clearinghouse Batteries `ca09e47`.

## Done when

- Checks cover the required **interfaces and auth configurations**, **restart and disconnect**,
  **uncertain final saves**, **late, unmatched and corrected cost observations**, and **replay without
  double application**.
- **SQLite migration and restore** are exercised with integrated records and the supported recovery
  handles. Injected failures are kept apart from observed upstream behavior, and unresolved external
  evidence limits are recorded.

**Depends on:** ISS-06 (#12), ISS-23 (#36), ISS-28 (#42), ISS-29 (#43), ISS-30 (#44), ISS-31 (#45),
ISS-32 (#46). **External:** H1, H2, H3.

## Current state (verified)

The base is strong; ISS-23 maps it by category. What exists for this ticket:

| Area | Existing checks (`d3df806`) | Gap |
| --- | --- | --- |
| Isolation | Cross-actor and revoked checks listed in the ISS-23 guide; auditor reads own application only (`services/policy.py:9-36`, D46) | Only REST and the facade exist; MCP (ISS-30) and enterprise auth (ISS-32/33) add surfaces. No sweep over *every* operation × principal |
| Restart | `test_records_survive_restart_and_interrupted_jobs_resolve` (`tests/store/test_durability.py:155`); `test_jobs.py::test_restart_recovery_marks_maybe_paid_jobs_uncertain`, `…after_an_unknown_payment_stays_uncertain`, `…between_attempts_after_a_paid_failover_is_failed`; `test_streaming.py::test_restart_resolves_an_open_stream_as_uncertain` | Async jobs and sessions (ISS-26/27) have no recovery yet |
| Uncertain final save | RELIABILITY "The store fails while a stream ends": the job stays `running` until the next start; `test_a_crash_while_signing_leaves_the_cost_pending` (`test_durability.py:252`) | No test that fails `finish_job` for a buffered job and restarts |
| Late / unmatched / corrected | `test_costs.py`: `…marks_corrections` (222), `test_rows_that_arrive_before_the_attempt_match_on_the_next_sync` (316), `…manifest_shared_by_two_sessions…` (342), `test_a_row_committed_while_a_sync_classifies_the_job_is_never_lost` (676); `test_contract.py` evidence-version tests (311–413), refusals (487–580) | — |
| No double application | `apply_usage` skips known row ids in one transaction with the cursor (`store/sql.py:294-316`); `test_cursor_mismatch_restarts_from_the_beginning` (`test_costs.py:405`); properties `test_fees_add_up_however_the_rows_are_split`, `test_every_attributed_charge_is_counted_exactly_once` (`test_properties.py:62,80`) | No **rebuild** check: derived state recomputed from the source must equal the incremental result |
| Migration | `test_upgrade_preserves_records_written_at_each_revision`, `test_migrations_match_the_schema` | — |
| Backup / restore | `test_sqlite_backup_and_restore` (one job), `test_backup_guards` | Not with sessions, projections, cursor, secrets, keys; not followed by a sync; not with a missing `LPB_SECRET_KEY` |
| Injected vs observed | Every check is fixture-based (ISS-23 finding) | No labelling; no live recovery evidence since M2 |

### What replay means here (system of record vs derived data)

| Data | Authority | In the engine |
| --- | --- | --- |
| Usage rows, allocations, spent | **Batteries** | `lpb_usage_rows` is a cache; retention may delete it (`store/retention.py`) |
| Jobs, attempts, session log (`manifest_id`, `payment_state`) | **The engine** | `lpb_jobs`, `lpb_attempts`, `lpb_payment_sessions` |
| Matches (`match_status`, `payment_session_id`), projections, cursor | **Derived** | recomputable from the two above |

A projection is a deterministic function of the engine's records and Batteries' rows, **except three
path-dependent fields**: `status = corrected` (set when fees differ from the previous projection,
`services/costs.py:165-183`), `first_observed_at` and `updated_at` (from the clock). A rebuild therefore
yields `observed` where history said `corrected`. Equivalence must be defined on the rest. **ISS-46
changes the label rule** ([iss-46-events-feed.md](iss-46-events-feed.md)): `save_projection` sets
`corrected` when the content (job fees, each attempt's class and fees) differs from the last cost event,
and adds `lpb_cost_projections.revision`. Both stay path-dependent, so equivalence ignores `status` and
`revision` as well as the timestamps.

### Candidate defects found by reading (to pin with a test first, not yet reproduced)

- **R1. Usage retention can flip an ambiguous match.** Every sync re-checks `ambiguous` keys
  (`store/matching.py:110-127`), and `_match_key` counts sessions only among cached rows (`:146-156`).
  If `LPB_RETENTION_USAGE_DAYS` purges the older session's rows while the newer remain, and job retention
  removed the older entry, the key sees one session and one entry and turns `matched`.
- **R2. Job retention moves delivered fees to `unattributed`.** Purging a job deletes its session log
  (`store/retention.py:31-34`); its cached rows then match no `matched` entry, so `unattributed_usage`
  (`store/cost_reads.py:123-130`) counts them. Reconciliation still balances, with a different split.

## Decision proposed

**Four check families, each test row tagged `injected` or `observed`, published in the traceability
spec ISS-23 creates; plus one rebuild-equivalence check that recomputes every derived table from the
systems of record and must reproduce the incremental answer.**

### 1. Isolation sweep (injected)

One table-driven test per surface: the FastAPI route table, the facade (`api.py`), and the MCP tool
list (ISS-30). Principals: owner actor, other actor same tenant, actor of another tenant, auditor same
tenant, auditor other tenant, tenant admin same tenant, tenant admin other tenant, clearinghouse admin on
each listener, a payment key (a credential at the signer only), revoked key, expired JWT, no credential.
Expected outcome per (operation kind, principal) from one table (200 / 403 / 404 per D44 / 401), run
under `LPB_AUTH=api_keys`, `jwt` and `jwt,api_keys`. A new route or tool is covered without editing the
test; one with no row fails. Includes job results, session proxy paths and async job reads.

### 2. Recovery (injected, with one observed run)

A store decorator (`decorate=` on `make_engine`, `testing/engine.py:30`) fails a named store call once.
For each mode (immediate buffered, streamed, async, session): crash before dispatch, after payment
intent, after `on_signed`, at `finish_job`; then a fresh engine on the same database starts. Rules
checked: nothing re-runs a job that may have reached a runner (engine.md "No exactly-once"); maybe-paid
ends `uncertain`; never-dispatched async work runs once; a session lapses `failed` with its cost kept;
the cost stays `pending` until usage settles it, never `none`.

### 3. Accounting replay (injected)

- **Idempotent re-feed.** Re-deliver pages, duplicate rows, `duplicate`/`ignored` statuses, a cursor
  mismatch, and two concurrent syncs: projections and reconciliation unchanged.
- **Crash between sync's three commits** (rows, matches, projections): the next sync converges
  (out-of-date jobs are recomputed, `jobs_needing_projection`, `store/matching.py:68-79`).
- **Rebuild equivalence.** New `store/replay.py`: on a **copy** of the database, delete
  `lpb_usage_rows`, `lpb_cost_cursor`, `lpb_cost_projections`; reset `match_status='unmatched'`,
  `payment_session_id=NULL` on sessions (keep `payment_state` and `payment_sent`, which are the engine's
  records). Sync to the end from a `UsageSource` (Batteries, or a recorded feed), project every ended
  job, then compare per job: `fees`, `billable`, per-attempt `(number, cost_class, fees)`, each
  session's match; and per allocation the reconciliation. `observed` and `corrected` compare equal;
  timestamps are ignored.
- **Property test.** Hypothesis generates jobs with sessions (collisions, refusals, unknowns), a feed
  with late and duplicate rows, page splits, duplicated pages and crash points. The final derived state
  equals a single clean pass. This is the main guard; the examples above are its readable cases.

### 4. Migration and restore (injected and observed)

An **integrated fixture database**: actors with secrets, access keys (active, revoked, rotated), jobs in
every state and mode, attempts, sessions in every `payment_state` and `match_status`, projections,
usage rows, the cursor, and ISS-11's operation ledger. Checks: upgrade from each older revision keeps
every record; backup while a sync runs → restore → start → every read equal; restore then sync re-reads
rows newer than the backup and applies each once; rebuild equivalence holds after restore; a restore
without the right `LPB_SECRET_KEY` fails on the first paid job with a clear error, not a wrong charge.
Async recovery handles (ISS-26) survive restore.

### Observed checks (live, recorded, not in CI)

On the dev stack, once: kill the engine during a paid job; stop Batteries during a sync; restart the
signer with an undelivered outbox. Record states, costs and reconciliation before and after. Batteries
`upstream/main` `d47d1ff` pauses webhook authorization on Kafka lag (#40); the pin `ca09e47` does not.

### External evidence limits to record

T6 (usage rows assumed immutable), T13/T16 (32-bit manifests; collisions), no void event for rejected
tickets (D21), no time filter on `/v1/usage` (console G6), signer outbox delivery is at-least-once.

### `lpb costs verify`

Expose rebuild equivalence as a read-only operator command: copy the database (the backup API), rebuild
in the copy, print the differences, exit 1 on any. It is "trust, but verify" for a deployment, and the
observed evidence for this ticket.

## Code areas

| File | Change |
| --- | --- |
| `store/replay.py` (new) | `reset_derived(copy_url)`, `compare(live, rebuilt)` |
| `cli.py` | `lpb costs verify` |
| `store/schema.py`, a migration, `store/sql.py` | the content of a set-aside usage row, kept with its record (T29) |
| `testing/` | `FailingStore` decorator; `RecordedUsageSource` (JSONL feed); integrated fixture builder |
| `tests/unit/test_isolation_sweep.py` (new) | family 1 |
| `tests/unit/test_recovery.py` (new) | family 2 |
| `tests/unit/test_properties.py`, `tests/store/test_replay.py` (new) | family 3 |
| `tests/store/test_durability.py` | family 4 |
| `docs/product-specs/m4-traceability.md` (new, or ISS-23's file extended) | rows with `injected`/`observed` |
| `docs/RELIABILITY.md`, `persistence.md`, `payments.md` | replay definition, R1/R2 outcome, `lpb costs verify` |

## Test plan (test-driven)

**Levels.** Unit with real `SqlStore` on in-memory SQLite and fakes; store contract tests on SQLite and
PostgreSQL (`LPB_TEST_POSTGRES_URL`); property tests (Hypothesis, already used); HTTP and MCP route
tests; observed runs outside CI.

**Seams.** `decorate` for fault injection, `FixedClock`, `FakeUsageSource`/recorded feed, the loopback
network (`tests/unit/livepeer_net.py`) for signer behavior. Never mock the store's SQL.

Marked on 15 December 2026: what holds each line is in
[m4-traceability.md](../../product-specs/m4-traceability.md), and the observed runs are still to do. Three
lines are met in other words than these: a purged job's fees read `purged` and not `unattributed` (R2) once
they were matched with it, or once their rows are purged too, an
open session that paid ends `uncertain` and only a free one `failed`, and the sweep is three tables and not
one ([plan](../../exec-plans/completed/iss-35-replay.md#decision-log)).

**Starter test:** rebuild equivalence on the smallest case: one delivered job, one row. It forces the
`replay.py` interface.

```text
Replay
[x] rebuild of one delivered job equals the incremental projection
[x] rebuild equals incremental for failover, ambiguous, refused, unknown-confirmed, late-row jobs
[x] corrected rebuilds as observed; the comparison treats them as equal
[x] re-feeding every page twice changes nothing
[x] a crash after apply_usage, then a sync: same result as no crash
[x] property: any split, duplication, crash point → the clean-pass state
[x] R1 pinned, then fixed: usage purge with an ambiguous key does not turn it matched
[x] R2 pinned: job purge moves fees to unattributed; reconciliation still balances
[x] R3 pinned: after a job and its usage rows are both purged, does reconciliation still balance? (decides Q3)
Recovery
[x] finish_job fails once → restart → uncertain (maybe paid) or failed; no second dispatch
[x] each mode × crash point leaves cost pending, never none, when a session may have paid
[x] queued async job survives restart and runs once
[x] open session at restart ends failed; its cost is kept
Isolation
[x] sweep over every route × principal × auth mode matches the table
[x] the same sweep over MCP tools and facade methods
[x] admin of application A is global; auditor of A cannot read B                    [=] D46
Restore
[x] integrated fixture survives upgrade from every revision
[x] backup during a sync, restore, start: reads equal
[x] restore then sync applies newer rows once
[x] wrong LPB_SECRET_KEY: the first paid job fails clearly, nothing is signed
[x] restore writes a new event epoch; a cursor with the old epoch gets 410 (ISS-46 Q9)
Observed (recorded once)
[ ] engine killed mid paid job; Batteries down during sync; lpb costs verify clean afterwards
```

**Definition of done.** Every item `[x]`, `[=]` or `[-]` with a reason; the traceability spec lists every
row with its evidence tag; the checks in `AGENTS.md` (including `tests/store` on PostgreSQL); the
observed runs recorded under `docs/references/evidence/`; R1 and R2 either fixed or accepted in a
decision.

## Upstream dependencies

| Upstream | Needed? | Why / workaround |
| --- | --- | --- |
| livepeer/node | No | Recovery never re-signs; outbox redelivery is absorbed by Batteries' de-duplication |
| livepeer-python-gateway | No | The runner call is the engine's (D53) |
| clearinghouse-batteries | No | Rebuild reads `/v1/usage` from the start, which Batteries keeps. Immutability of rows (T6) is an assumption to record, not a change to ask for |

## Alternatives considered

- **Event-sourced costs** (projections only from an append-only event log). Rejected: the engine's
  tables already separate records from derived data; the rebuild check gives the same guarantee.
- **Replay on the live database.** Rejected: destructive and races the sync loop; always a copy.

## Questions locked

Locked by Mike on 13 November 2026.

- **Q1, `lpb costs verify`:** shipped as a read-only operator command. Its run on the dev stack is the
  observed evidence for this ticket.
- **Q2, the `corrected` label:** it stays dependent on history and is left out of the rebuild comparison,
  with `revision` and the timestamps. The history of a cost lives in the events feed. Known limit: event
  retention can delete old correction events, after which the first figure is recorded nowhere.
- **Q3, retention and the cost data:** "option C if R3 is confirmed". R3 was confirmed by test on 13
  November, so option C applies. All of these effects need retention switched on, and the default keeps
  everything. The tests that showed them are not merged yet: slice 1 of this ticket adds them
  (`tests/store/test_retention_effects.py`). They ran on SQLite, with the ledger and the provider's
  `spent` faked; PostgreSQL has not been run.
  - **R1, confirmed.** A purge that leaves one cached ledger session and one engine entry for a key makes
    the next sync call it `matched`, whoever the two are. A fee was credited to the wrong job in four
    setups, two of which need only one retention setting. The fix: an ambiguous key is looked at again
    only within a window after its attempt, and never after rows for that key have been purged.
  - **R2, confirmed.** After a job purge its fee reads `unattributed`, and the books still balance.
  - **R3, confirmed.** After a job and later its usage rows are both purged, the fees are counted nowhere
    in the engine while Batteries still reports them as spent, and `balanced` is false on every later
    sync.
  - **The fix for R2 and R3:** the engine keeps a running total of fees removed by retention, per
    allocation. Reconciliation gains a figure, "fees of purged jobs", and can balance after any purge. The
    builder console changes with it.
  - **R4, found by the same tests.** With usage rows purged and the job kept, a later charge on the same
    session recomputes the job's cost from the rows that remain and stores it lower. **Locked by Mike on
    13 November:** the usage purge skips rows that a kept job still uses. It deletes a row only when its
    job is already purged, or when the row matches no job and is past the cutoff. This also protects
    `uncertain` jobs, which are never purged.
  - **A constraint on both fixes.** Cost sync reads the ledger's last page again on every sync, so a
    purged row on that page is cached again. The total of purged fees must not count such a row twice.
  - **The guide's startup rule** (usage retention not shorter than job retention) is not adopted. The
    purge rule above covers what it was for.

**Other decisions that touch this guide.**

- **Evidence limits to record:** a charge that reaches Batteries with no ticket (builder console issue 19)
  is recorded here as an upstream limit. A public issue in livepeer/node is John's to file.
- **Set-aside usage rows** (#114) are named by `lpb costs verify`, and reconciliation is per allocation
  (#115).
- **A set-aside row's content is kept by this ticket** (Mike, 26 November 2026, #158). Today its only
  copy is the WARNING `costs.usage_set_aside`, written after the record commits, so an engine killed
  between the two has the record and no content (tech debt T29). This ticket adds a column to
  `lpb_usage_set_aside` for the content (up to 2000 characters of the row as received), written in the
  transaction that records the row, with its migration: `lpb costs verify` reads it to name each row.
- **The isolation sweep** runs under API keys and JWT. The trusted-backend authenticator is not built
  (ISS-32), and admin comes from a token claim (ISS-33).
- **Event retention** has no required relation to job retention (ISS-46), and a restore writes a new event
  epoch.
- **The Batteries pin is `v0.0.3`** (#117). Its Kafka lag gate, which this guide names as upstream-only,
  is now in the pin and is reviewed under T28.

## Amended on 18 November 2026

The payment clearinghouse (D82 to D86, the [ISS-31 guide](iss-31-payment-configurations.md)) widens the
isolation sweep. Recovery and replay are unchanged.

- **New principals.** A tenant admin of the same tenant, a tenant admin of another tenant, a clearinghouse
  admin on each listener, and a payment key, which is a credential at the signer and 401 on every engine
  route. The list above is changed.
- **The payment key handover.** Allotment and rotation at a clearinghouse hand an actor's payment key to
  that tenant's own admin, or to a clearinghouse admin, and to nobody else: another tenant's admin is 403
  before any provider call (#166).
- **New routes.** The clearinghouse routes join the sweep: another tenant in the path is 403, and the
  private routes are 404 on the public listener (#165, #167).
- **Usage isolation.** The usage route returns one tenant's records (#166).
- **Where replay runs.** Accounting replay belongs to the work half. With a payment clearinghouse the
  usage rows arrive through the usage route in place of Batteries (#168).

## Delivery slices

1. Replay: `store/replay.py`, the property test, R1/R2 pinned.
2. Restore with the integrated fixture; `lpb costs verify`.
3. Recovery and isolation sweeps (after ISS-26, ISS-27, ISS-30 merge).
4. Observed runs and the traceability spec.
