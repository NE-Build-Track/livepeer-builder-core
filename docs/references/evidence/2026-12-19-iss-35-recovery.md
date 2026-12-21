# Runtime evidence: ISS-35's four recovery runs on the release, 19 December 2026

The four runs of [m4-traceability](../../product-specs/m4-traceability.md#observed-runs-still-to-do), on real
components and with real payments, on the released engine. They were first run on
[16 December](2026-12-16-iss-35-recovery.md), before ISS-49 replaced the code that finds a job's charge, and were to
be run again after it. This is that run, and it closes the rows.

| Component | Identity |
| --- | --- |
| Engine | `v0.4.0` (`898d4c6b`), `lpb --version` 0.4.0, in the `both` role, SQLite at migration 0027 |
| Batteries | `3ce0471`, embedded Kafka |
| Signer, discovery | livepeer/node `7fafb26` (v1.0.13) |
| SDK | livepeer-gateway 1.1.0 |
| Network | one funded wallet, and two public orchestrators on Arbitrum One |
| Spend | $0.080: four image charges of $0.020 and five of a session, $0.000000007 together |

## The runs

| Run | What was done | What was seen | Result |
| --- | --- | --- | --- |
| **1. The engine is killed** | `docker compose kill engine` 12 seconds into a paid `media/ffmpeg-live` session that was in use, then started again | The job is `uncertain`, `interrupted` / `restart`, `check`; one attempt, `paid`, its payment session kept, its counts unknown. The session is `closed`, `interrupted`. After the restart the log has `jobs.recovered` and `sessions.recovered` and no call to a runner. The same request again answers 200 with that session, closed, and pays nothing. Five charges are stored and the cost is `pending`; the read that began 5 minutes after the job ended makes it final: `uncertain`, billable 0, books `balanced` | pass |
| **2. Batteries is away** | An image job, and Batteries stopped half a second after the request was sent | The sync fails 503, `cost_sync_error` is `unavailable`, and the job's cost is `pending`. `lpb costs verify` exits 2: it could not say. Batteries was healthy 26 seconds after it was started, and the signer was recreated. No 503 from Batteries while it caught up (T28). A minute later the cost is still `pending` and the allocation's books do not balance, because the provider has the charge and the engine has not read it. The read 5 minutes after the job ended stores one charge: final, `failed_after_payment`, books `balanced` | pass |
| **3. The signer is killed after it signed** | `docker compose kill signer` half a second after an image job was sent, once its attempt was `paid` | The job ends, paid. With the signer down the cost is `pending` and the books balance: the event is in the signer's outbox. The signer is recreated. The read 5 minutes after the job ended stores exactly one charge for the payment session (`row_count` 1), and the books are `balanced` | pass |
| **4. The costs are rebuilt** | `lpb costs verify`, then `lpb backup`, `lpb verify`, a restore with the engine stopped, and the check again | Exit 0 both times: 36 jobs, 117 usage rows, no difference and nothing set aside. Nothing is open, and `/readyz` reports no error | pass |

## What is different from the runbook, and from 16 December

- **A cost that an outage left open is final after 5 minutes, not after one.** Since ISS-49 the engine reads usage
  5 seconds after a job ends, again 5 and 30 minutes after it while the cost is open, and every hour. A read that
  fails is not tried again sooner. In runs 2 and 3 the provider was back within half a minute, and the cost was
  final exactly 5 minutes after the job ended. `cost_sync_error` stayed `unavailable` until that read. An
  admin's `POST /v1/costs/sync` reads at once. The runbook's "after a minute" is corrected.
- **Run 1 used a session, and not an image job.** A job has to be running when the engine is killed, and the
  image runner did not hold one (below). The engine's part is the same: an attempt that paid and has no end.
- **For a session, the same request again answers 200 with the session, and not 409.** It is the session that
  `operation_ref` names, closed, and nothing is paid. The 409 of the runbook is the answer of `POST /v1/jobs`.

## The image runner

The two image jobs of runs 2 and 3 were paid, then answered 400 within half a second, `invalid_request_error`
"Unsupported or invalid input": `failed_after_payment`, $0.020 each. The runbook's `image` body had no path and no
`model`, and it now names both. **Why the runner refused is not known.** It gives the same answer to a first
request that it draws when asked again (T13 in ChatLPT's tracker), and to a field it does not take. Each job was
asked once (`max_attempts` 1), and only the runner's own log says which it was. *Corrected on 19 December 2026:
this page first gave the missing `model` as the cause.*

With `model` given, the runner (`text-to-image`, FLUX.2 klein 4B, on one orchestrator) answered 502 after 15
seconds, twice: `uncertain`, $0.020 each, billable 0. No picture was drawn in these runs. The refusal of 16
December ("quote cannot be paid within ticket EV and funding limits") was not seen: every payment was signed.
Later that day a new build of the runner was deployed, and the same request drew a picture at its first ask
(20:46 UTC, $0.0201, `delivered`).

No address, credential or tenant id is recorded here.
