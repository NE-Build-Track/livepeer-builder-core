# ISS-36: Funded journeys across the acceptance matrix

> **Questions locked on 12 and 13 November 2026.** Mike answered every open question; see [Questions
> locked](#questions-locked). Where an answer differs from the proposal below, the answer wins, and that
> section says which part it replaces. The answers are decision D80 in
> [m4-decisions.md](../m4-decisions.md).
>
> **Amended on 18 November 2026** by the payment clearinghouse (D82 to D86). See [Amended on 18
> November 2026](#amended-on-18-november-2026).
>
> **The reference app changed on 15 December 2026**: ChatLPT, not the builder console. See [The reference
> app, 15 December 2026](#the-reference-app-15-december-2026).

**Status:** proposal for discussion, 29 October 2026. Nothing here is decided until it is locked.\
**Tracker:** ISS-36 ([Network-Engineering-SPE#50](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/50)),
source task V2.\
**Owner:** Mike. **Reviewers:** Mike, John.\
**Verified against:** builder-core `releases/m3` at `d3df806`; console `main` at `938db3e`; ChatLPT
(pins builder-core `2134e29`); the M3 scope decision of 21 October.

## Done when

- The matrix selected in ISS-19 is complete: **all seven outcomes** across the required execution modes,
  interfaces, integration modes and **both payment configurations**, with pinned versions and real
  payment observations.
- Reproducible commands, results and correlation evidence are retained, with explicit limitations. No
  full-catalog or Cartesian-product obligation. ISS-39 (M5) rechecks the final artifacts.

**Depends on:** ISS-19 (#32), ISS-25 (#38), ISS-31 (#45), ISS-32 (#46), ISS-33 (#47), ISS-34 (#48),
ISS-35 (#49). **External:** H4 (funded environment).

## Current state (verified)

| Input | State | Where |
| --- | --- | --- |
| ISS-19 matrix | Dimensions named, rows not chosen: async (ISS-26), persistent (ISS-27), MCP (ISS-30), embedded vs service (ISS-32), enterprise auth (ISS-33), "the second payment configuration (ISS-31)" | console `docs/product-specs/m3-journey.md`, "What M3 covers, and what moves to M4" |
| ISS-25 method | Agent runs, Mike watches, after a dry run, on merged code; key issued through the console; operator funding shown; costs followed to their final class; **$1 cap** across dry and final runs; expected cost stated before each paid run | M3 decision 8 (`2026-10-21-m3-reference-app-and-scope.md`) |
| ISS-25 run | Done: the 2 November run counted as the dry run, and the final run was on 9 November | console `docs/references/evidence/2026-11-09-iss-25-funded-journey.md` |
| Observed prices (21 Oct dev runs) | Chat (Qwen, streamed) $0.000111, one ticket; image (FLUX schnell) $0.003007, one ticket | `m3-journey.md` |
| Evidence precedent | Markdown per run: component pins table, ids per step, Batteries rows behind each cost, reconciliation, "Not covered" | `docs/references/evidence/2026-10-19-dev-stack-session-log.md` |
| Evidence collector | **Not found.** Evidence has been assembled by hand from REST and Batteries reads | |
| Live probe | Proposed by ISS-23 (`scripts/live_probe.py`), not built | ISS-23 guide |
| Payment configurations | Configuration 1 = self-hosted payments, the console stack (ISS-13). Configuration 2 = a payment clearinghouse, with the enterprise's engine in its `work` role (ISS-31 guide, rewritten 18 November) | |

Note: until 18 November the second configuration was a separately operated payment service that ran
`per_application`. It is now a payment clearinghouse, and `per_actor` is the only allocation mode (D82).

## Decision proposed

**Seven rows that cover every value of every dimension at least once (a covering set, not a product),
each run end to end with all seven outcomes; one evidence record per row produced by a collector script
from the job ids; a $3 cap across dry and final runs; the ISS-25 procedure (agent runs, Mike watches).**

### The matrix

| Row | Job | Mode | Interface | Integration | Access (outcome 1) | Payment configuration |
| --- | --- | --- | --- | --- | --- | --- |
| **A** | Chat, Qwen, streamed | immediate | REST (console) | service | engine actor key | 1, `per_actor` |
| **B** | Image, FLUX schnell | immediate | REST (console) | service | enterprise sign-in (ISS-33, the console's OIDC flow) | 1, `per_actor` |
| **C** | Image, FLUX schnell | **async** | REST (console) | service | engine actor key | 1, `per_actor` |
| **D** | First ISS-27 endpoint | **persistent** | REST (console) | service | engine actor key | 1, `per_actor` |
| **E** | Chat, Qwen | immediate | **MCP** (pinned client, ISS-30) | service | JWT from the enterprise provider | 1, `per_actor` |
| **F** | Image, FLUX schnell | async | **MCP** (status and result tools) | service | JWT | **2**, payment clearinghouse |
| **G** | Chat, Qwen, streamed | immediate | facade | **embedded** (ChatLPT) | ChatLPT's own sign-in | **2**, payment clearinghouse |

Coverage check: modes (A, C, D); REST and MCP (A, E); service and embedded (A, G); standalone and
enterprise access (A, B); configuration 1 and 2 (A, F, G). Two rows on configuration 2 because one
alone could not show both interfaces. ChatLPT moves to `per_actor` and runs its embedded engine in the
`work` role (#116), so row G is also the proof that ISS-31 names.

**Failure and recovery observations** ride on the rows, not extra rows: on row A, a second job with
the allocation paused (an understandable failure before payment, $0); on row C, the engine restarted
while the async job is queued (ISS-35 observed check); on row D, the session closed by
`max_duration_s`.

### The seven outcomes, per row

| # | Outcome | Evidence field |
| --- | --- | --- |
| 1 | One credential | credential kind and id (key id, or JWT issuer and subject); never the token |
| 2 | Discover | offering, orchestrator, `observed_at` from the engine |
| 3 | Rate | amount, currency, unit, source and age, before submission |
| 4 | Invoke | job id, `operation_ref`, mode, the exact command or tool call |
| 5 | Result or failure | state, result reference and content type, SHA-256 of a stored result; failure kind and reason |
| 6 | Pay without crypto | allocation id; per attempt `manifest_id`, `payment_state`, `payment_session_id`; operator funding step and its id |
| 7 | Usage and charge | Batteries usage row ids and fees; `JobCost` status, class per attempt, `fees`, `billable`; reconciliation `balanced` |

### Evidence format

- **One JSON record per row**, `docs/references/evidence/m4-matrix/<row>.json`, and **one Markdown page**
  for the run, `docs/references/evidence/<date>-m4-matrix.md`, in the 19 October style: pins table,
  one section per row with the outcome table, limitations, "Not covered".
- **Pins** in every record: builder-core commit, console, ChatLPT, livepeer/node, clearinghouse-batteries,
  SDK, MCP client and version, discovery list, Compose project names.
- **Collector:** new `scripts/collect_evidence.py --row C --job <id> [--job <id>]`. It reads the engine
  with an auditor credential (`GET /v1/jobs/{id}`, `/cost`, `/v1/offerings`, `/v1/admin/reconciliation`)
  and Batteries with a read-only token (`GET /v1/usage?allocation_id=…&manifest_id=…`), and writes the
  JSON. It never writes, never prints a token, and fails when a job's cost is still `pending`, when
  reconciliation is still not balanced after a sync (it reads `False` while Batteries' `spent` is
  ahead of the synced rows, `services/costs.py:232-240`), or when a usage row has no matching session.
  It is the same
  correlation for every row, however the job was submitted.
- **Commands** are recorded as run: `curl` from the console's request panel ("Copy as curl"), the MCP
  client's command line, ChatLPT's request, each with credentials replaced by variable names.

### Budget

| Item | Expected | Basis |
| --- | --- | --- |
| Chat jobs (A, E, G) | about $0.0001 each | observed 21 Oct |
| Image jobs (B, C, F, recovery on C) | about $0.003 each | observed 21 Oct |
| Persistent session (D) | advertised rate × at most 60 s | stated before the run from the catalog |
| Dry runs | the same rows once more | |

**Cap $3 across dry and final runs** (M3 capped $1 for two jobs; seven rows, a session and a second
configuration need more headroom). The expected cost is stated before each paid run; spend is read
from Batteries after each row; the run stops when the cap would be passed.

### Runbook

1. **Preconditions.** ISS-31 to ISS-35 merged; console, ChatLPT and the MCP client pinned to the same
   builder-core merge; `lpb payments check` green on both configurations; ISS-35's `lpb costs verify`
   clean; the wallet's deposit and reserve funded; one signer per wallet (ChatLPT, the console stack and
   the configuration 2 clearinghouse share it today), so rows run one configuration at a time.
2. **Dry run** of every row on the same stacks, with the expected cost stated first; fix and re-pin
   before the final run.
3. **Per row, final run** (agent driving, Mike watching):
   1. state the row, the pins and the expected cost;
   2. admin step, shown: issue the credential and allot the allocation. In configuration 2 the
      clearinghouse admin onboards the tenant and tops up its grant, and the tenant admin allots;
   3. outcomes 2 to 5 through the row's interface;
   4. wait for the cost to leave `pending` (cost sync every 30 s), or `POST /v1/costs/sync`;
   5. `scripts/collect_evidence.py`; check the record; note anything unexpected.
4. **Stop rules.** Cap reached; a cost class other than expected; reconciliation unbalanced; a
   job `uncertain` outside the recovery observation. Stop, record, investigate; do not repeat a paid row
   until the cause is known.
5. **Write-up** the same day; Mike reviews; the matrix row in `m3-journey.md` (or its M4 successor)
   links each record.

## Code areas

| File | Change |
| --- | --- |
| `scripts/collect_evidence.py` (new) | the collector |
| `tests/unit/test_collect_evidence.py` (new) | against `httpx.MockTransport` |
| `docs/references/evidence/m4-matrix/` (new) | records |
| console `docs/product-specs/m3-journey.md` | the matrix rows (ISS-19's M4 update) |
| `docs/product-specs/milestones.md` | ISS-36 row |

## Test plan (test-driven)

The run itself is evidence, not a test. The collector is code and is test-driven with recorded engine
and Batteries responses; nothing in the suite spends money.

**Starter test:** a job with an `observed` cost and one matched session yields a record whose outcome 7
lists exactly that session's usage rows.

```text
[ ] observed job → record with fees, class per attempt and the usage row ids
[ ] pending cost → the collector fails and says which session waits
[ ] unbalanced reconciliation → fails
[ ] a usage row with no session in the record → fails
[ ] failover job → both attempts, billable apart from fees
[ ] no token or secret appears in the output (scan for lpk_, lpg_, Bearer)
[ ] the collector sends only GET requests
[ ] pins are read from the running services' reported versions, not typed by hand
```

**Definition of done.** Every row's record present with all seven outcomes and its limitations; the
Markdown page reviewed by Mike; spend under the cap; the collector's tests and the checks in `AGENTS.md`
green; the ISS-19 matrix updated with links; open limitations listed for ISS-39.

## Upstream dependencies

| Upstream | Needed? | Why / workaround |
| --- | --- | --- |
| livepeer/node | No | Pinned `f45d83f`; payments observed as in M3 |
| livepeer-python-gateway | No | The engine owns the paid call (D53) |
| clearinghouse-batteries | No | Usage reads with a read token; configuration 2 limits per ISS-31 |

H4 is the real dependency: representative runners that are up on the day (chat, image, the ISS-27
endpoint), and the funded payer.

## Consumer impact

Console, ChatLPT and the MCP client are run, not changed, apart from pins. ChatLPT's configuration 2
setup (a separately operated signer and Batteries) is a deploy change in its repository.

## Alternatives considered

- **Every combination.** Rejected by the tracker ("no Cartesian product").
- **Evidence by hand, as in M2.** Rejected: seven rows make manual correlation error-prone; the
  collector checks the chain the same way each time.
- **A separate failure row with a paid failure.** Rejected: a pre-payment failure and the ISS-35
  restart show outcome 5 without paying for a failure on purpose.

## Questions locked

Locked by Mike on 13 November 2026.

- **Q1, the rows:** the seven rows above.
  - Row C is FLUX schnell with `mode="async"`.
  - Row D is the `realtime-transcription` session, driven from an audio file, or the CPU-only fallback
    runner of ISS-27.
  - The MCP client in rows E and F is Claude Code.
  - No row needs runners that follow the new runner standard.
- **Q2, the cap:** $3 across dry and final runs. The session rate for `realtime-transcription` is unknown,
  and it is read from the catalog and stated before the first paid session.
- **Q3, where the evidence lives:** in builder-core, under `docs/references/evidence/`, beside the
  collector. Evidence about the builder console alone stays in its repository (ISS-25, ISS-33). Each
  record is read before it is committed.
- **Q4, the procedure:** M3 decision 8 carries to M4. The agent runs each step and Mike watches; a dry run
  first, the final run on merged code. Adjustments: the cap is $3; the JWT rows issue no engine key; on
  configuration 2 the funding step is to show the operator's funded allocation. John reviews the written
  evidence afterwards.

**Other decisions that touch this guide.**

- **Not verified:** Claude Code signing in to the Keycloak realm with OAuth. If it fails, rows E and F
  fall back to an engine key, and row B still shows the JWT sign-in.
- **The pins have moved** (#117): livepeer/node to a commit at or after `2364436`, Batteries to `v0.0.3`,
  the SDK to `7dc2a07`. The upstream table in this guide names the old node pin.
- **The candidate** every client pins is a `v0.3.0rcN` tag (ISS-32).
- **Admin from a token claim** (ISS-33) changes the JWT rows' settings.
- **ISS-48** is the last feature of M4 and may move to M5. The M4 gate, and this matrix, do not wait for
  it.

## Amended on 18 November 2026

The payment clearinghouse (D82 to D86, the [ISS-31 guide](iss-31-payment-configurations.md)) is now
configuration 2. The matrix keeps its seven rows.

- **Configuration 2** is an enterprise's engine in its `work` role with an engine in its `clearinghouse`
  role: the clearinghouse allots the allocations and hands over each actor's payment key, and the
  enterprise's engine signs at the clearinghouse's signer. It runs `per_actor`, like configuration 1.
  The tables above are changed.
- **Row G** is ChatLPT with its embedded engine. It is the proof ISS-31 names (#116).
- **Row F** uses an engine server in its `work` role.
- **Evidence item 6.** The clearinghouse admin's top-up of the grant and the tenant admin's allotment take
  the place of the operator funding step.
- **`lpb payments check`** is kept as a read-only check (D87), so the precondition in the runbook stands.
  A self-hosted engine probes the signer and Batteries. An engine that uses a clearinghouse probes the
  clearinghouse. It is built with the remote adapters (#168).
- **The cost sync route** in the runbook is `POST /v1/costs/sync`, in the work half (#164, D87). A
  clearinghouse admin credential of the engine that runs the jobs calls it.

## The reference app, 15 December 2026

Mike decided on 15 December 2026 that ChatLPT is the reference app. The builder console, which this guide
names for rows A to D, is being archived. ChatLPT embeds the engine, so those rows need another client to
show REST against an engine server. Mike approved the seven rows that replace the ones above on
16 December 2026; the other locked answers stand. The rows, the obstacles found since and the runbook that
replaces the one above are in [the exec plan](../../exec-plans/completed/iss-36-funded-matrix.md). The
collector is built: `scripts/collect_evidence.py`.

## Delivery slices

1. Collector and its tests; the ISS-19 matrix update (rows, inputs, expected observations).
2. Dry run of all rows; fixes.
3. Final run, records, write-up, review.
