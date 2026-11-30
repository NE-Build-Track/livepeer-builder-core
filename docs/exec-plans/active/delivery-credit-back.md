# Delivery confirmation and failed-job credits

## Status

Exploratory M4 work for tenant worker engines. The feature defaults off and awaits maintainer review.

## Goal

Let a tenant record whether a request reached its end user and fund failed deliveries from its
existing grant when its signer later refuses payment for exhausted allowance.

## Acceptance

- [x] Record one immutable decision per worker job ID or signed-ticket window.
- [x] Count only the fees of matched, applied wholesale charges.
- [x] Resume interrupted funding with the same allocation, amount and reference.
- [x] Exercise timeouts, concurrent rejections, grant shortfalls, allocation replacement and late marks.

## Progress

- [x] 2026-11-30 — Added the confirmation endpoint, payment evidence and durable credit batch.
- [x] 2026-11-30 — Exercised SQLite and PostgreSQL transaction fencing and the remote allocation precondition.

## Decision log

- 2026-11-30 — The tenant backend marks a job with its tenant admin credential at
  `PUT /v1/jobs/{job_id}/delivery` and sends `{"outcome":"delivered"}` or `{"outcome":"failed"}`.
  For streams it also supplies `window`, the signed-ticket event ID from the tenant's usage feed
  (provider usage-row ID when the event has no ID). This distinguishes ticket windows on the same request.
  M4's usage feed does not expose the ticket sequence. The worker request ID comes from
  `Livepeer-Job-Id`. Application marks can arrive before cost sync.
- 2026-11-30 — `LPB_DELIVERY_TIMEOUT_S` starts at dispatch for a request and at cost attribution for
  a stream window. The default is 300 seconds. `LPB_DELIVERY_CREDIT_BACK=true` enrolls new work only.
  A timeout or explicit failure is final. Repeating a mark succeeds and a conflicting mark returns 409.
- 2026-11-30 — Only an unpaid signer 402 for exhausted allowance triggers recovery. A frozen batch
  retains each unique usage ID and exact amount. Successful settlement advances the per-allocation
  watermark. A later usage row joins the next batch even if its payment predates the watermark.
  The provider transfer key survives a lost acknowledgement. Insufficient grant funds preserve
  the whole outstanding batch and emit `delivery.grant_shortfall`.
- 2026-11-30 — Enrolled jobs and their correlated usage persist through job and usage retention. This
  allows late charges to be reconciled. Production retention limits require a tenant settlement policy.
