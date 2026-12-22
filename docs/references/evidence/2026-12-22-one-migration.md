# Runtime evidence: every live test on new databases, SQLite and PostgreSQL, 22 December 2026

The live tests of M4 were run again on the change that makes the schema one first migration
([D90](../../design-docs/m5-decisions.md)), once on a new SQLite database and once on a new PostgreSQL 16 one, with
real payments: ISS-36's seven rows, ISS-35's four recovery runs and the payment clearinghouse's proof runbook.
Everything passed on both. ChatLPT's and the gateway's own runs are in their repositories.

| Component | Identity |
| --- | --- |
| Engine | Built from `1b26324d`, `/readyz` version `0.4.3.dev2+g1b26324d`, migration `0100` |
| PostgreSQL | 16, from [deploy/postgres/](../../../deploy/postgres/README.md), under the dev stack, the clearinghouse and both enterprises |
| Batteries | `3ce0471` |
| Signer, discovery | livepeer/node `7fafb26` (v1.0.13) |
| SDK | livepeer-gateway 1.1.0 |
| ChatLPT (row G) | `2dc3c3d`, on the same engine commit, its own databases SQLite both times |
| MCP client | Claude Code 2.1.355 |
| Network | One funded wallet on Arbitrum One; only one signer used it at a time |
| Spend | $0.281489: SQLite $0.140760, PostgreSQL $0.140729 |

Every volume was new. The records are in [one-migration/](one-migration/), written by `scripts/collect_evidence.py`.
Each has no limitation, a catalog read before its first job, and balanced books.

## Configuration 1: the paid dev stack

Before the rows, on both: `lpb revision` gives `0100` and `up_to_date`, `lpb payments check` exits 0 and
`lpb costs verify` exits 0.

| Row | What was seen, on both | SQLite | PostgreSQL |
| --- | --- | --- | --- |
| A | The reply streamed (48 and 49 events). With the allocation paused, the next request was refused, `not authorized`, nothing paid | $0.000140 | $0.000140 |
| B | A token from the identity provider paid for an image at its first request | $0.019959 | $0.019977 |
| C | An image queued with discovery held: no attempt after 10 seconds, then done after the engine came back; the result's hash checked | $0.019959 | $0.019977 |
| D | The app answered through the session proxy; the session closed itself with `max_duration` at 60 seconds | $0.000000024 | $0.000000024 |
| E | Alice, signed in through Keycloak in Claude Code, asked through MCP: one job, `run_job` and `get_job_cost` only | $0.000140 | $0.000139 |

### ISS-35's four recovery runs

| Run | What was seen, on both | SQLite | PostgreSQL |
| --- | --- | --- | --- |
| 1. The engine killed during a paid `media/ffmpeg-live` session in use | `uncertain`, `interrupted` / `restart`; one attempt, paid; the session `closed`, `interrupted`; `jobs.recovered` and `sessions.recovered`. The same request again: 200, the same session. The read 5 minutes after the job ended made the cost final: `uncertain`, billable 0, books balanced | $0.000000007 | $0.000000007 |
| 2. Batteries stopped after an image came back | The forced sync failed 503 `provider_unavailable`, `/readyz` `cost_sync_error: unavailable`, the cost `pending`; `lpb costs verify` exited 2. Once Batteries was back the charge was stored: `delivered`, books balanced | $0.019959 | $0.019977 |
| 3. The signer killed once the attempt was `paid` | The picture still came back. After the signer was recreated, the engine stored exactly one charge | $0.019979 | $0.019977 |
| 4. The costs rebuilt, and a restore | `lpb costs verify` exit 0. The database was backed up and restored with the engine stopped, and came back at `0100` with a new event epoch; verify exit 0 again, `lpb smoke` exit 0, nothing open. SQLite: `lpb backup`, `lpb verify`, `lpb restore`. PostgreSQL: `pg_dump`, `pg_restore`, `lpb events new-epoch` | $0 | $0 |

## Configuration 2: the clearinghouse and two enterprises

[The proof runbook](../../../deploy/README.md#proof-runbook) from new volumes, with `GRANT=0.15` and `ALLOT=0.05`.

| Step | What was seen, on both | SQLite | PostgreSQL |
| --- | --- | --- | --- |
| 1 | Role `clearinghouse`, ready, its checks exit 0; `POST /v1/jobs` and `/sign-orchestrator-info` 404, the published signer 405 | $0 | $0 |
| 2 | Two tenants, $0.15 each; onboarding 404 on the public listener; the admin's top-up 204, a tenant's own 404; bob's allotment hands a key once and replays without one; the clearinghouse stores no secret | $0 | $0 |
| 3 | Both enterprises in role `work`, checks exit 0; each stores its own actor's key, and the clearinghouse stores none | $0 | $0 |
| 4 | Alice's image: `succeeded`, paid; tenant one's usage 1, tenant two's 0; every cross-tenant path 404 on the public listener, a tenant's key 403 on the private one and the admin's 403 on the public one | $0.020003 | $0.019978 |
| 5 | A chat priced by the second: `succeeded`, paid, the charge in tenant one's usage | $0.000196 | $0.000194 |
| 6 | Carol's empty allocation: 402, `payment` / `allowance_exhausted`, nothing sent, no usage row | $0 | $0 |
| 7 | Dave's image at tenant two's engine: tenant two's only usage row, tenant one's count unchanged, each engine 401 for the other's key | $0.020003 | $0.019978 |
| 8 | Covered by configuration 1: an engine in its `both` role paying by itself, books balanced | $0 | $0 |

| Row | What was seen, on both | SQLite | PostgreSQL |
| --- | --- | --- | --- |
| F | An image queued at the enterprise, read from Claude Code with the three read tools only; the picture came back through `get_job_result`, and the charge is in tenant one's usage | $0.020003 | $0.019978 |
| G | ChatLPT as tenant two's worker, driven by a headless Chromium: a new user signed up and sent one message, the reply arrived in pieces, and the page logged no error | $0.000420 | $0.000416 |

## Attempts that were not evidence

- **Run 3 was asked too early, once on SQLite and twice on PostgreSQL.** The image was asked for within a second of
  the signer being recreated, and that signer's `/readyz` answered 503, `signer payment dependencies unavailable`, for
  about a second. The engine said `signer_unavailable` twice and "the signer refused payment (HTTP 400)" once, each
  with `recovery` `retry` and nothing paid. The script now waits for the signer's `/readyz`.
- **The epoch check of run 4 was wrong on SQLite at first:** it read the events with an actor's key, which has no
  `events.read`. The two database files showed the new epoch. On PostgreSQL the admin's key read it.

## Not covered

Voice: no orchestrator offered `live/voice-agent`. Ticket redemption on chain. ChatLPT's admin page in row G.

No address, credential or tenant id is recorded here.
