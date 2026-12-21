# Runtime evidence: costs by payment id (ISS-49), 17 December 2026

A first paid run of [the ISS-49 plan](../../exec-plans/completed/iss-49-cost-by-payment-id.md), on real
components. It is not the whole of the plan's paid checks: no paid job succeeded, and no job signed more
than once. See "Not shown".

| Component | Identity |
| --- | --- |
| Engine | `tasks/mz/iss-49-operate` at `31b6ef50`, in the `both` role, SQLite |
| Batteries | `3ce0471`, embedded Kafka |
| Signer, discovery | livepeer/node `7fafb26` (v1.0.13) |
| SDK | livepeer-gateway 1.1.0 |
| Network | one funded wallet, and one public orchestrator on Arbitrum One |
| Spend | $0.0000019: two charges of $0.00000097 |

## What was seen

| Check | What was done | What was seen | Result |
| --- | --- | --- | --- |
| **The upgrade** | The database of the runs of 16 December (0026: 11 jobs, 18 usage rows, 6 matched payments) was upgraded | `lpb costs open` before and after: nothing open. `lpb costs verify` against the real ledger: exit 0, no difference. No cost changed | pass |
| **A payment's id is stored** | A job on `media/ffmpeg-metadata`, a fixed $0.000001. The runner took the payment and answered 404 (the path was wrong) | The payment has its payment session, `answered` 1, `unanswered` 0. The cost is `pending` the moment the job ends | pass |
| **The read 5 seconds after** | The same job | 5.3 seconds after the reply the cost is final: `failed_after_payment`, one charge, billable 0. The charge was readable at Batteries within 5 seconds | pass |
| **Batteries is away** | Stopped as a second such job ended, started 30 seconds later | The read at 5 seconds fails, `cost_sync_error` is `unavailable`, the cost stays `pending`. The read at 5 minutes succeeds and finds no charge. `lpb costs open` names the payment, `open_for: charge` | pass |
| **The read at 30 minutes** | The signer was recreated 6 minutes after that job, and nothing else was done | The engine read usage exactly 30 minutes after the job ended, and the cost became final with its one charge. No read was made between 5 and 30 minutes | pass |
| **A refusal** | An image job, with $0.02 not left in the actor's allotment | The signer answers 402. The job fails `payment` / `allowance_exhausted`, unpaid, the cost is `none` at once, and the payment counts no signing | pass |
| **The books** | `lpb costs verify` after each job | Exit 0 each time. At the end: 14 jobs, 20 usage rows, no difference, nothing set aside, nothing open | pass |

## What the run showed that the plan did not say

- **The signer does not deliver its events again after Batteries restarts.** It retried every 30 seconds for six
  minutes and failed each time, until it was recreated. The dev stack's README says to recreate the signer
  after Batteries. In the stack the signer uses Batteries' network, which a restart replaces. An operator
  who restarts only Batteries sees costs stay `pending`, with the alert after an hour. The charge is not
  lost: the event is in the signer's outbox.
- **`blueclaw/chat/qwen3.8-27b` was not in the dev stack's list.** Only its successor was, priced per token, which
  the engine does not pay. The dev stack finds runners through the chain's registrations and two aggregators,
  and `open-pool`'s own list was not read. *Corrected on 19 December 2026: this page first said the app was gone.
  That day `open-pool`'s own list offered it, priced per second, while the dev stack's list still had no entry of
  `open-pool`.*

## Not shown

- A paid job that succeeds (`delivered`). The id and the counts take the same path, and only the cost class differs.
- A job with several signings, where `answered` is above 1 and the charges are counted against it.
- A signing whose answer is lost (`unanswered`), and the five minute rule that follows it.
- `lpb costs settle` against a real ledger.
- PostgreSQL. This run was on SQLite.

No address, credential or tenant id is recorded here.
