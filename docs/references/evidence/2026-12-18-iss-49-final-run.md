# Runtime evidence: costs by payment id (ISS-49), the run on the last commit, 18 December 2026

The paid checks of [the ISS-49 plan](../../exec-plans/completed/iss-49-cost-by-payment-id.md) once more, after the
review of #315 to #318 was answered, on the commit that review left. It repeats
[the run earlier that day](2026-12-18-iss-49-cost-by-payment-id.md) and adds retention on a copy of the real
database, checked against the real ledger, and the refusal of a downgrade. The run was made between 01:20 and
01:45 UTC on 19 December.

| Component | Identity |
| --- | --- |
| Engine | `tasks/mz/iss-49-operate` at `480bc362`, in the `both` role, SQLite |
| Batteries | `3ce0471`, embedded Kafka |
| Signer, discovery | livepeer/node `7fafb26` (v1.0.13) |
| SDK | livepeer-gateway 1.1.0 |
| Network | one funded wallet, and one public orchestrator on Arbitrum One |
| Spend | $0.000002: two charges of $0.000001 and 29 of three sessions, $0.00000004 together |

## What was seen

| Check | What was done | What was seen | Result |
| --- | --- | --- | --- |
| **The upgrade** | A copy of the database from before 0027 (11 jobs) was reported on, upgraded, and checked against the real ledger | `lpb costs open` at 0026 and at 0027: nothing open, nothing that becomes `uncertain`. `lpb costs verify`: exit 0, no difference | pass |
| **The read 5 seconds after** | A job on `media/ffmpeg-metadata`, a fixed $0.000001. The runner took the payment and answered 404 | The payment has its payment session, `answered` 1, `unanswered` 0. The cost is `pending` at the reply and final 5.5 seconds later: `failed_after_payment`, one charge | pass |
| **A job that succeeds, with many signings** | A `media/ffmpeg-live` session of 60 seconds, over REST | While it is open its counts are unknown and its cost `pending`. It ends `max_duration` and its job `succeeded`, `answered` 20 and `unanswered` 0. Five seconds later 20 charges are stored and the cost is final: `delivered` | pass |
| **A session that ends by itself** | Such a session that was not used ended `idle` after 10 seconds | Its job `succeeded`, `answered` 4, four charges, `delivered`, final at the first read | pass |
| **Batteries is away** | Stopped as a job ended, started 14 seconds later | The read at 5 seconds fails, `cost_sync_error` is `unavailable`, the cost is `pending`, and `lpb costs open` names the payment, `open_for: charge` | pass |
| **What settle refuses** | A job that is not there, an id for a payment that has one, no reason; and a write-off of a payment that waits for nothing | Exit 2 with the reason for the first three, and no answer written. The fourth exits 0 and writes no answer | pass |
| **A write-off, and then the charge** | `lpb costs settle --write-off` while the charge was held in the signer's outbox. Then the signer was recreated | The cost is final at once, with no charge, and nothing is open. After the signer delivered, the next sync stores one new row and the cost is `corrected` to its fee. `lpb costs verify` exits 0 | pass |
| **The engine is killed** | `docker kill` 15 seconds into a session that was in use, then started again | The job is `uncertain`, `interrupted` / `restart`, `check`. The session is `closed`, `interrupted`. The payment kept its id, and its counts are unknown. Five charges are stored and the cost stays `pending`. The read that began exactly 5 minutes after the job ended decides it: `settled` is `waited`, the class `uncertain`, billable 0 | pass |
| **The books** | `lpb costs verify` and reconciliation of both actors at the end | Exit 0: 31 jobs, 108 usage rows, no difference, nothing set aside, nothing open. Both allocations `balanced`, nothing unattributed. No error in the engine's log | pass |
| **The costs are rebuilt** | The database was copied with the engine stopped, and `lpb costs verify` run on the copy | Exit 0: 31 jobs, 108 usage rows, no difference | pass |
| **Retention, against the real ledger** | On that copy, `lpb purge` with one day for jobs and for usage, then `lpb costs verify` | 13 jobs and 19 usage rows deleted. Each deleted row is recorded with its payment session and as counted, seven payment sessions are kept as purged jobs', and two allocations have a purged total. `lpb costs verify` exits 0: the totals of the purged fees agree with the provider's ledger. Nothing is open | pass |
| **A downgrade after a purge** | `migrate.downgrade` to 0026 on that copy | Refused, naming the three purge tables and the backup to restore. The revision is still 0027 | pass |

## What was different from the earlier runs

- **`live/voice-agent` was not offered.** `media/ffmpeg-live`, a persistent app at the same price on the same
  orchestrator, took its place. It answers 404 on `/healthz` through the proxy, which is enough to keep a session
  in use.
- **The live database had one column added by hand,** `lpb_purged_usage.counted`, which the review added to
  migration 0027 after this database ran it. No release has seen that migration.

## Not shown

- An image job: the actor has less than $0.02 left, and no allotment was raised.
- `lpb costs settle --payment-session` accepted on a real ledger, and with it the read of the provider's whole usage
  that comes before: no real payment lacks its id.
- A signing whose answer is lost in the middle of a call.
- PostgreSQL. The paid stack's engine is on SQLite.

No address, credential or tenant id is recorded here.
