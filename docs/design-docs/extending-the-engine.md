# Extending the engine: from simple defaults to enterprise implementations

The engine ships **simple defaults** behind every extension interface. An enterprise keeps the same
core release and swaps in its own, richer implementations through
`BuilderEngine.create(settings, supply=..., decorate=...)`. It never patches or subclasses core.

**Generated references** (always current, drift-checked in CI):

- [generated/interfaces.md](../generated/interfaces.md): every interface, its methods and its default implementations;
- [generated/contracts.md](../generated/contracts.md): the core data contracts that cross every interface.

**Runnable examples:** `examples/embedded` implements every enterprise variant
shown below, wires it into a real engine, and proves the behavior in CI. `examples/service` is the
engine server, and `examples/commerce` is the mock-commerce fixture, which keeps its invoices in step with
the [events feed](../contracts/events.md) and resyncs after a 410.

## What you can replace

| Interface | Default (simple) | Enterprise version (example) | Wire it with |
| --- | --- | --- | --- |
| `Authenticator` | engine API keys (`ApiKeys`); with `LPB_AUTH=jwt`, the built-in `JwtBearerAuthenticator` for OAuth access tokens ([access.md](../contracts/access.md#jwt-bearer)) | `SignedSsoHeaderAuthenticator`: trust a signed SSO-proxy header (an HMAC over the fields as netstrings, so no field can move text into another). Or mTLS, session cookies (then serve the session proxy from an origin of its own: [below](#rules-every-implementation-must-keep)) | supply `authenticators=(...)` (tried **before** API keys, and replacing the configured JWT one); `api_keys=None` turns keys off. With `LPB_AUTH=jwt` and `LPB_MCP_RESOURCE`, supplying them is refused at start, because the engine names `LPB_JWT_ISSUER` to MCP clients and only its own check verifies that issuer: add to that check with `decorate` ([mcp.md](../contracts/mcp.md#authentication)) |
| `HeaderCredentialAuthenticator` (optional `credential_headers` beside `authenticate`) | none: the built-in authenticators read `Authorization`, which the session proxy never sends on | `SignedSsoHeaderAuthenticator` names its four `X-SSO-*` headers, so the session proxy never sends them to a runner's app (review of #106) | set it on the authenticator you supply; a wrapper passes its inner one's on |
| `AccessPolicy` | `DefaultPolicy` (permissions + own records + admin kind) | `TeamReadPolicy`: teammates read each other's jobs; an actor the directory lists in no team (an API-key actor) is nobody's teammate. Or org admins, RBAC/ABAC, entitlements | decorate (wrap `parts.policy`) or supply `policy=` |
| `SecretStore` | `RoutingSecretStore` (the Fernet-encrypted DB store, with `LPB_SECRET_KEY`) | `AuditedVaultSecretStore`: HashiCorp Vault, AWS/GCP secret manager, HSM | supply `secret_store=` |
| `WritableSecretStore` (optional `writable()` beside `put`) | `RoutingSecretStore` (`False` without `LPB_SECRET_KEY`) | A vault that is sealed, or a token without write access. Allotment and key rotation ask it just before the provider is called, and `False` refuses them (#112, C2); a repeat of a finished command, or a resume whose key is stored, is not asked. Without it, the store is not asked. A decorator that wraps the built-in store must forward `writable`, or the store escapes both this check and the one at startup | supply `secret_store=` |
| `SelectionPolicy` | `MostCapacityFirst` | `CheapestReadyFirst`: price-aware. Or latency-ranked, region-pinned, SLA-weighted | supply `selection=` |
| `DiscoverySource` | `HttpDiscoverySource` (reads `LPB_DISCOVERY_URL`, required to start) | `ApprovedOrchestratorsOnly`: an allow-list wrapper around the HTTP source | decorate (wrap `parts.discovery_source`) |
| `RunnerTransport` | `SdkRunnerTransport` (Live Runner via the SDK), signing at `LPB_SIGNER_URL`. With a payment clearinghouse it is the same transport, and that address is the clearinghouse's published signer (#168) | Another network transport, or a recording proxy for audit | supply or decorate `transport=` |
| `StreamingRunnerTransport` (optional `open` beside `call`) | `SdkRunnerTransport` | The same transport, streaming. Without `open`, `jobs.streaming` is `None` and the REST streaming route answers 400 (D33) | supply `transport=` |
| `BoundedRunnerTransport` (optional `call_bounded` beside `call`) | `SdkRunnerTransport` | The same transport, reading an async job's answer with a bound. Without `call_bounded`, the worker calls `call` and the answer is read whole before `LPB_ASYNC_RESULT_MAX_BYTES` is applied (ISS-26) | supply `transport=` |
| `AllocationManager` / `UsageSource` | `BatteriesClient` / `BatteriesUsageSource` | Another payment provider (a payment clearinghouse, which replaced Mode B in D82, is the next row) | supply `allocation_manager=` / `usage_source=` |
| `AllocationManager` / `UsageSource` with a payment clearinghouse | `ClearinghouseAllocations` / `ClearinghouseUsage`, selected by `LPB_ROLE=work` (#169), for the clearinghouse `LPB_CLEARINGHOUSE_URL` names (#168) | The same ports, over another wire | supply `allocation_manager=` / `usage_source=` |
| `AllocationsByActor` (optional `for_actor` on an allocation manager) | `ClearinghouseAllocations` | A provider whose API names a tenant's actor and not an allocation's id. The engine asks for the manager of the actor a command is about. Without it the manager is called with the allocation's id | supply `allocation_manager=` |
| `ReadyBeforeCommands` (optional `ready_for_commands` on an allocation manager) | `ClearinghouseAllocations` | A provider of which the manager must learn something before any command: at a clearinghouse, whose tenant admin key the engine holds. The engine awaits it before a command's operation record is begun, so it spends none of the command's budget and its refusal leaves no record. Without it nothing is awaited | supply `allocation_manager=` |
| `CredentialResolver` / `AllowanceReader` | The engine's own records (`PaymentsService`). With a clearinghouse the resolver is still the engine's own, over the keys it was handed, and the reader is `ClearinghouseAllowances` | Payment keys held in another system, or an allowance read from another ledger | supply `credentials=` / `allowances=` (`None`: the engine's own) |
| `AllocationManager` for the tenant desk | `BatteriesClient` with `LPB_BATTERIES_GRANTS_TOKEN`, else off | Another grant administration API | supply `grants_manager=` (`None` turns the desk off) |
| `EngineStore` | `SqlStore` (SQLite or PostgreSQL) | The enterprise's managed PostgreSQL (same `SqlStore`, different URL), or a custom store passing `tests/store/` | supply `store=` or set `LPB_DATABASE_URL` |
| `AllocationCostSnapshot` (optional `attempt_allocations` on the store's cost snapshot) | `SqlCostSnapshot` | A custom store that can say which allocation paid each attempt, so reconciliation counts one allocation at a time and balances after a revoke and a second allotment (#115, C9). Without it, every attempt of the actor is counted against the current allocation | supply `store=` |
| `UsageOnceRepo` (optional `set_usage_once` on the store) | `SqlStore` | A custom store that writes a job's usage once, so two reports at the same moment store one (#115, C20). Without it, the engine checks the job it read and calls `set_usage`, and that race remains | supply `store=` |
| `ActorCommandRepo` (optional `set_actor_status` and `set_actor_key` on the store) | `SqlStore` | A custom store whose admin commands write only their own actor columns, each with its condition in the write (#115, C4). Without it, the engine checks the condition itself and saves the whole row with `save_actor` | supply `store=` |
| `ActorByAllocation` (optional `actor_by_allocation` on the store) | `SqlStore` | A custom store that can look up the actor of a tenant that holds one allocation, so an engine that uses a payment clearinghouse reads an allowance with one actor row (A12). Without it, that read lists every actor of the tenant to find the one | supply `store=` |
| `ActorCommandRepo.allot_actor` (the third optional write, with the two above) | `SqlStore` | A custom store whose allotment writes an actor's row only where the actor has none, or still has the revoked row allotment read (#115, C4). Without it, the engine checks that itself and saves with `save_actor` | supply `store=` |
| `Clock` | `SystemClock` | A controlled clock for tests | supply `clock=` |

**Not replaceable, by design:** the services (`JobService`, `PaymentsService`, `CostService`, …).
They hold the rules that protect money and correctness: when a job may fail over, idempotency,
cost classification. Change behavior through the interfaces they call, not by subclassing them.

## An enterprise build

```mermaid
classDiagram
    direction LR
    class BuilderEngine {
        +async create(settings, supply, decorate)$ BuilderEngine
        +jobs JobService
        +payments PaymentsService
        +costs CostService
    }
    class Authenticator {
        <<interface>>
        +async authenticate(request) ActorContext?
        +challenge() str?
    }
    class AccessPolicy {
        <<interface>>
        +check(actor, operation, resource) None
    }
    class SecretStore {
        <<interface>>
        +async put(name, secret) SecretRef
        +async get(ref) str
        +async delete(ref) None
    }
    class SelectionPolicy {
        <<interface>>
        +order(candidates, request) Runner[]
    }
    class DiscoverySource {
        <<interface>>
        +async fetch() Runner[]
    }
    class ApiKeyAuthenticator {
        default
    }
    class DefaultPolicy {
        default
    }
    class RoutingSecretStore {
        default
    }
    class MostCapacityFirst {
        default
    }
    class HttpDiscoverySource {
        default
    }
    class SignedSsoHeaderAuthenticator {
        enterprise
        -shared_secret bytes
        +credential_headers set
    }
    class TeamReadPolicy {
        enterprise
        -directory map
        -fallback AccessPolicy
    }
    class AuditedVaultSecretStore {
        enterprise
        -vault map
        -audit list
    }
    class CheapestReadyFirst {
        enterprise
    }
    class ApprovedOrchestratorsOnly {
        enterprise
        -inner DiscoverySource
        -approved set
    }
    Authenticator <|.. ApiKeyAuthenticator
    Authenticator <|.. SignedSsoHeaderAuthenticator
    AccessPolicy <|.. DefaultPolicy
    AccessPolicy <|.. TeamReadPolicy
    TeamReadPolicy o-- DefaultPolicy : delegates to
    SecretStore <|.. RoutingSecretStore
    SecretStore <|.. AuditedVaultSecretStore
    SelectionPolicy <|.. MostCapacityFirst
    SelectionPolicy <|.. CheapestReadyFirst
    DiscoverySource <|.. HttpDiscoverySource
    DiscoverySource <|.. ApprovedOrchestratorsOnly
    ApprovedOrchestratorsOnly o-- HttpDiscoverySource : wraps
    BuilderEngine ..> Authenticator : chain
    BuilderEngine ..> AccessPolicy
    BuilderEngine ..> SecretStore
    BuilderEngine ..> SelectionPolicy
    BuilderEngine ..> DiscoverySource
```

## Supply or decorate

`BuilderEngine.create(settings, supply=..., decorate=...)` builds an engine in three stages
(`livepeer_builder.runtime.assembly`):

1. **Supply (Replace).** `EngineSupply(...)` names parts you already have. Every field defaults to
   `UNSET`; the engine builds only what you did not supply, so a supplied part is never built, and the
   defaults that depend on it use yours: API keys and the encrypted secret store are built from a
   supplied store. `None` is a value, not a missing one: `api_keys=None` turns engine keys off,
   `grants_manager=None` turns the tenant desk off. Supplied parts are borrowed; the engine never closes
   them.
2. **Decorate.** A plain function `(EngineParts) -> EngineParts` wraps the configured parts where
   they are used, typically with `dataclasses.replace`. `TeamReadPolicy` wraps `parts.policy`;
   `ApprovedOrchestratorsOnly` wraps the configured discovery source, so you never re-create a default
   by hand. A decoration that needs I/O is really a new resource:
   open it yourself and supply it.
3. **Assemble.** The services are built last, from the final parts, so a decorated policy reaches
   every service.

**The rule for choosing:** if other parts depend on it (the store), supply it; if you only add
behavior around a default, decorate it. A decorated part is not seen by parts built before
decoration.

**Engine API keys off.** Supplying `api_keys=None` removes the key routes from the app and its
OpenAPI, sets `engine.keys` to `None`, and accepts no `lpk_` key. The stock `lpb bootstrap-admin`
uses the default wiring, so a keys-off deployment has no bootstrap command. Your authenticator then
carries every caller, so it must grant admin permissions to operators.

## Wiring it

<!-- example: examples/embedded/embedded_example/extensions.py#wiring -->
```python
def enterprise_supply(sso_secret: bytes) -> EngineSupply:
    """Replace: parts that substitute a default outright, or that other parts depend on. ``sso_secret`` is
    the one the SSO proxy signs with: the deployment's own, with no default."""
    return EngineSupply(
        authenticators=(SignedSsoHeaderAuthenticator(sso_secret),),  # tried before the engine's API keys
        secret_store=AuditedVaultSecretStore(),  # payment keys never touch the engine database
        selection=CheapestReadyFirst(),
    )


def enterprise_decorations(parts: EngineParts) -> EngineParts:
    """Decorate: wrap the configured defaults where they are used."""
    return dataclasses.replace(
        parts,
        policy=TeamReadPolicy(DIRECTORY, fallback=parts.policy),
        discovery_source=ApprovedOrchestratorsOnly(parts.discovery_source, approved={"https://orch.example"}),
    )
```

This block is the tested example: `scripts/check_docs.py` fails if it drifts from the region in
`examples/embedded/embedded_example/extensions.py`. Then, with the SSO proxy's secret from the
deployment, never the example's `SECRET`, which is public:

```python
settings = EngineSettings.from_env()
settings.require_discovery_url()  # refuse before the database is opened and migrated
supply = enterprise_supply(os.environ["SSO_SHARED_SECRET"].encode())  # a missing or empty one stops it
engine = await BuilderEngine.create(settings, supply=supply, decorate=enterprise_decorations)
await engine.start()
```

The same engine serves both integration modes: call it in-process with your own `ActorContext`
(imported; [embedded-mode.md](../guides/embedded-mode.md)), or run it behind HTTP
([Service mode](#service-mode)).

## Service mode

`livepeer_builder.http.server` (the `[server]` extra) has two entry points. Both take the same
`supply` and `decorate` as `create`, plus `extend`, a hook that adds routes:

- **`serve(settings, *, supply, decorate, extend)`** runs the whole service, as `lpb serve` does.
  It configures logging, creates the engine and runs uvicorn on `LPB_HTTP_HOST`/`LPB_HTTP_PORT`. It
  stops the engine whatever happens, including when an `extend` hook raises or uvicorn fails
  before its lifespan runs.
- **`build_app(settings, *, supply, decorate, extend)`** returns the FastAPI app without running it,
  for mounting in another ASGI stack. The engine lives as long as the app's lifespan, which starts and
  stops it (a failed start stops it too), so the host must run that lifespan, as any ASGI server does.
  To hold the engine yourself, build it with `BuilderEngine.create` and pass it to
  `livepeer_builder.http.create_app`. Logging is left to the host.

Both refuse without `LPB_DISCOVERY_URL` before they build the engine, so the database is not opened or
migrated for an engine that would not start (#154).

**Two listeners (#167).** With `LPB_HTTP_PRIVATE_PORT` set, `serve` runs a public and a private
listener over the one engine, each with an app of its own
([access.md](../contracts/access.md#listeners)). `extend` then runs once for each app, with the same
engine, and `app.state.listener.name` is `"public"` or `"private"` (`"only"` with one listener), so a
hook can add a route to one of them. A route that authenticates with `actor_dependency` takes the
credentials its listener takes: a clearinghouse admin is 403 on the public one, and anyone else on the
private one. A route that authenticates another way does not get that rule. `build_app` builds one app,
so it raises `ValueError` when the setting is on: run `serve`, or hold the engine yourself and build
each app with `create_app(engine, listener="public")` and `create_app(engine, listener="private")`.
Start that engine once: pass `manage_lifecycle=False` to both and start it yourself, or leave it on for
one app and start that app first.
An engine in its `clearinghouse` role always has two: `create_app(engine)` alone raises `ValueError` for it. Call
`serve`, or build `create_app(engine, listener="public")` and `create_app(engine, listener="private")`.

`extend(app, engine)` receives the app and the engine, so a router gets the engine as an argument
rather than from `app.state`. `actor_dependency(engine)` is the dependency the built-in routes use:
an extra endpoint that depends on it gets the same authenticators, and the same 401 for a missing
or bad credential.
With API keys on, it also declares the `lpk_` bearer scheme, so Swagger offers Authorize. With
`LPB_AUTH=jwt` it declares the JWT bearer scheme. With neither it declares none, because the engine
cannot know what your authenticator expects; declare your scheme in `extend` if Swagger should send it.

A route you add is yours, and reads its query as you wrote it. The engine's own routes refuse a query
name they do not declare, a 422 ([access.md](../contracts/access.md#answers), #158), and that check is
on the routes the engine adds, not on the app: a route of yours that takes `request: Request` and reads
`request.query_params` freely is answered, and so is one that declares its names and is sent
another. The mark that puts the check on a route, `@engine_routes`, is the engine's own and not for
your routes: it reaches a route added with `@app.get` inside the marked function, and not one added
through an `APIRouter` and `include_router`, as `corp_routes` below adds its route.

<!-- example: examples/service/service_example/app.py#service-mode -->
```python
def corp_supply(sso_secret: bytes) -> EngineSupply:
    """SSO is the only credential. ``api_keys=None`` removes the key routes and accepts no ``lpk_`` key.
    ``sso_secret`` is the one the SSO proxy signs with: the deployment's own, with no default."""
    return EngineSupply(
        authenticators=(SignedSsoHeaderAuthenticator(sso_secret),),
        api_keys=None,
    )


def corp_decorations(parts: EngineParts) -> EngineParts:
    approved = ApprovedOrchestratorsOnly(parts.discovery_source, approved={"https://orch.example"})
    return dataclasses.replace(parts, discovery_source=approved)


def corp_routes(app: FastAPI, engine: EngineApi) -> None:
    """An extra endpoint: it gets the engine and the same authentication as the built-in routes."""
    router = APIRouter()
    Actor = Annotated[ActorContext, Depends(actor_dependency(engine))]

    @router.get("/v1/corp/whoami")
    async def whoami(actor: Actor) -> dict[str, str]:
        return {"actor_id": actor.actor_id, "tenant_id": actor.tenant_id}

    app.include_router(router)
```

A customized service is a small entrypoint of its own; there is no `lpb serve` flag for it. The SSO
proxy's secret comes from the deployment, never from the example, whose `SECRET` is public:

```python
asyncio.run(
    serve(
        EngineSettings.from_env(),
        supply=corp_supply(os.environ["SSO_SHARED_SECRET"].encode()),  # a missing or empty one stops it
        decorate=corp_decorations,
        extend=corp_routes,
    )
)
```

## Discovery

Which runners exist is decided outside the engine. `LPB_DISCOVERY_URL` points at a
`GET /discovery` document that follows livepeer/node's contract
([contract](../contracts/discovery.md)), and an engine does not start without it: `start()` refuses,
naming the variable (#154). The reference implementation is livepeer/node's
`livepeer-discovery`. This package does not ship a discovery process.

To change who the engine calls without replacing that process, wrap `HttpDiscoverySource` through
`decorate`. Raising from the wrapper keeps the last good snapshot. To replace the inventory entirely,
serve the same document from another process and point `LPB_DISCOVERY_URL` at it.

The `decorate` stage receives the built-in reader when the address is set. An engine built without the
address holds a source that reads nothing, and that is what `decorate` receives. An engine whose
`decorate` stage replaces the discovery source still needs `LPB_DISCOVERY_URL` to start. Whether such an engine should start without it is left open
(#154).

## Rules every implementation must keep

These rules are what make a replacement safe. The default implementations follow them; the tests
named here show each one.

| Interface | Rule |
| --- | --- |
| `Authenticator` | Return `None` for a credential that isn't yours. Raise `NotAuthenticated` for one that is yours but invalid; the chain stops with 401 and never falls through. **Never trust an unchecked request field** (sign or verify it). Put no secrets in `ActorContext.attributes` (`test_unrecognized_credentials_fall_through_but_invalid_ones_stop`). **One that accepts cookies:** serve the session proxy (`/v1/sessions/{id}/app/...`) from an origin of its own, one the cookie is not sent to. The proxy serves a runner app's content, HTML and scripts included, on the engine's origin, so on the same origin that content could call every other route as the signed-in user ([engine.md](../contracts/engine.md#persistent-sessions)) **One that reads a header of its own** (not `Authorization`, `Cookie` or an API-key header): name it in `credential_headers` (`HeaderCredentialAuthenticator`), or the session proxy sends it to the runner's app, and whoever runs the runner could sign in as the caller. A wrapper passes its inner one's names on (`test_session_credential_headers.py`) |
| `AccessPolicy` | Raise `AccessDenied`; never return a value. Keep admin operations restricted to admin credentials, typically by delegating to `DefaultPolicy`. Reads of other owners' records surface as 404 automatically |
| `SecretStore` | Return an opaque `SecretRef`, never the secret. Never log secret values. `get` raises `NotFound` for unknown refs. `delete` of a reference that is not there succeeds: a command that deleted a secret and then failed deletes it again on its repeat (#158). The engine also reads `NotFound` from `delete` as a secret that is gone; any other error is the command's answer. Rotation is `put` new, then `delete` old. A reference is opaque text of any length: the actor row holds it in an unbounded `text` column (#115), so a vault path of any size is stored on SQLite and PostgreSQL alike. A reference must be text every database keeps: no NUL, which PostgreSQL stores in no text, and no lone surrogate, which no database stores. The engine checks what `put` returns, before it notes the reference anywhere (#158). For one with either it calls your `delete` with that reference, so `delete` has to take whatever `put` returned, and fails the allotment or the rotation with `SecretReferenceNotKept`, an error that is no refusal: the provider has minted the key by then, and the command's reference stays held with nothing noted. Over REST it is HTTP 500 with a problem (`code: secret_reference_not_kept`), where an error your store raises itself is a 500 with no body a caller can read. What follows depends on the payment provider, and the error's text, which is the problem's `detail`, says which. Batteries replays the key to a repeat, so the same `operation_ref` finishes once `put` returns text. A payment clearinghouse (an engine in its `work` role) handed the key over once, so the key is lost and no repeat of that reference finishes: once `put` returns text, the tenant's admin revokes the allocation at the clearinghouse and the engine allots again under a new `operation_ref`, or, for a rotation, the engine rotates again under a new one. Until that rotation the actor cannot pay, since the key the engine holds is ended at the clearinghouse. If that `delete` raises, its error is the command's answer and the copy stays in your store |
| `SelectionPolicy` | Pure and fast: order candidates, don't call the network. The engine applies `max_attempts` and [the failover rule](../contracts/engine.md#behavior-the-contract-fixes). On a paid job it then moves the runners whose price the signer does not take (no rate, or a unit or currency it does not pay) after the rest, keeping your order within each part. A free runner, with a price of `0`, is not moved: it stays with the runners the job pays. The engine hands you every runner for the app, those advertising zero capacity included, and tries what you return in your order (#114, C17): order them last, as `MostCapacityFirst` does, or leave them out to drop them. Returning no runner fails the job `no_offering`. One case is decided before you are asked: when every runner advertises zero capacity and the job pays, the runners it would sign a payment for are left out, and with none left the job fails `no_capacity` ([contract](../contracts/discovery.md#advertised-capacity)) |
| `DiscoverySource` | Return a tuple or a list of contract `Runner`s. Raising keeps the last good snapshot (`discovery_error` in health, as a code; the text is logged). So does returning anything else, a list with one item in it that is no `Runner` included: that refresh fails with `invalid_answer` ([contract](../contracts/discovery.md#what-the-engine-reads), `tests/unit/test_supplied_discovery_source.py`). Each runner is held to four rules of the built-in reader, by the reader's own functions: every text field is valid Unicode text with no control character (an optional field may hold a tab or a line break); `url`, and `orchestrator_url` when you set it, is a URL the engine can call (`http` or `https`, an ASCII host, so a host that is not ASCII goes by its IDNA name, no userinfo, query or fragment); `openapi_url`, when you set it, is an absolute `http` or `https` URL a client can fetch (no userinfo, no space; a query is allowed); and `app` is 1 to 200 characters. The engine skips a runner that breaks one, logs `discovery.inventory_skipped` and keeps the rest; when it kept none of the runners you returned, the refresh fails with `invalid_answer` and the last good snapshot stays. `observed_at` is not checked: leave it out and the catalog times the rate by the poll. `orchestrator_url` need not share the runner URL's origin ([contract](../contracts/discovery.md#the-rules-hold-for-any-source), `tests/unit/test_supplied_runner_rules.py`, `tests/unit/test_runner_text.py`) |
| `CredentialResolver` (implemented by `PaymentsService` unless you supply `credentials=`) | Return a `PaymentKey` with the signer bearer and the allocation that bearer spends, or raise `NotProvisioned` for an actor with no allocation. A `token` of `None` makes the call unpaid; `PaymentsService` never returns one, since no job runs without an allocation |
| `RunnerTransport` | Await **`on_signed(payment)`** for each session the signer signs, before the paid request goes out: the engine stores the evidence there, so a cancel or crash mid-request keeps the charge attributed (D42). `payment` is a `PaymentReport`: the challenge's `manifest_id`, the provider's own **`payment_session_id`**, which is how the job's charges are found (D88), and `seq`, the session's place in the call from 0. Without the id the job runs and its cost is `uncertain`. Return, or raise `RunnerCallError` with, an accurate **`payment_sent`** and **`payments`**: one report per session, in order, with how many signings the signer `answered` and how many went `unanswered` (no usable answer, or any 5xx: each may be a charge). A count you leave out is not said, and is not 0: with neither, the session is `paid` with unknown counts. Report a session the signer refused with both as 0; with one of them left out and nothing answered it is `unknown`. When the callback has `ended`, call it with the same reports once nothing more will be signed, on a cancel too. Failover, `uncertain` and cost attribution all depend on them; a session reported through `on_signed` keeps the attempt paid even if the error says otherwise. When the callback has `remember` and `refused` (the engine's recorder does), await `remember(payment)` before asking the signer and sign nothing if it raises, and await `refused(payment)` when the signer refuses (D54). Use `payment_refused` only for orchestrator-specific refusals before payment. Set `reason` on a `payment` refusal (`not_authorized`, `allowance_exhausted`, `signer_unavailable`, D58) and write `message` in your own words: it reaches builders, so it must not quote the signer's URL or body. Report `content_type` (on the reply, and on a stream) as text a response header can hold: the header's bytes read as Latin-1, with no control character but a tab. The engine answers and stores any other value as `application/octet-stream` ([contract](../contracts/engine.md#rest-d37), `tests/unit/test_runner_content_type.py`) |
| `StreamingRunnerTransport` | `open` returns once the runner answered (status, content type), with `payment_sent` already known. `payments` goes on counting renewals, and is final once `aclose` returned. The stream has `released`: `True` once the orchestrator released the session that pays for it, `False` for a stream that renews nothing. The engine reads it after `aclose`, so it stays `True` then. It must give up after `request.first_byte_timeout_s` and raise `RunnerCallError("timeout")` once a connection exists, or `RunnerCallError("not_connected")` when that deadline fires before any connection exists (or `payment` / `signer_unavailable` when the deadline lands on signer identity, before the runner is asked) with the payment evidence so far; the engine stops an `open` that runs `LPB_STREAM_OPEN_GRACE_S` (default 5 s) longer and treats it as paid (D35). Iteration raises `RunnerCallError` mid-stream; `aclose` closes the connection and stops any ongoing funding, and may be called more than once (`tests/unit/test_stream_deadlines.py`) |
| `BoundedRunnerTransport` | `call_bounded` is `call` for an answer nobody waits for: the same request, payment, `on_signed` and errors, bounded by `request.timeout_s`. Read the answer in pieces and never hold more than `max_bytes` of it. Return `size_bytes` and `sha256` of the whole answer; `content` is all of it when it is at most `max_bytes` and empty when it is longer, and `data` is `None`. The engine stores `content` as the job's result when `size_bytes` is within the limit, and trusts both numbers (`tests/unit/test_async_reply_bound.py`) |
| `AllocationManager` | Every money-moving call honors its `idempotency_key`. A replay returns the original result. `create_key_for_grant` and `top_up_allocation` refuse an amount larger than the grant's unallocated balance, and a call that names an unknown grant, with a `ProviderError` (a 4xx: 409, 404): the engine passes the refusal on and computes no balance itself. `read_grant` and `grant_balances` return each grant as a `TenantGrant` (the tenant's id is the grant's id) with what is left to allot, what its allocations have spent and what they still hold unspent (each allocation's amount less what it spent, never below zero for one), and `set_grant_status` sets `active` or `paused`; the tenant desk calls the three on the grants manager (#165). `create_grant` stores `metadata` with the grant and `list_grants` returns it, every page; `grant_page(cursor)` returns one page, oldest first, and a cursor that goes on from it: the engine finds a grant it created by its `lpb_operation` tag, resuming the search from a recorded cursor (D57, Q5). An answer you cannot read is an error (`ProviderError` with a status that is not a 4xx, or `ProviderUnavailable`), never an empty list or page: a resumed grant create that reads "no grants" creates a second one (#114, C21). A `grant_page` that returns the cursor it was given fails the resumed search with a `ProviderError`; your own `list_grants` loop needs the same check. The engine keeps a new key's `allocation_id` and `api_key_id`, and a new grant's `id` as its tenant's id, in 200-character columns: return ids of at most 200 characters, with no NUL and no lone surrogate. A new grant's id is also one path segment, since the routes that act on a tenant's grant name it by that id in their path: no `/`, `\`, `?`, `#`, `%` or control character, not `.` or `..`, not empty, and no white space around it. The engine refuses a key or a grant with any other id as a `ProviderError`, before it stores anything, although your provider has applied the command (#158). It checks the grant it takes, a new one or the one a resumed search finds by its tag: `grant_page` returns every grant of a page as your provider names it, and an error there for one grant's id fails the search at that page on every resume |
| `UsageSource` | Opaque cursor. Raise `CursorMismatch` on a rejected cursor so the worker resyncs. Rows are immutable per `id`. An item you cannot read as a `UsageRow` goes in `UsagePage.set_aside` (build it with `contracts.costs.set_aside_record`; its reason is one of `SetAsideReason`, and `unreadable_row` when no other fits), not in an exception: raising fails the page on every pass, so the cursor never moves. The worker itself sets aside a `UsageRow` whose text the store cannot keep (#114, C13), and one whose fee is longer than 64 characters when its digits are written out with no exponent (#158): give a fee as a plain decimal, as Batteries does. A page whose `next_cursor` is the cursor it was asked with, or one the sync was at earlier in the pass (A, B, A; #158), fails the sync (`invalid_answer`): following it would never end (#114, C21) |
| `EngineStore` | Pass the store suite (`tests/store/`). Never weaken `operation_ref` uniqueness or the before-call attempt write. `create_job` compares fingerprints on a duplicate (`OperationConflict`), and with `retry_of` supersedes that failed job by a compare-and-set in the same transaction as the insert; `job_by_operation_ref` returns only the job not superseded (D57). The operation ledger (`OperationRepo`, D57) stores one record per caller scope and `operation_ref` under a unique constraint: `begin_operation` writes nothing and returns the holder when the reference is held, and every later write (`resume_operation`, `remember_operation`, `complete_operation`, `abandon_operation`) is a compare-and-set on the record's `fencing_token` that returns `False` once another run took it over. Keep ledger records: no retention purge. `insert_access_key` and `rotate_access_key` take the `done` ledger record of the command and write it in the same transaction as the key, writing nothing and returning `False` when that reference is held; a `KeyRepo` supplied apart from the store (`ApiKeys(store=...)`) therefore keeps the ledger records of key commands too, and answers `get_operation` for them. `finish_attempt` and `record_payment_evidence` may run more than once for one attempt: add sessions not stored yet, move a stored session's `payment_state` on unless it is `paid` (final), never clear `payment_sent`, the provider's id of a session or its counts of signings, once they are there (D54, D88). `finish_job` and `finish_job_with_result` take `attempts` and store their sessions with the job's end, in one transaction, and open the job's cost. `CostRepo` has `settle_waited`, `first_open_cost` and `jobs_for_projection`. Its `save_projection` returns the cost now stored, and the store gives a final one its label: `observed` the first time, `corrected` once its content differs. It never writes over a cost computed from newer evidence, and of two first saves at once it keeps one and fails neither. `list_jobs`, `list_sessions` and `recent_with_projections` list newest first by `(created_at, id)` and take `after`, the id a page continues after: answer what follows it in the same scope, and raise `InvalidCursor` when the scope holds no such item. Without `after` the first page works and the next one is a 500. `maintenance` may be `None`: the engine then purges nothing and reports no schema revision |
| `AllocationCostSnapshot` (optional, on the store's cost snapshot) | `attempt_allocations(tenant_id, actor_id)` returns the allocation each attempt recorded, keyed by job id and attempt number, for the actor's jobs (the application's when `actor_id` is `None`), read in the same snapshot as the other cost reads. Leave out attempts that record no allocation. Without it, reconciliation counts every attempt of the actor against the current allocation and knows no earlier one (#115, C9; `tests/store/test_attempt_allocations.py`) |
| `UsageOnceRepo` (optional, on the store) | `set_usage_once(job_id, usage)` is one statement that stores the usage only where the job has none and is `succeeded`, and returns whether it stored it; `False` writes nothing. "None" is however your store holds a job without usage (the SQL store holds a JSON `null`). Keep `set_usage` as it is: the engine calls it only for a store without this protocol (#115, C20; `tests/store/test_usage_once.py`) |
| `ActorCommandRepo` (optional, on the store) | One statement per call. `set_actor_status` writes `status` and `updated_at`; `set_actor_key` writes `api_key_id`, `secret_ref`, `credential_custody` (a keyword the engine always passes: who holds the key, #166) and `updated_at`; neither writes any other column. Write only where the actor still holds the given `allocation_id` and is not `revoked` (and, with `only_from`, has that status), and return the actor as stored after the write, or `None` with nothing written. The condition belongs in the write itself: a read followed by a write is what the engine already does for a store without this protocol, and it leaves two commands on one actor able to overwrite each other (#115, C4; `tests/store/test_actor_commands.py`) |
| `ActorCommandRepo`: two rotations, and allotment (#115, C4) | `set_actor_key` takes one more argument, `only_from`, the key the rotation began from: write only where the stored `api_key_id` is that key or already the new one, so two rotations never undo each other. `allot_actor(actor, replacing=...)` writes the whole row of a newly allotted actor and returns whether it did: with `replacing=None`, insert only where the actor has no row; otherwise replace only the row that is `revoked` and holds the allocation `replacing`. Implement all three writes or none: the engine uses them only together |

**A `SecretStore` returns a new reference for every `put`** (#158): one that no earlier `put` returned,
for the same name too, and whether or not the earlier secret was deleted since. The engine deletes a
secret by its reference, so a vault that keeps one path for an actor is not supported: name a new
path, or one version of the secret, in each reference
([contract](../contracts/payments.md#allotment)). The check is `new_reference_for_every_put` in
`tests/unit/test_adapter_edges.py`, which runs over the built-in stores and over
`AuditedVaultSecretStore`; copy it to test a store of your own.

## Testing your implementation

- **Unit test** it against the protocol with the shipped fakes: `livepeer_builder.testing` provides
  `FixedClock`, `ScriptedTransport`, `ScriptedStreamTransport` (with `StreamScript` for chunks,
  pauses, mid-stream errors and slow opens), `FakeAllocationManager` (which holds grants and refuses
  as Batteries does: `add_grant(id)` gives it a tenant's grant), `FakeUsageSource` (whose `tenant_page`
  returns one tenant's rows, by `grant_of`, a map from an allocation to its grant) and
  `MemorySecretStore`.
- **Wire it** into `BuilderEngine.create(settings, supply=EngineSupply(...))` with an in-memory SQLite
  store, as `examples/embedded` does.
- **A replacement store** must pass `tests/store/test_contract.py` and `test_durability.py`.

## What's coming

| Interface | Status |
| --- | --- |
| `ServiceCredentialAuthenticator` (trusted backend with `actors.assert`) | Defined in [access.md](../contracts/access.md#service-mode); not built, and not in M5 (D91, T7, [#362](https://github.com/NE-Build-Track/livepeer-builder-core/issues/362)) |
| `EventFeed` | [Built](../contracts/events.md) over the engine's own log (ISS-46); supply `EngineSupply.events` to replace it. A supplied store offers the log with the optional `EventRepo` |
| `SessionManager` | [Built](../contracts/engine.md#persistent-sessions) as `SessionService` (ISS-27) when the store keeps sessions (`SessionRepo`) and the transport reserves (`ReservationTransport`); supply `EngineSupply.sessions` to replace it |
| `UsageMeter` (engine-side usage measurement) | A later extension; today usage is app-reported |
