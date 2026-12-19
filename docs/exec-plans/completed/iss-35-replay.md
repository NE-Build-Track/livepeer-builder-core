# ISS-35: Isolation, recovery and accounting replay

## Status

- **Owners:** Mike decides and reviews. Built by an agent under his review.
- **Ticket:** ISS-35
  ([Network-Engineering-SPE#49](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/49)).
- **Guide:** [iss-35-isolation-recovery-replay.md](../../design-docs/m4-guides/iss-35-isolation-recovery-replay.md).
  "Questions locked" and "Amended on 18 November 2026" win over the proposal above them.
- **Decisions:** D79 in [m4-decisions.md](../../design-docs/m4-decisions.md), with D75's epoch and D83's names.
- **Branch:** `tasks/mz/iss-35-replay`, the last of the stack: on `tasks/mz/iss-36-collector`.
- **Progress:** done. Built and merged, and the four [observed
  runs](../../product-specs/m4-traceability.md#observed-runs-still-to-do) passed on the release, `v0.4.0`, on
  19 December 2026 ([evidence](../../references/evidence/2026-12-19-iss-35-recovery.md)).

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
- [x] **16 December 2026, the independent review's six findings.** Each code defect failed first in a test, on
  SQLite and PostgreSQL where the store is concerned, and each rule a test names was removed in turn to see
  that test fail. Decisions below.
- [x] **19 December 2026, the observed runs.** All four passed on the release, `v0.4.0`, for $0.08
  ([evidence](../../references/evidence/2026-12-19-iss-35-recovery.md)). A first pass on 16 December, before ISS-49,
  is [kept](../../references/evidence/2026-12-16-iss-35-recovery.md). The runbook's image body and its waits are
  corrected: a cost that an outage left open is final 5 minutes after its job ended.
- [x] **19 December 2026, close-out.** Mike reviewed and merged the record of the runs
  ([#322](https://github.com/NE-Build-Track/livepeer-builder-core/pull/322)). The evidence is linked here and
  from the ticket, and this plan is in `completed/`.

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
  and its description says both. A purged job's fees are in it at once, while its rows are still cached,
  when one of its entries was matched; one purged before any match has its rows `unattributed` until usage
  retention deletes them (corrected on 16 December).
- **15 December 2026, the window is a day (confirmed by Mike, 16 December 2026).** An `ambiguous` key may still become a match for a day
  after its attempt ended. The answer said a window and no length. The one thing that resolves a key is the
  signer's refusal, which comes within the attempt, and a day is the shortest retention the settings take.
  (That second reason did not hold, and the purge now leaves such a key's rows: 16 December, below.)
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
  **Replaced on 16 December (#298 review):** when the provider refused the cursor, the rows came back and were
  counted beside that cost. Migration 0025 clears the cursor instead, so the ledger is read again once. Every
  row is back, also those of jobs that are gone, and no purge has to guess.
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
- **16 December 2026, the usage purge leaves an ambiguous key's rows for its day (review finding 3; for Mike:
  it widens D79 point 4, "rows that a kept job still uses", to rows it may yet use).** The
  day was thought safe from the usage purge because no row of the key could be a day old yet. A row is dated
  when it is charged, up to a whole session before the attempt ends, so a purge inside the day took it,
  recorded the key, and a refusal could no longer make the other entry a match. The purge now keeps a row
  while its key has an entry that is `ambiguous` and inside its day, or that waits to be matched, as R4
  already did. It keeps only rows matching counts (applied, with a provider session): an entry whose charge
  never comes would otherwise keep a stray row on its key for ever. Once the day is over the rows go, and
  the purge, which passes over the rows it keeps by id, still ends.
- **16 December 2026, a purge and cost sync take turns (review finding 2; for Mike).** A sync read a key, a
  usage purge then deleted its row, recorded the key and committed, and the sync wrote its match on it. The
  row came back with the ledger's last page, and its fee was in the job's cost and in `purged`, for good.
  Each chunk of a purge, and cost sync's write of a page and of its matches, now takes one lock first (an
  advisory lock on PostgreSQL, the one write lock on SQLite), so none of them commits between another's
  reads and writes. The review's other suggestion, refusing the `matched` write on a recorded key, was not
  taken: on PostgreSQL a purge can still commit while that write's statement runs. The cost: two syncs (the
  loop and an admin's) write their pages and matches one at a time, and a purge chunk waits for them, and
  they for it, at most one transaction.
- **16 December 2026, why the purge cannot deadlock against the evidence writers.** On PostgreSQL (SQLite has
  one writer, and each of these starts as that writer). The evidence writers (the write before signing,
  `on_signed`, the close after a cancel) never take the books lock. Each locks one attempt, then that
  attempt's log entries, then at most its job, and waits for nothing after the job. `keys_were_purged` used
  to change log entries with no attempt locked, and to bump one allocation's jobs before it changed the next
  allocation's entries, so a writer holding an attempt and one of its entries could wait for a job the purge
  had bumped while the purge waited for that entry. It now locks every attempt it needs first, sorted, then
  their entries, then the jobs, sorted; the job purge locks its attempts before it deletes their entries.
  Matching locks each attempt before its entries and bumps jobs at its end. So a purge or a match waiting
  for an attempt holds no entry of it and no job, and a writer holding a job waits for nothing: no cycle
  can form with a writer. Among themselves, the purge chunks and cost sync's writes take the books lock
  before any other lock, and one waiting for it holds nothing. Cost sync's page write bumps jobs before it
  puts a matched entry back to waiting, but a writer never locks a matched entry: a match makes it `paid`,
  and a writer only changes an entry that is not.
- **16 December 2026, what each retention test pins (review finding 5).** A test that names a rule fails
  when that rule alone is taken out. The R1 tests purge inside the day of the entry that is left, where only
  the record of the purge says the key is ambiguous; the day itself has tests of its own, its edge included;
  and the test of two purges at once runs them again after a sync cached every purged row again. Two tests
  rest on a seam as well as on their rule: the race test hooks the sync's read of `lpb_purged_keys`, and
  the chunk tests of the purge hook its first write, which is now the books lock. Each fails loudly if its
  seam goes.
- **16 December 2026, the documents the review corrected (finding 6).** The traceability page now cites the
  disconnect checks that "restart and disconnect" rests on; says that the property test's refusal comes at
  the attempt's own time, after a sync saw both entries, and that a refusal later in the day is tested
  apart; and says what the check changes. `payments.md` no longer says that `purged` holds every purged
  job's fees: a job purged before any of its entries matched has its cached rows `unattributed` until
  usage retention takes them.
