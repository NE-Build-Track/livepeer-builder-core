# Serving replicas: one owner and stateless serving processes

## Status

- Owners: agent (built), Mike (reviews; the decision change is his)
- Ticket: none yet — this proposal needs a D-decision before anything beyond the scaffold lands
- Current state: **proposed**. The design is written; the scaffold (opt-in setting + start-time gate) is
  on branch `feat/split-engine-serving-db-ownership`, uncommitted-for-review.

## Goal

Let one database be served by many engine processes: a single owner that keeps the queue, cost sync,
retention, restart recovery and live sessions, and any number of stateless serving replicas that
authenticate, read, run paid job calls and submit async jobs through the same conditional statements the
owner uses — with default behaviour unchanged for every existing deployment.

## Acceptance

- [ ] The design in [2026-12-30-serving-replicas.md](../../design-docs/2026-12-30-serving-replicas.md) is
      reviewed and turned into a D-decision (the "No HA" decision in
      [engine.md](../../contracts/engine.md#deployment-performance-and-recovery-assumptions) is amended in
      the contract; Mike's formal sign-off is still requested).
- [x] Scaffold: `LPB_OWNS_WORK` setting with refusals in the repo's style; default `true` keeps every
      deployment's behaviour byte-for-byte.
- [x] Scaffold: `start()` gates restart recovery and the cost-sync, retention and async-worker loops on
      `runs_jobs and owns_work`; a non-owning engine still requires the discovery address, checks the
      schema and serves.
- [ ] T22 (session `seq` numbering inside the locked transaction) fixed, or sessions documented as
      owner-written-only, before any replica writes a session row.
- [ ] A serving-replica test: two engines over one file database, one owning and one not; the non-owner
      submits an async job, the owner's worker claims and runs it; the non-owner's `start()` resolves
      nothing the owner holds.
- [ ] A decision on replica admission for immediate/stream calls (shared counter vs per-process limit).
- [ ] A decision on the wake: one `LPB_ASYNC_POLL_S` of submission latency accepted, or a Postgres
      `NOTIFY` wake required.
- [ ] Session stickiness (or owner-only sessions) decided with the enterprise apps, and the session proxy
      routes' behaviour on a replica stated in the REST contract.
- [ ] Later, if failover is wanted: owner election by advisory-lock heartbeat, built on the `QUEUE_LOCK`
      pattern, with its own key documented beside it.

## Progress

- 2026-12-30: seams verified in code (loops, recovery, session watchers, queue statements, wake path,
  T22/T44, "One engine, not two" in pymthouse). Design doc written. Scaffold added: setting, gate,
  tests. No route, store or protocol changes.

## Decision log

- 2026-12-30: **The "No HA" contract decision is amended.** [engine.md](../../contracts/engine.md#deployment-performance-and-recovery-assumptions) now states the owner-plus-serving-replicas topology (opt-in `LPB_OWNS_WORK`, default `true`) as an accepted
  design path superseding the prior no-HA decision. Mike's formal sign-off is still requested; no-HA is no
  longer treated as a hard blocker for this topology.
- 2026-12-30: **Database as the protocol, not a relay.** Serving talks to the shared store directly; the
  conditional-UPDATE claims and claim-number fencing in `store/job_queue.py` already make concurrent
  writers safe at the statement level. A relay would add an owner-down failure mode the database does
  not have.
- 2026-12-30: **Configuration, not election, chooses the owner in this step.** Election (advisory-lock
  heartbeat) changes what `start()` means and is deferred to the scale-out step, where failover needs it.
- 2026-12-30: **Sessions stay owner-only in this step.** Watchers, idle clocks and in-flight counts are
  process state; a replica builds no `SessionService` and its session routes answer the loud 501 of
  `ReservedSessions`. No replica writes a session row, so T22 does not gate this step.
- 2026-12-30: **One poll interval of submission latency is accepted for now.** The worker's wake is an
  in-process event (`services/async_jobs.py`); a cross-process submit is seen at the next poll. `NOTIFY`
  is the later optimisation, Postgres-only.