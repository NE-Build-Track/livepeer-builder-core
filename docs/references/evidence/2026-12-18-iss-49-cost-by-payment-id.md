# Runtime evidence: costs by payment id (ISS-49), second run, 18 December 2026

A second paid run of [the ISS-49 plan](../../exec-plans/completed/iss-49-cost-by-payment-id.md), after the review
of #314 to #318 was answered. It repeats [the run of 17 December](2026-12-17-iss-49-cost-by-payment-id.md)
and adds what that one did not show: a paid job that succeeds, a job with many signings, a job the engine
died in, `lpb costs settle` against a real ledger, and the restore check. It also repeats ISS-35's [four
recovery runs](2026-12-16-iss-35-recovery.md) on the new code, with these jobs in place of chat jobs.

| Component | Identity |
| --- | --- |
| Engine | `tasks/mz/iss-49-operate` at `8bb0da37`, in the `both` role, SQLite |
| Batteries | `3ce0471`, embedded Kafka |
| Signer, discovery | livepeer/node `7fafb26` (v1.0.13) |
| SDK | livepeer-gateway 1.1.0 |
| Network | one funded wallet, and one public orchestrator on Arbitrum One |
| Spend | $0.000005: five charges of $0.000001 and 25 of a session, $0.00000003 together |

## What was seen

| Check | What was done | What was seen | Result |
| --- | --- | --- | --- |
| **The upgrade** | A copy of the database from before 0027 (11 jobs, 18 usage rows) was reported on and upgraded | `lpb costs open` at 0026 and at 0027: nothing open, nothing that becomes `uncertain`. The report left the file's journal mode as it was | pass |
| **The read 5 seconds after** | Four jobs on `media/ffmpeg-metadata`, a fixed $0.000001 each. The runner took each payment and answered 404 | Each has its payment session and `answered` 1. Each cost is `pending` at the reply and final 5.3 or 5.4 seconds later: `failed_after_payment`, one charge, billable 0 | pass |
| **A job that succeeds, with many signings** | A `live/voice-agent` session of 60 seconds, over REST | While it is open its counts are unknown and its cost `pending`. It ends `max_duration` and its job `succeeded`. `answered` is 20 and `unanswered` 0. Five seconds after it closed, 20 charges are stored and the cost is final: `delivered`, $0.000000024 | pass |
| **The engine is killed** (ISS-35 run 1) | `docker kill` 15 seconds into such a session, then started again | The job is `uncertain`, `interrupted` / `restart`, `check`. The session is `closed`, `interrupted`. The payment kept its id, and its counts are unknown. The same request again names the job. Five charges are stored and the cost stays `pending`. The read that began exactly 5 minutes after the job ended decides it: `settled` is `waited`, the class `uncertain`, billable 0 | pass |
| **Batteries is away** (ISS-35 run 2) | Stopped as a job ended, started 20 seconds later | The read at 5 seconds fails, `cost_sync_error` is `unavailable`, the cost is `pending`, and `lpb costs open` names the payment, `open_for: charge` | pass |
| **What settle refuses** | A job that is not there, an id for a payment that has one, and no reason | Exit 2 each time, with the reason, and no answer written | pass |
| **A write-off, and then the charge** (ISS-35 run 3) | `lpb costs settle --write-off` while the charge was still held in the signer's outbox. Then the signer was recreated | The answer is kept with who and why. The cost is final at once: `failed_after_payment`, no charge. Nothing is open. After the signer delivered, the next sync stores one new row and the cost is `corrected` to its fee. `lpb costs verify` exits 0 before and after | pass |
| **The books** | `lpb costs verify` after each step, and reconciliation of both actors at the end | Exit 0 each time. At the end: 21 jobs, 50 usage rows, no difference, nothing set aside, nothing open, both allocations `balanced` with nothing unattributed | pass |
| **The costs are rebuilt** (ISS-35 run 4) | The database was copied with the engine stopped, and `lpb costs verify` run on the copy | Exit 0: 21 jobs, 50 usage rows, no difference | pass |

## The same again, on the last commit

The review found three more things after this run, and their fixes changed how a cost is saved and when the
schedule reads. So the checks were run a third time that day, on `f2a19bf6`, for $0.000002: a paid job
(final 5.4 seconds after the reply), a 60-second session (`succeeded`, 20 signings, 20 charges, `delivered`
6 seconds after it closed), Batteries away with a write-off and the charge after it (`corrected`), the
engine killed in a paid session (`uncertain`, five charges, decided by the read exactly 5 minutes after the
job ended), the books (`lpb costs verify` exit 0 with 25 jobs and 77 usage rows, nothing open, both
allocations balanced) and the restore check (exit 0). Every one passed, as in the table above.

## What the run showed that the plan did not say

- **A session is charged once for each signing, and the counts match exactly.** 20 signings in 60 seconds, 20 usage
  rows. On 16 December a 60-second session had two rows
  ([#282](https://github.com/NE-Build-Track/livepeer-builder-core/issues/282)). The cost per second is
  unchanged.
- **No path of `media/ffmpeg-metadata` was found.** `/`, `/metadata`, `/v1/metadata`, `/process` and `/run` answer 404
  after the payment, and the runner publishes no OpenAPI document. Every unpaid request is refused 402, so a
  path cannot be looked for without paying.
- **`lpb costs verify` on a copy refuses a folder its user cannot write to** (exit 2), as its contract says. The first
  try of the restore check failed that way, and passed once the copy belonged to the engine's user.
- **The live database was at this branch's earlier 0027.** The review added a column to that migration
  (`lpb_purged_usage.payment_session_id`), so it was added by hand to this one database, which no release
  has seen.

## Not shown

- An image job: the actor has less than $0.02 left, and no allotment was raised for this run.
- A signing whose answer is lost in the middle of a call (`unanswered` above 0 on a job that ended by itself). The
  job the engine died in shows the same rule from unknown counts.
- `lpb costs settle --payment-session` accepted on a real ledger: no real payment lacks its id.
- PostgreSQL. The paid stack's engine is on SQLite, and a new database would need a tenant and allotments of its own.

No address, credential or tenant id is recorded here.
