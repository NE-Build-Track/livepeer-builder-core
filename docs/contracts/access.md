# Access contract

**Tickets:** ISS-03, ISS-08, #49 (ISS-33), #165 (ISS-31) · **Design accepted:** 12 October 2026 (decisions D12–D16);
ISS-08 on 26 October (D44); JWT bearer on 26 October (D45); the tenant admin on 18 November (D83) · **Code:** `contracts/access.py`, `protocols/`,
`services/policy.py`, `services/ownership.py`, `services/keys.py`, `adapters/auth.py`, `adapters/jwt.py`,
`adapters/secrets.py`

The core never authenticates anyone. It consumes a validated `ActorContext` and asks an
`AccessPolicy` whether an operation is allowed. Everything about *how* identity is established lives
in adapters.

## Actor context

| Field | Meaning |
| --- | --- |
| `actor_id` | Opaque to the engine; the owner of jobs, costs and allocations |
| `tenant_id` | Tenant isolation; defaults to `default`. A tenant's id is its grant's id ([payments.md](payments.md#tenants)) |
| `permissions` | `Operation` values (see below) |
| `credential_kind` | `actor`, `clearinghouse_admin` (an admin of every tenant), `tenant_admin` (an admin of one tenant, its own: D83), `auditor` (a read-only admin of one tenant, D46) or `service` |
| `attributes` | Non-secret labels copied onto records. **Never secrets** |
| `auth` | Provenance (method, issuer, credential id), for audit only |

**Operations:** `discover`, `jobs.run`, `jobs.read`, `costs.read`, `events.read`, `admin.keys`,
`admin.allocations`, `admin.costs`, `admin.read`, `admin.tenants`, `actors.assert`. `admin.read` is every
admin read of one tenant: the key list and key inspection, the actor list and one actor's allocation,
the tenant's grant, and reconciliation. The other `admin.*` operations are the writes.
`admin.tenants` (#165) is what only a clearinghouse admin does to a tenant: onboard it, list every
tenant, top up its grant, pause or resume it, and read the wallet report. The tenant list is every tenant's
grant, so no tenant admin and no auditor reads it.

**Where the admin routes are.** The routes are two sets (D84, #164). The clearinghouse set, under
`/v1/clearinghouse`, has tenants and their grants, a tenant's actors and their allocations, a tenant's access
keys and usage, the runner list and the wallet report ([payments.md](payments.md#tenants)). A tenant's own
routes name no tenant (`/v1/clearinghouse/grant`, `/actors`, `/keys`, `/usage`) and take a tenant admin or
auditor credential; the same routes under `/v1/clearinghouse/tenants/{tenant_id}` take a clearinghouse admin
only ([rest.md](rest.md#clearinghouse-routes)). The work set has
three groups of admin routes beside the routes every actor calls: an engine's own access keys
(`/v1/keys`), reconciliation (`GET /v1/costs/reconciliation`) and cost sync (`POST /v1/costs/sync`). The
set a route is in decides nothing about access: each route needs the operation it needed before. The form
of a tenant's route, and the [listener](#listeners), decide which credential kinds reach it.

## Protocols

```python
class Authenticator(Protocol):
    async def authenticate(self, request: AuthRequest) -> ActorContext | None: ...
    def challenge(self) -> str | None: ...


class HeaderCredentialAuthenticator(Authenticator, Protocol):  # optional
    @property
    def credential_headers(self) -> frozenset[str]: ...


class AccessPolicy(Protocol):
    def check(
        self, actor: ActorContext, operation: Operation, resource: ResourceRef | None = None
    ) -> None: ...
```

- An `AuthRequest` carries the method, path, lower-cased headers and client address. That is enough
  for any scheme (bearer, cookies, Basic, mTLS) without changing core. Its `endpoint` (`rest` or `mcp`)
  says which endpoint the engine routed the request to; an authenticator that treats the MCP endpoint
  apart reads it, not the path, which is given whole (a mount's prefix included) and may only look like
  a route's (ISS-30, #237 review).
- `authenticate` has three outcomes:
  - `None`: "not my credential"; the chain tries the next authenticator.
  - An `ActorContext`: a valid credential.
  - `NotAuthenticated`: "my credential, but invalid"; the chain **stops** with 401 and never falls
    through.
- `AuthenticatorChain` runs the deployment's own authenticators (`EngineSupply.authenticators`) in
  order, then `ApiKeyAuthenticator` when engine API keys are on, and combines their challenges into one
  `WWW-Authenticate` header.
- **An authenticator that reads a header of its own names it** (`HeaderCredentialAuthenticator`,
  optional; review of #106). `credential_headers` holds the names, in any case, and the chain gathers
  every authenticator's. The session proxy sends none of them to a session's app, which runs on a runner
  the engine does not control ([engine.md](engine.md#persistent-sessions), P2). `Authorization`, `Cookie`
  and the API-key headers are never sent, so an authenticator that reads only those names none. One that
  leaves the names out has its credential sent to the app, and a wrapper around one passes its inner
  one's names on. A session proxy you write yourself keeps the same rule with
  `to_app(headers, credential_headers(engine.authenticator))` from `livepeer_builder.contracts.sessions`.
- **A bearer longer than 16 KiB is refused first (#113, C22).** The chain answers `NotAuthenticated`
  (401) before any authenticator sees an `Authorization: Bearer` credential longer than 16,384
  characters, so it also protects the API-key path and a deployment's own authenticators. It is counted
  on the whole header (16,384 characters and `Bearer `), whatever the scheme and however it is spelled,
  because a supplied authenticator may read as a bearer what the engine does not (a tab after `Bearer`). The cap is a
  fixed constant (`adapters/auth.py`, `MAX_BEARER_LENGTH`), not a setting.
- **Imported mode needs no authenticator.** The application builds `ActorContext` itself. The policy
  still applies.

## DefaultPolicy

- **Admin operations** (`admin.*`) need an **admin credential**: one of kind `clearinghouse_admin` or
  `tenant_admin`, or, for `admin.read` alone, `auditor`. A permission string on an actor key is not enough.
- **A clearinghouse admin credential** may act on any tenant's records.
- **A tenant admin credential** (D83, #165) is an admin of its own tenant and of no other. It divides
  its tenant's grant and cannot enlarge it:
  - **In its own tenant** it does what an admin does: allot, top up, pause and revoke allocations,
    rotate payment keys, issue and manage keys that are not admin keys, read its grant, its actors and
    their allocations, its usage and the clearinghouse's runner list (#166), and, on the work set, read
    every actor's jobs and costs and reconcile.
  - **Another tenant** is `AccessDenied`, whatever the operation: 403 for a tenant a body or an embedded
    call names, before any lookup or provider call. No route lets it name a tenant in a path: its own
    routes at the clearinghouse name none and act on its tenant, and a path that names a tenant is a
    clearinghouse admin's (D87 point 3, as amended on 19 November 2026; [Listeners](#listeners)).
    Another tenant's record found by its id alone (a job, a key, an actor) reads as missing, as for
    anyone ([Answers](#answers)).
  - **Never, in any tenant:** `admin.tenants` (onboard a tenant, list tenants, top up a grant, set a
    tenant's status); cost sync (`admin.costs`), which reads every tenant's usage; `actors.assert`; and
    issuing, rotating or revoking a `tenant_admin` or `clearinghouse_admin` key, its own included.
  - **It is confined by the policy, not by each route.** Every write passes the tenant it acts on to the
    policy as the resource (`ResourceRef.tenant_id`), and a key command passes the key's kind
    (`ResourceRef.credential_kind`). A write that names no tenant is refused to a tenant admin, so a
    command that forgot to name one fails closed.
  - A tenant admin credential is an engine key of kind `tenant_admin`, or an identity provider's token
    whose role claim says `tenant_admin` ([the role claim](#the-role-claim)), for the tenant the token is
    in. The policy asks the kind, so both are confined the same way
    (`tests/unit/test_jwt_role_sweep.py`).
- **An auditor credential** (D46) only reads: `admin.read`, `discover`, `jobs.read`, `costs.read` and
  `events.read`, across every actor of its own tenant. Its tenant's usage and the clearinghouse's runner
  list are `admin.read` (#166). Every write is `AccessDenied`, and so is any
  record of another tenant. It is for a dashboard or an audit reader that must not move money. An
  engine key can be issued as `auditor`, and a JWT is one when its role claim says so.
- **Everyone else** needs the operation's permission, and may touch only resources owned by their own
  `(tenant_id, actor_id)`.
- **Another actor's record** reads as missing (404), never 403, so its existence isn't revealed. A
  missing permission is 403. The order of the two checks is in [Answers](#answers).

**Public reads (D51, proposed).** Health (`/livez`, `/readyz`) and the offerings catalog
(`GET /v1/offerings`, `discovery.offerings`) take no actor and check no permission. The handler
returns the full `Offering`: modes, the rate range, `runner_count` and `ready_count`. It has no
runner URL, starts no work and spends nothing from an allocation. Pending Mike's agreement
([#5](https://github.com/NE-Build-Track/livepeer-builder-core/issues/5)). `discover` gates only
`GET /v1/runners` (`discovery.runners`), which returns runner URLs.

## Answers

Every route on a job or its cost answers the same way (D44, `services/ownership.py`):

1. **The permission first, before any lookup.** A caller without the operation's permission gets
   `AccessDenied` (403), whether or not the job exists, so the answer says nothing about any job.
2. **Then ownership.** Another actor's or tenant's job, and a job that does not exist, are both
   `NotFound` (404).

**An id no record can hold is a 422 (#113, C26).** Every id a route reads from its path or query string
(a tenant, actor or key id, `app`, a filter such as `actor_id`) is stored text: at most 200
characters and no NUL, as every record keeps it. A longer one, or one holding a NUL, is a 422 when the
request is parsed, after authentication (401) and before the permission check and any query, as a job id
that is not a UUID is. `tests/structure/test_route_params.py` fails when a
route declares a plain string path or query parameter. A JSON body that cannot be decoded is a 422 of
its own, before authentication (see "The order" below).

A time in a query string (`before` on `GET /v1/jobs`, `start` and `end` on `GET /v1/costs/summary`) is
converted to UTC when the request is parsed. One that UTC cannot hold, because its offset puts it before
year 1 or after year 9999 (`0001-01-01T00:00:00+14:00`), is a 422 at the same point. The
same test fails when a route declares a plain `datetime` query parameter.

**A query name a route does not declare is a 422 (#158).** Every route the engine registers refuses it,
`/livez` and `/readyz` included, as every request body refuses a field it does not know (#163 review).
Ignored, a misspelled filter would answer more than was asked for: a clearinghouse admin's key list with
its tenant's name mistyped would hold every tenant's keys. The
names a route declares are read from the route itself, its handler's parameters and its dependencies',
under the name each has in a query string (`app` on the catalog and the runner list); they are the query
parameters of its operation in the [published schema](../generated/openapi.json).

- **The answer** is FastAPI's 422 for an extra query parameter. `detail` has one entry for each unknown
  name, in the order the names were first sent:
  `{"type": "extra_forbidden", "loc": ["query", "<name>"], "msg": "Extra inputs are not permitted", "input": "<value>"}`.
  An unknown body field is the same entry at `["body", "<name>"]`. A name sent twice is one entry, whose
  `input` is the list of the values sent.
- **Everything the request got wrong is in one 422**, as for a body: the unknown query names first, then
  whatever else was refused, such as a declared name with a bad value or a body field. This is for a
  request whose body, if it has one, can be decoded.
- **The order.** On a route that asks for a credential, a request with none, or a bad one, is 401
  before its query is read, and a credential the listener or the route itself refuses is 403 ([Listeners](#listeners); a tenant's own
  routes and the paths that name a tenant each take their own kinds). Then the 422, when the request is
  parsed: before the permission check and before the route does anything, so no list is computed, no
  job starts and no provider is called. An actor key at `GET /v1/keys?nope=1` is therefore 422, where
  `GET /v1/keys` is its 403. A route that asks for no credential, such as `GET /v1/offerings` and the
  two health routes, has only the 422 to answer. This is the order for an unknown body field. A body over the request limit
  is 413 before any of it.
- **A JSON body that cannot be decoded is outside that order.** FastAPI decodes a body sent as JSON
  before it asks for a credential or reads the query. So a request whose JSON is malformed is answered
  422 with one entry, `json_invalid` at `["body", <offset>]`, with any credential or with none: before
  the 401, and without the unknown query names or anything else the request got wrong. A client that gets `json_invalid` mends its body and is then answered in the order
  above. A body sent as JSON that is not UTF-8 is answered the same way, before the credential, as a
  400 problem, `invalid_request`. A body sent
  under another content type, such as `text/plain`, is not decoded at that point, and the credential is
  asked for first; its 422 repeats the body as text, each byte that is not UTF-8 as its escape (`\x80`).
- **Not the engine's routes.** FastAPI's own schema and docs pages (`/openapi.json`, `/docs`, `/redoc`
  and the docs' sign-in redirect page, which reads a query of its own) are not held to it. Nor is a route
  an application adds to the app, with `extend` or on what `create_app` answers: one that reads its
  query freely still does ([extending-the-engine.md](../design-docs/extending-the-engine.md#service-mode)).
- **On an app of an application's own.** A mount function (`mount_work_routes`, the clearinghouse's)
  adds the engine's routes to an app directly. A dependency declared on that app before the mount
  (`FastAPI(dependencies=[...])`) is read: its query parameters, the fields of its query parameter
  model and the name of its `APIKeyQuery` scheme are names the engine's routes take, and what such a
  dependency refuses is in the same 422. Including the engine's routes under a parent router whose
  dependencies read a query (`include_router(..., dependencies=[...])`) is not supported: that
  parameter is published for the engine's routes and refused by them
  ([interfaces-and-http-servers.md](../design-docs/interfaces-and-http-servers.md#the-rest-service-http)).

The check is one class, `EngineRoute` (`http/query_names.py`), and no list of names is kept: each
function that adds the engine's routes to an app is marked `@engine_routes`, which makes the routes it
adds that class. `tests/structure/test_request_names.py` fails for a route of the engine that is not one,
and `tests/unit/test_query_name_sweep.py` calls every route of every role, on each listener and with
engine API keys on and off, with a name it does not declare.

A summary with no `start` starts 30 days before its `end`. An `end` before `0001-01-31T00:00:00Z` has no
such start, so with no `start` it is a 400 that names `end` (`InvalidRequest` in process), after the
permission check (#158). The same `end` with its own `start` is accepted.

**A 422 repeats the input it refused, as JSON every client reads.** Its body is FastAPI's: `detail` lists
each refused field with its `loc`, `msg`, `type` and `input`. Two inputs cannot be repeated as they came.
A lone surrogate is written as the escape it came in as (`"\ud800"`; #113, C26). A `NaN` or an infinity,
which the engine's JSON reader takes as a number and JSON has no number for, is written as a string of its
token: `"NaN"`, `"Infinity"` or `"-Infinity"` (#158). `POST /v1/jobs` with
`{"app":"example/echo","timeout_s":NaN}` answers 422 with `"input":"NaN"`. Every other 422 is byte for byte what FastAPI sends.

| Route | Permission |
| --- | --- |
| `GET /v1/jobs/{id}`, `GET /v1/jobs/{id}/result` | `jobs.read`. The result is an async job's stored answer, and goes to the job's own actor only: an admin or an auditor reads another actor's job and gets 404 for its result ([engine.md](engine.md#results-of-an-async-job)) |
| `GET /v1/jobs` | `jobs.read`. An actor lists its own jobs; an admin or an auditor lists every actor's jobs in its tenant. Newest first, paged by a cursor in the `Link` header; `before` narrows it by time ([job history](engine.md#job-history)) |
| `POST /v1/jobs/{id}/usage` | `jobs.run` (not `jobs.read`) |
| `POST /v1/jobs/{id}/cancel` | `jobs.run` (not `jobs.read`): cancels a queued async job. With the default policy the job's owner, a tenant admin of its tenant and a clearinghouse admin may; an auditor may not ([engine.md](engine.md#cancel), ISS-26) |
| `POST /v1/jobs` (including `mode=async`, which queues the job: [async jobs](engine.md#async-jobs)) | `jobs.run` |
| `GET /v1/jobs/{id}/cost` | `costs.read` |
| `GET /v1/costs/projections`, `GET /v1/costs/summary`, `GET /v1/allowance` | `costs.read`. An admin's or an auditor's projections and summary cover every actor in its tenant; summary and allowance take `?actor_id=` to name one |
| `GET /v1/clearinghouse/actors`, `GET /v1/clearinghouse/actors/{actor}/allocation`, and the same under `/v1/clearinghouse/tenants/{tenant}` for a clearinghouse admin | `admin.read`. Every known actor of the tenant (`KnownActor`): the allotted ones and the people an identity provider signed in (D48), each with `allotted`, its `allocation` when there is one, `label`, the provider's `name` and when it was first and last seen. Filter by `status` (allocations only), `allotted` and `limit`, and page with `cursor`. A tenant admin or an auditor lists its own tenant, at the paths that name none; a clearinghouse admin lists any, at the paths that name it. The single read returns the allocation with its amounts (`AllocationRead`: the record, and `allowance` as the provider reports it, #168). In embedded mode `payments.list_actors` still takes `tenant_id=None`, which is every tenant for a clearinghouse admin and its own for anyone else |
| `GET /v1/clearinghouse/grant`, and `GET /v1/clearinghouse/tenants/{tenant}/grant` for a clearinghouse admin | `admin.read` ([payments.md](payments.md#tenants)) |
| `POST /v1/clearinghouse/tenants`, `GET /v1/clearinghouse/tenants`, `POST .../tenants/{tenant}/grant/top-up`, `POST .../tenants/{tenant}/status`, `GET /v1/clearinghouse/wallet` | `admin.tenants`: a clearinghouse admin. With two [listeners](#listeners), on the private one only |

**Every route of a tenant answers the same way (#165):**

| The request | Answer |
| --- | --- |
| No credential, or a bad one | 401 |
| A kind that may not call the route (an actor on an admin route, an auditor on a write, a tenant admin on `admin.tenants`) | 403 |
| A tenant credential at a path that names a tenant, another tenant's or its own; a clearinghouse admin at a tenant's own routes, which name none | 403, before any store lookup or provider call |
| A record that does not exist (no such actor, key or grant), or another tenant's named by its id at a tenant's own routes | 404 (400 for a key's rotate or revoke) |
| No allocation, or an empty one, when a job needs it | 402 |

`tests/unit/test_admin_route_sweep.py` and `tests/unit/test_tenant_from_credential.py` read the routes
from the app, so a route added later that names a tenant is held to the third row.

`GET /v1/jobs/{id}/result` and `POST /v1/jobs/{id}/cancel` say what they say of a job (409 while it
has not ended, 410 for a result the engine does not hold) only to a caller the two checks let
through: they come first (ISS-26). Until then the result route answered 501.

**A result is its owner's alone.** After the two checks, `GET /v1/jobs/{id}/result` (`jobs.result`)
answers only the actor the job belongs to, in its tenant. Everybody else gets the 404 of the second
check, whatever their kind of credential: an auditor, a tenant admin and a clearinghouse admin read
the job's record and not its result. This one rule is the engine's and not the policy's, so a policy
you supply cannot hand a result's bytes to anybody but the owner
([engine.md](engine.md#results-of-an-async-job)). The cancel has no such rule: it answers whoever the
policy lets run the job.

**Using a session is its owner's alone**, by the same kind of rule. A request or a WebSocket through a
session's proxy (`sessions.forward`, `sessions.connect`) reaches the app only for the actor the session
belongs to, in its tenant. Everybody else gets the 404 of the second check: an admin would read and write
another person's live traffic, on that person's allowance. A tenant admin, in its own tenant, and a
clearinghouse admin still read the session and close it; an auditor reads it. Until 15 December 2026 the
default policy let both admins through the proxy
([engine.md](engine.md#persistent-sessions)).

Enterprises replace the policy for teams, organization admins or RBAC by implementing `AccessPolicy`.

## Listeners

**The role chooses the half, and the listener chooses within it.** An engine serves the routes of its
role (`LPB_ROLE`, D84, #169), and a listener serves some or all of those:

| `LPB_ROLE` | Routes served | Listeners |
| --- | --- | --- |
| `both`, the default | The work routes and the clearinghouse routes | One, or two with `LPB_HTTP_PRIVATE_PORT` |
| `work` | The work routes. A clearinghouse route, the wallet and the runner list are each 404, as any path the engine does not know, with a credential or without one | One, or two with `LPB_HTTP_PRIVATE_PORT`. It has no private group, so both serve the work routes, and the rule about kinds below still holds |
| `clearinghouse` | The clearinghouse routes. Every work route is 404 the same way: the job routes, `GET /v1/offerings`, `/v1/runners`, the cost routes, `GET /v1/allowance`, `/v1/events`, `/v1/sessions` and `/v1/keys` | Two, always: the settings do not load without `LPB_HTTP_PRIVATE_PORT`, and `create_app` refuses to build it the app of one listener |

`/livez` and `/readyz` are served in every role and on every listener, with no credential, and `/readyz`
names the role. The tables below describe an engine in its `both` role; in another role, read "every
route" as every route of that role.

A clearinghouse admin onboards tenants and tops up grants, so a leaked clearinghouse admin key could
spend the wallet. A deployment can keep what only a clearinghouse admin does off the address it
publishes (D84, #167).

**A tenant's routes come in two forms** (D87 point 3, as Mike amended it on 19 November 2026 after the
reviewer's comment on #175), and the rule about them holds on every listener. A tenant's own routes name
no tenant (`GET /v1/clearinghouse/grant`, `GET /v1/clearinghouse/usage`, `/v1/clearinghouse/actors/...`,
`/v1/clearinghouse/keys/...`): they act on the tenant of the credential, take a `tenant_admin` or an
`auditor` credential, and refuse any other with 403, a clearinghouse admin's included, which has no
tenant of its own. The same routes under `/v1/clearinghouse/tenants/{tenant_id}` act on the tenant the
path names, take a `clearinghouse_admin` credential, and refuse any other with 403, a tenant admin's of
that tenant included. Each kind keeps what it may do on each route ([DefaultPolicy](#defaultpolicy)).
The tenant is resolved where the route authenticates (`http/clearinghouse.py`), before the service is
asked, and both forms call the same service with it.

**One listener is the default.** Without `LPB_HTTP_PRIVATE_PORT` the engine serves one listener, on
`LPB_HTTP_HOST` and `LPB_HTTP_PORT`, with every route, and both forms of a tenant's routes,
each to its own kinds. Self-hosted payments runs this way, and its clearinghouse admin key does
everything it did, at the paths that name a tenant.

**With `LPB_HTTP_PRIVATE_PORT` set, the engine serves two**, each with an app of its own over one engine
in one process:

| | Public listener | Private listener |
| --- | --- | --- |
| Address | `LPB_HTTP_HOST`, `LPB_HTTP_PORT` | `LPB_HTTP_PRIVATE_HOST` (`127.0.0.1` unless set), `LPB_HTTP_PRIVATE_PORT` |
| Routes | Every route but the private group | Every route but a tenant's own routes |
| The private group: onboarding, the tenant list, a grant's top-up, a tenant's status, the wallet report, and a tenant's routes at the paths that name the tenant | 404, as any path the engine does not know, with a credential or without one | Served |
| A tenant's own routes, which name no tenant | Served | 404, the same way |
| A clearinghouse admin credential | 403 on every route that takes a credential, the work routes included | Accepted |
| A tenant admin, an auditor, an actor or a service credential | Accepted, as with one listener | 403 on every route, its own tenant's included |
| No credential, or a bad one | 401 | 401 |
| `/livez`, `/readyz`, `GET /v1/offerings` | Served, with no credential | Served, with no credential |
| `/openapi.json`, `/docs` | The public listener's routes only | The private listener's routes only |

- **The private listener is for a clearinghouse admin only.** It is where a clearinghouse admin does
  everything, for any tenant, naming the tenant in the path. A tenant's admin and its auditor use the
  public listener, at their own routes, and a tenant credential that reaches the private address is
  refused there.
- **A tenant admin key of kind `tenant_admin` is issued on the private listener:**
  `POST /v1/clearinghouse/tenants/{tenant_id}/keys` is served there only, and only a clearinghouse admin
  may issue that kind ([a tenant's access keys](#a-tenants-access-keys)).
- **Who keeps an allocation's key follows the role, on one listener or two** (#169). An engine in its
  `both` role runs jobs, so allotment and rotation store the key in its `SecretStore` and answer the
  allocation alone, on the public listener and on the private one. An engine in its `clearinghouse`
  role hands each key to the caller once and stores none, on both of its listeners: to the tenant's
  admin on the public one, at the path that names no tenant, and to a clearinghouse admin on the
  private one, at the path that names the tenant, who passes it to the tenant
  ([payments.md](payments.md#payment-keys)). `delivers_allocation_keys(role)` in `http/listeners.py`
  decides, and `create_app` passes its answer to every app it builds. No listener serves a signer path
  in any role: an engine signs at the signer itself.
- **The credential rule is a property of the listener, not of each route.** It is applied where every
  route authenticates (`http/auth.py`), by kind, after the credential is verified. A route added later
  is covered with no check of its own, and so is a route an extension adds with `actor_dependency`
  ([extending the engine](../design-docs/extending-the-engine.md#service-mode)). A JWT whose role
  claim says `clearinghouse_admin` is a clearinghouse admin credential and is treated as one.
- **Which group is served by which role and on which listener is one table,** `ROUTE_GROUPS` in
  `http/listeners.py`: each group of routes with its half and which of two listeners serves it
  (`served_on`: `every`, `public` or `private`). A group of routes that is not in it fails a test
  (`tests/unit/test_listeners.py`), which also reads the routes from each app: every route of the
  private group is 404 on the public listener, every route that takes a credential refuses a
  clearinghouse admin key on the public listener before the provider or the store is asked, and a
  tenant's own routes are the public listener's alone. `tests/unit/test_tenant_from_credential.py`
  sweeps both forms of a tenant's routes for the kinds each refuses. The routes that take no credential
  are named there, so a new one is a decision somebody made.
- **The published schema.** `docs/generated/openapi.json` is generated from an engine in its `both`
  role with one listener and every optional part on, so it has every route. Each route but health carries the tag of its half,
  `work half` or `clearinghouse half`, whose description names the roles that serve it. The routes of
  the private group also carry the tag `private listener`, and a tenant's own routes the tag
  `public listener`. Its allotment and rotation answer the allocation alone, as that engine does.
  `docs/generated/openapi-clearinghouse.json` is generated from an engine in its `clearinghouse` role:
  the routes of that role and no other, with the answer that hands an allocation's key over
  ([payments.md](payments.md#payment-keys)). No one listener of that role serves them all, so the
  document is its two listeners' put together, and the two tags say which serves each route. An
  engine's own `/openapi.json` names the routes of its role and its listener, and no other.
- **A clearinghouse has no route that issues a second clearinghouse admin key** (#169). `/v1/keys`,
  which issues every kind, is a work route. The first clearinghouse admin key is `lpb bootstrap-admin`'s,
  once. It is kept under the tenant `default`, so its holder lists, rotates and revokes it on the private
  listener under `/v1/clearinghouse/tenants/default/keys`, where a tenant's keys are; those routes issue
  auditor and tenant admin keys only (tech debt T42).
- **Publish the public listener only.** The private one listens on loopback unless
  `LPB_HTTP_PRIVATE_HOST` says otherwise. Whoever can reach it still needs a clearinghouse admin
  credential.

An engine in its `clearinghouse` role requires the private listener (#169); in its other two roles it
is a deployment's choice. In embedded mode there is no listener: the enterprise app builds the
`ActorContext` and the policy applies in the same way.

## Modes

The engine is a **resource server**: it verifies credentials. How a client *obtains* a token is the
enterprise identity provider's concern.

| Mode | Where it lives | Status |
| --- | --- | --- |
| Engine API key (`lpk_…`, hashed at rest, scoped, revocable) | `ApiKeyAuthenticator` | **Implemented**, on by default. `EngineSupply(api_keys=None)` turns keys off: `engine.keys` is `None`, and the `/keys` routes of both sets (`/v1/keys`, `/v1/clearinghouse/keys`, `/v1/clearinghouse/tenants/{tenant_id}/keys`) are absent. OpenAPI then declares no bearer scheme unless JWT is on |
| JWT bearer: `iss`, `aud`, `exp`, resource (RFC 8707) via JWKS; claim mapping in config | `JwtBearerAuthenticator` | **Implemented** (D45): `LPB_AUTH=jwt` or `jwt,api_keys`. See [JWT bearer](#jwt-bearer) |
| MCP OAuth (PKCE public clients) | Enterprise authorization server issues; engine verifies with JWT bearer and publishes RFC 9728 protected-resource metadata | Implemented with MCP (ISS-30): with `LPB_MCP_RESOURCE`, the metadata at `/.well-known/oauth-protected-resource{LPB_MCP_PATH}`, `resource_metadata` on MCP's 401, and the MCP endpoint takes only tokens for that resource ([mcp.md](mcp.md#authentication)) |
| Trusted backend (see [service mode](#service-mode)) | `ServiceCredentialAuthenticator` | **Not built, and not in M5** (D91, T7, [#362](https://github.com/NE-Build-Track/livepeer-builder-core/issues/362)). A `service` key with `actors.assert` can be issued, and nothing reads `Livepeer-Actor` |
| CIMD and client catalog, device flow, token exchange | Enterprise authorization server or client (appendix) | Not engine work |
| HTTP Basic for end users | An enterprise-supplied `Authenticator` | Example only |
| Local gateway (payment key leaves the server) | Per-device allocations | Out of scope |

## JWT bearer

The REST service accepts OAuth 2.0 access tokens from the enterprise's identity provider (D45). The
engine is the **resource server**: it verifies tokens and never runs a login. Configuration chooses the
mode, with no code:

| `LPB_AUTH` | Accepted | Engine API keys |
| --- | --- | --- |
| `api_keys` (default) | `lpk_` keys | On |
| `jwt` | The provider's tokens | **Off**: `engine.keys` is `None`, so the key routes and `lpb bootstrap-admin` disappear |
| `jwt,api_keys` | Both. The order does not matter, because each authenticator recognizes only its own credential | On. The migration mode, for example while the console still signs in with an `lpk_` admin key |

**Setup:**
- set `LPB_JWT_ISSUER` (matched exactly against `iss`) and `LPB_JWT_AUDIENCE` (one of them must be in
  `aud`: a comma-separated list, D73 point 2);
- the keys come from the issuer's metadata (OpenID Discovery, then RFC 8414), or from `LPB_JWT_JWKS_URL`;
- the issuer and the key URL must be `https`. `LPB_JWT_ALLOW_HTTP=true` allows `http`, for local
  development only (a Keycloak in a compose stack);
- the other `LPB_JWT_*` settings are in [RELIABILITY.md](../RELIABILITY.md#configuration).
- A supplied `EngineSupply.authenticators` still replaces the configured ones.

**Startup refuses risky settings (D47):**
- an `http` issuer or key URL without the development override;
- `LPB_JWT_ADMIN_SCOPE` or `LPB_JWT_ADMIN_READ_SCOPE`, when `jwt` is in `LPB_AUTH`: no scope makes a token
  an admin's, only [the role claim](#the-role-claim) does;
- an empty `LPB_JWT_TOKEN_TYPES`;
- `jwt` in `LPB_AUTH` with `LPB_ROLE=clearinghouse` (D85 point 2). Whoever runs the identity provider could
  otherwise make themselves an admin of every tenant and its funding. People sign in at their enterprise's
  own engine. An authenticator supplied in code is the deployment's own choice, and is not judged here.

**Verification** (`JwtBearerAuthenticator`, `adapters/jwt.py`):
- **Algorithms:** only `LPB_JWT_ALGORITHMS`, which takes asymmetric algorithms only (`RS256,ES256` by
  default). `none` and `HS*` are refused, so the published key can never be used as a shared secret.
- **Token type (RFC 9068, D47):** the header's `typ` must be in `LPB_JWT_TOKEN_TYPES`, compared without
  case (`at+jwt,application/at+jwt` by default). An ID token (`typ: JWT`) or a logout token with the right
  audience is refused, as is a token with no `typ`.
  - **The opt-out:** add `jwt` for a provider that cannot send `at+jwt`. It accepts `typ: JWT` and a missing
    `typ`, and drops the `client_id` and `jti` requirements. It is weaker: only the audience then tells an
    access token from an ID token, so `LPB_JWT_AUDIENCE` must be this engine's resource identifier, never a
    client ID.
- **Signature:** checked against the issuer's JWKS.
  - **Which keys:** only asymmetric keys for signatures count (`kty` `RSA`, `EC` or `OKP`). A shared-secret
    key (`kty: oct`), a key with `use: enc`, or one with `key_ops` that lack `verify`, is skipped; a key
    that omits `use` counts. A key published with an `alg` verifies only that algorithm (RFC 8725).
  - **The algorithm must fit the key (D50):** `RS*` and `PS*` need an `RSA` key, `ES*` an `EC` key on the
    algorithm's curve, and `EdDSA` an `OKP` key. This matters for a key published without `alg`, which
    RFC 7517 allows: the token's header then names the algorithm, and a mismatch is a 401.
  - **Key length (D50):** an RSA key shorter than 2048 bits never verifies (NIST SP 800-131A).
  - **Caching (D47):** keys older than 10 minutes are refreshed in the background while requests keep
    using them, so a slow provider never stalls a request, and a key the provider withdrew stops verifying
    within about 10 minutes. Keys older than an hour are not served: the request waits for a fetch. A token
    that names an unknown `kid` causes a fetch at most once a minute; only a refetch that worked uses up
    that minute.
  - **One fetch at a time (D49):** a refresh, a cold start and an unknown-`kid` refetch all share one fetch,
    and only that fetch updates the cache, so an older response can never put back a key set the provider
    has since changed. An unknown `kid` first waits for a fetch already in flight (it may predate the
    rotation that minted the `kid`), then asks again. No lock is held while the provider answers.
  - **No `kid`:** a token without `kid` is accepted only when the provider publishes exactly one signing key.
- **Claims:** `iss`, `aud`, `exp` and `iat` are required, plus `client_id` and `jti` unless the opt-out is
  on (RFC 9068 2.2). `exp`, `nbf` and `iat` are checked with `LPB_JWT_LEEWAY_S` (30 s). `aud` may be a
  list that contains the engine.
- **Lifetime (D47):** a token whose `exp - iat` exceeds `LPB_JWT_MAX_LIFETIME_S` (an hour) is refused,
  however valid its signature. This is what makes the short-lifetime revocation guidance enforceable.
  `exp` and `iat` must be numbers: a numeric string, which PyJWT accepts, is a 401 (D49).
- **Sender-constrained tokens are refused.** A token with `cnf` is bound to a client certificate
  (RFC 8705) or a DPoP key (RFC 9449). This engine verifies neither, so it refuses the token rather than
  accept it as a plain bearer token.
- **Reading the keys:** the keys URL comes from the issuer's metadata, which must name the configured issuer
  and an `https` `jwks_uri` (`http` too with the development override).
  - **Two metadata URLs (D47):** OpenID Discovery first (`<issuer>/.well-known/openid-configuration`); if
    that request fails, RFC 8414 (`https://host/.well-known/oauth-authorization-server/<issuer path>`). A
    document that answers but is wrong is not retried at the other URL.
  - **Bounded:** each document must arrive whole within 3 s (one deadline, not one per read, so a provider
    that trickles bytes is cut off, D49), is capped at 1 MiB, and redirects are not followed.
    The token's own `jku` and `x5u` headers are ignored, so a token cannot choose where its keys come from.
  - **No host block (a decision, D47):** the metadata comes from the operator's configured issuer over
    `https`, and a provider in the same cluster (a Keycloak) legitimately sits on a private address, so
    private, link-local and loopback hosts are allowed. Agreed in the #50 review.
  - **A bad URL is retried:** a discovered URL is kept only once it has served a usable key set, so a bad
    one, or one the issuer has moved, is discovered again.
  - **After a failed fetch,** the provider is left alone for 5 s, counted from when the fetch failed (D49),
    and token requests answer 503 meanwhile, unknown `kid`s included. Any failure counts, including a key
    set the parser rejects (a non-text `kty` or `alg` is skipped): it is a 503, never a 500.
  - **Logging:** the reason, the URL and the client's error are logged as `auth.jwks_unavailable`. The 503
    body is a fixed message and never carries them.
- **Answers:**

| The credential | Answer |
| --- | --- |
| Not a JWT (an `lpk_` key, Basic, garbage), or a JWT from another issuer | `None`: the next authenticator gets a turn. A payload that cannot be read, a deeply nested one that makes JSON parsing raise `RecursionError` included, names no issuer (#113, C22) |
| From this issuer, failing a check | `NotAuthenticated` (401), with the reason: expired, not yet valid, audience, signature, algorithm, token type, lifetime, a role the engine does not know, unknown key, a key the algorithm cannot use or one that is too short, missing claim, or a header PyJWT refuses (an unknown `crit`, a `kid` that is not text) or that cannot be read, a deeply nested one included (`RecursionError`, #113, C22). The issuer is read from the payload before the header, so a bad header cannot make this issuer's token look like another's |
| The provider's keys cannot be read, or its discovery document names another issuer | `IdentityUnavailable` (a `ProviderUnavailable`, 503, code `identity_unavailable`) with a fixed message, because no token can be checked. `category` is `access` and `recovery` is `retry`. The details are logged |

**Claims become an `ActorContext`:**

| Field | From |
| --- | --- |
| `actor_id` | `LPB_JWT_ACTOR_CLAIM` (`sub`). Keep the default: `sub` is the provider's immutable subject, while a username can be renamed or reused, and the engine keys money and history on `actor_id`. A readable name is the actor's `label`, given at allotment (D46). At most 200 characters and no NUL, as every record stores it: a longer claim, or one holding a NUL, is a 401, never cut, before anything is written |
| `tenant_id` | `LPB_JWT_TENANT_CLAIM`, the claim that names it, or `LPB_JWT_TENANT_ID`, the one tenant every token is in (at most 200 characters: a longer one fails at startup). Exactly one is set: neither has a default, and with neither or both the engine refuses to start (#163 review). A claim over 200 characters, or holding a NUL, is a 401 |
| `permissions` | The scopes in `LPB_JWT_SCOPE_CLAIM` (`scope`, a space-separated string, or a list such as `scp`) that name an operation after `LPB_JWT_SCOPE_PREFIX` is removed: `discover`, `jobs.run`, `jobs.read`, `costs.read`, `events.read`. Never `actors.assert` (the trusted backend's) and never `admin.*` |
| `credential_kind` | `LPB_JWT_ROLE_CLAIM`, the claim that names the role: `clearinghouse_admin`, `tenant_admin` or `auditor`. With no such claim in the token, or no such setting, `actor` ([the role claim](#the-role-claim)) |
| `auth` | `AuthProvenance(method="jwt", issuer, credential_id=jti)`. The token itself is never kept or logged |
| `display_name` | `LPB_JWT_NAME_CLAIM` (`preferred_username`), when it is text. Only for the operator's actor list (D48): never an identity, never copied onto records |

### The role claim

Admin by token comes from one claim and never from a scope (D77 point 4, ISS-33). `LPB_JWT_ROLE_CLAIM`
names it. It is a claim at the top level of the token, read by its exact name.

It must be a claim of its own. The engine does not start when it is `scope` or `scp`, or the claim that
`LPB_JWT_SCOPE_CLAIM`, `LPB_JWT_ACTOR_CLAIM`, `LPB_JWT_TENANT_CLAIM` or `LPB_JWT_NAME_CLAIM` names, and
`JwtSettings` refuses the same, and takes `role_claim` and the fields after it by keyword only. Otherwise a token whose one scope is `clearinghouse_admin` would be an admin's.

| The token | The credential |
| --- | --- |
| The claim says `clearinghouse_admin` | An admin of every tenant of this engine |
| The claim says `tenant_admin` | An admin of the token's own tenant |
| The claim says `auditor` | A reader of the token's own tenant, for example a dashboard's service account |
| No such claim | An ordinary actor, with the permissions its scopes name |
| The claim says anything else | **Refused, 401.** An unknown word, `actor`, another case, an empty text, `null`, and a list, even of one role. The answer names the claim and the three roles, and does not repeat the value |

- **With the setting unset no token is an admin's,** whatever claims it carries. An engine that takes only
  tokens (`LPB_AUTH=jwt`) then has no admin at all.
- **A role the engine does not know is never read as "no role".** The provider said something about this
  person that the engine cannot read. Taking the token as an ordinary actor's would hide the mistake, and
  would register an operator as an actor (D48).
- **A credential carries one kind.** The provider decides which role wins for a person who holds two.
- **The scopes still give `permissions`,** which the built-in policy does not ask of the three admin kinds.
- **Only the provider's administrators may set the claim.** The engine trusts what the token says. Do not
  map it from a profile field a user can edit, or from a scope a client can ask for.
- **A provider that sends its roles as a list** (a Keycloak realm role mapper, Entra's `roles`) needs a
  claim of its own for this one. In Keycloak, that is a hardcoded claim mapper in a client scope that only
  the operator's realm role may hold.

**Registration on first sign-in (D48).** An actor is the provider's `sub`, which an operator cannot
guess. So the first time a builder's token reaches the engine, the engine records that actor in
`lpb_actor_sightings`, with the provider's display name. The operator's actor list then shows them
before any allocation (`allotted: false`), and allotting to them takes that name as the label
unless the operator gives one. The allocation still belongs to the `sub`: a renamed person keeps
their actor, and a reused name never inherits one.
- **Who:** actor credentials only. Operators (admin), auditors and engine-key actors are not recorded;
  the key list already shows key holders.
- **Cost:** one write per person per process, then one an hour to move `last_seen_at`, and one at once
  when the name changes. A failed write is logged (`actors.sighting_failed`) and never fails the request.
- **Retention:** sightings are kept until removed by hand, like actors.

**Revocation.** A JWT cannot be revoked before it expires; an `lpk_` key can. Issue short-lived access
tokens (5 to 15 minutes) and let the provider refresh them. The engine enforces the ceiling: no token
lives longer than `LPB_JWT_MAX_LIFETIME_S`, and a withdrawn signing key stops verifying within about
10 minutes (D47).

**OpenAPI.** With keys off, the service declares a JWT bearer scheme, so Swagger UI's Authorize sends a
token.

**Not here:**
- opaque tokens (RFC 7662 introspection);
- the trusted backend, which is [designed below](#service-mode) and not built ([#362](https://github.com/NE-Build-Track/livepeer-builder-core/issues/362)).

## Service mode

Two generic ways are designed for an enterprise backend that calls the deployed engine on behalf of
many users. **Only (A) is built:**

- **(A) JWT bearer.** Use this for direct clients (browser, MCP). The enterprise identity provider
  issues tokens whose audience is the engine. The engine is configured with issuer(s), audience and a
  claim mapping (`sub` → `actor_id`, a claim → `tenant_id`, the scope claim → permissions).
- **(B) Trusted backend. Not built** (D91,
  [#362](https://github.com/NE-Build-Track/livepeer-builder-core/issues/362)). The engine ignores the
  `Livepeer-Actor` header, and a service key acts only as itself. Until it is built, a backend sends each
  user's own token (A), keeps an engine key for each user, or embeds the engine.
  - **The design:** the backend holds a **service credential** with `actors.assert`, **bound to one
    `tenant_id`**, and names the actor in a `Livepeer-Actor` header. The header will count **only** with
    that credential, so it is never an unchecked request field. Service credentials are never issued to
    browsers.

Both are generic: no enterprise logic lives in the engine.

### The two clients of mode A

A client gets its token from the enterprise's authorization server in one of two shapes (#51). Both end
with the same kind of access token, and the engine cannot tell which grant produced it.

| | Public client | Confidential client |
| --- | --- | --- |
| Examples | A single-page app, a native app, a CLI, an MCP host | An enterprise backend, a backend-for-frontend included |
| Client authentication at the token endpoint | None: it cannot keep a secret | `client_secret_basic` or `private_key_jwt` |
| Grant for a person | Authorization code with PKCE `S256` | The same, PKCE included |
| Grant without a person | Not available | `client_credentials` |
| `resource` it asks for (RFC 8707) | A value of `LPB_JWT_AUDIENCE`; for an MCP host, `LPB_MCP_RESOURCE` | A value of `LPB_JWT_AUDIENCE` |
| Who holds the access token | The client, in memory | The backend. The browser never has it |
| The role claim | Do not issue it | Only to an operator's backend, and to an auditor's |

```mermaid
sequenceDiagram
    actor User
    participant Client as Client (public or confidential)
    participant AS as Authorization server
    participant Engine as builder-core
    User->>Client: Open the app
    Client-->>AS: GET /authorize (PKCE S256, scope, resource), through the browser
    User-->>AS: Sign in
    AS-->>Client: Redirect with a code
    Client->>AS: POST /token (code, verifier, and the client's secret if it has one)
    AS->>Client: Access token
    Client->>Engine: The request, with the token as its bearer
    Engine->>AS: Metadata and signing keys, cached
    Engine->>Client: The answer, or 401, 403, 503
```

A client without a person skips to `POST /token` with `grant_type=client_credentials`. Sign-in, consent,
PKCE and client authentication are the authorization server's: the engine has no authorize or token
endpoint. What it checks on every token is in [JWT bearer](#jwt-bearer).

## Boundaries

- **End users:** an end user never needs an engine key. Enterprises enroll and authenticate their
  users with their own identity provider (imported mode or JWT bearer); `lpk_`
  keys are for standalone callers and operators.
- **Browser:** browsers never hold admin, management or payment credentials. A browser reaches the
  engine through the enterprise backend, or directly with a JWT whose audience is the engine. CORS is
  off by default.
- **Admin:** `clearinghouse_admin` and `tenant_admin` are distinct credential kinds. The first
  clearinghouse admin key comes from `lpb bootstrap-admin`, which works only while no active
  clearinghouse admin key exists, and only when engine API keys are on. There is no network
  bootstrap route and no static admin token. A tenant's first admin key comes from onboarding it, and
  only a clearinghouse admin issues another. A deployment with a private listener accepts a
  clearinghouse admin credential there only ([listeners](#listeners)).
- **Payment keys (#166):** an allocation's key (`lpg_`) is no access key. It is a credential at the
  signer and nowhere else: as a bearer on any engine route it gets what no credential gets, 401. The
  engine that runs an actor's jobs holds that actor's key. With self-hosted payments that is the one
  engine, which keeps it in its `SecretStore` and returns it in no answer. At a standalone clearinghouse
  it is the enterprise's engine: allotment and rotation hand it the key once, in an answer only that
  tenant's admin or a clearinghouse admin can get, and the clearinghouse keeps none
  ([payments.md](payments.md#payment-keys)).
- **Request fields:** no request field establishes identity. The body's `actor_id` on admin routes
  names a *target* and needs an admin credential.

## Credential lifecycle

| Credential | Issued by | Held by | Rotated / revoked by |
| --- | --- | --- | --- |
| Caller API key (`lpk_`) | Engine admin (`POST /v1/keys`) | Client or enterprise backend | Engine admin: `rotate` (instant) / `revoke`, see the [example flow](#example-standalone-flow) |
| Caller JWT | Enterprise identity provider | Client | Identity provider (expiry) |
| Service credential (`actors.assert`: not used by anything yet, [#362](https://github.com/NE-Build-Track/livepeer-builder-core/issues/362)) | Engine admin | Enterprise backend | Engine admin |
| Clearinghouse admin credential | `lpb bootstrap-admin`, then a clearinghouse admin | Operator | Clearinghouse admin |
| Tenant admin key | Onboarding the tenant (`POST /v1/clearinghouse/tenants`), then a clearinghouse admin (`POST .../tenants/{tenant_id}/keys`, kind `tenant_admin`) | The enterprise app | Clearinghouse admin; never a tenant admin |
| A tenant's auditor key | That tenant's admin (`POST /v1/clearinghouse/keys`), or a clearinghouse admin (`POST .../tenants/{tenant_id}/keys`) | A dashboard or audit reader | That tenant's admin, or a clearinghouse admin |
| Batteries management credential | Batteries operator | Engine settings (`LPB_BATTERIES_TOKEN`) | Batteries operator |
| Batteries grants credential (tenant desk) | Batteries operator | Engine settings (`LPB_BATTERIES_GRANTS_TOKEN`), optional; without it the tenant desk is off | Batteries operator |
| Allocation key (`lpg_`) | Engine, through the Batteries management API | Self-hosted payments: the engine's `SecretStore` (a reference in the DB). At a standalone clearinghouse: the enterprise's engine, handed the key once by allotment or rotation; the clearinghouse keeps a receipt and no key (`credential_custody`, [payments.md](payments.md#payment-keys)) | Engine: `rotate-payment-key` / `revoke`, on the tenant admin's command |
| Signer webhook token; Kafka credentials | Batteries operator | Signer | Batteries operator |

## Example standalone flow

A deployment with no identity provider of its own: engine API keys, an operator, and one end user. The
same steps run on the dev stack.

| Step | Call | Answer |
| --- | --- | --- |
| 1. First admin key | `lpb bootstrap-admin` (CLI only; refused once an active admin key exists) | `{"key_id", "token": "lpk_...", "note": "shown once; store it now"}` |
| 2. A key for the user | `POST /v1/keys` `{"kind": "actor", "actor_id": "alice", "tenant_id": "<tenant id>", "label": "alice laptop", "operation_ref": "key-alice-1"}` | `201` `IssuedKey`: the key and its token, **shown once**. `tenant_id` is required, and a field the body does not know is a 422 (#163 review). Permissions default to `discover`, `jobs.run`, `jobs.read`, `costs.read`. A repeat of the reference is answered without the token ([below](#repeated-key-commands)) |
| 3. Allot to the user | `POST /v1/clearinghouse/tenants/{tenant_id}/actors/alice/allocation` `{"amount": {"amount": "5", "currency": "USD"}, "operation_ref": "allot-alice"}`, where the tenant's id is its grant's id (onboard the tenant first, and issue the user's key with that `tenant_id`) | `201` `ActorAllocation`; the payment key (`lpg_`) goes straight into the `SecretStore` and is never returned |
| 4. The user works | `POST /v1/jobs` with `Authorization: Bearer lpk_...` | the runner's answer, with `Livepeer-Job-Id` |
| 5. Inspect the key, and who is allotted | `GET /v1/keys/{key_id}` (or `GET /v1/keys` for all); `GET /v1/clearinghouse/tenants/{tenant_id}/actors` for the allotted actors | `AccessKey`: kind, actor, tenant, permissions, label, created and revoked times. Never the token, which the engine does not keep; never its hash |
| 6. Rotate it | `POST /v1/keys/{key_id}/rotate` `{"operation_ref": "rotate-alice-1"}`, optionally with `"label"` | `201` `IssuedKey` with a new key ID and token, shown once. The old token answers 401 at once: there is no overlap window. Kind, actor, tenant and permissions carry over. A revoked or unknown key answers 400 |
| 7. Revoke it | `POST /v1/keys/{key_id}/revoke` | `204`; the token answers 401 from then on |

### A tenant's access keys

A tenant's keys are also in the clearinghouse set (D87, #165), in two forms (D87 point 3, as amended on
19 November 2026). Its admin and auditor call `GET`, `POST /v1/clearinghouse/keys`,
`GET .../keys/{key_id}`, `POST .../keys/{key_id}/rotate` and `POST .../keys/{key_id}/revoke`, which name
no tenant: the tenant is the credential's. A clearinghouse admin calls the same routes under
`/v1/clearinghouse/tenants/{tenant_id}/keys`, for the tenant it names. They are the commands above with
the tenant taken from the credential or the path:

- **The body names no tenant** (a `tenant_id` there is a 422) **and takes two kinds:** `auditor` (the
  default) and `tenant_admin`. An actor's or a service's key belongs to an engine that runs jobs, and
  is issued under `/v1/keys`.
- **A tenant admin** issues, lists, inspects, rotates and revokes its tenant's keys that are not admin
  keys. Issuing, rotating or revoking a `tenant_admin` key is 403 for it, its own key included.
- **A clearinghouse admin** issues another tenant admin key with kind `tenant_admin`, and revokes one.
- **A key of another tenant**, named by its id under this tenant's routes, is missing: 404 for the read,
  400 for a rotate or revoke, as for a key that never existed.

Under `/v1/keys`, where no path names a tenant, a tenant admin is confined the same way: it lists its
own tenant's keys, a body that names another tenant is 403 (over REST `tenant_id` is required; in process
`keys.issue` defaults it to `default`, which is 403 too unless that is its tenant), another
tenant's key is missing, and an admin key is 403. A tenant admin key is bound to its tenant when it is
issued, and rotation carries the tenant over: nothing moves a key to another tenant.

### Repeated key commands

Issuing and rotating a key take a required `operation_ref` (D57, Q4; 422 when it is missing), scoped
to the calling admin. The new key and its operation-ledger record commit in one transaction, so the
outcome is never unknown. A repeat of the reference with the same request answers `201` with the key
as it was issued, **`"token": null`** and **`"replayed": true`** (`false` on the first answer), and
`Idempotent-Replayed: true`:
the engine keeps only the token's hash, so it cannot show the token again. An admin who lost it
rotates the key (under a new reference). The same reference with another request, or on another
command, is 409 `code: operation_conflict` ([payments.md](payments.md#repeat-safe-commands)). A
repeated rotation is answered from its record only to a caller its first run would have answered
(#165 review): repeated under another tenant's path it is `400`, as for a key that tenant never had, and
repeated by a caller who may not change a key of that kind it is `403`. Neither shows the replacement
key. Revoking
a key takes no reference: a repeat cannot revoke twice, and a repeat of one that finished answers as
the first did (`204`), so a retry after a lost answer is not an error (D61); a key that never existed is
`400`. `lpb bootstrap-admin` takes none either.

**Audit log.** Each change is one INFO line: `keys.bootstrapped`, `keys.issued`, `keys.rotated` (with
`replaced_key_id`) and `keys.revoked`, carrying `key_id`, `kind`, `actor_id`, `tenant_id` and
`by` (the acting admin's `actor_id`, or `cli`). No log line carries a token, a token hash or a payment
key (`tests/unit/test_access.py`). A database driver's own DEBUG output echoes the parameters it
stores, token hashes among them; the engine's logging never turns that on, and a hash is not a
credential.

**Replacing enrollment.** Nothing above is required:
- **Your own identity:** an enterprise supplies its own authenticators
  (`EngineSupply(authenticators=(...))`, tried before API keys) or turns engine keys off
  (`EngineSupply(api_keys=None)`: the key routes and `lpb bootstrap-admin` disappear).
- **Your own rules:** it can wrap the policy with `decorate`.
- **Imported mode:** the application builds `ActorContext` itself.

The answer rule and the policy apply the same way in every case
([extending-the-engine.md](../design-docs/extending-the-engine.md)).

## Appendix: authorization-server guidance (non-normative)

Harvested from John's drafts (`enterprise-authorization-server.md`, `enterprise-auth-provider-modes.md`,
fork branch `jm/builder-integration-plans` `300c127`):

- **MCP public clients:** PKCE `S256`; RFC 9728 protected-resource metadata on the engine; RFC 8414
  authorization-server metadata on the enterprise issuer; RFC 8707 resource indicator equal to the
  engine's MCP or API resource.
- **Audience:** access tokens must name the engine as their resource. Tokens for another audience are
  exchanged at a trusted issuer (RFC 8693) before they reach the engine.
- **Client registration:** clients register by CIMD URL or a default catalog ID. Dynamic client
  registration is optional.
- **Device flow** (RFC 8628) belongs to CLIs and local tools. Each deployment configures its own
  client ID and scope.
- **The caller's token stops at the engine.** It is never forwarded to the signer or Batteries.
