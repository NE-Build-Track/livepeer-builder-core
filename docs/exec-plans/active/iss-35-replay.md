# ISS-35: Isolation, recovery and accounting replay

## Status

- **Owners:** Mike decides and reviews. Built by an agent under his review.
- **Ticket:** ISS-35
  ([Network-Engineering-SPE#49](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/49)).
- **Guide:** [iss-35-isolation-recovery-replay.md](../../design-docs/m4-guides/iss-35-isolation-recovery-replay.md).
  "Questions locked" and "Amended on 18 November 2026" win over the proposal above them.
- **Decisions:** D79 in [m4-decisions.md](../../design-docs/m4-decisions.md), with D75's epoch and D83's names.
- **Branch:** `tasks/mz/iss-35-replay`, the last of the stack: on `tasks/mz/iss-36-collector`.
- **Progress:** built, and waits for Mike's review. The [observed
  runs](../../product-specs/m4-traceability.md#observed-runs-still-to-do) are written and not run: they spend
  money, so they are Mike's to start.

## Goal

A deployment can trust its costs after anything that happens to it: a crash, a lost page, a purge, a restore.
It can check that itself, with one command that changes nothing. And what one actor or tenant holds stays out
of every other's reach, on every surface.

## Acceptance

- [x] Checks cover the required interfaces and auth configurations, restart and disconnect, uncertain final
  saves, late, unmatched and corrected cost observations, and replay without double application:
  [m4-traceability.md](../../product-specs/m4-traceability.md).
- [x] SQLite migration and restore are exercised with integrated records and the supported recovery handles.
- [ ] Injected failures are kept apart from observed upstream behavior (done: every row is tagged), and the
  observed behavior is recorded (the four runs, with Mike).
- [x] Unresolved external evidence limits are recorded
  ([list](../../product-specs/m4-traceability.md#what-upstream-evidence-cannot-show)).
- [x] The content of a set-aside usage row is kept with its record (Mike, 26 November 2026, T29).

## Progress

- [x] **15 December 2026, retention (D79 points 3 and 4).** R1 to R4 each failed first in
  `tests/store/test_retention_effects.py`, on SQLite and PostgreSQL. Migration 0025, `store/purged.py`,
  `Reconciliation.purged`.
- [x] **15 December 2026, the set-aside row's content.** Migration 0026.
- [x] **15 December 2026, replay.** `store/replay.py`, `runtime/cost_verification.py`, `lpb costs verify`, and
  the property test. It found two defects nobody had listed (below).
- [x] **15 December 2026, recovery and restore.** Six crash points in four modes, and one database with every
  kind of record, through each upgrade and a restore. The restore-epoch line of the checklist is in it.
- [x] **15 December 2026, isolation.** `tests/unit/test_isolation_sweep.py` adds what the existing sweeps
  left out: the sessions, the facade, the MCP tools, the lists, and dead credentials under each `LPB_AUTH`.
- [x] **15 December 2026, the evidence collector.** `scripts/collect_evidence.py` (ISS-36) counts `purged`.
- [ ] **Observed runs.** [Four, with exact steps](../../product-specs/m4-traceability.md#observed-runs-still-to-do),
  about $0.06 to $0.12 in all. Record them in `docs/references/evidence/`.
- [ ] **Close-out.** Mike's review; the evidence linked here and from the ticket; this plan moved to
  `completed/`.

## Decision log

Marked **for Mike** where the locked answers left a choice.

- **15 December 2026, a deleted usage row leaves its id (for Mike).** The total must not count a row twice, and
  the provider serves old rows again: the last page on every sync, and the whole ledger when it refuses a
  cursor. Only the id says for certain that a row was counted, so `lpb_purged_usage` keeps it, and
  `lpb_purged_keys` a short row for each purged payment session. Neither is ever purged. So usage retention
  frees most of a row's space and not all of it. A rule by time would free it all and would miscount a
  row that arrives late with an old date.
- **15 December 2026, one figure, `purged` (for Mike).** The locked name is "fees of purged jobs". The total also
  takes the fees of unattributed rows deleted by age, which the books need as much, so the field is `purged`
  and its description says both. A purged job's fees are in it at once, while its rows are still cached.
- **15 December 2026, the window is a day (for Mike).** An `ambiguous` key may still become a match for a day
  after its attempt ended. The answer said a window and no length. The one thing that resolves a key is the
  signer's refusal, which comes within the attempt, and a day is the shortest retention the settings take.
  The cost: if no sync works for a day after a refusal, the other entry stays `ambiguous`, its fee
  `unattributed`, and `lpb costs verify` reports it. `test_a_refusal_no_sync_read_for_a_day_is_reported`
  shows that.
- **15 December 2026, a matched entry can lose its match to a purge.** When the other half of a collision is
  purged before any sync saw it, the entry that is left becomes `ambiguous`. A sync in time would have said
  the same, and so does a rebuild. Found by the property test.
- **15 December 2026, a defect from before retention.** A sync stored the row of a second provider session
  and died before it matched anything. The row was not new to the next sync, so the key was never looked at
  again and the job kept a fee that was nobody's. Storing such a row now puts the entry back to waiting, in
  the same transaction. Found by the property test.
- **15 December 2026, the purge also leaves rows that wait for their match.** R4 names the rows a kept job
  uses. A purge can run between a sync's two commits, so a row whose key a kept job's entry still waits on
  is left too.
- **15 December 2026, what an earlier release purged.** A kept job whose rows that release deleted still has its
  stored cost. The purge of the job counts that cost, or the books of every such deployment would stop
  balancing as those jobs age out. Charges whose job and rows are both gone already cannot be brought back.
- **15 December 2026, the check copies tables and not the file (for Mike).** The guide says to copy the database
  with the backup API. `lpb costs verify` copies the tables that decide a cost into SQLite files of its own.
  No payment key or stored result leaves the database, and it works on PostgreSQL, which the backup API does
  not. The live SQLite file is opened so that it refuses every write (changed on 16 December, below).
- **15 December 2026, rows newer than the last sync.** The provider is always ahead, so a plain comparison
  would report a difference on every live engine. Both sides are given those rows, and the report counts them.
  A row the sync's cursor has passed is not one of them: it shows in what it cost. (How they are found was
  changed on 16 December, below.)
- **15 December 2026, exit 2.** The locked answer is exit 1 on any difference. A check that could not be made
  exits 2, so that a provider that is away never reads as wrong books.
- **15 December 2026, `match_sessions` takes the time (for Mike).** The window needs a clock, and the store has
  none, so `CostRepo.match_sessions` gains the keyword `now`. A supplied store has to take it; the upgrade
  notes say so.
- **15 December 2026, the sweep is three tables.** Principals times routes runs under engine keys. The kinds of
  an admin by token are `test_jwt_role_sweep.py`'s (ISS-33), and what is no credential runs under all three
  values of `LPB_AUTH`. The policy asks the kind and never where it came from, so the full product would
  repeat the same answers.
- **15 December 2026, the guide's `testing/` additions are not shipped.** The fault injection and the fixture
  are in `tests/`. Nothing outside this repository has asked for them, and what the package ships it has to
  keep.
- **16 December 2026, "not synced yet" is what the engine's next sync would take up (review finding 1).**
  The check used to give the stored copy every provider row after the last one the copy held, so rows an
  earlier release purged, with nothing synced since, read as not synced yet and the check said `ok`. The
  stored copy now runs the sync from its own cursor, and from the first page when the provider refuses that
  cursor, as the engine would. That reads the ledger's tail twice, both times with `GET`. The stored copy is
  given only rows the whole read listed, so a row added between the two reads is in neither side.
- **16 December 2026, the live SQLite file is opened as the engine opens it, with every write refused (review
  finding 4; for Mike).** Opened read-only, SQLite made a `-wal` and a `-shm` beside a stopped engine's
  database and could not remove them, and an engine run as another user then failed to start. Opened to
  write with `query_only` on, SQLite removes them when the check closes last, and an engine that starts
  meanwhile shares them under SQLite's own locks, so this is safe while one may be starting. Two costs: the
  check needs the right to write the file, and refuses (exit 2) a user without it, since that user could not
  remove the files either; and when an engine stopped without closing its database, the check, closing last,
  folds the log the engine left into the file, as the engine's next start would. What the database holds
  does not change. The alternative, `immutable`, makes no files but reads past the log of an engine that is
  running, so it was not taken.
