# REST contract

Every operation the engine's REST service serves, with the facade call it makes, the permission the
service checks, where it is served and what it answers (ISS-29). The facade is the same engine an
application embeds, so an operation and its facade call share one behavior: the same access policy and
ownership rules ([access.md](access.md)), the same repeat rules ([engine.md](engine.md#idempotency)) and
the same errors. `tests/structure/test_rest_coverage.py` keeps this document equal to the routes the
engine serves in each role and to every facade member: a route or a facade member with no row fails it.

**Errors.** Every error answer is an RFC 9457 problem with a stable `code`
([engine.md](engine.md#problems)). Each row names the codes particular to its operation. Any operation
may also answer `not_authenticated` (401), `access_denied` (403), `validation_failed` (422),
`request_too_large` (413, a body over the limit) and `internal` (500). An operation that takes an id
of an engine-owned record answers `not_found` (404) when that id is not there or not the caller's
(D44): a job, an access key read, an actor's allocation. A missing key on revoke or rotate, and a
grant the provider does not hold, are not that code; those rows name their own. A JWT check whose
signing keys cannot be read is `identity_unavailable`. A payment write that may already have left,
or a command past the ledger's budget, is `provider_outcome_unknown`; a provider that was never
reached is `provider_unavailable`. Any operation that asks the payment provider may answer
`provider_unavailable`, and `provider_error` (502) for a provider answer it cannot use, whether or not its
row names them.

**Permissions** are the access policy's operations ([access.md](access.md)). A route of a tenant's own
(no tenant in its path) takes the tenant from the credential and refuses a clearinghouse admin; a route
that names a tenant is the clearinghouse admin's and refuses a tenant credential (D87 point 3). A
credential whose tenant id a record cannot keep (over 200 characters, or with a NUL) is refused (403)
on a tenant's own routes before the route runs, as a path that names one is a 422 (#195). Issuing a key
on those routes refuses that credential before a key is stored. A key already stored with such an id
(SQLite accepted the row before this check) is refused the same way when it is presented. A JWT's tenant
claim over 200 characters or with a NUL is refused (401), as its actor claim is. A supplied `Authenticator`
may carry either.

**Paging.** A list answers an array. A page that holds `limit` items has a `Link: <...>; rel="next"`
header whose opaque `cursor` continues after its last item; a page with fewer is the last
([engine.md](engine.md#job-history)). The rows below marked *paged* do this; a bad cursor is
`invalid_cursor`, and so is one that names the right item in any text but the engine's own (review of
#106).

**Versioning.** Every route but health (`/readyz`, `/livez`) is under `/v1`. Within `/v1` a change is additive: a new route, a new
optional member or field, a new code or enum value, all of which a client tolerates. Until the M5 release
(ISS-38) a breaking change needs a decision record and a re-pin of the consumers, and is listed under
[breaking changes](#breaking-changes); after it, a changed resource gets a `/v2` path. CI checks it:
`scripts/check_api_compat.py` fails on a break since the newest release that is not allowed under a heading
that names that release ([the list](#upgrading-the-breaks-the-compatibility-check-allows-since-v030rc1)).

## Health

| Operation | Facade | Permission | Served by | Success | Codes |
| --- | --- | --- | --- | --- | --- |
| `GET /readyz` | `health` | none | every role and listener | 200; 503 while not ready, with the same body | |
| `GET /v1/me` | `whoami` | any authenticated caller | every role and listener | 200 `Me` | |

The published OpenAPI documents leave out three things the engine serves, so they have no row here:
`GET /livez`, which answers 200 `{"status": "ok"}` with no credential in every role and on every listener
(`http/app.py`); the MCP endpoint at `LPB_MCP_PATH` with `LPB_MCP=true`, on each listener that serves the
work routes, and its RFC 9728 metadata under
`/.well-known/oauth-protected-resource` with `jwt` and `LPB_MCP_RESOURCE` ([mcp.md](mcp.md)); and the
session WebSocket, `sessions.connect` ([below](#facade-members-with-no-route)).

**Optional parts.** Some rows are served only when the engine has the part behind them, and are 404
otherwise: the `/keys` routes of both sets with API keys on (`LPB_AUTH` includes `api_keys`); the tenant
list, onboarding, a tenant's status and both forms of `GET .../grant` with the tenant desk
(`LPB_BATTERIES_GRANTS_TOKEN`, which the `clearinghouse` role requires); both forms of `GET .../usage` with a
source of one tenant's usage; `GET /v1/clearinghouse/wallet` when the provider reports the escrow and the
transport can ask the signer; and `GET /v1/clearinghouse/discovery` when the discovery source holds the
document it read. The session routes answer 501 `not_implemented` on an engine whose transport cannot
reserve a persistent runner or whose store keeps no sessions (a supplied part).

## Work routes

Served by an engine in its `both` or `work` role ([the two halves](../../ARCHITECTURE.md#the-two-halves)).

| Operation | Facade | Permission | Success | Codes |
| --- | --- | --- | --- | --- |
| `GET /v1/offerings` | `discovery.offerings` | none: the public catalog (D51) | 200 `Offering[]` | |
| `GET /v1/runners` | `discovery.runners` | `discover` | 200 `Runner[]` | |
| `POST /v1/jobs` | `jobs.run`; `jobs.streaming.stream` with `?stream=true` or `Accept: text/event-stream`; `jobs.submit` with `mode="async"` | `jobs.run` | the runner's own status and body; a stream as it arrives; 202 `Job` for an async job, 200 with `Idempotent-Replayed` for a repeat | `job_failed`, `operation_exists`, `operation_in_progress`, `operation_conflict`, `no_capacity`, `invalid_request` |
| `GET /v1/jobs` | `jobs.list_jobs` | `jobs.read` | 200 `Job[]`, newest first; *paged* | `invalid_cursor` |
| `GET /v1/jobs/{job_id}` | `jobs.get` | `jobs.read` | 200 `Job` | `not_found` |
| `POST /v1/jobs/{job_id}/cancel` | `jobs.cancel` | `jobs.run` | 200 `Job` | `not_found`, `job_not_queued` |
| `GET /v1/jobs/{job_id}/result` | `jobs.result` | `jobs.read`, the job's own actor only | 200, the stored bytes and content type, as a download: `Content-Disposition: attachment` and `X-Content-Type-Options: nosniff`, so a browser never runs a runner's HTML or SVG on the engine's origin | `not_found`, `job_not_finished`, `job_failed`, `result_expired` |
| `POST /v1/jobs/{job_id}/usage` | `jobs.report_usage` | `jobs.run` | 200 `Job` | `not_found`, `invalid_request` |
| `GET /v1/jobs/{job_id}/cost` | `costs.for_job` | `costs.read` | 200 `JobCost` | `not_found` |
| `GET /v1/costs/summary` | `costs.summary` | `costs.read` | 200 `CostSummary`; `start` and `end` each need an offset (`Z` or `+00:00` is UTC), as `before` on `GET /v1/jobs` does | `invalid_request` |
| `GET /v1/costs/projections` | `costs.recent` | `costs.read` | 200 `JobCost[]`, newest first; *paged* | `invalid_cursor` |
| `GET /v1/costs/reconciliation` | `costs.reconcile` | `admin.read` | 200 `Reconciliation`. An unreachable spent read is still 200, with `provider_spent` null | `not_found`, `provider_unavailable`, `provider_error`, `provider_rejected` |
| `POST /v1/costs/sync` | `costs.sync_now` | `admin.costs` | 200 `SyncReport` | `provider_unavailable`, `provider_error`, `cursor_mismatch` |
| `GET /v1/allowance` | `payments.allowance` | `costs.read` | 200 `Allowance` | `not_found`, `provider_unavailable`, `provider_rejected`, `provider_error` |
| `GET /v1/events` | `events.after` | `events.read` | 200 `EventPage` ([events.md](events.md), ISS-46) | `cursor_expired` (410); `not_implemented` over a supplied store that keeps no event log |
| `POST /v1/sessions` | `sessions.open` | `jobs.run` | 201 `Session`; 200 with `Idempotent-Replayed` for a repeat (ISS-27) | `job_failed`, `operation_exists`, `operation_in_progress`, `operation_conflict`, `no_capacity`, `invalid_request` |
| `GET /v1/sessions` | `sessions.list_sessions` | `jobs.read` | 200 `Session[]`, newest first; *paged* | `invalid_cursor` |
| `GET /v1/sessions/{session_id}` | `sessions.get` | `jobs.read` | 200 `Session` | `not_found` |
| `POST /v1/sessions/{session_id}/close` | `sessions.close` | `jobs.run` | 200 `Session`, as it ended | `not_found` |
| `GET /v1/sessions/{session_id}/app/{path}` | `sessions.forward` | `jobs.run`, the session's own actor | the app's own status, headers and body, streamed, with `X-Content-Type-Options: nosniff` | `not_found`, `session_app_unavailable`, `invalid_request` |
| `POST /v1/sessions/{session_id}/app/{path}` | `sessions.forward` | `jobs.run`, the session's own actor | the app's own status, headers and body, streamed, with `X-Content-Type-Options: nosniff` | `not_found`, `session_app_unavailable`, `invalid_request` |
| `PUT /v1/sessions/{session_id}/app/{path}` | `sessions.forward` | `jobs.run`, the session's own actor | the app's own status, headers and body, streamed, with `X-Content-Type-Options: nosniff` | `not_found`, `session_app_unavailable`, `invalid_request` |
| `PATCH /v1/sessions/{session_id}/app/{path}` | `sessions.forward` | `jobs.run`, the session's own actor | the app's own status, headers and body, streamed, with `X-Content-Type-Options: nosniff` | `not_found`, `session_app_unavailable`, `invalid_request` |
| `DELETE /v1/sessions/{session_id}/app/{path}` | `sessions.forward` | `jobs.run`, the session's own actor | the app's own status, headers and body, streamed, with `X-Content-Type-Options: nosniff` | `not_found`, `session_app_unavailable`, `invalid_request` |
| `GET /v1/keys` | `keys.list_keys` | `admin.read` | 200 `AccessKey[]` | |
| `POST /v1/keys` | `keys.issue` | `admin.keys` | 201 `IssuedKey` | `operation_conflict`, `invalid_request` |
| `GET /v1/keys/{key_id}` | `keys.get` | `admin.read` | 200 `AccessKey` | `not_found` |
| `POST /v1/keys/{key_id}/revoke` | `keys.revoke` | `admin.keys` | 204 | `invalid_request` |
| `POST /v1/keys/{key_id}/rotate` | `keys.rotate` | `admin.keys` | 201 `IssuedKey` | `invalid_request`, `operation_conflict` |

## Clearinghouse routes

Served by an engine in its `both` or `clearinghouse` role. A clearinghouse has a public and a private
listener (D84 point 4). An engine in its `both` role serves every route on its one listener, or, with
`LPB_HTTP_PRIVATE_PORT` set, has the same two listeners and serves the work routes on both. The tenant's
own routes are on the public listener, the clearinghouse admin's on the private one.

| Operation | Facade | Permission | Listener | Success | Codes |
| --- | --- | --- | --- | --- | --- |
| `GET /v1/clearinghouse/discovery` | `runner_list.document` | `admin.read`: a clearinghouse admin, a tenant admin, or an auditor | both | 200, livepeer/node's discovery document | `runner_list_unread` |
| `GET /v1/clearinghouse/grant` | `payments.tenants.grant` | `admin.read` | public | 200 `TenantGrant` | `provider_rejected`, `provider_unavailable` |
| `GET /v1/clearinghouse/usage` | `payments.usage.page` | `admin.read` | public | 200 `UsagePage` | `cursor_mismatch`, `provider_error`, `provider_unavailable` |
| `GET /v1/clearinghouse/actors` | `payments.list_actors` | `admin.read` | public | 200 `KnownActor[]`; *paged* | `invalid_cursor` |
| `GET /v1/clearinghouse/actors/{actor_id}/allocation` | `payments.get_allocation` | `admin.read` | public | 200 `AllocationRead` | `not_found` |
| `POST /v1/clearinghouse/actors/{actor_id}/allocation` | `payments.allot`, `payments.allot_for_delivery` | `admin.allocations` | public | 201 `ActorAllocation`; at a standalone clearinghouse `DeliveredAllocationBody`, with the key handed over once | `already_allotted`, `not_found`, `invalid_request`, `operation_*`, `provider_rejected`, `provider_error`, `secret_reference_not_kept` |
| `POST /v1/clearinghouse/actors/{actor_id}/allocation/top-up` | `payments.top_up` | `admin.allocations` | public | 200 `ActorAllocation` | `not_found`, `invalid_request`, `operation_*`, `provider_rejected` |
| `POST /v1/clearinghouse/actors/{actor_id}/allocation/status` | `payments.set_status` | `admin.allocations` | public | 200 `ActorAllocation` | `not_found`, `invalid_request`, `provider_rejected` |
| `POST /v1/clearinghouse/actors/{actor_id}/allocation/rotate-payment-key` | `payments.rotate_payment_key`, `payments.rotate_for_delivery` | `admin.allocations` | public | 200 `ActorAllocation` or `DeliveredAllocationBody` | `not_found`, `invalid_request`, `operation_*`, `provider_rejected`, `provider_error`, `provider_outcome_unknown`, `secret_reference_not_kept` |
| `POST /v1/clearinghouse/actors/{actor_id}/allocation/revoke` | `payments.revoke` | `admin.allocations` | public | 200 `ActorAllocation` | `not_found`, `provider_rejected` |
| `GET /v1/clearinghouse/keys` | `keys.list_keys` | `admin.read` | public | 200 `AccessKey[]` | |
| `POST /v1/clearinghouse/keys` | `keys.issue` | `admin.keys` | public | 201 `IssuedKey` | `operation_conflict`, `invalid_request` |
| `GET /v1/clearinghouse/keys/{key_id}` | `keys.get` | `admin.read` | public | 200 `AccessKey` | `not_found` |
| `POST /v1/clearinghouse/keys/{key_id}/revoke` | `keys.revoke` | `admin.keys` | public | 204 | `invalid_request` |
| `POST /v1/clearinghouse/keys/{key_id}/rotate` | `keys.rotate` | `admin.keys` | public | 201 `IssuedKey` | `invalid_request`, `operation_conflict` |
| `GET /v1/clearinghouse/tenants` | `payments.tenants.list_tenants` | `admin.tenants` | private | 200 `TenantGrant[]` | `provider_unavailable`, `provider_rejected`, `provider_error` |
| `POST /v1/clearinghouse/tenants` | `payments.tenants.onboard` | `admin.tenants` | private | 201 `OnboardedTenant` | `invalid_request`, `operation_*`, `provider_rejected`, `provider_error`, `provider_outcome_unknown` |
| `POST /v1/clearinghouse/tenants/{tenant_id}/status` | `payments.tenants.set_status` | `admin.tenants` | private | 200 `TenantState` | `invalid_request`, `operation_*`, `provider_rejected` |
| `GET /v1/clearinghouse/tenants/{tenant_id}/grant` | `payments.tenants.grant` | `admin.read` | private | 200 `TenantGrant` | `provider_rejected`, `provider_unavailable` |
| `POST /v1/clearinghouse/tenants/{tenant_id}/grant/top-up` | `payments.top_up_grant` | `admin.tenants` | private | 204 | `invalid_request`, `operation_*`, `provider_rejected` |
| `GET /v1/clearinghouse/tenants/{tenant_id}/usage` | `payments.usage.page` | `admin.read` | private | 200 `UsagePage` | `cursor_mismatch`, `provider_error`, `provider_unavailable` |
| `GET /v1/clearinghouse/tenants/{tenant_id}/actors` | `payments.list_actors` | `admin.read` | private | 200 `KnownActor[]`; *paged* | `invalid_cursor` |
| `GET /v1/clearinghouse/tenants/{tenant_id}/actors/{actor_id}/allocation` | `payments.get_allocation` | `admin.read` | private | 200 `AllocationRead` | `not_found` |
| `POST /v1/clearinghouse/tenants/{tenant_id}/actors/{actor_id}/allocation` | `payments.allot`, `payments.allot_for_delivery` | `admin.allocations` | private | as the tenant's own route | as the tenant's own route |
| `POST /v1/clearinghouse/tenants/{tenant_id}/actors/{actor_id}/allocation/top-up` | `payments.top_up` | `admin.allocations` | private | 200 `ActorAllocation` | as the tenant's own route |
| `POST /v1/clearinghouse/tenants/{tenant_id}/actors/{actor_id}/allocation/status` | `payments.set_status` | `admin.allocations` | private | 200 `ActorAllocation` | as the tenant's own route |
| `POST /v1/clearinghouse/tenants/{tenant_id}/actors/{actor_id}/allocation/rotate-payment-key` | `payments.rotate_payment_key`, `payments.rotate_for_delivery` | `admin.allocations` | private | as the tenant's own route | as the tenant's own route |
| `POST /v1/clearinghouse/tenants/{tenant_id}/actors/{actor_id}/allocation/revoke` | `payments.revoke` | `admin.allocations` | private | 200 `ActorAllocation` | `not_found`, `provider_rejected` |
| `GET /v1/clearinghouse/tenants/{tenant_id}/keys` | `keys.list_keys` | `admin.read` | private | 200 `AccessKey[]` | |
| `POST /v1/clearinghouse/tenants/{tenant_id}/keys` | `keys.issue` | `admin.keys` | private | 201 `IssuedKey` | `operation_conflict`, `invalid_request` |
| `GET /v1/clearinghouse/tenants/{tenant_id}/keys/{key_id}` | `keys.get` | `admin.read` | private | 200 `AccessKey` | `not_found` |
| `POST /v1/clearinghouse/tenants/{tenant_id}/keys/{key_id}/revoke` | `keys.revoke` | `admin.keys` | private | 204 | `invalid_request` |
| `POST /v1/clearinghouse/tenants/{tenant_id}/keys/{key_id}/rotate` | `keys.rotate` | `admin.keys` | private | 201 `IssuedKey` | `invalid_request`, `operation_conflict` |
| `GET /v1/clearinghouse/wallet` | `payments.wallet.report` | `admin.tenants` | private | 200 `WalletReport` | `provider_unavailable`, `provider_rejected`, `provider_error` |

`operation_*` on a ledger command is `operation_in_progress` (while its record is `started`) and
`operation_conflict` (a different body under the same reference); a finished same-body repeat is the
recorded result with `Idempotent-Replayed` ([engine.md](engine.md#idempotency)). `operation_exists` is
the case of `POST /v1/jobs` and `POST /v1/sessions` alone: a job that ran cannot be replayed, so it keeps
its own row.
Key issue and rotate write their record `done` in one transaction, so they answer `operation_conflict`
only and spell it out rather than use this shorthand.

## Facade members with no route

| Facade member | Why |
| --- | --- |
| `start`, `stop` | The lifecycle of an embedded engine. `lpb serve` starts and stops the service's own |
| `discovery.candidates` | Internal: the runners a job may be sent to, after the job service's own policy check |
| `keys.bootstrap_admin` | The first admin key, issued by `lpb bootstrap-admin` on the host, never over the network |
| `sessions.connect` | The WebSocket on `{proxy_path}/{path}` (ISS-27), which OpenAPI does not describe: `jobs.run`, the session's own actor; a refused upgrade is answered with its problem where the server can send an HTTP answer, and otherwise closed with 1008 (1011 for a 5xx) and the problem's `code` as the reason ([engine.md](engine.md#persistent-sessions)) |
| `payments.get_actor` | The engine's record of an actor's allocation, with no provider call: an embedded application's read. Over REST the allocation route answers the record with its amounts (`payments.get_allocation`) |

## Breaking changes

Each breaking change to `/v1`, with its decision. The consumers re-pin with the release that makes it.

| Change | Decision | Where |
| --- | --- | --- |
| Persistent sessions (`POST /v1/sessions`): `idle_timeout_s` defaults to 30 s, not 300, and counts the caller's traffic only (paused while the engine's keepalive holds the session); the relayed WebSocket is `verbatim` by default, with no engine `start` and `end` frames (ask for `relay: "frames"` to keep them), and each ending closes it with its own code; a renewal or keepalive 404 nobody asked for ends a session `interrupted`, not `released` | D70 points 2, 8 and 9 as amended (ISS-27, Mike and John, 2 and 3 December 2026) | [persistent sessions](engine.md#persistent-sessions) |
| `GET /v1/costs/summary` refuses a `start` or `end` with no offset (422 `validation_failed`); it read one as UTC. The published schema is unchanged (both are `date-time`), so the compatibility check does not report it | T25, D59 (ISS-29) | [work routes](#work-routes) |
| Error answers are RFC 9457 problems: `error` is `detail`, the content type is `application/problem+json`, a 422 lists its fields under `errors`, and a failed job's `Retry-After` follows its `recovery` | D72 point 2 (ISS-29) | [upgrade notes](index.md#upgrading-to-rfc-9457-problems-iss-29) |
| A query name a route does not declare is a 422 on every route | #158, #205 | [upgrade notes](index.md#upgrading-to-query-names-that-are-refused-158) |
| Tenants at the clearinghouse; a tenant's routes take the tenant from the credential | D83, D87 (ISS-31, #165, #185) | [upgrade notes](index.md#upgrading-to-a-tenants-routes-that-name-no-tenant) |
| The work routes and the clearinghouse routes are separate sets; the admin routes move under `/v1/clearinghouse` and `/v1/keys` | D84 (ISS-31, #164) | [upgrade notes](index.md#upgrading-to-the-work-routes-and-the-clearinghouse-routes) |
| Routes, classes and settings in the domain language | D83 (ISS-31, #163) | [upgrade notes](index.md#upgrading-to-the-domain-language-names) |

### Upgrading: the breaks the compatibility check allows since v0.3.0rc1

`scripts/check_api_compat.py` compares the generated spec with the one at the newest `v*` release tag
(by PEP 440, as the package is versioned: `v0.3.0rc1` comes before `v0.3.0`), in CI, and fails on a
removed operation, a removed success answer, a removed field of a success answer at any depth
(`events.application_id` is a field of each event in the page), or a new required request field or
parameter (D72 point 5). A break passes only when it is listed under the heading that names that tag,
word for word as the script reports it, with the decision that made it: once a newer release is tagged,
this list exempts nothing. The newest release is now `v0.4.0`, so the list below is a record: a break since
`v0.4.0` needs a heading of its own that names that tag. These came with M4, after `v0.3.0rc1`:

- `removed response field allocation_mode from GET /readyz 200`: D82 (#162): one allocation mode, per actor
- `removed operation GET /v1/admin/actors`: D83, D84 (#163, #164): the clearinghouse routes, under `/v1/clearinghouse`
- `removed operation GET /v1/admin/applications/{application_id}/actors/{actor_id}/allocation`: D83 (#163): `application_id` is `tenant_id`
- `removed operation GET /v1/admin/grants`: D83, D84 (#163, #164): the clearinghouse routes, under `/v1/clearinghouse`
- `removed operation GET /v1/admin/keys`: D84 (#164): the engine's own admin routes, under `/v1/keys` and `/v1/costs`
- `removed operation GET /v1/admin/keys/{key_id}`: D84 (#164): the engine's own admin routes, under `/v1/keys` and `/v1/costs`
- `removed operation GET /v1/admin/reconciliation`: D84 (#164): the engine's own admin routes, under `/v1/keys` and `/v1/costs`
- `removed response field events.application_id from GET /v1/events 200`: D83 (#163): `application_id` is `tenant_id`
- `removed response field application_id from GET /v1/jobs 200`: D83 (#163): `application_id` is `tenant_id`
- `removed response field application_id from GET /v1/jobs/{job_id} 200`: D83 (#163): `application_id` is `tenant_id`
- `removed operation POST /v1/admin/applications/{application_id}/actors/{actor_id}/allocation`: D83 (#163): `application_id` is `tenant_id`
- `removed operation POST /v1/admin/applications/{application_id}/actors/{actor_id}/allocation/fund`: D83 (#163): `application_id` is `tenant_id`
- `removed operation POST /v1/admin/applications/{application_id}/actors/{actor_id}/allocation/revoke`: D83 (#163): `application_id` is `tenant_id`
- `removed operation POST /v1/admin/applications/{application_id}/actors/{actor_id}/allocation/rotate-key`: D83 (#163): `application_id` is `tenant_id`
- `removed operation POST /v1/admin/applications/{application_id}/actors/{actor_id}/allocation/status`: D83 (#163): `application_id` is `tenant_id`
- `removed operation POST /v1/admin/costs/sync`: D84 (#164): the engine's own admin routes, under `/v1/keys` and `/v1/costs`
- `removed operation POST /v1/admin/grant/fund`: D83, D84 (#163, #164): the clearinghouse routes, under `/v1/clearinghouse`
- `removed operation POST /v1/admin/grants`: D83, D84 (#163, #164): the clearinghouse routes, under `/v1/clearinghouse`
- `removed operation POST /v1/admin/keys`: D84 (#164): the engine's own admin routes, under `/v1/keys` and `/v1/costs`
- `removed operation POST /v1/admin/keys/{key_id}/revoke`: D84 (#164): the engine's own admin routes, under `/v1/keys` and `/v1/costs`
- `removed operation POST /v1/admin/keys/{key_id}/rotate`: D84 (#164): the engine's own admin routes, under `/v1/keys` and `/v1/costs`
- `removed response field application_id from POST /v1/jobs/{job_id}/usage 200`: D83 (#163): `application_id` is `tenant_id`
- `removed response field application_id from POST /v1/sessions 200`: D83 (#163): `application_id` is `tenant_id`
