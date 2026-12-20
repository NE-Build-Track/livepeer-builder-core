# ISS-46: The versioned integration events feed

## Status

- **Owners:** Mike decides and reviews. Built by an agent under his review.
- **Ticket:** ISS-46
  ([Network-Engineering-SPE#51](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/51)).
- **Guide:** [iss-46-events-feed.md](../../design-docs/m4-guides/iss-46-events-feed.md).
- **Decisions:** D75 in [m4-decisions.md](../../design-docs/m4-decisions.md), with D83's names.
- **Branches:** one pull request per slice, each on the one before it: `tasks/mz/iss-46-event-log`, then
  `tasks/mz/iss-46-event-feed`.
- **Progress:** done. Both slices merged into `releases/m4` on 16 December 2026
  ([#294](https://github.com/NE-Build-Track/livepeer-builder-core/pull/294),
  [#295](https://github.com/NE-Build-Track/livepeer-builder-core/pull/295)), and Mike closed the ticket the same
  day with its evidence. The guide's test plan is marked: 33 items name their tests. Push delivery is #124, not
  part of this.
- **Follow-up:** nine items of the guide's
  [test plan](../../design-docs/m4-guides/iss-46-events-feed.md#test-plan-test-driven) name no test that
  shows all of them. Each is left `[ ]` there and says what is missing. Whether the commerce example reads
  this feed is open in [ISS-32's plan](iss-32-embedding-and-extensions.md), for Mike to decide.

## Goal

A tenant application keeps its own records in step with the engine by reading a versioned feed of job, usage
and cost events, without a Batteries credential, and can pick up where it left off.

## Acceptance

- [x] A versioned feed of job, usage and cost events, with stable ids and replay and de-duplication semantics,
  scoped so that a tenant application reads its own events.
- [x] A reporting or delivery failure preserves the state of the execution. Network cost, settlement and retail
  billing stay distinguishable.

## Progress

- [x] **15 December 2026, slice 1: the log.** `lpb_events` and its counter (migration 0024), written by the
  transaction that makes each change (`store/events.py`); a cost's revision and label decided where it is
  stored (`store/projections.py`). Shown by `tests/store/test_event_log.py` on SQLite and PostgreSQL.
- [x] **15 December 2026, slice 2: the feed.** `GET /v1/events`, its scope, pages, the 410, the epoch, event
  retention, the FakeEngine's events and the contract page. Shown by
  `tests/store/test_event_feed_reads.py`, `tests/unit/test_events_feed.py` and `tests/unit/test_fake_events.py`.
- [x] **20 December 2026, close-out.** Mike reviewed and merged both slices and closed the ticket on 16 December
  2026. The guide's test plan is marked: 33 items name their tests, and nine are left open, each with what no
  test shows yet (Status). This plan is in `completed/`.

## Decision log

- **15 December 2026, the two first slices of the guide are one.** `store/sql.py` had been split already
  (`store/jobs.py`), so the tidy-up that was left moved with the log.
- **15 December 2026, queued jobs end in four places.** The guide was written before ISS-26 was built. A queued
  job's cancel and the queue's time limit write `job.finished` too, one for each job they end. A claim
  writes nothing (D75 point 6).
- **15 December 2026, newer evidence looks again.** The guide says a save that lost a race is not tried again.
  That holds for the same evidence. A save from newer evidence does try again, as the store promised before
  (#158): stopping would leave the older figure until the next sync.
- **15 December 2026, payloads are kept as stored.** A session job's payload holds its raw manifests, which an
  actor may not see (D70 point 6). Slice 2 hides them when it is read, as every other read does.
- **15 December 2026, an actor's API key does not hold `events.read` by default.** ISS-29 left this question
  here. Keys already issued would not change, and the reader this feed is for, an application that follows
  all its users, uses an auditor key. An actor key is given the permission when it is issued.
- **15 December 2026, the log is an optional store protocol.** The guide gives `StoreMaintenance.purge` another
  argument. That would break a supplied store's `purge`, so deleting events is on `EventRepo`, beside
  reading them. A supplied store without it answers 501 and otherwise runs as before.
- **15 December 2026, events are deleted in chunks.** The guide has one transaction. Every other purge commits
  500 rows at a time so that a writer on SQLite never waits for the whole, and here each chunk raises the
  floor with it, so a reader between two chunks is told the truth.
- **16 December 2026, unset event retention follows job retention** (Mike; John's suggestion on #295). Deleting
  jobs after N days would otherwise leave each job's record in the log for ever. A set value still wins, shorter
  or longer, and with neither set everything is kept.
- **16 December 2026, two steps were missing from the resync** (#295 review). A restored log issues the same event
  ids again, so a reader forgets the ids it holds. And when jobs are kept for less time than events, a job can be
  gone from the list while its events are kept, so a reader takes those from the events after `floor`. The feed
  itself did not change. `tests/unit/test_events_resync.py` follows the page step by step through both.
- **15 December 2026, the commerce example still reads the jobs list.** D76 lets it, and changing it is one
  adapter (`examples/commerce/commerce_example/changes.py`). It is not needed for this ticket's acceptance.
