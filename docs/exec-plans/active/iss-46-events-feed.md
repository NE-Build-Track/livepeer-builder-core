# ISS-46: The versioned integration events feed

## Status

- **Owners:** Mike decides and reviews. Built by an agent under his review.
- **Ticket:** ISS-46
  ([Network-Engineering-SPE#51](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/51)).
- **Guide:** [iss-46-events-feed.md](../../design-docs/m4-guides/iss-46-events-feed.md).
- **Decisions:** D75 in [m4-decisions.md](../../design-docs/m4-decisions.md), with D83's names.
- **Branches:** one pull request per slice, each on the one before it: `tasks/mz/iss-46-event-log`, then
  `tasks/mz/iss-46-event-feed`.
- **Progress:** slice 1 (the log) is built. Slice 2 (the feed) is next. Push delivery is #124, not part of this.

## Goal

A tenant application keeps its own records in step with the engine by reading a versioned feed of job, usage
and cost events, without a Batteries credential, and can pick up where it left off.

## Acceptance

- [ ] A versioned feed of job, usage and cost events, with stable ids and replay and de-duplication semantics,
  scoped so that a tenant application reads its own events.
- [ ] A reporting or delivery failure preserves the state of the execution. Network cost, settlement and retail
  billing stay distinguishable.

## Progress

- [x] **15 December 2026, slice 1: the log.** `lpb_events` and its counter (migration 0024), written by the
  transaction that makes each change (`store/events.py`); a cost's revision and label decided where it is
  stored (`store/projections.py`). Shown by `tests/store/test_event_log.py` on SQLite and PostgreSQL.
- [ ] **Slice 2: the feed.** `GET /v1/events`, its scope, pages, the 410, the epoch, event retention, the
  FakeEngine's events and the contract page.
- [ ] **Close-out.** The guide's test plan marked, and this plan moved to `completed/` after Mike's review.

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
