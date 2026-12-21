# Runtime evidence: ISS-49's follow-ups on real payments, PostgreSQL and a lost signer answer, 20 December 2026

What [the ISS-49 plan](../../exec-plans/completed/iss-49-cost-by-payment-id.md) left unshown on real components:
an engine on PostgreSQL, a signer's answer lost after it signed, and an id accepted by `lpb costs settle`. Mike
asked on 20 December 2026 for them to be shown, for under $0.01. The run was made between 23:46 and 23:56 UTC on
20 December, on the paid dev stack. Its engine was moved, for the run alone, onto a new PostgreSQL database and
behind a proxy in front of its signer. Then it was put back on its own database and signer.

| Component | Identity |
| --- | --- |
| Engine | `releases/m4` at `2f576ce7` (`0.4.1.dev92+g2f576ce7`), in the `both` role, on a new PostgreSQL 16 database |
| Batteries | `3ce0471`, embedded Kafka |
| Signer, discovery | livepeer/node `7fafb26` (v1.0.13) |
| SDK | livepeer-gateway 1.1.0 |
| Network | one funded wallet; chat on `blueclaw/chat/qwen3.8-27b` (open pool), Arbitrum One |
| Spend | $0.000278: two charges of $0.000139. A new actor, `pg-alice`, was allotted $0.02 from the tenant's grant |

**How the answer was lost.** A small proxy stood at the engine's `LPB_SIGNER_URL` and sent every request on to
the signer. The first `POST /generate-live-payment` was read whole from the signer, so the signer had signed and
Batteries had charged, and then the engine's connection was dropped with no answer. Its log names paths and
statuses only: `DROPPED the answer to POST /generate-live-payment: the signer said 200, 2094 bytes`. Every later
request was passed on.

## What was seen

| Check | What was done | What was seen | Result |
| --- | --- | --- | --- |
| **PostgreSQL from nothing** | The engine started on an empty database; `lpb bootstrap-admin`; `pg-alice` allotted $0.02 and given an actor key | The database was at revision 0027 when the engine was ready. The allotment is `active`, its key in the engine's secret store | pass |
| **A lost first answer** | One chat job, `max_attempts` 1, while the proxy dropped the signer's answer | 503 `job_failed`: "the signer gave no answer while signing; it may have charged", category `payment`, recovery `check`. The job is `uncertain`, `payment_unknown` / `signer_unknown`. Its payment has no id, payment state `unknown`, `unmatched` | pass |
| **Nobody is billed, and the books balance** | A cost sync, then the job's cost and `pg-alice`'s reconciliation | The sync stored the one charge. The cost is final at once: $0, billable $0, class `uncertain`. The books balance; the charge, $0.000139, is the one unattributed row ([payments.md](../../contracts/payments.md#correlation)) | pass |
| **The id, from the provider's usage** | The tenant's usage, read as an operator would, for `pg-alice`'s allocation | One row, whose `manifest_id` is the job's session's, gives the payment session. `lpb costs open` lists nothing: a lost answer is final at once, and waits for nobody | pass |
| **`lpb costs settle` takes the id** | `lpb costs settle --job … --payment-session … --by mike --reason …`, beside the running engine | Exit 0. The answer is kept: `payment_session`, the id, who and why. After the next sync the payment is `matched` and its state is still `unknown`. The cost is `corrected`: $0.000139, billable $0, class `uncertain`. The books balance, with nothing unattributed | pass |
| **A job that pays, on PostgreSQL** | The same chat job again, the proxy passing everything on | 200 in 1.6 s. The cost is `pending` 5 seconds after it ended, and `observed` by 15 seconds: $0.000139, billable, `delivered`. Nobody asked for a sync | pass |
| **The books** | `lpb costs verify`, `lpb costs open` and `pg-alice`'s reconciliation | Exit 0: 2 jobs, 201 usage rows, no difference, nothing set aside, nothing open. Balanced: $0.000278 spent, one charge `delivered` and one `uncertain` | pass |
| **Back as it was** | The engine restarted on its own SQLite database and the real signer | Ready, at revision 0027, nothing open. The proxy and the PostgreSQL database were removed | pass |

## Also checked that day, without money

- **Migration 0027 on every engine database on this machine.** Each was compared with the schema the current code
  writes:
  - These match it: the paid dev stack's database, patched by hand on 18 December; ChatLPT's; inference-gateway's;
    and the three engines of the proof's configuration 2.
  - These are at an earlier revision, so their upgrade runs the final 0027: older copies, and a measurement
    stack's.
  - Two snapshots of the paid database, taken during the runs of 17 and 18 December, held an earlier draft of
    0027. They are deleted.
  - Only one release, `v0.4.0`, includes 0027, and its 0027 is the one on `releases/m4` today, so no published
    package carried a draft. Only a database run from the ISS-49 branch before it merged could.
- **The books lock on PostgreSQL** (`tests/store/test_books_lock.py`). Each pair of a purge and another writer was
  run in both orders, with the lock and without it. `lpb costs settle` needs the lock. Without it, an id given
  while the purge of usage takes that charge counts it twice: on the job, and in the purged total. A write-off
  over an allocation fails while the purge of jobs runs. A sync, `settle_waited` and the engine's own late id
  lose nothing without it. The lock stays.

## Not shown

- `lpb costs settle --write-off`, and retention, on a PostgreSQL engine with real usage. The store suite runs
  both on PostgreSQL; the 18 December run showed them on real usage with SQLite.
- A lost answer on a renewal of a running session. The first answer was the one lost here.

No address, credential or tenant id is recorded here.
