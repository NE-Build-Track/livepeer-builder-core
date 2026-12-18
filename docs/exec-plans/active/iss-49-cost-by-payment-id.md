# ISS-49: Match every charge to its job by the payment's own id

## Status

- **Owners:** Mike decides and reviews, John reviews. Built by an agent under Mike's review.
- **Ticket:** ISS-49
  ([Network-Engineering-SPE#60](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/60)).
- **Design:** [2026-12-16-cost-by-payment-id.md](../../design-docs/2026-12-16-cost-by-payment-id.md), approved by
  Mike and John on 17 December 2026 (#309). D88 in [m4-decisions.md](../../design-docs/m4-decisions.md).
- **Branches:** one feature branch, `tasks/mz/iss-49-cost-by-id`, which merges into `releases/m4` whole. One pull
  request per slice goes into it. It starts from `releases/m4` with #312, #313 and #314 merged in, so it cannot
  merge before they do.
- **Progress:** slice 1 is built.

## Goal

The engine records which charge at Batteries is a job's when the payment is signed, looks the charge up by that
id, and reads a job's cost seconds after the job ended. It stops guessing from a `manifest_id` that is not unique,
and stops asking every 30 seconds whether a job ran or not.

## Acceptance

From ISS-49, as amended on 17 December 2026. The cases behind each line are the design's
[tests that decide it](../../design-docs/2026-12-16-cost-by-payment-id.md#tests-that-decide-it).

- [ ] A payment's id at Batteries, and the number of its signings, are recorded with the attempt. A charge belongs
  to the attempt that holds its id, and to no other.
- [ ] A cost is final when every expected charge has arrived. Until then it is `pending`, in a read as well as when
  it is stored, so no job is billed too little.
- [ ] The engine asks 5 seconds after a paid job ends, again after 5 and 30 minutes while its cost is `pending`, and
  otherwise once an hour.
- [ ] A charge whose signer answer was lost stays unmatched: the cost is `uncertain`, nobody is billed, and the
  totals still balance.
- [ ] The `manifest_id` matching, `ambiguous`, the one-day window and the records of purged keys are gone. The books
  lock goes only when PostgreSQL shows it can.
- [ ] The engine always starts after the upgrade. A confirmed payment with no match stays `pending` and is listed,
  and an operator's answer for it is kept.
- [ ] Every case of the design is tested, on SQLite and PostgreSQL, and one paid run compares each job's cost with
  Batteries' own figure.

## Progress

- [x] **17 December 2026, slice 1: record.** The signer's `AuthID` and the counts of signings
  (`adapters/signer_state.py`), carried by `PaymentReport` through `on_signed`, the reply, the error, the stream and
  the reservation, and stored with the attempt and with the job's end (`store/payment_log.py`, migration 0027).
  Cost sync still matches by manifest. Shown by `tests/unit/test_payment_reports.py` and
  `tests/store/test_payment_log.py`.
- [ ] **Slice 2: look up.** Costs by id and by count, the stored decision that a cost is final, and the end of the
  matching, with purge and `lpb costs verify` reworked for it.
  Until it is in, slice 1 must not be released alone (#315 review): the matching still clears the id of an entry it
  calls `ambiguous`, and it locks attempts in the order of their manifests, where a job's end locks them by number.
- [ ] **Slice 3: when to ask.** The follow-up, its two retries, the hourly read, and the alert on a timer.
- [ ] **Slice 4: operate.** The command that settles what stays open, the report before and after the upgrade, and the
  contracts.
- [ ] **The books lock:** removed only if a purge and a sync at once lose nothing without it on PostgreSQL.
- [ ] **The paid run,** with its expected cost stated first. Mike starts it.

## Decision log

- **17 December 2026, one entry for each payment session, not for each signing.** John's implementation plan said
  each signing. A renewal signs under the same id, so the unique index would refuse a long call's second payment.
  The counts are on the entry.
- **17 December 2026, the counts are stored as each attempt ends too.** The design stores them with the job's end.
  A crash after a failover would then lose the counts of the attempt that had ended. The job's end still writes
  them, in its own transaction.
- **17 December 2026, a place in the call names a payment session.** Two sessions of one call may share a manifest
  and neither has an id before it is signed, so `PaymentReport.seq` says which is meant, and it is the row's `seq`.
- **17 December 2026, a transport says when paying is over.** A cancelled call returns no reply and no error of the
  engine's, so the recorder has `ended(payments)`, which the transport calls however the call ended.
- **17 December 2026, counts can be unknown without a crash.** A transport that outlives its deadline is dropped and
  reports none. They are stored as unknown, and the cost follows the rule of a crash. The job's class is its own.
- **17 December 2026, two entries with one id become `ambiguous` in the migration.** No database should hold such a
  pair. The unique index would fail on one and keep the engine from starting.
- **17 December 2026, final decisions are kept with the payment, not with the stored cost.** John's plan put them on
  the cost. `lpb costs verify` deletes every stored cost and works it out again, so they would be lost there.
- **17 December 2026, a downgrade is written and tested.** Restoring a backup would lose every job since.
