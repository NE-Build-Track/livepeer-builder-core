# Reliability

## Configuration

Settings come from `LPB_<FIELD>` environment variables (`EngineSettings.from_env`). An empty
variable is unset, and one the engine does not know is ignored. Defaults favor safety: a durable SQLite
file and admission limits on. Payments are always `per_actor`: no setting chooses an allocation mode or
holds a payment key (D82).

| Variable | Default | Meaning |
| --- | --- | --- |
| `LPB_ROLE` | `both` | Which half of the engine this deployment runs (D84, #169): `both`, `work` or `clearinghouse`. It chooses the routes that are mounted, what the payment ports reach and what the engine starts ([Roles](#roles)). Any other value is refused at startup, and so is a setting that contradicts the role: the refusal names settings and echoes no value |
| `LPB_OWNS_WORK` | `true` | Whether this process owns the database's work ([proposal](design-docs/2026-12-30-serving-replicas.md)). `true` (the default) is one engine per database, as every deployment ran before: it resolves interrupted jobs at start and runs cost sync, retention, the async worker and the session watchers. `false` makes this process a serving replica beside one owner: it serves its role's routes, still reads discovery and checks the schema, resolves nothing, runs no loop but discovery, and holds no session (its session routes answer 501). It writes the database through the statements that are safe for concurrent writers, and sees an async job it queued at the owner's next poll. The role still chooses the half; this chooses the process. A `clearinghouse` engine runs no job to own, so the setting changes nothing for it |
| `LPB_DATABASE_URL` | `sqlite+aiosqlite:///./livepeer-builder.db` | Or `postgresql+asyncpg://…` (with the `[postgres]` extra). [deploy/postgres/](../deploy/postgres/README.md) is a Compose override that adds one |
| `LPB_AUTO_MIGRATE` | `true` | Migrate on start. Production may set `false` and run `lpb migrate`. With `false`, `start()` compares the database's revision with the package's and refuses to start on any mismatch, behind or ahead. The message names both revisions and the database that was checked, says to run `lpb migrate` against that database when it is behind, and says that another release made it when its revision is one this package does not know. It checks at start only, so replicas already running through a rolling deploy keep running. With `true`, an engine whose package does not know the database's revision does not start either, and the database is left as it was ([persistence.md](contracts/persistence.md#migrations)) |
| `LPB_SIGNER_URL` | unset | The remote signer, for payments only. Refused at startup with userinfo, a query or a fragment: the engine logs this URL (D58) |
| `LPB_DISCOVERY_URL` | unset; required to start | `GET` this URL for livepeer/node's `/discovery` contract ([contract](contracts/discovery.md)). The engine does not start without it: settings without it are read, and `start()` refuses, naming the variable, before it polls or writes anything (#154). `BuilderEngine.create` has by then opened the database, and migrated it when `LPB_AUTO_MIGRATE` is `true`. So `lpb serve` and `build_app` refuse before they open it, and an application that starts its own engine calls `settings.require_discovery_url()` before `create` ([embedded mode](guides/embedded-mode.md#1-construct-and-start-the-engine-once)). An empty value is unset. No credential is sent. Must be an `http://` or `https://` URL with a host (a bare `host:port` is refused), with no userinfo, query or fragment; one that is not is refused when settings are read. Redirects are not followed: a 3xx is a failed refresh. Each poll has 5 s in all. A failed poll keeps the last good snapshot. A record the reader cannot use is skipped (`discovery.inventory_skipped`); an answer with records and no readable runner is a failed poll (#114, C28) |
| `LPB_BATTERIES_URL`, `LPB_BATTERIES_TOKEN` | unset | Management API and the least-privilege credential (`grants.fund`, not `grants.*`) |
| `LPB_BATTERIES_GRANTS_TOKEN` | unset | `grants.read`, `grants.create`, `grants.fund`, `grants.status`, `allocations.read` and, for the wallet report (#167), `escrow.read`. Optional: without it the tenant desk is off (`payments.tenants` is `None`; onboarding, the tenant list, a grant's read, a tenant's status and the wallet report are absent) |
| `LPB_BATTERIES_TIMEOUT_S` | `30` | Each Batteries HTTP request |
| `LPB_SECRET_KEY` | unset | Fernet key for stored payment keys (`lpb gen-secret-key`, or `livepeer_builder.generate_secret_key()` in code). Required with a payment provider when the built-in secret store is used, by an engine that stores allocation keys, which is one in its `both` or its `work` role: without it `lpb serve`, `lpb smoke` and an engine an application starts refuse to start ([payments.md](contracts/payments.md#allotment)). An engine in its `clearinghouse` role stores no allocation's key and needs none ([Roles](#roles)). `lpb purge` and `lpb bootstrap-admin` never allot, so they do not need it (#106 review) |
| `LPB_OPERATION_STALE_S` | `120` | How long an admin command may stay `started` in the operation ledger before a repeat resumes it rather than answering 409 `operation_in_progress` (D57, Q3). At least four times `LPB_BATTERIES_TIMEOUT_S`, or the engine refuses to start: a resume must not overlap a call the earlier run may still have in flight |
| `LPB_ENGINE_ID` | `livepeer-builder` | Namespaces this engine's idempotency keys at the payment provider; at least one character. **Do not change it while one of these commands is left `started` in the operation ledger:** an allotment, a rotation, an allocation's top-up, a grant's top-up, or an onboarding. Each sends the provider an idempotency key, or for an onboarding a tag on the new grant, built from this value, so its resume under another value is a new command to the provider. A resumed top-up of either kind adds its amount a second time. A resumed onboarding that had not yet noted its tenant does not find the first grant by its tag and creates a second. What a resumed allotment or rotation does depends on the payment provider and on where its first run stopped; the table, with what to check afterwards, is in [payments.md](contracts/payments.md#a-resume-under-another-engine-id). In short: an allotment that had saved its actor sends nothing. Otherwise Batteries funds a second allocation, or mints a further key, and leaves the first live; a rotation that had already pointed its actor at its key revokes the further one and is refused, and the actor keeps the key it pays with. A payment clearinghouse refuses the second allotment of an actor, which leaves the engine with no record of that actor until the allocation is revoked there and allotted again; and it ends the earlier key each time it rotates, so the resume of a rotation replaces the actor's key and succeeds. What is left at the provider, a second grant, an amount added twice, and with Batteries the first allocation or the first key, is the operator's to end there. A tenant's status command, an allocation's status command and a revoke send no key built from this value and are not affected. Repeat each interrupted command to its end first ([payments.md](contracts/payments.md#repeat-safe-commands)) |
| `LPB_MAX_PAYMENT_CHALLENGE_RETRIES` | `3` | Maximum retries per runner call for payments that answer HTTP 402 challenges (≥ 0). The first challenge payment plus retries allows up to 4 challenge signatures at the default. Metered live sessions sign renewal payments separately, outside this cap. The call has a separate budget of the same size for unsigned requests, including the initial request and requests for fresh challenges after a signer HTTP 480. A runner HTTP 402 after the last permitted challenge payment ends the attempt with `http` (402). A signer HTTP 480 that exhausts the unsigned-request budget ends the attempt with `payment_refused`. |
| `LPB_DEFAULT_CURRENCY` | `USD` | Grant and allocation currency (`USD` or `ETH`) |
| `LPB_MAX_CONCURRENT_JOBS`, `LPB_MAX_CONCURRENT_JOBS_PER_APP` | `64`, unset | Admission limits (503 + `Retry-After`, before payment) |
| `LPB_MAX_PAID_ATTEMPTS` | `2` | Paid attempts a job may fail over from (1 to 10; `1` turns paid failover off). The operator pays for them, so the caller's `max_attempts` cannot raise it (D55) |
| `LPB_ASYNC_WORKERS` | `4` | Async jobs dispatched at once (at least 1), inside the admission limits above, which immediate jobs and streams share ([async jobs](contracts/engine.md#async-jobs), D69). A job keeps its worker and its admission slot until its end is written, so one whose end the database refused holds them until the database answers |
| `LPB_ASYNC_MAX_QUEUED` | `1000` | Async jobs that may wait at once, a hard limit: it holds for submits at the same moment. A submit beyond it is 503 + `Retry-After`, with nothing stored. The stored requests of a full queue are at most this many times the request limit: about 16 GiB at the defaults (1000 jobs, 16 MiB) |
| `LPB_ASYNC_QUEUE_TTL_S` | `3600` (1 h) | An async job still queued this long after its submit ends `failed`, `no_capacity`, with nothing paid. It is how long a job waits for a worker, and for a runner to be listed or to have room, or its actor's credential to be readable: none of those fails a queued job by itself |
| `LPB_ASYNC_RESULT_MAX_BYTES` | `16777216` (16 MiB) | The largest answer the engine stores for an async job. A larger answer is not stored: the job ends `failed`, `result_not_stored`, and its payment is `failed_after_payment`. It also bounds the memory one answer takes in a worker: the answer is read in pieces, and one that grows past the limit is measured to its end and not kept ([engine.md](contracts/engine.md#results-of-an-async-job)). The answers the workers hold are then bounded by `LPB_ASYNC_WORKERS` times this, and twice that while kept answers are being stored |
| `LPB_ASYNC_POLL_S` | `1` | How often the async worker looks at the queue while jobs wait. A submit wakes it at once, and an engine with nothing queued does not look. It is also how long the worker backs off after a step that failed, how long a job that was given back or whose claim failed is left alone (doubling each time, up to 32 intervals), and how often an end the store refused is written again |
| `LPB_ASYNC_DRAIN_TIMEOUT_S` | `30` | On stop, how long running async jobs may take to end before they are cancelled: one stopped before its first attempt goes back to the queue (on the third claim that counts it ends `failed`, `interrupted`; a claim given back by a job that only had to wait does not count), and any other ends `uncertain` when it may have paid |
| `LPB_DISCOVERY_INTERVAL_S` | `15` | How often the runner list is read |
| `LPB_COST_SYNC_INTERVAL_S` | `3600` | The longest the engine goes without reading usage. A job's own cost is read seconds after it ended, whatever this says ([contract](contracts/payments.md#when-usage-is-read)). |
| `LPB_MCP_RESOURCE` | unset | The MCP endpoint's URL (its path is `LPB_MCP_PATH`): with `jwt`, the engine serves RFC 9728 metadata for it, and the endpoint takes only tokens for it, REST only the others ([mcp.md](contracts/mcp.md#authentication)). With `jwt` and supplied authenticators the engine does not start: they replace its own check of the issuer's tokens, and the metadata would name an issuer nothing verifies. Wrap the engine's check through `decorate`, or leave this unset |
| `LPB_MCP`, `LPB_MCP_PATH`, `LPB_MCP_ALLOWED_ORIGINS`, `LPB_MCP_MAX_RESULT_BYTES` | `false`, `/mcp`, none, `1048576` | The MCP endpoint (ISS-30, the `[mcp]` extra): on, where it is served beside the work routes, the `Origin`s it takes (any other is 403), and the largest result returned inline ([mcp.md](contracts/mcp.md)) |
| `LPB_COST_PENDING_ALERT_S` | `3600` | How long after its job ended a cost may stay `pending` before health counts it and reconciliation lists it (ISS-28, Q4). Its usage has not arrived or not matched: look at the usage feed. The job and its cost class do not change |
| `LPB_RATE_MAX_AGE_S` | `600` | An orchestrator-stamped rate older than this makes its offering `stale` ([engine.md](contracts/engine.md#rates-iss-10)). Catalog policy (D62 (3)). The default is two of livepeer/node `livepeer-discovery`'s default 5-minute refreshes |
| `LPB_STREAM_FINALIZE_TIMEOUT_S` | `10` | The most a stream's closing writes may take; the slot is released regardless (D34). Also the most that the clean-up of a cancelled run may take. When its writes hang too, the job stays `running` and the next start ends it |
| `LPB_STREAM_DRAIN_TIMEOUT_S` | `30` | On stop, how long open streams may finish before they are abandoned (D36) |
| `LPB_MAX_SESSIONS`, `LPB_MAX_SESSIONS_PER_ACTOR` | `16`, `2` | Persistent sessions open at once, in all and per actor (ISS-27): a session past either is `NoCapacity` (503), before payment |
| `LPB_SESSION_MAX_DURATION_S`, `LPB_SESSION_MAX_IDLE_S` | `86400`, `3600` | The most a session may ask for as `max_duration_s` and `idle_timeout_s`; more is 400 |
| `LPB_SESSION_DRAIN_TIMEOUT_S` | `10` | On stop, how long open sessions may take to close (`engine_stopped`); the next start ends any left `interrupted` |
| `LPB_STREAM_SETTLE_S` | `1` | After a disconnect or cancel, how long the runner may take to end the stream and count as succeeded; `0` turns it off (D38) |
| `LPB_STREAM_OPEN_GRACE_S` | `5` | How far past its first-byte deadline a transport's open may run before the engine stops it |
| `LPB_RETENTION_JOBS_DAYS`, `LPB_RETENTION_USAGE_DAYS`, `LPB_RETENTION_EVENTS_DAYS` | unset | See [contracts/persistence.md](contracts/persistence.md#retention) |
| `LPB_RETENTION_RESULTS_DAYS` | `7` | How long an async job's stored result is kept after the job ended (at least 1). In code, `EngineSettings(retention_results_days=None)` keeps it as long as its job. The job keeps its record ([persistence.md](contracts/persistence.md#retention)) |
| `LPB_RETENTION_INTERVAL_S` | `21600` (6 h) | How often the retention purge runs, in every engine that runs jobs. With job, usage or event retention on, the first purge runs at start; otherwise one interval after it, so the default settings add no write at start. With every retention setting off it still runs: a result stored while results had a time keeps its `expires_at` and is deleted when that time comes |
| `LPB_AUTH` | `api_keys` | `api_keys`, `jwt`, or `jwt,api_keys`: which credentials the REST service accepts ([access.md](contracts/access.md#jwt-bearer)). `jwt` alone turns engine API keys off. An engine with `LPB_ROLE=clearinghouse` takes `api_keys` only |
| `LPB_JWT_ISSUER`, `LPB_JWT_AUDIENCE` | unset | Required with `jwt`: the exact `iss` (`https`), and the values (comma-separated) one of which `aud` must contain (D73 point 2) |
| `LPB_JWT_JWKS_URL` | unset | The issuer's keys (`https`); unset, found through the issuer's OpenID or RFC 8414 metadata |
| `LPB_JWT_ALLOW_HTTP` | `false` | Development only: allows an `http` issuer and key URL, such as a local Keycloak |
| `LPB_JWT_TOKEN_TYPES` | `at+jwt,application/at+jwt` | Accepted `typ` headers (RFC 9068). Adding `jwt` accepts plain JWTs and drops the `client_id` and `jti` requirements: weaker |
| `LPB_JWT_MAX_LIFETIME_S` | `3600` | A token whose `exp - iat` is longer is refused |
| `LPB_JWT_ALGORITHMS` | `RS256,ES256` | Allowed signature algorithms, asymmetric only |
| `LPB_JWT_ACTOR_CLAIM`, `LPB_JWT_TENANT_CLAIM`, `LPB_JWT_TENANT_ID` | `sub`, unset, unset | Which claims become `actor_id` and `tenant_id`. With `jwt` in `LPB_AUTH`, set exactly one of `LPB_JWT_TENANT_CLAIM` (the claim that names each token's tenant) and `LPB_JWT_TENANT_ID` (the one tenant every token is in): neither has a default, and with neither or both the engine refuses to start (#163 review) |
| `LPB_JWT_SCOPE_CLAIM`, `LPB_JWT_SCOPE_PREFIX` | `scope`, empty | Scopes named after operations become permissions. No scope makes an admin |
| `LPB_JWT_ROLE_CLAIM` | unset | The claim that names an admin by token: `clearinghouse_admin`, `tenant_admin` or `auditor` (D77). A token without the claim is an ordinary actor's, and one with any other value in it is refused (401). It must be a claim of its own: the engine does not start when it is one the scopes, the actor, the tenant or the name is read from. Unset, no token is an admin's ([the role claim](contracts/access.md#the-role-claim)). It replaced `LPB_JWT_ADMIN_SCOPE` and `LPB_JWT_ADMIN_READ_SCOPE`: with `jwt` in `LPB_AUTH`, an engine still set with either refuses to start |
| `LPB_JWT_NAME_CLAIM` | `preferred_username` | The person's display name, recorded on first sign-in for the operator's actor list (D48); empty turns it off |
| `LPB_JWT_LEEWAY_S` | `30` | Clock skew allowed on `exp` and `nbf` |
| `LPB_HTTP_HOST`, `LPB_HTTP_PORT`, `LPB_LOG_JSON` | `127.0.0.1`, `8080`, `true` | Service and logging. With a private listener, this address is the public listener |
| `LPB_CLEARINGHOUSE_URL`, `LPB_CLEARINGHOUSE_TOKEN`, `LPB_CLEARINGHOUSE_TENANT_ID` | unset | The payment clearinghouse of an engine in its `work` role (D84, #168, #169): the address of its public listener (a scheme, a host and an optional port, and nothing after them), the tenant admin key (a secret) and the tenant's id. Required with `LPB_ROLE=work`, set together, and refused at startup with any other role or beside a Batteries setting. Allotment, the allowance and usage then reach the clearinghouse, and `LPB_DISCOVERY_URL` defaults to its runner list ([payments.md](contracts/payments.md#the-remote-adapters)). `LPB_SIGNER_URL` names the clearinghouse's published signer, where the engine signs itself; unset, the engine does not pay. `LPB_SECRET_KEY` is still required: the engine keeps the key each allotment and rotation hands over |
| `LPB_CLEARINGHOUSE_TIMEOUT_S` | `20` | Each request to the clearinghouse. `LPB_OPERATION_STALE_S` must be at least six times it: a command is cancelled at half the stale window, and the longest one makes three calls to the clearinghouse ([payments.md](contracts/payments.md#the-remote-adapters)) |
| `LPB_HTTP_PRIVATE_PORT` | unset | Turns the private listener on (D84, #167). Unset, the engine serves one listener with every route. Set (1 to 65535), `lpb serve` serves two: the public one without the routes only a clearinghouse admin calls, where a clearinghouse admin credential is 403, and the private one with every route but a tenant's own routes, which name no tenant, for a clearinghouse admin only ([access.md](contracts/access.md#listeners)). Required with `LPB_ROLE=clearinghouse` (#169). Refused at startup when it is the public listener's port on the same host |
| `LPB_HTTP_PRIVATE_HOST` | `127.0.0.1` | Where the private listener binds. Read only with `LPB_HTTP_PRIVATE_PORT`. Loopback unless set: publish the public listener, never this one |
| `LPB_HTTP_MAX_REQUEST_BYTES` | `16777216` (16 MiB) | A `/v1/` request body over it is refused with 413 `request_too_large` before it is read (D59); at least 1024. It fits an 8 MiB `raw_body` as base64 |

### Roles

One program covers three deployments (D84, #169). `LPB_ROLE` says which one this is.

| | `both`, the default | `work` | `clearinghouse` |
| --- | --- | --- | --- |
| Who runs it | An enterprise with self-hosted payments | An enterprise that uses a payment clearinghouse, as an engine server or an embedded engine | A payment clearinghouse |
| Routes | The work routes and the clearinghouse routes | The work routes. Every clearinghouse route is 404 | The clearinghouse routes. Every work route is 404: jobs, the catalog (`GET /v1/offerings`), runners, costs, the allowance read and `/v1/keys` |
| Allotment and rotation | The engine stores each allocation's key for its own jobs and answers none (`deliver_allocation_keys=False`) | No route allots. The engine's own commands store the key its clearinghouse hands over | Each key is handed to the caller once, and none is stored (`deliver_allocation_keys=True`) |
| Payment ports | Batteries and its signer | The clearinghouse, for allocations, the allowance and usage; its own secret store for keys | Batteries |
| Signs | At its signer, `LPB_SIGNER_URL` | At the clearinghouse's published signer, `LPB_SIGNER_URL` | Nothing: it never runs a job. Its transport can only ask the signer's identity, for the wallet report |
| Listeners | One, or two with `LPB_HTTP_PRIVATE_PORT` | One, or two with `LPB_HTTP_PRIVATE_PORT` | Two, always |
| Needs, or it does not start | With Batteries, `LPB_SECRET_KEY` | `LPB_CLEARINGHOUSE_URL`, `LPB_CLEARINGHOUSE_TOKEN`, `LPB_CLEARINGHOUSE_TENANT_ID` and `LPB_SECRET_KEY` | `LPB_HTTP_PRIVATE_PORT`, `LPB_BATTERIES_URL`, `LPB_BATTERIES_TOKEN` and `LPB_BATTERIES_GRANTS_TOKEN`. No `LPB_SECRET_KEY`: it stores no allocation's key |
| `LPB_SIGNER_URL` unset | It starts, and runs its jobs unpaid | It starts, and runs its jobs unpaid | It starts, and its wallet report says the signer is `not_configured` |
| Refuses | The `LPB_CLEARINGHOUSE_*` settings | Any Batteries setting | The `LPB_CLEARINGHOUSE_*` settings: a clearinghouse is no tenant of another. `jwt` in `LPB_AUTH`: it takes engine keys only (D85) |
| Starts | Resolving interrupted jobs, discovery, cost sync, retention, the async worker | The same | Discovery alone, for the runner list it publishes. It holds no job: nothing is resolved, synced, purged or queued, and `LPB_COST_SYNC_INTERVAL_S`, the retention settings and the `LPB_ASYNC_*` settings do nothing |
| Runs jobs | Yes | Yes | No. `jobs.run` refuses an embedding caller too: `InvalidRequest`, from admission, before the job's reference is claimed or anything is recorded. `jobs.streaming` is `None`: the role's default transport opens no stream. With a transport a caller supplies that does, `jobs.streaming.stream` is refused the same way. So are `jobs.submit`, which queues nothing, and a step of the async worker, whose loop never starts (ISS-26) |
| Serves the wallet report and the runner list | Yes, with Batteries | No: it is nobody's clearinghouse | Yes |

- **One place decides who keeps the keys.** `delivers_allocation_keys(role)` in `http/listeners.py`.
  `create_app` asks it for every app, on one listener and on two, and nothing else chooses.
- **The secret key is needed where the engine stores allocation keys:** in its `both` role, the keys
  its Batteries mints, and in its `work` role, the keys its clearinghouse hands over. Without it such an
  engine does not start (#112, C2). An engine in its `clearinghouse` role stores none and is not asked.
- **No role is refused for a missing signer address.** `lpb payments check` fails for it in every role,
  and says what follows: a `both` or a `work` engine runs its jobs unpaid, and a clearinghouse's wallet
  report cannot say whether the signer answers.
- **A clearinghouse runs the signer and signs nothing.** Its `LPB_SIGNER_URL` is the address its own
  engine reaches the signer at, where the wallet report reads the signer's readiness. Enterprise
  engines reach the signer at its published address, which may be another one: neither the wallet
  report nor the clearinghouse's `lpb payments check` tests that address. An enterprise's
  `lpb payments check` does, from its own side. The signer keeps its Batteries authorization webhook,
  which is the only check at signing ([SECURITY.md](SECURITY.md)).
- **What a `clearinghouse` engine needs is judged on the parts it will run with.** Batteries is an
  allocation manager and a grants manager, so a part supplied through `EngineSupply` counts. Without
  one the engine does not start, and the error names the settings.
- **An engine in its `work` role must name an engine in its `clearinghouse` role.** Pointed at an
  engine that keeps the keys itself, a `both` engine, its allotment is answered without a key: the
  command fails with a `ProviderError` that says which role `LPB_CLEARINGHOUSE_URL` must name, and the
  allocation exists there.
- **`/livez` and `/readyz` are served in every role, on every listener.** `/readyz` names the role.
- **`create_app(engine)` mounts the routes of the engine's role.** For an engine in its `clearinghouse`
  role it takes `listener="public"` or `listener="private"`; the app of one listener is refused.
- **An engine server in its `work` role serves no route that allots.** The allocation routes are the
  clearinghouse half's. An embedding app allots through `engine.payments.allot`, which calls the
  clearinghouse and stores the key it hands over (tech debt T41).
- **The two Compose projects and a proof runbook** for a clearinghouse and an enterprise on one host
  are in [deploy/README.md](../deploy/README.md).

## Operations

`lpb migrate`, `revision`, `backup`, `restore` and `events new-epoch` read only `LPB_DATABASE_URL`, so
another setting that would not load does not stop them. `lpb purge`, `bootstrap-admin` and `smoke` load
every setting but do not need `LPB_DISCOVERY_URL`. `purge` and `bootstrap-admin` build an engine and never
start it, and only an engine that starts needs the address (#154). `smoke` starts one: without the variable
it uses an address nothing listens on, so its one poll is refused. `lpb serve`, and any engine an
application starts, still require it (#112, C23): `serve` exits with code 1 before it opens the database,
and the error names the variable. With a payment provider, `purge` and `bootstrap-admin` also do not need
`LPB_SECRET_KEY`, since they allot nothing. `smoke` and `serve` need it in the roles that store allocation
keys, `both` and `work`, and not in the `clearinghouse` role, which stores none and needs it for no command
([Roles](#roles)). `gen-secret-key`, `verify` and `gen-docs` read no setting.

| Command | When |
| --- | --- |
| `lpb migrate` / `lpb revision` | Before starting a new version; `revision` exits 2 when the database is not at the package's revision, behind or ahead. A deployment starts on an empty database: one that a release before v0.4.3 made is refused and not changed. There is no downgrade: go back by restoring the backup taken before ([persistence.md](contracts/persistence.md#migrations), D89) |
| `lpb bootstrap-admin` | Once per deployment; prints the first admin key once |
| `lpb gen-secret-key` | Once; store the key in your secret manager, never in the database |
| `lpb serve` | Run the REST service (`[server]` extra) |
| `lpb payments check` | Read-only: every request is a GET, no engine is built and no database is opened (D87, #168). It prints the role and probes what that role needs (#169): every role probes the signer at `LPB_SIGNER_URL`; an engine in its `both` or its `clearinghouse` role also probes Batteries, and its grants credential: when one is set, and always in the `clearinghouse` role, where the check fails without it; one in its `work` role probes its grant and its usage at the clearinghouse, and the runner list when that is its discovery address. Exit 0 when every probe passed, 1 when one was refused or failed, 2 when the settings are refused. It prints setting names, never a credential or an address ([payments.md](contracts/payments.md#lpb-payments-check)) |
| `lpb costs verify` | When reconciliation does not balance, after a restore, or on a schedule. It rebuilds every cost in a copy from the engine's records and the provider's usage, and prints what differs and each usage row that was set aside ([payments.md](contracts/payments.md#checking-the-books)). Safe beside a running engine: the database is only read (on SQLite, run it as the engine's user: it needs the right to write the file so that it leaves no `-wal` or `-shm` behind, and refuses otherwise), and the provider is only asked to list its usage: all of it, then again from the engine's own cursor, as its next sync would. The copies go in the system's temporary directory (`TMPDIR`) and need about twice the space of the job and usage tables. Exit 0 equal, 1 something differs, 2 the check could not be made. It loads every setting but needs no `LPB_DISCOVERY_URL` or `LPB_SECRET_KEY`. SQLite and PostgreSQL |
| `lpb costs open` | When `/readyz` reports `costs_pending_too_long`. It lists every payment whose cost is not final and who closes it ([payments.md](contracts/payments.md#settling-what-stays-open)). It only reads `LPB_DATABASE_URL` |
| `lpb costs settle` | For a payment whose charge will not come, which it writes off: one payment, or every open one of an allocation in a time range. Or for a payment the signer never named, to which it gives the payment session you found in the provider's usage. `--by` and `--reason` are kept. It reads usage first and writes to the database, beside a running engine if there is one. Exit 0 written, 2 refused |
| `lpb smoke` | Import, migrate, start, health, stop; used by CI and after an install. It ignores `LPB_DATABASE_URL` and runs on a throwaway SQLite file, so it never touches a live database: starting an engine there resolves its running jobs as interrupted. To check the configured database, run `lpb revision`, which only reads. The engine is built in the role `LPB_ROLE` names, from the deployment's settings, and the output names the role (#169): settings that contradict the role, or a `clearinghouse` engine without Batteries, fail here |
| `lpb events new-epoch` | After `pg_restore`: every reader of the events feed resyncs (below) |
| `lpb backup FILE` / `lpb verify FILE` / `lpb restore FILE --yes` | SQLite backup and restore (below) |
| `lpb purge` | Apply retention now |

**Two listeners in one process (#167).** With `LPB_HTTP_PRIVATE_PORT` set, `lpb serve` binds both
addresses, and listens on both, before the engine starts. An address that is taken is logged, the one
opened before it is released, and the process exits with the status it exits with for one listener; the
engine has not started. That holds for a wildcard host and a specific one on the same port (`0.0.0.0`
and the private listener's default of `127.0.0.1`), which the system refuses only when the second one
listens. The engine starts once, before either listener accepts a request, and stops once, after both
have ended. Neither serves without the other: SIGINT or SIGTERM ends both in order, each waiting for its
open connections (a second Ctrl-C does not wait for them), and a listener that ends for a reason of its
own ends the other. That other one does not wait: it hangs up on its open connections, as after a
second Ctrl-C. A request still running then is cancelled, and `serve()` waits for it before it stops
the engine, so a paid job in flight ends as a cancelled job does (`uncertain`, its paid attempt kept)
and is not left `running` under an engine that has stopped. The app's shutdown handlers run after
that, once, as they do when the listener ends in order; the engine still stops in order. The process then
ends, also while a connection is held open. `lpb serve` then exits 0. An application that runs `serve()` in a task of its own stops it by
cancelling that task, and off the main thread, where no signal arrives, that is the only way. A cancel does
not wait for requests in flight, with one listener or two: each listener is closed and hangs up on its open
connections, the requests still running are cancelled and waited for, the app's shutdown handlers run, the
engine stops in order, and the task ends with its cancellation, within a moment and not when the last
request would have ended. Nothing of the server outlives `serve()`. A handler that does not end when it is
cancelled, or a shutdown handler that never returns, holds `serve()`. A cancel that arrives after a first
signal, or a second cancel, does the same. Whichever way `serve()` ends, every listener has ended, its port
is free again, and the process has the signal handlers it had before. Both listeners answer `/livez` and
`/readyz`, from the one engine, so a health check may use either. The log line `http.listeners_bound` names
both addresses.

Health is reported by `GET /readyz` (and `engine.health()`): the engine's role (#169), discovery
freshness and errors, the last cost sync, its error and the count of usage rows it has set aside
(`cost_sync_set_aside`), the ended jobs whose cost has stayed `pending` longer than
`LPB_COST_PENDING_ALERT_S` and how long ago the oldest ended (`costs_pending_too_long`,
`oldest_pending_cost_s`, counted about once a minute while a cost is open (a read of usage that is under way
is finished first), `null` when they could not be counted, which logs `costs.pending_count_failed`; ISS-28,
D71 Q4), the payments signed since the process started that did not name their payment session
(`payments_without_id`; D88: alert above zero, because those jobs' charges cannot be told from others and
are not billed; each is logged as `jobs.payment_without_id`), running jobs, the async jobs waiting
(`queued_jobs`) and how long the oldest has waited in seconds (`oldest_queued_s`, `null` when none waits;
ISS-26), and the version. Alert on `oldest_queued_s`, not on the depth of the queue: a deep queue that
drains is healthy, and one old job means nothing is being claimed. Both numbers are the worker's last count,
read without a database call: a count under way when a job is queued is not kept, so for a moment they may
say more than the queue holds, and never less. An engine in its `clearinghouse` role syncs no cost, so its
`cost_sync_at` stays `null`.
Logs are JSON lines, and every line of the engine's own has an `event` field ([Log events](#log-events)).

`/readyz` needs no credential, so `discovery_error` and `cost_sync_error` are short fixed codes, never
an exception's text (#113, C7). The text, which can quote a URL, a provider's words or a store error's
SQL and parameters, goes to the log with the code, in `discovery.failed` and `costs.sync_failed`:

| Code | Meaning |
| --- | --- |
| `unavailable` | The discovery source or the usage source gave no answer (a timeout, a refused connection), answered with a status that is not 2xx (an error, or a redirect), or raised anything not listed below |
| `invalid_answer` | It answered 2xx with something the engine could not read: a content encoding that does not decode, not JSON, not the expected shape, a value it cannot convert, or a discovery document with records and no readable runner |
| `store_error` | Cost sync failed after the usage source answered: writing the usage or a cost to the engine's store |

The codes are a closed set in the contract (`SourceFailureCode` for `discovery_error`, `FailureCode` for
`cost_sync_error`), so the OpenAPI schema lists them and nothing else can be written there. The shipped
adapters decide the code where they read the answer; a supplied source's failure is read by its
exception type (a `ValueError`, `KeyError`, `TypeError` or `ArithmeticError` is `invalid_answer`).
What a supplied discovery source returns that is no collection of `Runner` objects is `invalid_answer`
too, and so is an answer of its that held runners of which the engine kept none: the refresh fails as
if the source had raised ([contract](contracts/discovery.md#the-rules-hold-for-any-source)).

`cost_sync_error` is the outcome of the last cost sync, whoever started it: the schedule, or an
admin with `POST /v1/costs/sync`. A sync that fails sets the code and writes `costs.sync_failed`, and
the next one that works clears it.
**Do not alert on the age of `cost_sync_at` alone:** a healthy idle engine reads once an hour. A request
refused before any sync (403, or 503 from an engine with no usage source) sets nothing.

`scripts/live_probe.py` checks a running stack over REST: access, revocation and one repeated top-up
(D61). Name the stack with `LPB_PROBE_URL` and `LPB_PROBE_ADMIN_KEY`, and its tenant with `LPB_PROBE_TENANT`
when that is not `default` (a dev stack's tenant is its grant's id); it spends only with `--yes` and
`LPB_PROBE_FUND_ACTOR`, at most a few cents. See
[m3-traceability](product-specs/m3-traceability.md#live-probe).

### Log events

Every `event` the engine writes. A new one needs a row here (`tests/structure/test_guides.py`). What to do about
the ones that need someone is in [the operations guide](guides/operations.md#when-something-goes-wrong).

| `event` | Level | Meaning |
| --- | --- | --- |
| `engine.started` | info | With `role`, `version`, `api_keys`, `own_authenticators` and `tenant_desk` (`on` or `off`): what this engine runs |
| `engine.stopped` | info | The engine has stopped, and everything it owed is written |
| `engine.close_failed` | error | A `resource` could not be closed on stop. The others were |
| `http.listeners_bound` | info | The `public` and `private` addresses, with two listeners |
| `http.listener_not_bound` | error | An `address` cannot be used, for example because it is taken. The engine did not start |
| `http.engine_error` | error | A request was answered 500: the `error_type` and the `error` |
| `auth.jwks_unavailable` | warning | The identity provider's keys cannot be read: the `reason`, the `url` and the `error`. Its tokens are answered 503 |
| `actors.sighting_failed` | warning | A person's first sign-in was not recorded, so they are missing from the actor list. The request went on |
| `keys.bootstrapped` | info | The first admin key was made. This and the next three name the `key_id`, its `kind`, its owner, and `by` whom |
| `keys.issued` | info | An access key was issued |
| `keys.rotated` | info | A key was replaced: `replaced_key_id` is the old one |
| `keys.revoked` | info | A key was revoked |
| `discovery.failed` | warning | A refresh of the runner list failed: the `code` that `/readyz` shows, and the `error` |
| `discovery.inventory_skipped` | warning | The runner list held records the engine cannot use. `entries` and `runners` count them |
| `jobs.finished` | info | A running job ended: its `job_id`, its `state`, and the `seconds` since it began to run. An async job's time in the queue is not counted, and a session's job runs for as long as the session. An async job that never started has no such line: it was cancelled in the queue, it expired there, or it was refused at submit because its user had no allocation. `jobs.recovered` counts the jobs a restart ended |
| `jobs.finish_missed` | warning | A job had already ended when its run came to write the end. Its record is unchanged |
| `jobs.recovered` | warning | At start: `count` jobs that an earlier process left running were ended, and `requeued` went back in the queue |
| `jobs.close_failed` | error | The end of a job could not be written. The next start resolves it |
| `jobs.paid_attempt_cap` | info | A job was not tried again, because `paid` attempts is the limit (`LPB_MAX_PAID_ATTEMPTS`) |
| `jobs.payment_without_id` | error | A payment does not name its payment session: the job's cost will be `uncertain` ([payments.md](contracts/payments.md#settling-what-stays-open)) |
| `jobs.evidence_write_failed` | warning | What a payment sent could not be stored with its job |
| `jobs.async_requeued` | info | A claimed job went back in the queue, with its `reason`: nothing was sent for it |
| `jobs.async_drained` | info | The engine is stopping and its async jobs are done; `cancelled` counts those it did not wait for |
| `jobs.queue_expired` | warning | `count` queued jobs waited longer than `LPB_ASYNC_QUEUE_TTL_S` and failed |
| `jobs.async_failed` | error | An async job raised an error the engine did not expect. The job ends, with the error's kind on it |
| `jobs.async_step_failed` | error | The async worker could not look at the queue, or claim from it. It tries again after `LPB_ASYNC_POLL_S` |
| `jobs.async_end_failed` | error | The end of an async job could not be written. The worker keeps its slot and writes it again |
| `jobs.async_claim_lost` | warning | A job no longer runs under this worker's `claim`, so the worker writes nothing more for it. A second engine on the database causes this |
| `jobs.stream_ended` | info | A stream ended: its `outcome`, its job's `state` and the `bytes` sent |
| `jobs.stream_finish_failed` | error | The end of a streamed job could not be written. The next start resolves it |
| `jobs.streams_closed` | info | On stop: the open streams are closed, and `abandoned` counts those that did not finish in time |
| `jobs.slot_release_failed` | error | An admission slot was not given back. One place fewer is free until a restart |
| `sessions.ended` | info | A session ended |
| `sessions.recovered` | warning | At start: `count` sessions that an earlier process left open were ended |
| `sessions.held_by_keepalive` | warning | Only the runner's keepalive holds a session: its caller has sent nothing for `quiet_s` seconds, and it is still paid for |
| `sessions.keepalive_failed` | info | A runner did not answer one keepalive |
| `sessions.address_in_memory` | warning | No secret store keeps a session's stop address, so a restart cannot stop it at the runner |
| `sessions.stop_released` | info | The runner had already released a session when it was stopped |
| `sessions.stop_refused` | warning | The runner refused a stop, with this `status` |
| `sessions.stop_failed` | warning | A stop could not be sent to the runner |
| `sessions.watch_failed` | warning | The loop that watches a session's limits failed once |
| `runner.call_timings` | info | Where one runner call's time went before the answer: `challenge_ms`, `signing_ms`, `response_ms` |
| `runner.signer_refresh` | info | The signer asked for a new payment challenge. Normal |
| `runner.signer_error` | warning | The signer refused or failed a payment: its words are in `detail` |
| `signer.not_ready` | warning | The signer did not answer, or not as a signer does: the `reason` and the `status_code` |
| `costs.sync_failed` | warning | A read of usage failed: the `code` that `/readyz` shows, and the `error` |
| `costs.follow_up_failed` | warning | The open costs could not be looked at. The next step tries again |
| `costs.pending_count_failed` | warning | `costs_pending_too_long` could not be counted, and is `null` |
| `costs.usage_set_aside` | warning | A usage row the engine cannot read: the `reason`, its fees and its content. It is in no job's cost |
| `costs.usage_redelivered` | warning | A known usage row came again with another fee. The stored one is kept |
| `payments.allowance_failed` | warning | An allowance could not be read at the payment provider |
| `payments.allocation_allowance_unread` | warning | An allocation was answered with `allowance: null`, because the provider could not be read |
| `payments.status_read_back_failed` | warning | An allocation's status was changed, and the provider could not be asked to confirm it |
| `payments.secret_reference_not_kept` | error | A supplied secret store returned a reference the engine cannot keep. `error` says what to do |
| `store.purged` | info | Retention ran: how many records of each kind it deleted |
| `store.purge_failed` | error | Retention failed. It runs again after `LPB_RETENTION_INTERVAL_S` |

## Backup and restore

- **SQLite:** `lpb backup FILE` uses SQLite's online backup API, so the copy is consistent while the
  engine runs, and is integrity-checked. `lpb verify FILE` prints the schema revision.
  `lpb restore FILE --yes` verifies the backup, then writes it over the live database. **Stop the
  engine first.** Run `lpb costs verify` after it: the sync that follows a restore reads the newer rows again.
  The tested drill, with every kind of record and a backup taken in the middle of a sync, is
  `tests/store/test_integrated_database.py`.
- **PostgreSQL:** use `pg_dump` and `pg_restore`. The `lpb` commands refuse non-SQLite URLs. **After
  `pg_restore`, run `lpb events new-epoch` before starting the engine.**
- **The events feed after a restore.** The restored log is behind its readers and uses their numbers again.
  A new epoch makes each of them resync once ([contracts/events.md](contracts/events.md#resync)).
  `lpb restore` does it by itself.
- **Keys:** back up `LPB_SECRET_KEY` separately. Without it, stored payment keys can't be decrypted,
  so they would have to be rotated. The engine starts with another one, and the first paid job of an actor
  fails before any call, with nothing signed. The log names the setting.

## Failure behavior

| Situation | Behavior |
| --- | --- |
| The engine dies mid-job | On start, `running` jobs become `uncertain` (may have paid) or `failed`. Never re-run. An async job is the exception before its first attempt: nothing went out, so it goes back to the queue, three claims at most, then `failed`, `interrupted`. A `queued` one stays queued ([restart and stop](contracts/engine.md#restart-and-stop)) |
| The async queue is full (`LPB_ASYNC_MAX_QUEUED`) | A submit is 503 + `Retry-After`; nothing is stored. Jobs already queued run as workers come free |
| An async job waits past `LPB_ASYNC_QUEUE_TTL_S` | `failed`, `no_capacity`, nothing paid, cost `none`. `oldest_queued_s` in `/readyz` shows a queue that is not being drained |
| No runner is listed for a queued job's app, every runner it would pay advertises no room, or its actor's credential cannot be read | The job stays `queued`; other apps' jobs are not held up. One job of such an app is claimed each `LPB_ASYNC_POLL_S` and given back if it has to wait, so the wait costs one claim an app in an interval, whatever the queue's length. The job runs when the cause has passed, or ends `no_capacity` at `LPB_ASYNC_QUEUE_TTL_S`. A discovery read that failed at start therefore fails no queued job ([engine.md](contracts/engine.md#running)) |
| An actor's allocation is revoked while its job is queued | The job fails `not_provisioned`, unpaid, when the worker reaches it, also while its app has no runner or no room: a queued job is asked about its actor first |
| A queued job does not pay (its credential has no key) and every priced runner is full | It runs on a runner that advertises no room, as an immediate job does: only a job that would pay for the refusal waits |
| The database is away when an async job ends | The worker keeps the job and its slot and writes the end again every `LPB_ASYNC_POLL_S` (`jobs.async_end_failed`), with no restart. A paid answer that could not be stored is dropped: the job ends `uncertain`, `interrupted` / `final_save_failed`, and the payment is `uncertain` |
| The async worker's step fails (the database is away, a claim raises) | Logged (`jobs.async_step_failed`) and tried again after `LPB_ASYNC_POLL_S`, not sooner. A job whose claim raises is set aside and the jobs behind it are claimed |
| A job's `timeout_s` runs out between two attempts, or while an attempt's row is being written | No further runner is called or paid: `failed`, `timeout`. An attempt whose row was written and whose runner was then not called is recorded `refused`, unpaid. `timeout_s` is one deadline for all of a job's attempts, from its start (an async job's from its claim) ([engine.md](contracts/engine.md#behavior-the-contract-fixes), 6) |
| A paid async answer is larger than `LPB_ASYNC_RESULT_MAX_BYTES` | No bytes are stored and the job is never `succeeded`: `failed`, `result_not_stored`. The payment is `failed_after_payment`, never billed as delivered |
| The write of a job's end fails after the runner answered | No bytes are stored and the job is never `succeeded`: `uncertain`, `interrupted` / `final_save_failed`, even when nothing was paid. The payment is `uncertain`, not `delivered` (D71 (1)) |
| The signer or runner times out after payment | Job `uncertain`; cost classified `uncertain` |
| Batteries unreachable | Cost sync records `cost_sync_error` (`unavailable`); costs stay `pending`; jobs still run |
| The usage cursor is rejected | Resync from the start; known rows are skipped (no double application) |
| Batteries answers a 2xx the engine cannot read | A content encoding that does not decode, not a JSON object, a JSON object that names one of its own keys twice, a list page whose `items` is not a list of objects or whose `next_cursor` is not a string, a list page whose `next_cursor` is the cursor it was asked with or one the list was at earlier (A, B, A), a grant, a key or an allocation with no `id` or with a field that is not text, an id, a key's secret, a grant's name or status, a grant's or an allocation's currency, an allocation's status or an escrow account's `chain_id`, `contract_address` or `sender` with a lone surrogate (#158; all but those of a grant on a page that a resumed onboarding searches for its tag, whose id is checked on the grant the search takes, next row; one such grant fails the whole tenant list and wallet report, and is not left out of them), or an amount of an allocation or a grant stated as `NaN` or `Infinity` or with more than 64 digits written out (`9E+999999`): a provider error. An admin command answers 502 and its `operation_ref` stays held (an unknown outcome, resumed after `LPB_OPERATION_STALE_S`); cost sync fails that pass with `cost_sync_error` `invalid_answer` and asks for the page again. Never read as an empty answer (#114, C21). A redirect (3xx) is the same provider error whatever its body, and never the call's answer; as `cost_sync_error` it is `unavailable` |
| The payment provider answers a new key or a new grant with an id the engine cannot keep | An `allocation_id`, a key `id` or a grant `id` of more than 200 characters, or with a NUL or a lone surrogate, from Batteries, a payment clearinghouse or a supplied allocation manager: a provider error, on SQLite and on PostgreSQL. So is a grant `id` that is not one path segment (a `/`, `..`, white space around it): it would be a tenant whose grant no route can name. The allotment, the rotation or the onboarding answers 502 and stores nothing (no secret, no actor, no tenant admin key, nothing noted in its record), and its `operation_ref` stays held (an unknown outcome, resumed after `LPB_OPERATION_STALE_S` and refused again while the provider answers the same id). The provider applied the command: the allocation, the key or the grant exists there and nothing in the engine names it. No error, log line or record repeats such an id, and Batteries is not asked to read a new grant back by one: its error for that read could repeat it. A payment clearinghouse hands a key over once, so no repeat of that reference can finish there: the tenant's admin revokes the allocation at the clearinghouse and the engine allots again under a new reference, or, for a rotation, rotates again under a new one ([the key an enterprise's engine is handed](contracts/payments.md#the-key-an-enterprises-engine-is-handed), #158) |
| A supplied secret store returns a reference with a NUL or a lone surrogate for a new payment key | No database keeps such text in every column the reference goes to. The engine deletes the copy from the store again and the allotment or the rotation fails with `SecretReferenceNotKept`: HTTP 500 with a problem (`code: secret_reference_not_kept`) whose `detail` says what to do next, and an ERROR `payments.secret_reference_not_kept` in the service's log. Nothing is noted, no actor is written or changed, and the `operation_ref` stays held, since the provider minted the key. What follows depends on the provider, and the error says which. With Batteries, the repeat (after `LPB_OPERATION_STALE_S`) finishes once the store returns text: Batteries replays the key. A payment clearinghouse handed the key over once, so it is lost and no repeat finishes: once the store returns text, the tenant's admin revokes the allocation at the clearinghouse and the engine allots again under a new reference, or, for a rotation, rotates again under a new one, and until then that actor cannot pay ([the key an enterprise's engine is handed](contracts/payments.md#the-key-an-enterprises-engine-is-handed)). A reference of any length is kept (#115, #158) |
| Batteries delivers a usage row the engine cannot read or store | The row is set aside and the sync goes on: an unknown status, no id (or a blank one) or timestamp, a fee that is not a plain decimal string as Batteries writes one (an exponent, a JSON number, `NaN`), a text the store's column cannot keep (too long, a NUL, a lone surrogate), a fee whose digits written out are longer than its column (`9E+999999` from a usage source other than Batteries; #158), or a row the JSON decoder's limits refuse (an integer of more than 4300 digits, nesting past its depth; #158). Its id, the reason, its fees and its content are one row of `lpb_usage_set_aside`; a WARNING `costs.usage_set_aside` says the same, once. `cost_sync_set_aside` in `/readyz` counts the rows left out in all, and `rows_set_aside` in the sync report the new ones. No job's cost includes the row, so reconciliation may not balance until it is accounted for (#114, C13; [payments.md](contracts/payments.md#cost-classification)) |
| Two cost syncs are asked for at once (the schedule and `POST /v1/costs/sync`) | The second waits for the first, then reads again. Two processes on one database (`lpb costs` beside an engine) can overlap: each usage row is stored once and each set-aside row recorded once, by whichever writes it first, and a job both of them project has one projection, from the newer evidence of the two (#158) |
| Batteries is away when a job ends | Its cost is read again 5 and 30 minutes after it ended, and then every hour. An outage that is over before the second retry raises no alert |
| A runner answers an error, or a 402 payment challenge, with a very long body | The engine reads 16 KiB of an error and keeps its first 4096 characters. It reads a challenge up to 64 KiB; a longer one is refused unsigned (`http`, 402), as a malformed one is. The rest of the body is not read and the connection is closed ([failures](contracts/engine.md#failures)) |
| An orchestrator's payment challenge has a manifest id the store cannot keep | Refused before signing (`payment_refused`): nothing stored or paid, and the job fails over (#114, C13) |
| Batteries delivers a known usage row id again with another fee | The stored copy is kept: it is not a correction, and only a new row id changes a job's cost. A WARNING `costs.usage_redelivered` carries the row id and both fees (D61) |
| Discovery fails | The last good snapshot is kept; `discovery_error` is set to a code; it goes stale after three intervals |
| Discovery answers with records and no readable runner | A failed refresh, not an empty inventory: the last good snapshot is kept and goes stale after three intervals; `discovery_error` is `invalid_answer`; `discovery.inventory_skipped` and `discovery.failed` carry the counts of skipped entries and runners. An empty answer (`[]`) still empties the catalog (#114, C28). The same holds for a supplied discovery source whose runners were all skipped: a runner of its that breaks the text rule, the URL rule or the `app` rule is skipped and counted as the reader's record is (#158; [contract](contracts/discovery.md#the-rules-hold-for-any-source)) |
| livepeer/node's `livepeer-discovery` fails a refresh | A TLS failure, a non-200, or a document `Decode` rejects keeps that source's last successful snapshot until `MaxFailedRefreshes` consecutive failures (default 6). The dev stack leaves that default and refreshes every 30s. A source that has never succeeded stays out. A runner with no `observed_at`, or one more than 30s ahead, is skipped inside `Decode` and does not drop the source when another runner in the document is valid. The same holds for a runner with a wrongly typed optional field, a repeated key or a key in another letter case (node #82). The engine keeps its own last good snapshot ([contract](contracts/discovery.md)) |
| Every runner for an app advertises zero capacity | A job that would sign no payment (unpaid, or the runners are free or have no price the signer pays) tries them anyway, in selection order: the advertisement can lag. If each refuses, the job fails `refused`, 503 + `Retry-After: 5`. A job that would pay them is not tried: it fails `no_capacity` before any attempt, 503 + `Retry-After: 5`, with nothing signed, because a full runner's refusal can come after the signer returned a ticket: a livepeer/node without the capacity check (node #67) asks for payment before it looks at capacity, and with the check a slot can be taken between the challenge and the paid request (#114, C17; [contract](contracts/discovery.md#advertised-capacity)) |
| Admission limit reached | 503 + `Retry-After` before any payment |
| A streaming client disconnects | The stream ends (`abandoned`, or `succeeded` if the runner closes within `LPB_STREAM_SETTLE_S`) and its slot is released |
| The store fails while a stream ends | The slot is released; the job stays `running` until the next start resolves it (`jobs.stream_finish_failed` in the log) |
| `start()` fails (a store error, or a cancellation) | The engine stops itself and closes what `create` opened before the error reaches the caller; create a new engine |
| `start()` again on a running engine | Refused with `RuntimeError`; the running engine and its one set of background loops carry on (#113, C27). The REST app's lifespan (`create_app(engine)`) on a running engine is refused the same way and does not stop it |
| The engine stops with open streams | They get `LPB_STREAM_DRAIN_TIMEOUT_S` to finish, then end `abandoned`; `stop()` returns only after every end is written |
| The engine stops with async jobs running | It claims no more from the first moment of `stop()`, before it waits for open streams, and starts none it had claimed and not yet started: that job goes back to the queue. It gives running jobs `LPB_ASYNC_DRAIN_TIMEOUT_S` to end, then cancels the rest: one with no attempt goes back to the queue, any other ends as a cancelled immediate job does. A step of the worker still under way after that time is cancelled too, also one driven with `run_once()`, and what it claimed goes back to the queue. `stop()` returns only after every end is written and no step is under way. An exit of `serve()` that does not wait for callers (a cancel, or a second Ctrl-C with two listeners) still stops the engine this way: the drain time is not skipped (`tests/unit/test_async_forced_exit.py`) |
| A client goes away after an async submit | Nothing changes: the job belongs to the worker, and its owner reads it back by id |

There is no HA, exactly-once or SLA. See
[contracts/engine.md](contracts/engine.md#deployment-performance-and-recovery-assumptions).
