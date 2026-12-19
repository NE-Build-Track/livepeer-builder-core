# Runtime evidence: ISS-35's four recovery runs, 16 December 2026

The four runs of [m4-traceability](../../product-specs/m4-traceability.md#observed-runs-still-to-do), on real
components and with real payments. **They are to be run again after ISS-49**, which replaces the code that finds a
job's charge, and on the release candidate. So the rows there stay "to do".

| Component | Identity |
| --- | --- |
| Engine | `releases/m4` at `ec6df607` (`0.3.0rc4.dev141+gec6df607`), from a clean clone, in the `both` role, SQLite |
| Batteries | `3ce0471`, embedded Kafka |
| Signer, discovery | livepeer/node `7fafb26` (v1.0.13) |
| SDK | livepeer-gateway 1.1.0 |
| Network | one funded wallet, and one public orchestrator on Arbitrum One |
| Spend | $0.000417 for these runs: three charges |

**What was different from the runbook.** It uses image jobs. The image runner refused this wallet's payments that day
(below), so each job was a chat on `blueclaw/chat/qwen3.8-27b`. Runs 1 and 3 asked for a long reply, to leave time to
stop something in the middle.

## The runs

| Run | What was done | What was seen | Result |
| --- | --- | --- | --- |
| **1. The engine is killed** | `kill` once the job's attempt was paid, then started again | The job is `uncertain`, `interrupted` / `restart`, `check`. No call to a runner after the restart. The same request again: 409 `operation_exists`, naming the job. One charge, class `uncertain`, billable 0, books `balanced` | pass |
| **2. Batteries is away** | Stopped right after a job ended | The sync fails 503, `cost_sync_error` is `unavailable`, and the job's cost is `pending`. `lpb costs verify` exits 2: it could not say. A job sent meanwhile fails `payment` / `signer_unavailable`, unpaid. Batteries and the signer were ready 2 seconds after they were started. A minute later the cost was final, `delivered`, and the books `balanced` | pass |
| **3. The signer is killed after it signed** | `kill` once the attempt was paid, while the job ran | The job succeeds. With the signer down, a sync finds no charge and the cost is `pending`: the event was still in the signer's outbox. A minute after the signer was recreated there is exactly one charge for the payment session, at Batteries and in the engine, and the books are `balanced` | pass |
| **4. The costs are rebuilt** | `lpb costs verify`, then a backup, a restore with the engine stopped, and the check again | Exit 0 both times: 9 jobs, 4 usage rows, no difference and nothing set aside | pass |

In run 3 the model spent its 900 tokens on reasoning, and the reply has no answer text. It was delivered and paid for.

No 503 from Batteries was seen while its accounting caught up (T28): it was ready before the first request.

## The image runner's refusal

`text-to-image` (twice) and `live/voice-agent` on one orchestrator answered 400, "quote cannot be paid within ticket
EV and funding limits", between 21:47 and 21:50 UTC. Nothing was signed, and each job's cost is `none`. The wallet had
0.2188 ETH on deposit and 0.12 ETH in reserve, of which that orchestrator can claim 0.0012. With livepeer/node
v1.0.13's defaults, its own `ticketTerms` accepts all of these quotes for such a wallet. The cause was not known when
this was written.

No address, credential or tenant id is recorded here.
