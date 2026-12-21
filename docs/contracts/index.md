# Contracts

What each public interface promises. **Implemented** means code and tests exist. **Defined** means
the contract is fixed but the implementation is scheduled later; calling it answers 501.

| Contract | Ticket | Status |
| --- | --- | --- |
| [engine.md](engine.md): discovery, jobs, attempts, results, usage, failures, idempotency | ISS-02, ISS-26, ISS-27 | Immediate, streamed and async jobs, and persistent sessions, implemented and served (streaming is optional: `jobs.streaming`) |
| [rest.md](rest.md): every REST operation, its facade call, permission and answers; versioning | ISS-29 | Implemented; kept equal to the served routes by a structure test |
| [access.md](access.md): actor context, authenticators, policy, credentials | ISS-03 | API key, JWT bearer (D45) and policy implemented; trusted backend defined, moved to M5 (D76) |
| [payments.md](payments.md): allocations, allotment, units, cost classification | ISS-04, ISS-31, ISS-49 | Implemented: self-hosted payments, the payment clearinghouse (ISS-31, D82 to D87) and costs by payment id (ISS-49, D88) |
| [events.md](events.md): versioned event feed | ISS-02, ISS-46 | Implemented (D75) |
| [persistence.md](persistence.md): store, migrations, retention, backup | ISS-06 | Implemented |
| [mcp.md](mcp.md): MCP tools over Streamable HTTP, beside the work routes, with REST's auth and problems | ISS-30 | Implemented, off by default (`LPB_MCP=true`, the `[mcp]` extra); served where the work routes are, never by an engine in its `clearinghouse` role. With `jwt` and `LPB_MCP_RESOURCE`, it serves RFC 9728 metadata and takes only tokens whose audience is the endpoint's (D73 point 2) |
| [discovery.md](discovery.md): livepeer/node's `/discovery` contract | ISS-09, #45, D63 | `HttpDiscoverySource` reads `LPB_DISCOVERY_URL`. This repository ships no discovery process; a clearinghouse's engine serves the document it read (#166) |

The REST surface is generated into [../generated/openapi.json](../generated/openapi.json): every route
of an engine in its `both` role, each tagged with its half. The routes of an engine in its
`clearinghouse` role, whose allotment and rotation answer the allocation with its key, are generated
into [../generated/openapi-clearinghouse.json](../generated/openapi-clearinghouse.json) (#169): its
public and its private listener's routes in one document, each tagged with its listener.

## Upgrading to top-ups that are never resumed without their note

| What | Before | Now |
| --- | --- | --- |
| A repeat of `top_up` under the `operation_ref` of a record left `started` by a release before #158, which notes no actor (`began_as`) | Resumed on the allocation the actor held at that moment: the provider was sent a top-up for it, under a new idempotency key when the actor had been revoked and allotted again | `operation_conflict` (409). Nothing is sent, the provider is not made ready, and the record stays `started` as it was, for good. It stays unresolved until the provider's own record shows whether the amount was added: the allocation's total does not ([payments.md](payments.md#allotment)) |
| A record a top-up of this release or any since #158 began | | Unchanged: it notes its actor as it begins, and is resumed as before |
| `began_elsewhere`, and `began_as(run, actor)` (`livepeer_builder.services.actor_writes`, internal) | | `sends_nothing(held, actor)`, `resumes(held)` and `began_as(record)` |

## Upgrading to the sixth review round of #106

| What | Before | Now |
| --- | --- | --- |
| `deploy/enterprise`: the engine's settings (`LPB_CLEARINGHOUSE_URL`, `LPB_CLEARINGHOUSE_TOKEN`, `LPB_CLEARINGHOUSE_TENANT_ID`, `LPB_SIGNER_URL`, `LPB_SECRET_KEY`) | In `.env`, read by Compose: a variable of the same name exported in the shell that ran Compose replaced the line, so an `LPB_SIGNER_URL` left there made an engine pay whose `.env` left it empty | In a file of the engine's own, `engine.env` (`engine.env.example`), handed to the container as written. Write into `engine.env` the values the engine runs with now, which are not always the `.env` lines: a variable exported in the shell that started the project replaced the line. Read them before the project is recreated, from the container: `docker compose exec -T engine env \| grep '^LPB_'`, or for a stopped one `docker inspect --format '{{json .Config.Env}}' lpb-enterprise-engine-1`. `LPB_SECRET_KEY` above all: the stored keys were written under the key the container holds, and an engine started with the `.env` line when the shell had set another reads none of them. Keep that key somewhere safe before anything is recreated. `LPB_CLEARINGHOUSE_URL` needs a value: a `.env` that left it out, or had the line empty (`LPB_CLEARINGHOUSE_URL=`), relied on Compose's default, which is gone. Write `LPB_CLEARINGHOUSE_URL=http://clearinghouse:8080`, as `engine.env.example` has it, or the address the container shows, or the engine does not start. Write each value out: Compose expands a `${NAME}` inside a value from the shell. `.env` keeps `IMAGE_REGISTRY` and `ENTERPRISE_PORT` |
| `deploy/enterprise` run a second time under another project name, with the engine's settings set in the shell (the runbook's `ent2`) | The shell's values reached that engine | They reach no engine. Name a file of that project's own with `ENGINE_ENV_FILE`, as the runbook's step 3 writes `$ES2/engine.env` |
| `deploy/enterprise`: a clearinghouse setting or `LPB_SECRET_KEY` left out | Compose refused to load the project and named the variable | The engine refuses to start and names it (`docker compose logs engine`) |
| `deploy/dev-stack/keycloak`: when Keycloak counts as healthy | When its readiness answer held `UP` anywhere, a 503 that named one check as `UP` included | When `/health/ready` answers 200 |
| The examples (`examples/commerce`, `embedded`, `service`) | Required `livepeer-builder`, any version | Require `livepeer-builder>=0.4.0` |
| `FakeUsageSource` (`livepeer_builder.testing`): a cursor whose offset has more digits than `int` reads | `ValueError` | `CursorMismatch`, as any other cursor that is not its own |

## Upgrading to the fifth review round of #106

| What | Before | Now |
| --- | --- | --- |
| A `cursor` of any paged list (jobs, sessions, cost projections, the actors lists) whose JSON is not the engine's own text: other spacing, its keys in another order, a field of its own, a character escaped (`\u00e9`) | Continued after the item it named | `invalid_cursor` (400). A cursor passed back as it was given, or written with `job_cursor` or `actor_cursor`, is unaffected |

## Upgrading to the fourth review round of #106

| What | Before | Now |
| --- | --- | --- |
| `EngineSupply(authenticators=...)` with `LPB_AUTH=jwt` and `LPB_MCP_RESOURCE` | The engine started, and named `LPB_JWT_ISSUER` to MCP clients (the RFC 9728 document, `resource_metadata` in a 401) while the supplied authenticators had replaced its check of that issuer's tokens | It does not start (`ValueError`, before anything is opened). Wrap the engine's own check through `decorate`, or leave `LPB_MCP_RESOURCE` unset ([mcp.md](mcp.md#authentication)) |
| `Location` of `POST /v1/sessions`, under a mount or behind a proxy that stripped a prefix | `/v1/sessions/{id}`, outside the mount | Below the path the open was sent to, as an async submit's (`/engine/v1/sessions/{id}`) |
| The session proxy's answer, when the app sent two fields with one name | The last of them | Each, in the app's order (two `Vary`, two `Content-Security-Policy`) |
| The session proxy, HTTP and WebSocket, when an escape is written before the app's path (`/v1/sessions/{id}/%61pp/x`) | The app received `/` | The app receives its path, as written. With the slash before the app's path itself written as an escape (`/app%2Fx`), where the app also received `/`: 400 `invalid_request`, as for an encoded separator inside the app's path |
| A `cursor` of the jobs list, the sessions list or the cost projections that spells its job's id another way (no hyphens, upper case, braces, a URN) | Continued after that job | `invalid_cursor` (400). A cursor passed back as it was given is unaffected |
| A `limit` that is no `int`, in-process (`1.5`, `True`) | Passed when inside the bound | `InvalidRequest` (400), as REST answers 422 |
| A downgrade of the database | Described revision by revision | Not supported (D89): restore the backup taken before the upgrade ([persistence.md](persistence.md#migrations)) |
| `deploy/dev-stack`: the engine's settings | In `.env`, every line of which reached the engine's container, the RPC URL of `onchain-discovery` with it | In a file of the engine's own, `engine.env` (`engine.env.example`). `.env` keeps `IMAGE_REGISTRY` and the RPC URL, and reaches no container. A stack that has a `.env` moves its `LPB_` lines to `engine.env` as they are, `LPB_SECRET_KEY` unchanged: a new key reads none of the credentials the engine stored |
| `deploy/enterprise`: `LPB_SIGNER_URL` empty or absent in `.env` | The signer at `http://signer:8937` | No signer: the engine runs its jobs unpaid. `.env.example` sets the address |

## Upgrading to credentials the session proxy keeps (review of #106)

| What | Before | Now |
| --- | --- | --- |
| A credential in a header of an authenticator's own, through the session proxy (HTTP and WebSocket) | Sent to the session's app, unless it was `Authorization`, `Cookie` or an API-key header | Not sent, when the authenticator names the header in `credential_headers` ([access.md](access.md#protocols)). An authenticator that leaves the names out still has them sent: add them |
| `to_app` (`livepeer_builder.contracts.sessions`) | `to_app(headers)` | and `credentials`, more names to leave out; `credential_headers(authenticator)` reads an authenticator's, the engine's chain included |
| Optional protocols | | `HeaderCredentialAuthenticator` (an authenticator) |

## Upgrading to list limits held in-process

| What | Before | Now |
| --- | --- | --- |
| `jobs.list_jobs`, `sessions.list_sessions`, `costs.recent`, `payments.list_actors` and `payments.usage.page`, in-process | Any `limit` reached the store: 0 was an empty page, and SQLite read a negative one as no limit | One outside REST's bound is `InvalidRequest` (400, `invalid_request`), after the permission: 1 to 500 for jobs and sessions, 1 to 25 for the cost projections, 1 to 1000 for actors and usage. REST is unchanged. The fake engine holds jobs and sessions to the same bound |
| The 501 of the events feed or of sessions on an engine that cannot run them (one that runs no jobs, or a supplied store or transport that cannot hold them) | `detail`: "… is defined but not implemented until M4" | `detail`: "this engine does not offer …", and why. `milestone` (`M4`) and `ticket` are unchanged |
| `NotImplementedInMilestone` | `feature`, `milestone`, `ticket`, `held_by` | and the keyword `unavailable`: why this engine does not offer a feature that was built |

## Upgrading to keys only at a clearinghouse

| What | Before | Now |
| --- | --- | --- |
| `LPB_AUTH` with `jwt` on an engine with `LPB_ROLE=clearinghouse` | Accepted | The engine does not start (D85 point 2): set `LPB_AUTH=api_keys` and give each tenant its admin key ([access.md](access.md#jwt-bearer)). The roles `both` and `work` take tokens as before |

## Upgrading to costs by payment id (ISS-49)

| What | Before | Now |
| --- | --- | --- |
| `OnSigned` (a supplied transport) | Called with a `manifest_id` | Called with a `PaymentReport`: the manifest, the provider's `payment_session_id` and the session's place in the call ([extending-the-engine.md](../design-docs/extending-the-engine.md)) |
| The recorder's `remember` and `refused` | Took a `manifest_id` | Take a `PaymentReport`. New: `ended(payments)`, called once nothing more will be signed |
| `RunnerReply`, `RunnerCallError`, `RunnerStream`, `Reservation` | `manifest_ids` | `payments`, one `PaymentReport` per session with its counts of signings. A count that is left out is not said, and is not 0: the session is `paid` and its counts stay unknown. A session the signer refused has both counts 0 |
| `JobRepo.finish_job`, `finish_job_with_result` (a supplied store) | | Also take `attempts`, a keyword: store their sessions and final counts, and that the cost is open, in the same transaction |
| `SignedSession` | | Also `answered` and `unanswered`, `null` when unknown. `payment_session_id` is there as soon as the payment is signed |
| `EngineHealth` | | Also `payments_without_id`. Alert above zero: those jobs are paid and cannot be billed |
| How a charge finds its job | By its manifest, when one payment and one session shared it | By its `payment_session_id` ([payments.md](payments.md#correlation)). Nothing new is `ambiguous` |
| A long call's cost | `observed` at its first charge, then `corrected` as the others came | `pending` until every answered signing has its charge, then `observed` once |
| A lost first answer | `pending` until usage matched it | `uncertain` at once, and the charge, if there is one, `unattributed` |
| `LPB_COST_SYNC_INTERVAL_S` | 30: usage was read every 30 seconds | 3600: the longest without a read. A job's cost is read 5 seconds after it ended, and again after 5 and 30 minutes while it is not final ([payments.md](payments.md#when-usage-is-read)). **If you set it, unset it** |
| `cost_sync_at` | At most about 30 seconds old on a healthy engine | Up to an hour old. Do not alert on it alone |
| `CostRepo` (a supplied store) | `match_sessions`; `jobs_for_projection(job_ids)` gives jobs | No `match_sessions`. New: `settle_waited(read_began)` and `first_open_cost(ended_after)`. `jobs_for_projection()` gives the ids of the open costs |
| `SignedSession` | | Also `recorded` (`false` from before this) and `settled` |
| `CostDifference.kind` (`lpb costs verify`) | Also `match` | No `match`: which job a payment belongs to is a record |
| A confirmed payment from before, with no match | `pending` until usage matched it | `pending` until an operator says which charge is its own: `lpb costs open` lists it, before the upgrade too, and `lpb costs settle` answers ([payments.md](payments.md#settling-what-stays-open)). **Run `lpb costs open` before you upgrade** |
| An SDK without `LivePaymentSession._state` | | An engine that pays does not start. The package takes `livepeer-gateway` below 1.2 |
| Schema | Revision 0026 | 0027 ([persistence.md](persistence.md#migrations)). Stop every process of the earlier release first |

## Upgrading to books that balance after a purge (ISS-35)

Apart from the set-aside rows, only a deployment with a retention setting on sees a difference
([persistence.md](persistence.md#what-a-purge-keeps-of-the-books)).

| What | Before | Now |
| --- | --- | --- |
| Schema | Revision 0024 | 0025: `lpb_purged_fees`, `lpb_purged_usage` and `lpb_purged_keys`, and the first cost sync reads the provider's whole ledger once, which brings back what an earlier release's purge left out of the books. 0026: `lpb_usage_set_aside.content` |
| A usage row cost sync set aside | Its content was in one log line only | Also in its record, up to 2000 characters, written in the same transaction (every deployment) |
| `Reconciliation` | A purged job's fees read `unattributed`, and were counted nowhere once its usage rows were purged | Also `purged`, part of the sum `balanced` checks. A reader that adds up the classes itself adds it too |
| `LPB_RETENTION_USAGE_DAYS` | Deleted every usage row past the cutoff | Leaves the rows a kept job's cost needs, so more rows stay when jobs are kept longer than usage, or for ever. Their cost is never computed again from fewer rows |
| An `ambiguous` key after a purge | Became `matched` when one session and one entry were left, whoever they were | Stays `ambiguous`. So does any key still `ambiguous` a day after its attempt |
| `lpb costs verify` | | Rebuilds every cost in a copy and prints what differs ([payments.md](payments.md#checking-the-books)); `runtime.verify_costs(settings)` returns the same report (`CostVerification`) |
| A sync that died after it stored a second payment session's row for a matched key | The entry stayed matched for good | The next sync finds it `ambiguous` |
| `CostRepo.match_sessions` (a supplied store) | `(rows)` | Also `now`, a keyword the engine always passes |
| A supplied store | | Optional `PurgedFeesSnapshot.purged_fees(allocation_id)` on its cost snapshot (`purged` is `null` without it) |

## Upgrading to the events feed (ISS-46)

The engine now records every change to a job, its usage and its final cost, and serves them:
[events.md](events.md).

| What | Before | Now |
| --- | --- | --- |
| `GET /v1/events`, `engine.events.after` | 501, `not_implemented` | 200 `EventPage`, which has an `epoch`; takes `epoch` too; a negative `after` is 422; 410 `cursor_expired` (`CursorExpired`) with `floor`, `resume_after` and `epoch` |
| `events` on the facade | On `WorkApi` alone | On `ActorApi`, so the `FakeEngine` has it; `FakeEngine.record_cost` writes a cost and its event |
| A supplied `EventFeed` | `after(actor, cursor, limit)` | Is also passed `epoch` (or `None`), as a fourth argument |
| `EventRepo` (optional for a supplied store) | | `events_after`, `purge_events` and `new_epoch`. Without it the feed answers 501, as before ([persistence.md](persistence.md)) |
| Settings | | `LPB_RETENTION_EVENTS_DAYS`; unset keeps events as long as jobs (`LPB_RETENTION_JOBS_DAYS`), and for ever when that is unset too |
| `lpb purge`, `BuilderEngine.purge()` | `jobs_deleted`, `usage_rows_deleted`, `results_deleted` | and `events_deleted` |
| `lpb restore` | | Also gives the restored log a new epoch, so readers resync. After `pg_restore`, run the new `lpb events new-epoch` |
| Schema | Revision 0023 | 0024: `lpb_events`, `lpb_event_log`, `lpb_event_floor` and `lpb_cost_projections.revision` ([persistence.md](persistence.md#migrations)) |
| SQLite | Any version Python ships | 3.35 or newer |
| A cost's `corrected` | Once the job's total fees differed | Once anything in it differs: its fees, or an attempt's class or fees. A fee that moves between attempts changes `billable` with the total unchanged |
| `CostRepo.save_projection` (a supplied store) | Returned nothing, and stored the label it was given | Returns the cost now stored, and gives a final cost its label: `observed` the first time, `corrected` once its content changes |
| Two cost syncs that computed one job from the same evidence | The later save was kept | The first is kept. They can differ only by usage stored in between, which makes the next sync compute the job again |

## Upgrading to admin by a role claim (ISS-33)

On 15 December 2026 an admin by token stopped coming from a scope and comes from a claim of its own (D77
point 4). It breaks an engine that takes tokens and has an admin scope. An engine that uses keys only, or
that set no admin scope, changes nothing.

| What | Before | Now |
| --- | --- | --- |
| An admin of every tenant, by token | A token with the scope `LPB_JWT_ADMIN_SCOPE` names | A token whose claim `LPB_JWT_ROLE_CLAIM` says `clearinghouse_admin` |
| A read-only admin, by token | A token with the scope `LPB_JWT_ADMIN_READ_SCOPE` names | The same claim says `auditor` |
| An admin of one tenant, by token | Not possible | The same claim says `tenant_admin`, for the token's own tenant |
| Any other value in that claim | | 401. A token without the claim is an ordinary actor's ([the role claim](access.md#the-role-claim)) |
| The startup check on admin scopes | Operation names and standard OpenID scopes are refused | Gone with the settings: no scope makes an admin |
| `JwtSettings` (embedding the JWT adapter) | `admin_scope`, `admin_read_scope` | `role_claim`. It and every field after it are given by name: an old call that gave an admin scope by position is a `TypeError` |

**Before you start the new release:**

- **Have the identity provider issue the claim** to each person and service account that held an admin
  scope, as one text. A new claim does nothing on the release before this one, so add it first.
- **Set `LPB_JWT_ROLE_CLAIM` and remove both old variables.** With `jwt` in `LPB_AUTH`, an engine still
  set with either refuses to start and names it, whether or not the new one is set. Ignored, it would make
  every operator an ordinary actor without a word. `EngineSettings(...)` in code refuses the old fields as
  it refuses any it does not know. Without `jwt` the old variables meant nothing, and are ignored.

## Upgrading to provider records read by one rule (A11, A12)

| What | Before | Now |
| --- | --- | --- |
| A Batteries grant or allocation with a `currency` that is not `usd` or `eth`, missing or `""` included | Read in a currency the reader chose: a grant with `total_usd` and none was listed in ETH | A `ProviderError`, 502, from every read that reports one: the tenant list, the wallet report, a tenant's grant, the grant list and `GET /v1/allowance`. The page a resumed onboarding searches reads past it, as it reads past an odd name ([payments.md](payments.md#repeat-safe-commands)) |
| `ActorByAllocation` (optional for a supplied store) | | `actor_by_allocation(tenant_id, allocation_id)`: an engine that uses a payment clearinghouse reads an allowance through that one actor row. Without it, the tenant's actors are listed, as before ([persistence.md](persistence.md)) |

## Upgrading to the usage key index

| What | Before | Now |
| --- | --- | --- |
| Schema | Revision 0022 | 0023: the index `lpb_usage_rows_key` on `lpb_usage_rows` (`allocation_id`, `manifest_id`), the key cost sync matches usage on. No table, column or row changes ([persistence.md](persistence.md#migrations)) |
| The upgrade | | Builds the index over the usage rows already stored, so a database with many cached rows takes longer to migrate. On PostgreSQL, writes to `lpb_usage_rows` (cost sync) wait while it is built. On SQLite the build holds the write lock on the whole file, and any other writer, a job's save too, gives up after `busy_timeout` (5 seconds): run `lpb migrate` while no engine is writing. A downgrade to 0022 drops it |

## Upgrading to audiences and the MCP resource (ISS-30)

| What | Before | Now |
| --- | --- | --- |
| `LPB_JWT_AUDIENCE` | One value | A comma-separated list; a token for any of them is taken. One value reads as before |
| `JwtSettings.audience` (embedding the JWT adapter) | `str` | `tuple[str, ...]` (a `str` is still taken as one); `mcp_resource` names the MCP endpoint's resource, and may not be one of `audience` |
| `LPB_MCP_RESOURCE` | | The MCP endpoint's URL: with `jwt`, RFC 9728 metadata at `/.well-known/oauth-protected-resource{LPB_MCP_PATH}`, `resource_metadata` on MCP's 401, and a token for it is taken at MCP alone, and REST's at REST alone |
| `AuthRequest` (a supplied authenticator) | | Also `endpoint`, `rest` or `mcp`: the endpoint the engine routed the request to. Defaults to `rest`; read it, not the path, to treat MCP apart |

## Upgrading to the MCP endpoint (ISS-30)

Additive, and off by default ([mcp.md](mcp.md)).

| What | Before | Now |
| --- | --- | --- |
| `[mcp]` extra | | `mcp==2.3.0`, `mcp-types==2.3.0` (with `[server]`) |
| Settings | | `LPB_MCP`, `LPB_MCP_PATH`, `LPB_MCP_ALLOWED_ORIGINS`, `LPB_MCP_MAX_RESULT_BYTES` |
| `lpb serve` with `LPB_MCP=true` | | MCP at `LPB_MCP_PATH` on each listener that serves the work routes, with REST's authentication and problems; without the `[mcp]` extra, it exits 2 with what to install |

## Upgrading to costs reported pending too long (ISS-28, Q4)

Additive ([payments.md](payments.md#job-cost-status)).

| What | Before | Now |
| --- | --- | --- |
| `EngineHealth` (`/readyz`) | | `costs_pending_too_long` and `oldest_pending_cost_s`: ended jobs whose cost stayed `pending` past `LPB_COST_PENDING_ALERT_S`, as of the last cost sync; `null` before it, with a store that cannot count them, or when the last sync could not (`costs.pending_count_failed` is logged) |
| `Reconciliation` | | `pending_too_long` (`PendingTooLong`: `job_id`, `ended_at`, `reporting` / `admin`; the oldest 100) and `pending_too_long_count`: the reconciled allocation's, from its snapshot; both `null` when the store's snapshot cannot read them |
| Settings | | `LPB_COST_PENDING_ALERT_S` (3600) |
| A supplied store | | Optional `PendingCostReads.pending_costs_ended_before` for health (`null` without it) and `PendingCostSnapshot.pending_costs_for` on its cost snapshot for reconciliation (without it both are `null`: unknown, not none overdue) |

## Upgrading to released streams (ISS-28, T17)

| What | Before | Now |
| --- | --- | --- |
| A metered stream whose paying session the orchestrator released while it ran (a renewal 404) | `succeeded` when the runner then ended the stream cleanly | `uncertain`, `abandoned` / `released`, `execution` / `check` ([engine.md](engine.md#failures)) |
| `FailureReason` | | Also `released`. A `match` on the reason needs a case for it, or a default |
| `RunnerStream` (a supplied transport) | | Also `released`: `True` once the stream's payment loop ended on a release, and still `True` after `aclose`: the engine reads it after closing the stream. A stream with no renewals answers `False` |
| A session job a restart found open | `interrupted` / `restart`, `execution` / `check` | unchanged (ISS-27, #225); this release's `test_session_recovery.py` pins the row |
| Schema | Revision 0021 | 0022: no table and no column. A downgrade to 0021 sets the reason `released` to `null` ([persistence.md](persistence.md#migrations)) |

## Upgrading to sessions only their owner uses (ISS-27)

A correction: the contract already gave the session proxy to the session's own actor, and the default
policy let admins through it.

| What | Before | Now |
| --- | --- | --- |
| `{proxy_path}/{path}` over HTTP and WebSocket, `sessions.forward`, `sessions.connect` | A clearinghouse admin used any actor's session, and a tenant admin any in its tenant; a supplied `AccessPolicy` could let anybody | 404 `not_found` to everybody but the session's own actor, whatever the policy ([access.md](access.md)) |
| Reading, listing and closing a session | | Unchanged: an admin still ends another actor's session |

## Upgrading to the session WebSocket relay (ISS-27)

| What | Before | Now |
| --- | --- | --- |
| `{proxy_path}/{path}` | HTTP and SSE | Also a WebSocket, framed by the engine's `start` and `end` frames ([engine.md](engine.md#persistent-sessions)) |
| `[server]` extra | `fastapi`, `starlette`, `uvicorn` | Also `websockets`, so `lpb serve` accepts the upgrade. A deployment that installs its own server needs a WebSocket library in it |
| `SessionManager` (a supplied one) | | Also `connect(actor, session_id, ProxiedRequest) -> SessionSocket` |
| `Reservation` (a supplied transport) | | Also `connect(ProxiedRequest) -> AppSocket` |
| `livepeer_builder.testing` | | `ScriptedSocket`: an app's socket that echoes, for `ScriptedReservation` and `FakeSessions` |

## Upgrading to persistent sessions over REST (ISS-27)

The engine now opens sessions, and proxies their traffic ([engine.md](engine.md#persistent-sessions)).

| What | Before | Now |
| --- | --- | --- |
| `POST /v1/sessions`, `sessions.open` | 501 after the permission | 201 `Session`, or 200 with `Idempotent-Replayed` for a repeat |
| Routes | | `GET /v1/sessions` (paged), `GET /v1/sessions/{session_id}`, `POST /v1/sessions/{session_id}/close`, and the proxy `{proxy_path}/{path}` (GET, POST, PUT, PATCH, DELETE) |
| `ActorApi` | | `sessions`, which `WorkApi` had alone: an application typed against `ActorApi` holds sessions too. The FakeEngine has them (`testing.FakeSessions`) |
| `SessionManager` (a supplied one) | `open`, `close` | Also `get`, `list_sessions(actor, *, limit, cursor)` and `forward(actor, session_id, ProxiedRequest) -> ProxiedReply`. A supplied manager without them fails the engine's conformance as a type, and answers 500 on those routes |
| `SessionRepo.list_sessions` (a supplied store) | `(tenant_id, actor_id, limit)` | Also `after: UUID | None`, which pages and raises `InvalidCursor` for a session the list does not hold |
| Problem codes | | `session_app_unavailable` (502), `SessionAppUnavailable` in Python |
| `Reservation` (a supplied transport) | `ended`, `stop` | Also `forward(ProxiedRequest) -> ProxiedReply` |

## Upgrading to redacted session manifests (ISS-27, P2)

Only session jobs change. An actor reads a session job's
`manifest_id` as `hmac-sha256:` and 32 hex digits, in every answer that carries the job, problem bodies
included; an admin or an auditor reads it raw ([engine.md](engine.md#persistent-sessions)). A client that
matched a session job's manifest to usage rows does so with an admin's or an auditor's credential.

## Upgrading to persistent sessions, held by the engine (ISS-27)

The engine now keeps sessions and their store, and ends what a restart left open, but does not open one
yet: `sessions.open` and `POST /v1/sessions` answer 501 until the session routes land
([engine.md](engine.md#persistent-sessions)).

| What | Before | Now |
| --- | --- | --- |
| `ExecutionMode` (`Job.mode`) | `immediate`, `async` | Also `session`, a job that holds a session. A `match` on the mode needs a case for it, or a default. A job request with it is refused (400) |
| `Session` | | Also `created_at`, `max_duration_s`, `idle_timeout_s` and `ending` (`SessionEnding`); `SessionRequest.app` is stored text, as a job's. Both move to `contracts/sessions.py`, and stay importable from `contracts.reserved` |
| Settings | | `LPB_MAX_SESSIONS`, `LPB_MAX_SESSIONS_PER_ACTOR`, `LPB_SESSION_MAX_DURATION_S`, `LPB_SESSION_MAX_IDLE_S`, `LPB_SESSION_DRAIN_TIMEOUT_S` ([RELIABILITY.md](../RELIABILITY.md)) |
| A supplied store or transport | | The engine builds its sessions only with a store that is a `SessionRepo` and a transport that is a `ReservationTransport`; otherwise sessions stay reserved |
| Schema | Revision 0019 | 0020: the table `lpb_sessions`; 0021: its `relay` column, default `verbatim`; no row changes. A downgrade of 0020 writes each session job's mode as `immediate` and resolves a running one `uncertain` ([persistence.md](persistence.md#migrations)) |

## Upgrading to cursor paging and `GET /v1/me` (ISS-29)

Additive for a REST client and for an embedded application ([engine.md](engine.md#job-history)).

| What | Before | Now |
| --- | --- | --- |
| `GET /v1/jobs`, `GET /v1/costs/projections`, an admin's actors lists | Page with `before` (jobs only); jobs created in the same instant could be skipped | A full page has a `Link: rel="next"` header with an opaque `cursor`; nothing is skipped or repeated. `before` stays a date filter |
| Order | Newest first by `created_at` | Newest first by `created_at`, then by id (actors by tenant and actor, as before) |
| A bad cursor | | 400 `invalid_cursor` |
| `GET /v1/me`, `whoami` | | The caller's actor, tenant, kind of credential and permissions, on either half |
| `jobs.list_jobs`, `costs.recent`, `payments.list_actors` | | Take `cursor=` |

**A supplied store** (`JobRepo`, `CostSnapshot`): the engine passes `after` to `list_jobs` and
`recent_with_projections` only when a caller sends a cursor. A first page never sends one, so a store
whose methods do not take `after` still serves first pages. But a full page advertises `Link: rel="next"`
whatever the store is, and following that link sends `cursor=`, so the engine then calls the method with
`after`: a store that does not accept it raises `TypeError` and the client gets a 500, not a second page.
A store that serves these lists must therefore accept `after: UUID | None`, return the items after that
one in `(created_at, id)` order, newest first, and raise `InvalidCursor` when the list's scope holds no
such item.

## Upgrading to RFC 9457 problems (ISS-29)

**A breaking change for every REST client** (D72 point 2). Every error answer is an RFC 9457 problem,
sent as `application/problem+json`, with a stable `code` on every one
([engine.md](engine.md#problems)). An embedded application is not affected: it catches the same
exceptions as before.

| What | Before | Now |
| --- | --- | --- |
| An error's words | `error` | `detail` |
| Content type | `application/json` | `application/problem+json` |
| Members every error answer has | `error`; `code` on a few | `type`, `title`, `status`, `detail`, `code` |
| A failed job | `error` and `job`; branch on `job.failure.kind` | `code` `job_failed`, with `kind`, `reason`, `category`, `recovery` and `job` |
| `Retry-After` on a failed job | By kind: `no_capacity`, `refused`, `unreachable` (5 s) and `payment` (10 s), except a signer refusal | Exactly when `recovery` is `retry`: also `no_offering` (5 s); no longer a job that may have run (`unreachable` with the request sent) or a `refused` job that paid or may have run |
| A 422 | FastAPI's `{"detail": [...]}` | `code` `validation_failed`, the list under `errors`, `detail` a sentence |
| A 413 | `error`, `code`, `limit_bytes` | The same members in a problem: `detail`, `code`, `limit_bytes` |
| A passed-through payment provider 400, 404, 409 or 422 | The status, `error` | The status, `code` `provider_rejected`; any other provider error is 502 `provider_error` |
| An engine error no handler answered | The bare text `Internal Server Error` | 500, `code` `internal`, no words of the error's own |
| The published schema | No error responses | `ProblemBody` on every operation's 4XX and 5XX, except `GET /readyz` 503 (`EngineHealth`) and a streamed `POST /v1/jobs` that returns the runner's own body |

**A payment clearinghouse and the enterprises' engines that use it:** an engine in its `work` role
reads its clearinghouse's error answers, and two of their codes decide what it does (`cursor_mismatch`
and `operation_in_progress`). This release reads `detail` or `error`, so **upgrade the enterprises'
engines before their clearinghouse**: an engine of an earlier release reads no code from a
clearinghouse of this one.

A route FastAPI answers itself (an unknown path, a method a route does not take) keeps its own body,
and so does an application's own route mounted beside the engine's. A body one of the engine's routes
cannot read (JSON that is not UTF-8) is a 400 problem, `invalid_request`, since the review of #106; it
was FastAPI's `{"detail": "There was an error parsing the body"}`.

## Upgrading to failure categories and recovery (ISS-28)

Every job now says what its failure is about (`category`) and what is safe next (`recovery`), read from
its own record ([engine.md](engine.md#category-and-recovery)). The two fields are additive. Three new
failure reasons and one changed cost class are what an application may have to look at.

| What | Before | Now |
| --- | --- | --- |
| `Job` (in-process, REST, OpenAPI, FakeEngine) | | `category` and `recovery`, computed and never stored. A `Job` read back from its own JSON drops them and computes them again |
| `Failure.reason` (`FailureReason`) | The four payment reasons and `cancelled` | Also `restart` and `final_save_failed` on `interrupted`, and `queue_expired` on `no_capacity`. A `match` on the reason needs a case for each, or a default |
| A job whose runner answered and whose end the engine lost (the final write failed, or the engine stopped before it) | Resolved at the next start as `interrupted`, `uncertain` only when paid. An immediate job's paid attempt cost `delivered`, billable, although its caller got an error | `interrupted` / `final_save_failed`, always `uncertain`, `reporting` / `check`. The attempt cost `uncertain`: a succeeded attempt is `delivered` only when its job succeeded (D71 (1); [payments.md](payments.md#cost-classification)) |
| A restart | `interrupted`, no reason | `interrupted` / `restart` |
| A queued job that waited `LPB_ASYNC_QUEUE_TTL_S` | `no_capacity`, no reason | `no_capacity` / `queue_expired` |
| A runner the engine could not connect to (a name that did not resolve, a refused connection, a failed TLS handshake, a stream's connect timeout) | The attempt `unreachable`, the job `unreachable`, and a repeat under the same `operation_ref` refused (409): the request might have gone out | The attempt `not_connected` (`AttemptOutcome` gains it), the job `unreachable` / `not_connected`, `retry`, and a repeat dispatches again (D71 Q2). It fails over as before. A paid one (signed, then the paid request could not connect) is `uncertain` as before. A `match` on the outcome needs a case for it, or a default |
| Schema | Revision 0017 | 0018 and 0019: no table and no column. A downgrade to 0018 writes `not_connected` attempts as `unreachable` and sets that reason to `null`; one to 0017 also sets the three reasons of 0018 to `null` ([persistence.md](persistence.md#migrations)) |

Jobs that ended before the upgrade keep the reason they had (none for these three) and read their
`category` and `recovery` from their kind.

## Upgrading to query names that are refused (#158)

On 29 November 2026 every route the engine registers began to refuse a query name it does not declare:
a 422 that names it, before the route does anything. Until then such a name was ignored, and the request
was answered as if it had not sent it: `GET /v1/keys?application_id=acme` answered a clearinghouse admin
every tenant's keys, and `GET /v1/clearinghouse/tenants/{tenant_id}/actors?provisioned=false` the
allotted actors too. A request body already refused a field it does not know (#163 review).

| What | Before | Now |
| --- | --- | --- |
| A query name the route does not declare, on any route of the engine, `/livez` and `/readyz` included | Ignored: the route answered as without it | 422, with one entry for each such name: `{"type": "extra_forbidden", "loc": ["query", "<name>"], "msg": "Extra inputs are not permitted", "input": "<what was sent>"}` ([access.md](access.md#answers)) |
| `GET /v1/clearinghouse/actors?tenant_id=...` | 200, the credential's own tenant: the name was not read | 422: the route declares no `tenant_id` |
| A request with no credential, or one the listener or the route refuses, on a route that asks for one | 401, 403 | The same, before its query is read |
| The names a route declares (`app`, `stream`, `limit`, `before`, `after`, `cursor`, `tenant_id`, `actor_id`, `allocation_id`, `start`, `end`, `status`, `allotted`) | Read | The same |
| FastAPI's own pages (`/openapi.json`, `/docs`, `/redoc`), and a route an application adds to the app (`extend`) | Read their queries as they choose | The same: they are not the engine's routes |

**Move the clients.** A client sends each route only the query names its operation declares in the
[published schema](../generated/openapi.json). One that adds a name to every request (a cache-buster such
as `?_=1700000000`, or a tracing name) stops adding it to the engine's routes. The engine's own callers
send declared names only: an engine in its `work` role (`limit` and `cursor` on a tenant's usage),
`lpb payments check` and `scripts/live_probe.py`.

**An app that mounts the set itself** mounts it on the app directly (`mount_work_routes(app, engine)`,
`mount_clearinghouse_routes(app, engine, deliver_allocation_keys=...)`). A query input of a dependency
declared on that app before the mount is a name the engine's routes take. Including the engine's routes
under a parent router whose dependencies read a query (`include_router(..., dependencies=[...])`) is not
supported: the engine's routes refuse that parameter ([access.md](access.md#answers)).

## Upgrading to the discovery address checked at start (#154)

On 21 November 2026 the check that an engine has a discovery address moved from reading settings to
starting the engine. Nothing changes for a deployment that sets `LPB_DISCOVERY_URL`, and an engine
still does not start without it (D63).

| What | Before | Now | What an embedder does |
| --- | --- | --- | --- |
| `EngineSettings.discovery_url` | `str`, required | `str \| None`, `None` when unset | Code that reads it handles `None`, or calls `settings.require_discovery_url()`, which returns the address or raises |
| Settings without the address | `EngineSettings(...)` and `EngineSettings.from_env()` raise pydantic's `ValidationError` (`discovery_url`: field required), before any database is opened | They are read. `BuilderEngine.create` builds the engine: it opens the database, and migrates it when `LPB_AUTO_MIGRATE` is `true`. `start()` raises a `ValueError` that names `LPB_DISCOVERY_URL`, before it polls or writes anything, and stops the engine | An application that relied on reading settings to fail without the address checks `settings.discovery_url` itself, or lets `start()` refuse. One that starts its own engine calls `settings.require_discovery_url()` before `create` |
| `EngineSettings.from_env` | Takes `defaults=` | Takes the environment only | For a value the environment leaves unset, give `from_env` a mapping with your values under the environment's: `EngineSettings.from_env({"LPB_SIGNER_URL": url, **os.environ})`. Every rule of the settings runs on them. An empty variable in the environment is unset and hides your value, where `defaults=` kept it: leave empty variables out of the mapping to keep yours. `model_copy(update=...)` runs no rule, so it is only for a value that is valid by construction |
| `lpb serve`, `serve` and `build_app` without the address | `lpb serve` exits with code 1, `ValidationError` | They raise the `ValueError` naming the variable before the database is opened; `lpb serve` exits with code 1 | Nothing |
| `lpb purge`, `lpb bootstrap-admin` without the address | Run, with a placeholder address they never polled | Run, with no address | Nothing |

**Before you start the new release:** an application that builds its engine with
`BuilderEngine.create` and then starts it should call `settings.require_discovery_url()` first. Without
that call, a deployment that lost its address migrates the database to this release's revision and
then refuses to start, and the release before it does not start on that revision
([embedded mode](../guides/embedded-mode.md#1-construct-and-start-the-engine-once)). `lpb serve`,
`serve` and `build_app` make the call themselves.

A malformed address is refused when settings are read, as before, and an empty `LPB_DISCOVERY_URL` is
unset, as before. An engine whose `decorate` stage replaces the discovery source still needs the
address to start, as it did before ([discovery.md](discovery.md#what-the-engine-reads)).

## Upgrading to the M4 hardening (#112 to #115)

- **An empty `operation_ref` is refused** (#113, C19). A job or session request that sends
  `operation_ref: ""` is a 422 that names the field (a `ValidationError` in process), before anything
  is written; it used to count as a reference. A client that sends an empty string for "no retry key"
  leaves the field out instead ([engine.md](engine.md#idempotency)).
- **A supplied `DiscoverySource` is held to the reader's rules** (#158). An application that installs a
  discovery source of its own through `decorate` returns a tuple or a list of `Runner` objects, each
  with a `url` the engine can call (`http` or `https`, an ASCII host, no userinfo, query or fragment),
  an `orchestrator_url` that is absent or such a URL, and an `app` of 1 to 200 characters. A runner
  that breaks a rule is skipped and logged (`discovery.inventory_skipped`), where it used to be listed.
  When none of the runners returned is kept, or the source returns anything that is no collection of
  runners, the refresh fails with `invalid_answer` and the engine keeps its last good snapshot; the
  first used to empty the catalog and the second to stop the engine, or its refresh loop. A source that
  names a host outside ASCII writes its IDNA name (`xn--`). `observed_at` stays optional. `FakeEngine`
  lists, of the runners a test gives it, the ones an engine keeps
  ([discovery.md](discovery.md#the-rules-hold-for-any-source)).
- **A supplied `SecretStore` returns references every database keeps** (#158). A reference with a NUL
  or a lone surrogate, for a new payment key, fails the allotment or the rotation with
  `SecretReferenceNotKept`, a new error exported from `livepeer_builder`: HTTP 500 with the JSON body
  `{"error": ..., "code": "secret_reference_not_kept"}`. SQLite used to store such a reference, and
  PostgreSQL refused the actor's row after the key was minted. The error's text says what to do next,
  and the command's reference stays held ([payments.md](payments.md#allotment)).
- **A supplied `SecretStore` returns a new reference for every `put`** (#158). A store that returns
  the same reference for an actor each time, one path for an actor, must return one that no earlier
  `put` returned, for the same name too. The allowance for one reference for an actor's name is
  withdrawn. With such a store today, each `put` writes over the secret the actor's row names before
  the row moves, and a command that then deletes its own copy by its reference deletes the secret of
  the key the actor holds. Ordinary admin commands are enough: an allotment that is still at the
  provider while another allotment of the actor and then a rotation finish stores the first key's
  secret over the rotation's, and deletes it as it is refused. The actor's row then names a secret
  the store no longer has, and the engine cannot read the actor's payment key until that key is
  rotated. The built-in stores are not affected, and the engine is unchanged
  ([payments.md](payments.md#allotment)).

## Upgrading to the domain-language names

On 18 November 2026 the names in every contract followed the domain language (D83, #163). Only names
changed: no behaviour, no status code and no permission, except where an old name would otherwise be
ignored without a word (#163 review): an engine with JWT must name where a token's tenant comes from,
a key request and a reconciliation must name their tenant, and every request body refuses a field it
does not know. Since 29 November 2026 every query refuses a name its route does not know too (#158).
No old name is kept as an alias: an old route is 404, an old field or query name is refused as unknown,
and an old environment variable is ignored.

| What | Before | Now |
| --- | --- | --- |
| The tenant, in every body, record, parameter and `ActorContext` | `application_id` | `tenant_id` |
| The tenant in a JWT | `LPB_JWT_APPLICATION_CLAIM`, `LPB_JWT_APPLICATION_ID` | `LPB_JWT_TENANT_CLAIM`, `LPB_JWT_TENANT_ID` |
| The kind of an admin credential | `admin` | `clearinghouse_admin` |
| The prefix of the admin routes | `/v1/admin` | `/v1/clearinghouse` |
| An actor's allocation | `/v1/admin/applications/{application_id}/actors/{actor_id}/allocation` | `/v1/clearinghouse/tenants/{tenant_id}/actors/{actor_id}/allocation` |
| Its commands | `.../fund`, `.../rotate-key` | `.../top-up`, `.../rotate-payment-key` |
| The grant top-up | `POST /v1/admin/grant/fund` | `POST /v1/clearinghouse/grant/top-up` |
| Allot | `ProvisionRequest`, `ProvisionedActor`, `payments.provision`, `AlreadyProvisioned` (409 `already_provisioned`) | `AllotRequest`, `ActorAllocation`, `payments.allot`, `AlreadyAllotted` (409 `already_allotted`) |
| Whether an actor has an allocation, on the actor list | `provisioned`, as a field and as a query parameter | `allotted` |
| Top up | `FundRequest`, `payments.fund`, `payments.fund_grant` | `TopUpRequest`, `payments.top_up`, `payments.top_up_grant` |
| The payment key | `PaymentCredential`, `payments.rotate_key` | `PaymentKey`, `payments.rotate_payment_key` |
| The Batteries credential for the grant desk | `LPB_BATTERIES_OPERATOR_TOKEN` | `LPB_BATTERIES_GRANTS_TOKEN` |
| The `AllocationManager` port | `fund_allocation`, `fund_grant` | `top_up_allocation`, `top_up_grant` |
| The optional store write | `ActorCommandRepo.provision_actor` | `allot_actor` |
| The command a ledger record names, as a 409 shows it | `provision`, `fund`, `fund_grant` | `allot`, `top_up`, `top_up_grant` |

**Before you start the new release:**

- **Rename the environment variables.** An old one names no setting and is ignored, like any variable
  the engine does not know. With `jwt` in `LPB_AUTH`, an engine still set with
  `LPB_JWT_APPLICATION_CLAIM` or `LPB_JWT_APPLICATION_ID` refuses to start: exactly one of
  `LPB_JWT_TENANT_CLAIM` and `LPB_JWT_TENANT_ID` must be set, and neither has a default (#163 review),
  so tokens are never put in a tenant nobody chose. With `LPB_BATTERIES_OPERATOR_TOKEN` ignored, the
  grant desk is off.
- **Migrate.** `lpb migrate` applies revision 0014, or the engine does at start with
  `LPB_AUTO_MIGRATE` ([persistence.md](persistence.md#migrations)). Every row is kept.
- **Move the clients.** A client that sends `application_id`, the kind `admin` or an old path is
  refused. So is a key request without `tenant_id` and a reconciliation without `?tenant_id=`: neither
  is read as `default` any more, and any field a request body does not know is a 422 (#163 review).
  A query name a route does not know is a 422 as well (#158,
  [above](#upgrading-to-query-names-that-are-refused-158)): `GET /v1/keys?application_id=acme` and an
  actor list with `?provisioned=false` are refused, where each was answered as if the name were not
  there. The builder console and the sample apps move with their next pin.

**What a repeat gets.** An admin command recorded before the upgrade is still answered from its record
when it is repeated under the new names: the ledger compares the same fingerprint, and the provider
receives the same idempotency key ([repeat-safe commands](payments.md#repeat-safe-commands)).

**What keeps its name.** The failure kind `not_provisioned` (ISS-28 owns the failure table), the
permission strings `admin.*`, `LPB_JWT_ADMIN_SCOPE` and `LPB_JWT_ADMIN_READ_SCOPE` (removed since,
[above](#upgrading-to-admin-by-a-role-claim-iss-33)), `lpb bootstrap-admin`,
the `lpk_` prefix, an app ID (`app`), and the words Batteries uses on its own API (`/fund`,
`grants.fund`).

## Upgrading to the work routes and the clearinghouse routes

On 18 November 2026 the routes became two sets, the work routes and the clearinghouse routes (D84, D87,
#164). Three groups of work routes left the `/v1/clearinghouse` prefix, where the rename above had put
them, and the facade for operator work was split the same way. Only paths and names changed: who may
call each route, its body, its status codes and its repeat-safety are as they were. No old path or name
is kept as an alias: an old path is 404.

| What | Before | Now |
| --- | --- | --- |
| Reconciliation | `GET /v1/clearinghouse/reconciliation` | `GET /v1/costs/reconciliation` |
| Cost sync | `POST /v1/clearinghouse/costs/sync` | `POST /v1/costs/sync` |
| An engine's own access keys: issue and list | `POST`, `GET /v1/clearinghouse/keys` | `POST`, `GET /v1/keys` |
| One key, and its commands | `GET /v1/clearinghouse/keys/{key_id}`, `POST .../rotate`, `POST .../revoke` | `GET /v1/keys/{key_id}`, `POST /v1/keys/{key_id}/rotate`, `POST /v1/keys/{key_id}/revoke` |
| The operation ids of those seven routes in the OpenAPI document | `issue_key_v1_clearinghouse_keys_post`, `reconcile_v1_clearinghouse_reconciliation_get`, and so on | `issue_key_v1_keys_post`, `reconcile_v1_costs_reconciliation_get`, and so on: each follows its path |
| The facade for operator work, in embedded mode | `AdminApi` | `WorkApi` for the access keys, reconciliation and cost sync; `ClearinghouseApi` for allotment, top-ups and the grant desk. `EngineApi` is both |

**Move the clients.** A client that calls an old path gets 404, and a client generated from the
OpenAPI document is generated again, because the operation ids changed. Code typed against `AdminApi`
names the half it uses. The engine's members are unchanged: `engine.keys`, `engine.costs.reconcile`,
`engine.costs.sync_now` and `engine.payments` are called as before. The builder console and the sample
apps move with their next pin.

**What a repeat gets.** A key command recorded before the upgrade is still answered from its record
when it is repeated at the new path. The ledger compares the command and its request, and neither
names a path ([repeat-safe commands](payments.md#repeat-safe-commands)).

**What stays under `/v1/clearinghouse`.** The allocation routes, the actor list, the grant list and
creation, and the grant top-up. They are the clearinghouse set. The last four take their final shape,
nested under a tenant, with #165.

## Upgrading to tenants at the clearinghouse

On 18 November 2026 a tenant became an account at the clearinghouse, with an admin of its own (D83,
#165). A tenant's id is its grant's id, so no route or body takes a separate grant id, and the routes
that took a tenant in a query string or a grant in a body are nested under the tenant. No old path or
field is kept as an alias: an old path is 404, and an old field is a 422. So is an old query name, since
#158.

| What | Before | Now |
| --- | --- | --- |
| The actor list | `GET /v1/clearinghouse/actors?tenant_id=` | `GET /v1/clearinghouse/tenants/{tenant_id}/actors` |
| The grant list | `GET /v1/clearinghouse/grants` (`GrantRecord[]`) | `GET /v1/clearinghouse/tenants` (`TenantGrant[]`: each tenant with its grant's `total` and `unallocated`) |
| Creating a grant | `POST /v1/clearinghouse/grants` `{name, amount, operation_ref}`, `201` `GrantRecord` | `POST /v1/clearinghouse/tenants` `{name, amount, operation_ref, admin_actor_id?}`, `201` `OnboardedTenant`: the tenant's id (the grant's) and its first tenant admin key. `amount` may be zero |
| A grant's top-up | `POST /v1/clearinghouse/grant/top-up` with `grant_id` in the body | `POST /v1/clearinghouse/tenants/{tenant_id}/grant/top-up` |
| A grant's balance and status | not served | `GET /v1/clearinghouse/tenants/{tenant_id}/grant`; `POST /v1/clearinghouse/tenants/{tenant_id}/status` |
| A tenant's access keys | `/v1/keys`, with `tenant_id` in the body | also `/v1/clearinghouse/tenants/{tenant_id}/keys`, for the kinds `auditor` and `tenant_admin`. `/v1/keys` is unchanged |
| `grant_id` on allotment and top-up | A field of `AllotRequest`, `TopUpRequest` and their REST bodies; empty used the grant of the caller's own allocation | Gone. The grant is the tenant's. A body that names one is a 422, and so is the field on either contract |
| The kinds | `actor`, `clearinghouse_admin`, `auditor`, `service` | and `tenant_admin`, an admin of one tenant |
| The operations | `admin.keys`, `admin.allocations`, `admin.costs`, `admin.read` | and `admin.tenants`: onboarding, the tenant list, a grant's top-up, a tenant's status. A grant's top-up and the grant list needed `admin.allocations` before |
| `ResourceRef`, as an `AccessPolicy` receives it | `kind`, `tenant_id`, `owner_actor_id`, `id`; allot, top-up, status, revoke and key commands passed none | Those commands pass the tenant they act on. New: the kind `tenant`, and `credential_kind` for a key command |
| The grant desk, in embedded mode | `engine.payments.grants` (`GrantsApi`: `list_grants`, `create_grant`) | `engine.payments.tenants` (`TenantsApi`: `onboard`, `list_tenants`, `grant`, `set_status`) |
| A grant's top-up, in embedded mode | `payments.top_up_grant(admin, TopUpRequest(..., grant_id=))` | `payments.top_up_grant(admin, tenant_id, TopUpRequest(...))` |
| Key commands, in embedded mode | `keys.get(admin, key_id)`, `keys.rotate(...)`, `keys.revoke(admin, key_id)` | Each also takes an optional `tenant_id`, the tenant a route named |
| The `AllocationManager` port | | Three more methods, which the tenant desk calls on the grants manager: `read_grant`, `grant_balances`, `set_grant_status` |
| The command a ledger record names | `create_grant` | `onboard_tenant`, and `set_tenant_status`. Records of `create_grant` are kept |
| `FakeAllocationManager` (`livepeer_builder.testing`) | Took any grant id, and `calls` listed some calls | Holds grants: an unknown grant is its 404, and an allocation or top-up larger than the unallocated balance its 409. `add_grant(id)` gives it a grant under a chosen id, and `create_grant` the next `grant_<n>` no grant holds (#165 review). `calls` lists every call. `make_engine` starts with a grant for the tenant `default` |
| The `engine.started` log line | `grant_desk` | `tenant_desk` |

**Before you start the new release:**

- **No migration.** The schema is unchanged, and no row is rewritten or deleted. The kind `tenant_admin`
  fits the column revision 0014 widened.
- **Finish every `started` allotment and grant creation.** After the upgrade neither can be resumed
  (below). Repeat each under its reference until it answers, on the old release.
- **Give the grants credential what the tenant desk needs:** `grants.read`, `grants.create`,
  `grants.fund` (to onboard a tenant with an amount), `grants.status` and `allocations.read`
  (`LPB_BATTERIES_GRANTS_TOKEN`). It had `grants.read` and `grants.create`.
- **Move the clients.** The builder console and the sample apps move with their next pin.

**An engine that has tenants already.** Before this change a tenant's id was a free name, often
`default`, and its actors recorded their grant beside it. What such a deployment can and cannot do is
under [records from before a tenant's id was its grant's id](payments.md#records-from-before-a-tenants-id-was-its-grants-id):
every existing allocation works as before, on its own grant, and nothing new is allotted to a tenant
whose id is not a grant's id. Whether those records are re-keyed to the grant's id is not decided, and
this release does not do it.

**What a repeat gets.** No repeat of a command recorded before the upgrade reaches the provider under a
key it has not seen:

| Recorded before the upgrade | Repeated after it |
| --- | --- |
| An allocation's top-up, a payment key rotation, a key issue or rotation | As before: replayed, or resumed under the same provider key. Their requests did not change. A top-up left `started` by a release before #158 is the exception: it is [never resumed](#upgrading-to-top-ups-that-are-never-resumed-without-their-note) |
| A grant's top-up | Replayed, or resumed under the same provider key, when it is sent to `.../tenants/{that grant's id}/grant/top-up`: the fingerprint and the key hash the same text |
| An allotment that finished, whose request named its grant | Replayed, when the actor's record still names that grant. The request no longer names one, so the engine takes it from the record |
| An allotment that finished, whose request named no grant (the caller's own allocation chose it) | 409 `operation_conflict`. Nothing is sent. The allocation exists: read it |
| An allotment still `started` | 409 `operation_conflict`, however old and however often repeated. It is never resumed. For an actor allotted for the first time no actor is saved yet, so nothing says which grant it named. For an actor revoked and then allotted again, the actor's record names the grant, and the repeat is 409 all the same: this release allots only from the grant whose id is the tenant's, so it cannot finish that run. If its first call reached Batteries, that allocation stays there, funded, with no record in the engine, and has to be revoked at Batteries by hand. That is why each one is finished before the upgrade |
| A grant creation, finished or `started` | The route is gone. Onboarding under the same reference is another command: 409 `operation_conflict`, before any provider call |

**What keeps its name.** `ActorAllocation.grant_id` (the grant an allocation was allotted from: the
tenant's id for every allocation allotted from now on), `LPB_BATTERIES_GRANTS_TOKEN`,
`EngineSupply.grants_manager`, the permission strings, and the words Batteries uses on its own API.

## Upgrading to the payment key handover, a tenant's usage and the runner list

With #166 the clearinghouse gained what an enterprise's engine needs from it (D85 and D87, as Mike
amended them on 19 and 23 November 2026): each actor's payment key, handed over once by allotment and
rotation at a standalone clearinghouse, the tenant's usage and the runner list. Every allocation answer
gained a field, one contract gained a required field, and two routes are new. No path, body or status
code of an existing route changed.

| What | Before | Now |
| --- | --- | --- |
| `ActorAllocation` (every allocation answer and read, and each `KnownActor.allocation`) | | and `credential_custody`: `secret_store` (the engine's `SecretStore` holds the key) or `work_engine` (the key was handed to the enterprise's engine). It defaults to `secret_store` |
| The answer to allotting an allocation and to rotating a payment key, on the app `lpb serve` runs (`create_app`) | `201` and `200` `ActorAllocation` | The same, with `credential_custody: secret_store` and `Cache-Control: no-store`. The engine stores the key and returns none, as before |
| The same two answers, where the clearinghouse routes are mounted for a standalone clearinghouse | | The allocation, with `credential_custody: work_engine`, and `allocation_api_key` (the allocation's `lpg_` key, once), `replayed` and `resumed` ([payments.md](payments.md#payment-keys)) |
| Mounting the clearinghouse routes | `mount_clearinghouse_routes(app, engine)`, `mount_tenant_routes(app, engine)` | Each requires the keyword `deliver_allocation_keys`, which has no default: a call without it is a `TypeError`. `True` is a standalone clearinghouse, which hands each key to the caller and stores none. `False` is an engine that also runs jobs, which stores the key: `create_app` passes it, and so does an app that mounts the set itself on such an engine. With `True` there, that actor's jobs fail `not_provisioned` |
| Allot and rotate, in embedded mode | `payments.allot`, `payments.rotate_payment_key` return `ActorAllocation` and store the key | Unchanged. Beside them, `payments.allot_for_delivery` and `payments.rotate_for_delivery` return `DeliveredAllocation` and store no key. A command left unfinished is resumed only by the kind that began it: the other kind under that `operation_ref` is 409 `operation_conflict` ([payments.md](payments.md#payment-keys)) |
| A command that resumed an unfinished run, in embedded mode | `OPERATION_REPLAYED` (`livepeer_builder.contracts`) marks a replay | and `OPERATION_RESUMED`, `True` right after a command that resumed a run an earlier attempt left unfinished |
| `TenantGrant` (the tenant list, the grant read) | `tenant_id`, `name`, `status`, `total`, `unallocated` | and `spent`, required: what the tenant's allocations have spent |
| A tenant's payment records | not served | `GET /v1/clearinghouse/tenants/{tenant_id}/usage` (`UsagePage`); `engine.payments.usage` |
| The clearinghouse's runner list | not served | `GET /v1/clearinghouse/discovery`, livepeer/node's document; `engine.runner_list` |
| A usage cursor the provider refuses, over REST | `CursorMismatch` had no status of its own | 400, `code: cursor_mismatch` |
| The facade | `PaymentsAdminApi`, `ClearinghouseApi` | `PaymentsAdminApi.allot_for_delivery` and `rotate_for_delivery`, `PaymentsAdminApi.usage` (`TenantUsageApi \| None`), `ClearinghouseApi.runner_list` (`RunnerListApi \| None`). A facade of your own that stands in for `PaymentsAdminApi` adds them |
| The `AllocationManager` port | `read_grant` and `grant_balances` return a `TenantGrant` | The same, and each states `spent` |
| `ActorCommandRepo.set_actor_key` (a supplied store's conditional key write) | `(tenant_id, actor_id, allocation_id, api_key_id, secret_ref, updated_at, only_from)` | and the keyword `credential_custody`, which the engine always passes and the store writes with the key ([persistence.md](persistence.md#store)) |
| Optional protocols | | `TenantUsageSource` (a usage source), `DiscoveryDocumentSource` (a discovery source). A supplied part without one runs without what it serves |
| `FakeUsageSource` (`livepeer_builder.testing`) | `page` | and `tenant_page`, with `grant_of`, a map from an allocation to the grant it was allotted from |
| The published schema | | `ActorAllocation` has `credential_custody`. The schema is the combined app's (`create_app`), so it does not show the answer that hands a key over |
| Root exports | | `DeliveredAllocation`, `UsagePage`, `UsageRow` and `SetAsideUsage`. From `livepeer_builder.contracts` also `CredentialCustody` and `OPERATION_RESUMED` |

**Before you start the new release:**

- **Migrate.** `lpb migrate` applies revision 0015, or the engine does at start with `LPB_AUTO_MIGRATE`
  ([persistence.md](persistence.md#migrations)). It adds one column, `lpb_actors.credential_custody`,
  and every existing actor becomes `secret_store`.
- **Nothing to finish first.** No command hashes or sends anything it did not before, so a command
  recorded before the upgrade is replayed or resumed as it was. A record that notes no custody is read
  as `secret_store`: every secret then was the configured store's.
- **Existing allocations need nothing.** With self-hosted payments the engine keeps holding each key in
  its `SecretStore` and paying with it.
- **A supplied store** takes `credential_custody` on `set_actor_key`, when it has the conditional
  writes, and keeps `ActorAllocation.credential_custody` with the actor it saves and returns.
- **A supplied `AllocationManager`** states `spent` on the `TenantGrant` it returns, or building one
  fails.
- **Move the clients.** A client that reads the allocation from an answer keeps working. One that
  refuses unknown fields is generated again from the OpenAPI document.
- **A database that ran this work before it was released** is recreated. An earlier revision 0015
  created a table `lpb_payment_keys`; it was never released, and it is deleted, not undone by a later
  revision (Mike, 23 November 2026). The revision check will not tell you: that revision had the same
  number, so such a database records 0015 and passes for a sound one. The engine starts on it, and
  `lpb migrate` adds only what later revisions add. A database that has `lpb_payment_keys` is
  recreated. One at revision 0014 or earlier never ran that work and is migrated as usual
  ([persistence.md](persistence.md#migrations)).

**What a repeat gets.** The repeat of an allotment or a rotation recorded before the upgrade is answered
from its record, as before, with `credential_custody: secret_store`. No repeat of a finished command
hands a key over, on any app.

**What keeps its name.** `PaymentKey`, what the work half's `CredentialResolver` returns: the
allocation's Batteries key, which the runner call presents to the signer in both configurations.
`pipeline` on a usage row, Batteries' word for the capability. The route and the command
`rotate-payment-key`.

## Upgrading to a public and a private listener

On 19 November 2026 the engine gained a private listener and the wallet report (D84, #167). A deployment
that sets nothing new serves one listener, as before: no route, request body, status code or stored
record of an existing route changed, and no credential is refused that was accepted. One answer gained a
field, `TenantGrant`. There is no migration.

| What | Before | Now |
| --- | --- | --- |
| Listeners | One, on `LPB_HTTP_HOST` and `LPB_HTTP_PORT` | The same, unless `LPB_HTTP_PRIVATE_PORT` is set. Then two: that address is the public listener, and `LPB_HTTP_PRIVATE_HOST` (`127.0.0.1`) with `LPB_HTTP_PRIVATE_PORT` is the private one ([access.md](access.md#listeners)) |
| Onboarding, the tenant list, a grant's top-up and a tenant's status, with two listeners | | 404 on the public listener; served on the private one |
| A clearinghouse admin credential, with two listeners | | 403 on every route of the public listener; accepted on the private one |
| A tenant admin, auditor, actor or service credential, with two listeners | | Accepted on the public listener as before; 403 on every route of the private one |
| Allotment and payment key rotation, with two listeners | | As with one, on both: the engine stores the key and returns none ([access.md](access.md#listeners)) |
| `TenantGrant` (the tenant list, the grant read) | `tenant_id`, `name`, `status`, `total`, `unallocated`, `spent` | and `allocated_unspent`, required: what the tenant's allocations still hold, each one's amount less what it spent and nothing for one that spent more ([payments.md](payments.md#tenants)). The wallet report sums it with `unallocated` |
| The `AllocationManager` port | `read_grant` and `grant_balances` return a `TenantGrant` | The same, and each states `allocated_unspent` |
| The wallet | not served | `GET /v1/clearinghouse/wallet` (`WalletReport`), a clearinghouse admin's; `engine.payments.wallet` ([payments.md](payments.md#the-wallet-report)) |
| `create_app` | `create_app(engine, *, manage_lifecycle, max_request_bytes)` | and `listener`: `"only"` (the default), `"public"` or `"private"` |
| `serve`, `lpb serve` | One server | Two servers over one engine when `LPB_HTTP_PRIVATE_PORT` is set. `extend` runs once for each app |
| `build_app` | One app | The same. With `LPB_HTTP_PRIVATE_PORT` set it raises `ValueError`: it builds one listener's app |
| The published schema | | The routes of the private group carry the tag `private listener` |
| The facade | `PaymentsAdminApi` | `PaymentsAdminApi.wallet` (`WalletApi \| None`) |
| Optional protocols | | `EscrowSource` (a grants manager), `SignerProbe` (a runner transport). A supplied part without one runs without the wallet report |
| `FakeAllocationManager`, `ScriptedTransport` (`livepeer_builder.testing`) | | `escrow` and `escrow_accounts`; `signer` and `signer_readiness`. The fake's grants state `allocated_unspent` from its allocations: set `allocations[id].spent` above the allotted amount for an overdrawn one |
| Root exports | | `WalletReport`, `EscrowAccount`, `UnspentGrants`, `SignerReadiness` |
| The grants credential (`LPB_BATTERIES_GRANTS_TOKEN`) | `grants.read`, `grants.create`, `grants.fund`, `grants.status`, `allocations.read` | and `escrow.read`, for the wallet report |

**Before you start the new release:**

- **Nothing, to keep one listener.** Leave `LPB_HTTP_PRIVATE_PORT` unset.
- **For the wallet report, give the grants credential `escrow.read`.** Without it the route answers 502
  and names the permission; every other route is unaffected. For the deposit and reserve, run Batteries
  with its on-chain listener; without it the report's `escrow` is empty.
- **To serve two listeners,** set `LPB_HTTP_PRIVATE_PORT`, publish the public listener only, and move
  every use of a clearinghouse admin key to the private address: it is refused on the public one. Health
  checks may use either.
- **A caller's own implementation of `PaymentsAdminApi`** states `wallet` (`None` serves no report).
- **A supplied `AllocationManager`** states `allocated_unspent` on the `TenantGrant` it returns, or
  building one fails: the sum of what each allocation of the grant holds less what it spent, counting an
  allocation that spent more as zero. A test that builds a `TenantGrant` states it too.
- **Move the clients.** A client that refuses unknown fields is generated again from the OpenAPI
  document, for the new field of the tenant list and the grant read.
- **An entrypoint that calls `build_app`** keeps `LPB_HTTP_PRIVATE_PORT` unset, or builds each app with
  `create_app(engine, listener=...)` over an engine it starts itself.

**What a later release changed.** An engine in its `clearinghouse` role requires the private listener,
and it is that role which hands each allocation's key to the caller
([the engine's role setting](#upgrading-to-the-engines-role-setting)). In its other two roles two
listeners are a deployment's choice.

## Upgrading to an engine that uses a payment clearinghouse

The engine gained the remote adapters of the payment ports and `lpb payments check` (D84, D87, #168). A
deployment that sets nothing new runs self-hosted payments as before, and there is no migration. One
route's answer gained a field (the allocation read, below). An engine that uses a clearinghouse keeps
each actor's key, handed over once at allotment and rotation, in its own secret store, and signs with it
at the clearinghouse's signer itself ([payments.md](payments.md#the-remote-adapters)).

| What | Before | Now |
| --- | --- | --- |
| Settings | | `LPB_CLEARINGHOUSE_URL` (a scheme, a host and an optional port, and nothing after them), `LPB_CLEARINGHOUSE_TOKEN` and `LPB_CLEARINGHOUSE_TENANT_ID`, set together or not at all, and `LPB_CLEARINGHOUSE_TIMEOUT_S` (20; `LPB_OPERATION_STALE_S` must be at least six times it). Refused at startup beside `LPB_BATTERIES_URL`, `LPB_BATTERIES_TOKEN` or `LPB_BATTERIES_GRANTS_TOKEN` ([payments.md](payments.md#the-remote-adapters)) |
| `LPB_SIGNER_URL` | The engine's own signer | The same setting. An engine that uses a clearinghouse sets it to the clearinghouse's published signer. Unset, the engine does not pay, as before |
| `LPB_DISCOVERY_URL` | Required to start | The same, and with `LPB_CLEARINGHOUSE_URL` set and no address given it is the clearinghouse's runner list, where the reader carries the tenant admin key. An address of your own, in the environment or in the mapping you give `from_env`, is kept |
| `EngineSupply`, `EngineParts` | | `credentials` (`CredentialResolver`) and `allowances` (`AllowanceReader`). Unset, or `None`: the engine's own records, as before |
| Optional protocols | | `AllocationsByActor` (an allocation manager): `for_actor(tenant_id, actor_id, operation_ref=None)`. `OneKeyPerAllocation` (an allocation manager whose provider keeps one key for an allocation and hands it over once): `holds_key(allocation_id, api_key_id)`. `ReadyBeforeCommands` (an allocation manager that must learn something of its provider before any command, #165): `ready_for_commands()`, awaited before a command's operation record is begun. A supplied manager without them is called as before |
| Errors | | `ProviderOutcomeUnknown`, a `ProviderUnavailable` (503): a command left and no answer says whether it applied |
| Adapters | | `ClearinghouseAllocations`, `ClearinghouseAllowances`, `ClearinghouseUsage` (`livepeer_builder.adapters.clearinghouse`). `CredentialResolver` and signing have none: they are the engine's own |
| `HttpDiscoverySource` | `HttpDiscoverySource(discovery_url, *, client, timeout_s)` | and `bearer`, a credential for the discovery address |
| CLI | | `lpb payments check`: exit 0, 1 or 2 ([payments.md](payments.md#lpb-payments-check)) |
| `livepeer_builder.runtime` | | `check_payments(settings)` |
| Root exports | | `PaymentCheck`, `PaymentProbe`, `ProviderOutcomeUnknown`, `AllocationRead` |
| `GET /v1/clearinghouse/tenants/{tenant_id}/actors/{actor_id}/allocation` | The allocation's record (`ActorAllocation`) | `AllocationRead`: every field of the record where it was, and `allowance`, what `GET /v1/allowance` answers for that actor, or `null` when the provider could not be read ([payments.md](payments.md#allowance)) |
| The facade | `PaymentsAdminApi` | `PaymentsAdminApi.get_allocation`, which a caller's own implementation of the facade must state. `get_actor` still returns the record alone |
| An allotment or a rotation at an engine that uses a clearinghouse | | Answers the allocation, with `credential_custody: secret_store`: the engine's own store holds the key it was handed. An answer of the clearinghouse that carries no key is a refusal at the engine, never a success ([payments.md](payments.md#the-key-an-enterprises-engine-is-handed)) |

**Before you start the new release:**

- **Nothing, for self-hosted payments.** Leave the clearinghouse settings unset.
- **To use a clearinghouse,** set the three settings from what the clearinghouse admin handed over at
  onboarding (the address of the public listener, the tenant admin key and the tenant's id), set
  `LPB_SIGNER_URL` to the clearinghouse's published signer, keep `LPB_SECRET_KEY`, and unset every
  Batteries setting. The clearinghouse's address is a scheme, a host and an optional port: a path is
  refused. Run `lpb payments check`.
- **The clearinghouse must hand keys over.** It is an engine in its `clearinghouse` role
  ([the engine's role setting](#upgrading-to-the-engines-role-setting),
  [payments.md](payments.md#payment-keys)). An engine in its `both` role keeps each key with itself and
  hands none over: an enterprise's engine pointed at one allots there and cannot use the answer, which
  carries no key.
- **A caller's own implementation of `PaymentsAdminApi`** states `get_allocation`.
- **A reader of the allocation route** that refuses a field it does not know meets `allowance`.
- **Put every actor in the tenant.** `LPB_JWT_TENANT_ID` or the tenant claim, the `tenant_id` of the
  access keys the engine issues, and the `ActorContext` an embedding app builds all carry the tenant's
  id at the clearinghouse. An actor in another tenant is refused there.
- **Revoke each actor before the move, and allot it again after.** An actor allotted with self-hosted
  payments holds a key of the deployment's own Batteries and an allocation the clearinghouse does not
  know. Nothing is rewritten (T30): its commands are refused, and its jobs present the old key to the
  clearinghouse's signer, which refuses it.
- **A caller's own allocation manager** changes nothing.

## Upgrading to the engine's role setting

The engine has a role setting, and two Compose projects run a payment clearinghouse and an enterprise
that uses it (D84, D87, #169). A deployment that sets nothing new is in its `both` role and serves,
wires and starts what it did: self-hosted payments, as one deployment. There is no migration of its
own. Two things changed for deployments that had set something new: an engine that names a
clearinghouse now needs `LPB_ROLE=work`, and it no longer serves clearinghouse routes of its own.

| What | Before | Now |
| --- | --- | --- |
| Settings | | `LPB_ROLE`: `both` (the default), `work` or `clearinghouse` ([RELIABILITY.md](../RELIABILITY.md#roles)) |
| `LPB_CLEARINGHOUSE_URL`, `LPB_CLEARINGHOUSE_TOKEN`, `LPB_CLEARINGHOUSE_TENANT_ID` | Set together, they selected the remote adapters (#168) | They need `LPB_ROLE=work`, and `LPB_ROLE=work` needs them. With `LPB_ROLE` unset, `both` or `clearinghouse` they are refused at startup |
| The routes of an engine that names a clearinghouse | Every route. What only a clearinghouse admin does answered 403 | The work routes alone. Every `/v1/clearinghouse` route is 404 |
| That engine's embedded API | `engine.runner_list` served its discovery document | `engine.runner_list` is `None`, as `payments.wallet` is: it is nobody's clearinghouse. `engine.payments.allot` and the other commands are unchanged |
| A payment clearinghouse | An engine with one listener or two, serving every route, which stored each allocation's key and answered none | `LPB_ROLE=clearinghouse`: the clearinghouse routes alone, on two listeners. Every work route is 404, `GET /v1/offerings` and `/v1/keys` included. Allotment and rotation hand the allocation's key to the caller once (`allocation_api_key`, `replayed`, `resumed`), and nothing stores it |
| What a `clearinghouse` engine needs | | `LPB_HTTP_PRIVATE_PORT`, Batteries (`LPB_BATTERIES_URL`, `LPB_BATTERIES_TOKEN`) and the grants credential (`LPB_BATTERIES_GRANTS_TOKEN`), or the parts supplied in their place. Without one it does not start. It needs no `LPB_SECRET_KEY`, and it starts without `LPB_SIGNER_URL`: its wallet report then says the signer is `not_configured` |
| A `clearinghouse` engine's runner transport | | `IdentityOnlyTransport` (`livepeer_builder.adapters.sdk`): it asks the signer's identity for the wallet report and cannot pay. `engine.jobs.streaming` is `None` |
| What a `clearinghouse` engine starts | | Discovery alone. No interrupted job is resolved, and no cost sync or retention purge runs. `jobs.run` raises `InvalidRequest` before the job's reference is claimed, and `jobs.streaming` is `None` with the role's default transport |
| `GET /readyz`, `EngineHealth` | | and `role` |
| `lpb payments check`, `PaymentCheck` | `configuration`, `ok`, `probes`, `tenant` | and `role`. In the `clearinghouse` role the `batteries_grants` probe is always made, and is `not_configured` without the credential. A `signer` probe that is `not_configured` says what follows in that role |
| `lpb smoke` | An engine with the environment's settings | The same, in the role the environment names, and its output has `role` |
| `create_app(engine, ...)` | Mounted every group of routes, with `deliver_allocation_keys=False` | Mounts the groups of `engine.role`, and hands allocation keys over in the `clearinghouse` role alone. For an engine in its `clearinghouse` role, `listener="only"` raises `ValueError` |
| The facade | `EngineApi` | `EngineApi.role`, which a caller's own implementation of the whole-engine facade must state |
| `http/listeners.py` | `EVERY_LISTENER` and `PRIVATE_ONLY`, written by hand. `mount_listener_routes(app, engine, name)` | `ROUTE_GROUPS` (each group of routes, its half, and whether it is private) and `ROLE_HALVES`. The two tuples are read from the table. `delivers_allocation_keys(role)`, and `mount_listener_routes(app, engine, name, *, deliver_allocation_keys)`: the keyword is required, and a value that disagrees with the engine's role raises `ValueError` |
| The published schema | The private group's routes carry the tag `private listener` | and every route but health carries `work half` or `clearinghouse half`. `docs/generated/openapi-clearinghouse.json` is the `clearinghouse` role's own schema |
| `AdmissionLimiter` | `AdmissionLimiter(max_concurrent, max_per_app)` | and `runs_jobs` (true unless said) |
| Contracts | | `Role` (`livepeer_builder.contracts`) |
| The log line `engine.started` | | and `role` |
| Compose projects | `deploy/dev-stack` | and `deploy/clearinghouse` and `deploy/enterprise` ([deploy/README.md](../../deploy/README.md)) |

**Before you start the new release:**

- **Nothing, for self-hosted payments.** Leave `LPB_ROLE` unset.
- **An engine that uses a clearinghouse** sets `LPB_ROLE=work`. Whatever called that engine's own
  `/v1/clearinghouse` routes stops: an embedding app allots through `engine.payments.allot`, as before,
  and an engine server has no route for it (tech debt T41). Run `lpb payments check`.
- **A payment clearinghouse** sets `LPB_ROLE=clearinghouse` and `LPB_HTTP_PRIVATE_PORT`, publishes the
  public listener and its signer and nothing else, and moves every use of its admin key to the private
  address. The signer keeps its Batteries authorization webhook: enterprise engines sign there
  themselves, and it is the only check at signing. Nothing may call a work route there: its admin's own
  key is managed under `/v1/clearinghouse/tenants/default/keys` (tech debt T42).
- **A caller of a clearinghouse's allotment or rotation** reads the key from the answer and keeps it:
  it is shown once. An enterprise's engine in its `work` role does this itself.
- **A caller's own implementation of `EngineApi`** states `role`.
- **An entrypoint that calls `create_app` for a clearinghouse** builds two apps, `listener="public"` and
  `listener="private"`, or calls `serve`.

## Upgrading to a tenant's routes that name no tenant

On 19 November 2026 Mike amended D87 point 3 after the reviewer's comment on #175 (#165, #166). A
tenant's routes come in two forms, which call the same service with the tenant they resolve. On the
public listener they name no tenant: the tenant is the credential's, a tenant admin's or an auditor's.
On the private listener the clearinghouse admin names the tenant, at the paths it used before. One rule
holds on every listener, one listener included: a path that names no tenant refuses a clearinghouse
admin, and a path that names a tenant refuses a tenant credential, its own tenant's included. No service
rule changed: grant limits, repeat-safety, the allocation answer's amounts and who keeps each
allocation's key are as they were. There is no migration.

| What | Before | Now |
| --- | --- | --- |
| A tenant admin's or an auditor's routes | `/v1/clearinghouse/tenants/{tenant_id}/grant`, `.../usage`, `.../actors`, `.../actors/{actor_id}/allocation` and its `/top-up`, `/status`, `/revoke` and `/rotate-payment-key`, and `.../keys`, `.../keys/{key_id}` and its `/rotate` and `/revoke` | The same routes without `tenants/{tenant_id}`: `GET /v1/clearinghouse/grant`, `GET /v1/clearinghouse/usage`, `GET /v1/clearinghouse/actors`, `/v1/clearinghouse/actors/{actor_id}/allocation` and its commands, and `/v1/clearinghouse/keys` and its commands. The tenant is the credential's. Who may call each, its body and its answers are as they were |
| A tenant credential at a path that names a tenant | Its own tenant was answered; another tenant was 403 (`resource belongs to another tenant`) | 403 for its own tenant too, before any lookup or provider call. On the public listener such a path is 404 |
| A clearinghouse admin at a path that names a tenant | Answered on the private listener and with one listener | The same |
| A clearinghouse admin at a path that names no tenant | | 403: it has no tenant of its own |
| An actor or a service credential at a tenant's routes | 403 (the policy's) | 403, in either form |
| The public listener | Every route but the private group | Every route but the private group, which now holds the paths that name a tenant |
| The private listener | Every route | Every route but a tenant's own routes, which name no tenant (404 there) |
| `/v1/clearinghouse/keys`, `/v1/clearinghouse/keys/{key_id}` and its commands | 404: an engine's own keys left them for `/v1/keys` in #164 | A tenant's own access keys. A clearinghouse admin is 403 there, and the engine's own keys stay at `/v1/keys` |
| `GET /v1/clearinghouse/actors` | 404 since #165 | A tenant's own actor list. A `tenant_id` in its query names no other tenant: it was not read, and since #158 it is a 422, as any query name the route does not declare |
| An engine in its `work` role | Called `/v1/clearinghouse/tenants/{LPB_CLEARINGHOUSE_TENANT_ID}/...`, and the clearinghouse refused another tenant, and a key of another tenant than the path's (403) | Calls the paths that name no tenant. A command about another tenant than `LPB_CLEARINGHOUSE_TENANT_ID` is refused in the engine before anything is sent: a `ProviderError` 403, `resource belongs to another tenant`, as the clearinghouse's was. A key of another tenant than that setting is refused in the engine too: it reads the key's grant before its first request of a process, one `GET /v1/clearinghouse/grant` more, which a command makes before its operation record is begun, and every request is a `ProviderError` 403 while the key is another tenant's ([payments.md](payments.md#who-the-engine-is-at-the-clearinghouse)) |
| `lpb payments check` | `GET /v1/clearinghouse/tenants/{t}/grant` and `.../usage` | `GET /v1/clearinghouse/grant` and `GET /v1/clearinghouse/usage`. A 403 names `LPB_CLEARINGHOUSE_TOKEN`: the key is not a tenant admin's or an auditor's. A grant of another tenant than `LPB_CLEARINGHOUSE_TENANT_ID` is `unexpected`, says the key belongs to another tenant, and fails the usage probe too; no grant is printed |
| `http/clearinghouse.py` | `mount_tenant_routes` (a tenant's routes and the runner list) and `mount_clearinghouse_admin_routes` | `mount_tenant_routes` (a tenant's own routes, which name no tenant), `mount_named_tenant_routes`, `mount_runner_list_routes` and `mount_clearinghouse_admin_routes`. `mount_clearinghouse_routes` mounts them all. Each form of a tenant's routes takes the required `deliver_allocation_keys` |
| `http/listeners.py` | `RouteGroup(mount, half, private=False)`, `Listener.serves_private_routes`, `EVERY_LISTENER` and `PRIVATE_ONLY` | `RouteGroup(mount, half, served_on="every", allots=False)`, where `served_on` is `every`, `public` or `private` and `allots` says the group's mount function takes `deliver_allocation_keys`, and `RouteGroup.served_by(listener)`; `Listener` has its name alone; and `PUBLIC_ONLY` beside the two tuples |
| The published schema | The private group's routes carry the tag `private listener` | and a tenant's own routes carry `public listener` |

**Before you start the new release:**

- **A tenant's admin and auditor** (an enterprise app, a dashboard, a console's tenant view) drop
  `tenants/{tenant_id}` from every path they call. Nothing else in the request changes.
- **A clearinghouse admin** keeps its paths, on the private listener, or on the one listener of a
  deployment that has one. A script that used a tenant admin key at those paths moves to the paths that
  name no tenant.
- **Upgrade a clearinghouse and the engines that use it together.** An engine in its `work` role of this
  release calls paths that an earlier clearinghouse does not serve, and one of an earlier release calls
  paths that this clearinghouse serves on its private listener only. Run `lpb payments check` after.

## Upgrading to async jobs

ISS-26 built async jobs (D69): a job queued in the engine's own database, run by a worker in the
engine's process, and read back by id with its stored result ([engine.md](engine.md#async-jobs)). The
database migrates to revision 0016 ([persistence.md](persistence.md#migrations)). An engine that is sent
no async job runs as before, with four exceptions: results retention is on by default, the result
route of an immediate job answers 410, not 501, a runner's very long error answer or 402 is no
longer read to its end (the last row but one), and an immediate job's `timeout_s` is one deadline for
all its attempts (the row on `timeout_s`).

| What | Before | Now |
| --- | --- | --- |
| `POST /v1/jobs` with `mode="async"` | 501 | 202 with the queued job, `Location` and `Livepeer-Job-Id`; 200 with `Idempotent-Replayed: true` for a repeated `operation_ref`; 400 with `?stream=true`, `Accept: text/event-stream` or `return_http_errors` |
| `GET /v1/jobs/{id}/result` | 501, to the job's owner | An async job's stored bytes, with the runner's `Content-Type` (`application/octet-stream` in place of one no header can hold); 409 `job_not_finished` with `Retry-After` before it ends; the failure's status for a failed or uncertain job; 410 `result_expired` for an immediate job and for an expired result. Each of them to the job's own actor only: anybody else, an admin or an auditor too, gets 404 |
| `POST /v1/jobs/{id}/cancel` | | New: cancels a queued job (`jobs.run`; with the default policy the owner, a tenant admin of the job's tenant or a clearinghouse admin); 409 `job_not_queued` for any other |
| `GET /v1/jobs/{id}` | | `Retry-After: 1` while the job is `queued` or `running` |
| `jobs.run`, `jobs.streaming.stream` with `mode="async"` | `NotImplementedInMilestone` (501) | `InvalidRequest` (400): queue it with `jobs.submit` |
| `jobs.submit`, `jobs.result` | `NotImplementedInMilestone`; `submit` was not on `JobsApi` | `submit` returns the queued `Job`; `result` returns the `JobResult`, or raises `JobNotFinished`, `JobFailed` or `ResultExpired` |
| `JobsApi` (the facade) | | `submit` and `cancel`: a caller's own implementation of the facade adds them |
| `JobRepo` (a supplied store) | `finish_job` returned `None` and wrote whatever the job's state. `start_attempt(attempt)` returned `None` | `finish_job` returns whether it ended the job, and ends only a `running` one. Nine methods for the queue: `enqueue_job`, `queued_jobs`, `claim_job`, `requeue_unstarted`, `cancel_queued`, `expire_queued`, `finish_job_with_result`, `read_result`, `queued_stats`. `claim_job` answers with the claim's number as its fourth item, and four writes take it as a keyword, `claim`, `None` unless given: `start_attempt`, `finish_job`, `finish_job_with_result` and `requeue_unstarted` (which also takes `counted`). With a claim, each applies only while the job is `running` with that count of claims, and answers `False` otherwise. The count only grows, so a number is issued once: a claim given back (`counted=False`) is counted apart and leaves the count as it is; `start_attempt` now returns whether it wrote. The engine passes `claim` for async jobs only: for an immediate job and a stream it calls `start_attempt(attempt)` and `finish_job(...)` with no keyword, as before, and a `start_attempt` that returns `None` has written. `enqueue_job` takes the keyword `max_queued`, which the engine always passes: the store holds the queue's limit and raises `NoCapacity`, storing nothing, when that many jobs are `queued`, deciding it in the transaction that stores the job ([persistence.md](persistence.md#store)) |
| `timeout_s` of an immediate job (`jobs.run`, `POST /v1/jobs`) | Each attempt was given the whole `timeout_s`: a job that failed over could take `max_attempts` times as long (15 minutes at the defaults, 3 attempts of 300 s) | One deadline from the start of the job, as the contract always said ("the whole job"): each attempt is called with the time left, and when none is left before a further attempt the job ends `failed`, `timeout` (504), with no further runner called or paid. An async job counts the same way from its claim. A supplied `RunnerTransport` sees the time left as `request.timeout_s` ([engine.md](engine.md#behavior-the-contract-fixes), 6) |
| A queued async job nobody can run yet | | It waits: no runner listed for its app, no room on any runner it would pay, or a credential that cannot be read does not fail it. It ends `no_capacity` at `LPB_ASYNC_QUEUE_TTL_S` ([engine.md](engine.md#running)) |
| The cost class of an async job's paid answer | | `delivered` only when the job ended `succeeded`; `failed_after_payment` when the answer was too large to store. A lost final write is `uncertain` (ISS-28, [above](#upgrading-to-failure-categories-and-recovery-iss-28); [payments.md](payments.md#cost-classification)) |
| `AdmissionLimiter` | `AdmissionLimiter(max_concurrent, max_per_app, runs_jobs=...)` | and `async_workers` (4 unless said), the async worker's cap, with `async_lane`, the gate the worker takes its slots through. `BuilderEngine.stop()` closes it before anything else |
| Contracts | | `Job.started_at`; `ResultRef.expires_at`; the failure kind `result_not_stored`; `FailureReason`, the type of `Failure.reason`, which adds `cancelled` to the four payment reasons; `EngineHealth.queued_jobs`, `oldest_queued_s`; `PurgeReport.results_deleted` |
| Errors | | `JobNotFinished` (409), `ResultExpired` (410), `JobNotQueued` (409), exported from `livepeer_builder` |
| `BoundedRunnerTransport` (a supplied transport) | | New and optional, as `StreamingRunnerTransport` is: `call_bounded(runner, request, credential, on_signed, *, max_bytes)` beside `call`. The async worker calls it, with `LPB_ASYNC_RESULT_MAX_BYTES`, on a transport that has it, and `call` on one that has not, which then reads an async answer whole. `SdkRunnerTransport` has it. `RunnerTransport` itself is unchanged |
| `RunnerReply` | | `size_bytes` and `sha256`, both `None` unless `call_bounded` set them: the size and SHA-256 of the runner's whole answer, whose `content` is then all of it, or empty when it was longer than `max_bytes` |
| Settings | | `LPB_ASYNC_WORKERS`, `LPB_ASYNC_MAX_QUEUED`, `LPB_ASYNC_QUEUE_TTL_S`, `LPB_ASYNC_RESULT_MAX_BYTES`, `LPB_ASYNC_POLL_S`, `LPB_ASYNC_DRAIN_TIMEOUT_S`, and `LPB_RETENTION_RESULTS_DAYS` (7), which turns the retention purge on by default ([RELIABILITY.md](../RELIABILITY.md#configuration)) |
| Schema | Revision 0015 | 0016: `lpb_jobs.started_at`, `claims` and `claims_given_back`; the tables `lpb_job_requests` and `lpb_job_results`. A downgrade to 0015 rewrites each job's `result` and `failure` into what that release reads ([persistence.md](persistence.md#migrations)) |
| `FakeEngine` | Ran `mode="async"` as an immediate job and recorded it `immediate`; `jobs.result` returned an immediate job's result | `jobs.submit` queues, `await fake.jobs.advance()` runs what is queued, `jobs.result` and `jobs.cancel` answer by the engine's rules, and `jobs.run(mode="async")` is `InvalidRequest`. A stored result expires 7 days after its job ended, `jobs.result` parses `data` from the stored bytes, `Fails(kind="result_not_stored", body=...)` scripts a paid answer that was not kept, and an unscripted `health()` counts the queue. A job's content type, an immediate one's too, is `application/octet-stream` where no header can hold the scripted one |
| `make_engine` (testing) | | `async_workers=1`; step the worker with `await engine.jobs.worker.run_once()` |
| `lpb purge`, `BuilderEngine.purge()` | `jobs_deleted`, `usage_rows_deleted` | and `results_deleted` |
| Background loops | | `lpb-async-jobs`, in the `both` and `work` roles |
| A runner's error answer or 402 payment challenge, for every kind of job | Read whole, whatever its length | An error answer is read for 16 KiB: `failure.body` is its first 4096 characters, as before, and an error still arriving at the job's deadline now fails with the runner's status, not `timeout`. A 402 is read up to 64 KiB; a longer one is refused unsigned, `http` (402) ([engine.md](engine.md#failures)) |
| The log | | `jobs.async_step_failed`, `jobs.async_failed`, `jobs.async_end_failed` (a job's end could not be written; it is written again), `jobs.async_claim_lost`, `jobs.async_requeued`, `jobs.async_drained`, `jobs.queue_expired`, `jobs.finish_missed`; `jobs.recovered` gains `requeued` |

**Before you start the new release:**

- **Migrate** (`lpb migrate`, or start with `LPB_AUTO_MIGRATE=true`).
- **A database that ran the withdrawn payment-key work** is recreated, as said under
  [the payment key handover](#upgrading-to-the-payment-key-handover-a-tenants-usage-and-the-runner-list). The revision check does not find it here either: that work's second migration was
  numbered 0016, the number of this one, so a database that ran it records the head and has neither
  `lpb_actors.credential_custody` nor the tables of async jobs ([persistence.md](persistence.md#migrations)).
- **Decide how long results are kept.** `LPB_RETENTION_RESULTS_DAYS` is 7 unless set. The stored
  requests and results are not encrypted by the engine: protect the database and its backups.
- **A supplied store** implements the queue's methods of `JobRepo`, and `finish_job` returns `bool`.
  To run async jobs it also takes the keyword `claim` on `start_attempt`, `finish_job`,
  `finish_job_with_result` and `requeue_unstarted`, and checks it in the same statement or transaction
  as the write: without that check a worker that lost a job could still write for it. A store that
  runs immediate jobs and streams only is called as before.
- **A caller that relied on an immediate job outliving its `timeout_s` through failover** raises
  `timeout_s`: the job now ends `timeout` when that time is up, whatever attempt it is on.
- **A caller's own implementation of `JobsApi`** adds `submit` and `cancel`.
- **A test that relied on `FakeEngine` running `mode="async"` at once** calls `jobs.submit` and then
  `jobs.advance()`; one that read an immediate job's result from the fake expects `ResultExpired`.
- **A client that matched the 501 of `/result` or of `mode="async"`** reads the new answers above.

## Upgrading to usage fees measured by their digits (#158)

A usage row is kept only when each of its fees, written out with no exponent, fits the store's
64-character column ([payments.md](payments.md#cost-classification)). An earlier release measured a
fee as Python writes it and stored a row with a fee like `9E+999999`, which a usage source other than
Batteries can deliver: a supplied `UsageSource`, or a clearinghouse's usage page read by an engine in
its `work` role. Two such `applied` rows cannot be added, and every cost read that summed them
answered 500. The database migrates to revision 0017, which removes them, and with them every cost
projection that holds such a fee ([persistence.md](persistence.md#migrations)). A database that holds
no such row and no such projection is not changed.

| What | Before | Now |
| --- | --- | --- |
| A stored usage row with a fee of more than 64 digits written out, in either fee column, whatever its status | Stored, and counted when `applied` | Deleted, and recorded in `lpb_usage_set_aside` (`unstorable_computed_fee_eth` or `unstorable_computed_fee_usd`). No cost includes it |
| A job with a payment session matched to such an `applied` row | Its cost, and any summary or reconciliation that counted it, held the fee, or answered 500 once two such fees were summed | Its stored projection is deleted. Its cost is computed from the rows that are left, by each read and then by the next cost sync: `observed` anew, with a new `first_observed_at`, or `pending` when no applied row is left on a session it paid |
| A stored projection that holds such a fee itself, in its own `fee_eth` or `fee_usd` or in an attempt's fees, whether or not a usage row is left for it (usage retention deletes usage rows and leaves projections) | Served as the job's cost, and added by the summary and the reconciliation, which answered 500 once two such fees were summed | Deleted. Where the job's usage rows are still stored, its cost is computed from them again. Where retention has deleted them, the job cannot be computed again: its cost, the summary, the reconciliation and the list of recent costs answer it `pending`, with no fee and no row, and the next cost sync stores that |
| `cost_sync_set_aside` in `/readyz` | | Counts the rows the migration set aside too |
| Schema | Revision 0016 | 0017: no table and no column is added. A downgrade changes nothing and brings no row back |
| The log | | One WARNING `costs.usage_set_aside` for each row deleted and one `costs.projection_removed` for each projection, each with all the record held, in the message as well as in the line's fields |

**Before you start the new release:**

- **Stop every process of the earlier release before you migrate.** This is not a revision to roll
  out under running replicas. It adds no column and no constraint, so the database refuses nothing
  the earlier release writes: that release's cost sync keeps such a fee, reads its last page again
  on every pass (every `LPB_COST_SYNC_INTERVAL_S`), and stores as `applied` again a row the
  migration deleted. The revision runs once, so that row stays, and with two of them the cost reads
  fail as before. An engine of the earlier release cannot start against the migrated database:
  with `LPB_AUTO_MIGRATE=false` it refuses a revision it does not know, and with
  `LPB_AUTO_MIGRATE=true` its own migration fails on it. The one that can still write is an engine
  started before the migration, which checked the schema at its start and not since: a replica
  left running through a rolling deploy, or an application that embeds the earlier package. If one
  did store such a row after the migration, see [persistence.md](persistence.md#migrations).
- **Migrate with `lpb migrate` and keep what it prints on standard error**, or start with
  `LPB_AUTO_MIGRATE=true` and keep the engine's log of that start. The content of a deleted row or
  projection is in that output and nowhere else: `lpb_usage_set_aside` keeps a row's id, the reason
  and the fees it can hold ([payments.md](payments.md#rows-an-earlier-release-stored)). An
  application that migrates through `SqlStore.connect` gets the lines on the logger
  `livepeer_builder.store.migrations`.
- **A job whose usage rows retention has deleted loses its cost when its projection held such a
  fee.** Nothing is left to compute it from: it reads `pending` with no fee from then on. The log
  line of the migration (`costs.projection_removed`) carries every column of what was deleted.
- **A supplied store is not migrated by this package.** A store of your own that implements `CostRepo`
  holds the usage rows `apply_usage` was given, and the release before this one gave it such rows. Its
  owner removes every row for which `livepeer_builder.contracts.costs.storable_fee` is false for
  `computed_fee_eth` or `computed_fee_usd`, records it as set aside if the store keeps that record
  (`UsageSetAsideRepo`), and removes or recomputes the projection of each job matched to one, and
  every stored projection that holds such a fee itself or in an attempt's fees. Until
  then a cost read that sums two such fees raises `decimal.Overflow`. Cost sync hands a
  supplied store no such row any more.
- **A usage source of your own** that states a fee with an exponent has the row set aside when the
  digits written out are more than 64 characters; `3.9E-8` is `0.000000039` and is kept.
