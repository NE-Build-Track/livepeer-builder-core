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
- **Progress:** done. All four slices merged into `releases/m4` (#315 to #318) and were released in `v0.4.0`;
  ISS-49 closed by 19 December 2026. Its follow-ups were shown on 20 December 2026: an engine on PostgreSQL, a
  signer answer lost after it signed, and an id given by `lpb costs settle`, all on real payments
  ([evidence](../../references/evidence/2026-12-20-iss-49-follow-ups.md)). Migration 0027 was checked on every engine database on that machine.
  The books lock stays: PostgreSQL shows that `lpb costs settle` needs it (`tests/store/test_books_lock.py`).
- **Follow-up, for Mike:** on PostgreSQL the lock could go from `apply_usage` and `settle_waited`, which lose
  nothing without it. It is kept in all four places (decision log, 20 December 2026).

## Goal

The engine records which charge at Batteries is a job's when the payment is signed, looks the charge up by that
id, and reads a job's cost seconds after the job ended. It stops guessing from a `manifest_id` that is not unique,
and stops asking every 30 seconds whether a job ran or not.

## Acceptance

From ISS-49, as amended on 17 December 2026. The cases behind each line are the design's
[tests that decide it](../../design-docs/2026-12-16-cost-by-payment-id.md#tests-that-decide-it).

- [x] A payment's id at Batteries, and the number of its signings, are recorded with the attempt. A charge belongs
  to the attempt that holds its id, and to no other. Slices 1 and 2 (`tests/unit/test_payment_reports.py`,
  `tests/store/test_payment_log.py`, `tests/store/test_charges.py`), and the paid runs of 17 and 18 December.
- [x] A cost is final when every expected charge has arrived. Until then it is `pending`, in a read as well as when
  it is stored, so no job is billed too little. `tests/store/test_charges.py`; on real payments, a session of 20
  signings and 20 charges (18 December).
- [x] The engine asks 5 seconds after a paid job ends, again after 5 and 30 minutes while its cost is `pending`, and
  otherwise once an hour. `tests/store/test_cost_schedule.py`; on real payments on 17 December, and on PostgreSQL
  on 20 December: `pending` 5 seconds after the job, `observed` by 15 seconds, with no sync asked for.
- [x] A charge whose signer answer was lost stays unmatched: the cost is `uncertain`, nobody is billed, and the
  totals still balance.
  `tests/unit/test_signing_intent.py::test_a_signer_that_gives_no_answer_keeps_the_manifest_and_an_uncertain_job`
  (`uncertain`, no fee and nothing billable, the charge unattributed); the balance on real payments on 20 December,
  with the answer dropped after the signer had signed ([evidence](../../references/evidence/2026-12-20-iss-49-follow-ups.md)).
- [x] The `manifest_id` matching, `ambiguous`, the one-day window and the records of purged keys are gone (slice 2,
  #316). The books lock goes only when PostgreSQL shows it can: it showed it cannot, so the lock stays
  (`tests/store/test_books_lock.py`).
- [x] The engine always starts after the upgrade. A confirmed payment with no match stays `pending` and is listed,
  and an operator's answer for it is kept. `tests/store/test_payment_answers.py`, `tests/unit/test_costs_settle.py`;
  the upgrade of a real database on 17 December, and an id kept by `lpb costs settle` on 20 December.
- [x] Every case of the design is tested, on SQLite and PostgreSQL (the CI's store suite on PostgreSQL 16), and one
  paid run compares each job's cost with Batteries' own figure: `lpb costs verify` and reconciliation against the
  real ledger on 17, 18 and 20 December, the last on PostgreSQL.

## Progress

- [x] **17 December 2026, slice 1: record.** The signer's `AuthID` and the counts of signings
  (`adapters/signer_state.py`), carried by `PaymentReport` through `on_signed`, the reply, the error, the stream and
  the reservation, and stored with the attempt and with the job's end (`store/payment_log.py`, migration 0027).
  Cost sync still matches by manifest. Shown by `tests/unit/test_payment_reports.py` and
  `tests/store/test_payment_log.py`.
- [x] **17 December 2026, slice 2: look up.** Costs by id and by count (`services/cost_classes.py`,
  `store/charges.py`), the stored decision that a payment waits no longer, and the end of the matching, with purge
  and `lpb costs verify` reworked for it. Slice 1 must not be released without it (#315 review): the matching
  cleared the id of an entry it called `ambiguous`, and locked attempts in another order than a job's end does.
  Shown by `tests/store/test_charges.py`, `tests/store/test_replay_properties.py` and
  `tests/store/test_retention_effects.py`.
- [x] **17 December 2026, slice 3: when to ask.** The follow-up, its two retries, the hourly read, and the alert on
  a timer (`services/cost_schedule.py`). Shown by `tests/store/test_cost_schedule.py`, which runs the loop's steps
  at the times it names.
- [x] **17 December 2026, slice 4: operate.** `lpb costs open`, which also reads a database before the upgrade,
  and `lpb costs settle` (`runtime/cost_settlement.py`, `store/payment_answers.py`), with the upgrade from 0026
  and the contracts. Shown by `tests/store/test_payment_answers.py` and `tests/unit/test_costs_settle.py`.
- [x] **The books lock:** removed only if a purge and a sync at once lose nothing without it on PostgreSQL.
  It stays. Tested on 20 December 2026 (`tests/store/test_books_lock.py`), each pair in both orders, with the lock and
  without it. A sync, `settle_waited` and a late id lose nothing without it. `lpb costs settle` needs it: an id
  given while the purge of usage takes its charge counts that charge twice once the ledger is read again
  (`test_without_the_lock_an_operator_s_id_and_a_purge_of_its_charge_count_it_twice`).
- [x] **The paid run.** Twice, at Mike's word. On 17 December 2026 for $0.0000019
  ([evidence](../../references/evidence/2026-12-17-iss-49-cost-by-payment-id.md)): the upgrade of a real
  database, an id stored, the reads at 5 seconds, 5 minutes and 30 minutes, an outage of Batteries, a refusal.
  On 18 December for $0.000005, after the review
  ([evidence](../../references/evidence/2026-12-18-iss-49-cost-by-payment-id.md)): a session that succeeds
  with 20 signings and 20 charges, an engine killed in a paid job and the five minute rule, a write-off on the
  real ledger and the charge that came after it, and the restore check. Once more that day on the last commit,
  `480bc362`, for $0.000002 ([evidence](../../references/evidence/2026-12-18-iss-49-final-run.md)): the same
  checks, and retention on a copy of the real database checked against the real ledger, and a downgrade
  refused after a purge. What those runs left unshown was shown later: an image job on `v0.4.0` on 19 December
  (row B of [the M4 matrix](../../references/evidence/2026-12-19-m4-matrix.md), $0.019993, `delivered`), and an
  engine on PostgreSQL, a lost signer answer and an id accepted by `lpb costs settle` on 20 December, for
  $0.000278 ([evidence](../../references/evidence/2026-12-20-iss-49-follow-ups.md)).

## Decision log

- **20 December 2026, the books lock stays.** The race tests on PostgreSQL show that `lpb costs settle` needs it
  against the purge of usage, or a charge is counted twice, and against the purge of jobs, or a write-off fails.
  It is kept in `apply_usage` and `settle_waited` too, where no interleaving lost anything without it: one lock
  over the books is simpler to reason about. Removing it there is Mike's call.
- **20 December 2026, migration 0027 was checked on every engine database on that machine,** as John asked. Only
  two snapshots of the paid database from 17 and 18 December held a draft of it, and they are deleted. Only
  `v0.4.0` ships 0027, and it ships the final one.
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
- **17 December 2026, every ended job's cost is open, not a paid one's alone.** The design marks paid jobs. With the
  mark on all, the stored cost of a free job (`none`) is worked out by the same worker, and nothing else has to look
  for jobs without one. It asks nobody: there is no charge to look for.
- **17 December 2026, the rule of a final cost exists twice and is tested as one.** `cost_classes.waits` judges one
  payment session, `charges.waiting` asks the database of all of them, and `tests/store/test_charges.py` puts every
  kind of session to both.
- **17 December 2026, a charge counted as purged must not get an owner.** The property test found it: a charge
  that retention deleted and the last page brought back would be counted in the purged total and on the job. A charge
  precedes its id by seconds, so only an operator's answer could do it. The settle command has to refuse it.
- **17 December 2026, within an engine one sync runs at a time, an admin's too.** A second waits and then reads again.
  Two overlapped before, and were only kept from counting a row twice.
- **17 December 2026, the age of open costs is counted every minute, and only while one is open.** An idle engine
  makes no query for it.
- **17 December 2026, the two commands are `lpb costs open` and `lpb costs settle`, and there is no route.** An answer
  changes what somebody is billed, so it is given on the engine's own host, by whoever can read its database.
- **17 December 2026, a lost first answer can be given its id too.** The design gives an id to old payments. The same
  answer gives the operator back the link the engine never had. The job stays `uncertain` and nobody is billed.
- **17 December 2026, an old payment that is written off with no charge is `delivered` at no fee,** when its job
  succeeded. The operator has said there is nothing to wait for, and the job was delivered.
