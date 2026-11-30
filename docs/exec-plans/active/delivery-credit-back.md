# Delivery confirmation and failed-job credits

## Status

Exploratory M4 work for tenant worker engines. The feature defaults off and awaits maintainer review.

## Goal

Credit the tenant user's allocation from the grant once execution or delivery has definitively failed
and Batteries has applied an attributable charge.

## Acceptance

- [x] Credit in either event order and recover after downtime, without waiting for a balance rejection.
- [x] Preserve the successful failover attempt, held uncertain charges, and individual stream decisions.
- [x] Resume interrupted funding with the same allocation, amount and reference.
- [x] Exercise deadlines, concurrent recovery, grant shortfalls, allocation replacement and late marks.

## Progress

- [x] 2026-11-30 — Added the opt-in execution and downstream-delivery policies and durable credit batch.
- [x] 2026-11-30 — Verified event ordering, mixed windows, gross and billable reads, provider replay,
  and transaction fencing on SQLite and PostgreSQL.

## Decision log

- 2026-11-30 — `LPB_DELIVERY_CREDIT_BACK=true` enrolls new worker jobs. The default `engine`
  policy reuses M4's execution classifier. It credits a definitive paid failure, including a
  paid failed attempt a job fails over from. A successfully returned or stored result is delivered.
  A transport timeout that left execution uncertain stays held. Neither elapsed time nor a tenant
  mark can override engine-confirmed delivery.
- 2026-11-30 — A tenant that controls a later end-user handoff chooses `LPB_DELIVERY_CONFIRMATION=application`.
  Its backend calls `engine.delivery.mark(...)` with a tenant admin context, or the equivalent
  authenticated HTTP adapter. Per-request or per-ticket-window marks are immutable. A missing mark
  expires after `LPB_DELIVERY_TIMEOUT_S`, from dispatch for ordinary jobs and first attribution
  for stream windows. Stream keys use the signed-ticket event ID, falling back to the provider
  usage-row ID. M4's usage feed exposes neither ticket sequence nor window timestamps.
- 2026-11-30 — The worker settles eligible fees on a failed application mark, committed execution
  evidence, cost import, and the cost worker's periodic recovery pass. The same pass runs after
  restart, including if a previously drained grant is replenished. An unpaid signer 402 can also
  retry once when credit is already owed. Each provider usage-row ID enters at most one transfer.
  The persisted amount, membership and provider key survive a lost acknowledgement. An insufficient
  grant preserves the full batch and logs `delivery.grant_shortfall`.
- 2026-11-30 — The snapshot behind job and recent cost reads combines M4's wholesale evidence with
  final application marks. A delivered sibling window retains its billable fees. Failed and
  awaiting application windows contribute zero. Gross fees, provider spent and the execution
  class rollups continue to report network usage.
- 2026-11-30 — Enrolled jobs and their correlated usage survive job and usage retention for late
  charges. Production retention limits need a tenant settlement policy. A transfer holds the
  allocation row through its external acknowledgement. SQLite takes a writer lock during that call.
