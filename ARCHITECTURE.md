# Architecture

The engine sits between enterprise applications and existing Livepeer network and payment
components. It answers **what the network did and what it cost**; applications keep **who the
customer is and what they are charged**.

```mermaid
flowchart TB
    App["Enterprise application<br/>(imports the engine, or calls the service)"]
    subgraph Engine["livepeer-builder"]
        HTTP["http, mcp_server (REST and MCP, the [server] and [mcp] extras)"]
        RT["runtime: BuilderEngine wiring"]
        SVC["services: policy, keys, discovery, jobs, sessions, payments, costs, events"]
        PROV["protocols (providers)"]
        AD["adapters: SDK, Batteries, clearinghouse, auth, secrets"]
        ST["store: SQLite / PostgreSQL"]
    end
    Disc["livepeer/node livepeer-discovery<br/>(GET /discovery)"]
    SDK["livepeer-gateway (PyPI)"]
    Signer["livepeer/node signer"]
    Bat["clearinghouse-batteries"]
    CH["A clearinghouse's engine<br/>(LPB_ROLE=clearinghouse)"]
    Orch["Orchestrators + Live Runners (on the network)"]
    App --> HTTP --> RT
    App -->|"in-process"| RT
    RT --> SVC --> PROV
    AD -.implements.-> PROV
    ST -.implements.-> PROV
    AD --> SDK --> Signer -->|"webhook"| Bat
    SDK --> Orch
    AD -->|"LPB_DISCOVERY_URL: GET /discovery"| Disc -->|"GET /discovery, trusted TLS"| Orch
    AD -->|"both: management API, /v1/usage"| Bat
    AD -->|"work: /v1/clearinghouse/*"| CH -->|"management API, /v1/usage"| Bat
```

Diagrams for the components, the deployment topologies and the key flows (authentication, allotment, a paid
job with failover, a background job, payment through a clearinghouse, MCP, cost sync, reconciliation,
recovery) are in
[docs/design-docs/architecture-diagrams.md](docs/design-docs/architecture-diagrams.md), which begins with
what to read for which question. The data model is generated into
[docs/generated/db-schema.md](docs/generated/db-schema.md#the-data-model-in-brief). Class and
sequence diagrams of the interfaces and of the REST service are in
[docs/design-docs/interfaces-and-http-servers.md](docs/design-docs/interfaces-and-http-servers.md).

## Layers

Code depends only "forward" through these layers. `tests/structure/test_layers.py` enforces every
edge and prints how to fix a violation.

| Layer | Package | May import |
| --- | --- | --- |
| Utils | `utils.py` | nothing internal |
| Types | `contracts/` | nothing internal |
| Errors | `errors.py` | contracts |
| Problems | `problems.py`: how an error answers a caller, an RFC 9457 problem, the same on every adapter (ISS-29, ISS-30) | contracts, errors |
| Providers | `protocols/` | contracts, errors |
| Facade | `api.py` (`ActorApi`, `WorkApi`, `ClearinghouseApi`, `EngineApi`) | contracts, errors, protocols |
| Config | `config.py` | contracts, errors |
| Service | `services/` | contracts, errors, protocols, config, utils |
| Repo | `store/` | contracts, errors, protocols, config, utils |
| Adapters | `adapters/` | contracts, errors, protocols, config, utils |
| App wiring | `runtime/` (`assembly.py` builds the parts, `engine.py` runs them) | everything above but problems |
| Test doubles | `testing/` (`make_engine` builds a real engine) | everything `runtime/` may, plus runtime |
| UI | `http/` (`server.py` is the stock server's composition root and the only module that imports uvicorn; the routes are [two sets](#the-two-halves)) | runtime, api, contracts, errors, problems, config, mcp_server |
| MCP | `mcp_server/` (the `[mcp]` extra): the MCP tools, over the facade like `http/`, mounted from `http/mcp.py` | api, contracts, errors, problems, config |
| Entry points | `cli.py`, `docs_gen.py`, `docs_diagrams.py`, `__init__.py` | anything |

Services never touch a database, SDK or HTTP client directly: they receive protocol implementations
from the runtime. That is what lets an enterprise replace authentication, policy, secret storage,
discovery or transport **without patching core**.

`BuilderEngine` (and `FakeEngine`, for `ActorApi`) satisfies the facade Protocols structurally; mypy checks it through
`create_app(engine: EngineApi)` and `tests/structure/test_conformance.py`. The CLI, the stock
server import only the public API
(`tests/structure/test_public_api.py`). Importing the root or `api` loads no heavy dependency
(`test_import_weight.py`), and no module may import a DI container (`test_layers.py`).

## The two halves

The engine is one program with two halves, which meet at five payment ports (D84,
[guide](docs/design-docs/m4-guides/iss-31-payment-configurations.md#the-engines-two-halves)). The halves
live in `http/` and `services/`. Every module of the two is one half's or shared.

| | Work half | Clearinghouse half | Shared |
| --- | --- | --- | --- |
| Does | Network capabilities, runner choice, the runner call, streaming, job records, the cost of each job | Tenants, grants, allocations, payment keys, a tenant's access keys and usage, the runner list it publishes | Access, the operation ledger, health |
| Routes | `http/work.py` (`mount_work_routes`): `/v1/offerings`, `/v1/runners`, `/v1/jobs`, `/v1/costs`, `/v1/allowance`, `/v1/events`, `/v1/sessions`, and the engine's own access keys under `/v1/keys` | `http/clearinghouse.py` (`mount_clearinghouse_routes`): everything under `/v1/clearinghouse`, in groups that also mount by themselves: a tenant's own routes, which name no tenant and take it from a tenant admin's or an auditor's credential (`mount_tenant_routes`, as amended on 19 November 2026), the same routes under `/v1/clearinghouse/tenants/{tenant_id}` for the clearinghouse admin (`mount_named_tenant_routes`), the runner list at `/v1/clearinghouse/discovery` (`mount_runner_list_routes`, #166), and what only a clearinghouse admin does (`mount_clearinghouse_admin_routes`, #165), with the wallet report at `/v1/clearinghouse/wallet` (#167) | `http/app.py` (`shared_app`: the lifecycle, the error answers, the request limit, `/livez` and `/readyz`), `http/auth.py`, and `http/listeners.py`: which role and which listener serve which group of routes, which credentials a listener takes, and which role hands allocation keys to the caller (#167, #169). `http/query_names.py`: every route of either set, and health, refuses a query name it does not declare (`EngineRoute`, #158) |
| Facade | `WorkApi` | `ClearinghouseApi` | `EngineApi` is both |
| Services | `admission`, `async_held`, `async_jobs`, `cost_classes`, `cost_schedule`, `cost_window`, `costs`, `discovery`, `dispatch`, `events`, `evidence`, `failover`, `failure_codes`, `job_runners`, `jobs`, `operations`, `reconciliation`, `redaction`, `request_identity`, `reserved`, `results`, `session_live`, `session_opening`, `sessions`, `streams`, `usage_intake`, `usage_reports` | `actor_writes`, `allocation_delivery`, `allocation_read`, `grants`, `payment_key_records`, `payment_keys`, `payments`, `runner_list`, `tenant_usage`, `tenants`, `wallet` | `arguments`, `keys`, `ledger`, `ownership`, `paging`, `policy`, `sightings` |

Each set is one function that adds its routes to an app, so a deployment can serve one half. The
engine's role chooses (`LPB_ROLE`, #169), and `create_app` mounts the routes of that role:

| `LPB_ROLE` | Serves | Allocation keys | The payment ports reach | Signs | Starts |
| --- | --- | --- | --- | --- | --- |
| `both`, the default | Both halves' routes: self-hosted payments | Stored by the engine, for its own jobs | Batteries and its signer | At its signer | Everything |
| `work` | The work half's routes | Handed over by its clearinghouse, and stored by the engine | A payment clearinghouse, for allocations, the allowance and usage (`runtime/payment_defaults.py`) | At the clearinghouse's published signer | Everything; it is nobody's clearinghouse (`runtime/assembly.py`) |
| `clearinghouse` | The clearinghouse half's routes, on a public and a private listener | Handed to the caller once; none stored (`http/listeners.py`) | Batteries | Nothing | Discovery alone: it runs no jobs (`runtime/engine.py`, `services/admission.py`) |

The role decides in four places: the settings check that the other settings agree with
it (`config.py`), `payment_defaults` chooses the adapters, `assemble` leaves out what the role does not
offer and asks for the secret store only where keys are stored, and the listener table mounts its routes
and says who keeps the keys. What each role needs and refuses is in
[RELIABILITY.md](docs/RELIABILITY.md#roles).

The work half reaches payments through five ports and nothing else: signing inside `RunnerTransport`,
`CredentialResolver`, `AllocationManager`, `AllowanceReader` and `UsageSource`. An enterprise that uses a
payment clearinghouse runs the work half alone (#168): `AllocationManager`, `AllowanceReader` and
`UsageSource` point at the clearinghouse, `CredentialResolver` returns the payment keys the clearinghouse
handed to the enterprise's own engine, and signing goes to the clearinghouse's signer directly.
`tests/structure/test_two_halves.py` enforces the seam and prints how to fix a violation: no module of
one half imports the other, a work module names no payment protocol but the five ports, every protocol
is classified, and each set of routes is typed against its own half of the facade. It states the rule
for each role too (#169): every group of routes a role serves is of that role's half, the role alone
chooses what is behind the five ports, and the adapters of the `work` role import nothing of Batteries.

## Providers

Cross-cutting concerns enter only through `livepeer_builder.protocols`:

| Protocol | Default implementation | Replace it to… |
| --- | --- | --- |
| `Authenticator` | `ApiKeyAuthenticator`, and `JwtBearerAuthenticator` with `LPB_AUTH=jwt` (D45), in an `AuthenticatorChain` | use SSO, mTLS, another token scheme |
| `AccessPolicy` | `DefaultPolicy` (permissions + ownership) | add teams, org admins, RBAC |
| `SecretStore` | `RoutingSecretStore` (settings + Fernet-encrypted DB) | use Vault or a cloud secret manager |
| `DiscoverySource` | `HttpDiscoverySource` (`LPB_DISCOVERY_URL`, required to start) | read another service that serves the same contract, by wrapping the source through `decorate` ([contract](docs/contracts/discovery.md)) |
| `SelectionPolicy` | `MostCapacityFirst` | rank by price or latency |
| `RunnerTransport` | `SdkRunnerTransport` | add another network transport |
| `AllocationManager`, `UsageSource` | `BatteriesClient`, `BatteriesUsageSource`; in the `work` role `ClearinghouseAllocations`, `ClearinghouseUsage` | use another payment provider |
| `EngineStore` (+ repos) | `SqlStore` | — (one store; two databases) |
| `TenantUsageSource`, `DiscoveryDocumentSource` (optional, #166) | `BatteriesUsageSource`, `HttpDiscoverySource` | read one tenant's usage, or hold the discovery document a clearinghouse serves. A supplied part without one runs without what it serves |
| `EscrowSource`, `SignerProbe` (optional, #167) | `BatteriesClient`, and in the `clearinghouse` role `IdentityOnlyTransport` (`SdkRunnerTransport` in `both`) | report the wallet's deposit and reserve as the payment provider has confirmed them, and ask whether the signer answers: what the wallet report reads. A supplied part without one means no wallet report |
| `EventFeed`, `SessionManager` | `StoreEventFeed` over the engine's event log (ISS-46), `SessionService` (ISS-27). A 501 placeholder (`services/reserved.py`) only for an engine that runs no jobs, or whose supplied store or transport cannot keep events or sessions | supply `EngineSupply.events` or `EngineSupply.sessions` |

How to replace each default with an enterprise implementation, with class diagrams and runnable
examples, is in [docs/design-docs/extending-the-engine.md](docs/design-docs/extending-the-engine.md).

## Third-party boundaries

Each third-party package is confined to one module so a dependency change has one blast radius
(enforced by `tests/structure/test_layers.py`):

| Package | Only in |
| --- | --- |
| `livepeer_gateway` | `adapters/sdk.py`, `adapters/runner_call.py`, `adapters/payment_events.py`, `adapters/signer_failures.py`, `adapters/signer_state.py` |
| `aiohttp` | `adapters/runner_call.py`, `adapters/payment_events.py`, `adapters/signer_failures.py`, `adapters/reservation.py`, `adapters/session_keepalive.py` |
| `yarl` | `contracts/discovery.py` (the one rule for a URL the engine can call, which the discovery reader and the discovery service both ask, #158), `adapters/runner_address.py` |
| `publicsuffixlist` | `adapters/runner_address.py` (a host's root domain, #366) |
| `httpx` | `adapters/batteries.py`, `adapters/jwt.py`, `adapters/sdk.py`, `adapters/clearinghouse_wire.py` (the one module that calls a payment clearinghouse's routes, #168) and `adapters/payment_probes.py` (`lpb payments check`, GET requests only). `adapters/batteries_usage_rows.py`, which reads one Batteries usage item, and `adapters/clearinghouse.py`, the remote adapters, with `adapters/clearinghouse_tenant.py`, which holds them to the engine's own tenant (#165), hold no client |
| `jwt` (PyJWT) | `adapters/jwt.py` |
| `cryptography` | `adapters/secrets.py` |
| `sqlalchemy`, `alembic`, `aiosqlite`, `asyncpg` | `store/` |
| `fastapi`, `starlette` | `http/` |
| `uvicorn` | `http/server.py` |
| `mcp`, `mcp_types` | `mcp_server/` |
| DI containers (`dishka`, `dependency_injector`, `injector`, …) | nowhere (decision 1) |

## Domains

| Domain | Service | Contract doc |
| --- | --- | --- |
| Access | `services/policy.py`, `services/keys.py`, `adapters/auth.py` | [access](docs/contracts/access.md) |
| Discovery | `services/discovery.py`; `services/runner_list.py` (the list a clearinghouse serves) | [engine](docs/contracts/engine.md#discovery), [discovery](docs/contracts/discovery.md#the-clearinghouses-runner-list) |
| Jobs | `services/jobs.py`, `services/dispatch.py` (the paid call), `services/job_runners.py` (who could run a job, and what a queued job is asked first), `services/async_jobs.py` (the worker that runs queued async jobs), `services/async_held.py` (a job the worker holds, and the end it owes it), `services/admission.py` (the limits, and the gate an async job passes before its claim); `store/job_queue.py` (the queue, a queued job's request and a stored result); `http/job_handles.py` (an async job's submit answer, result and cancel) | [engine](docs/contracts/engine.md), [async jobs](docs/contracts/engine.md#async-jobs) |
| Payments | `services/payments.py`, `services/payment_keys.py` (keeping the key a command gets back, and recording who holds it), `services/allocation_delivery.py` (handing a key to an enterprise's engine in place of storing it), `services/tenants.py` (the tenant desk: onboarding, a tenant's grant and status), `services/tenant_usage.py` (a tenant's payment records), `services/grants.py` (the provider's idempotency keys and grant tag) | [payments](docs/contracts/payments.md) |
| Costs | `services/costs.py` | [payments](docs/contracts/payments.md#cost-classification) |
| Events, sessions | `services/events.py` (the feed over the event log); `services/sessions.py`, `services/session_opening.py`, `services/session_live.py`, `services/redaction.py`, `http/sessions.py`, `http/session_relay.py`; `services/reserved.py` (the 501 placeholders) | [events](docs/contracts/events.md), [engine](docs/contracts/engine.md#persistent-sessions) |
| Persistence | `store/` | [persistence](docs/contracts/persistence.md) |

## Integration modes

- **Imported:** `engine = await BuilderEngine.create(settings, supply=..., decorate=...)`, typed as
  `ActorApi` where it only runs jobs; the application authenticates its own users and passes an
  `ActorContext`. The `AccessPolicy` still applies. Walkthrough:
  [docs/guides/embedded-mode.md](docs/guides/embedded-mode.md).
- **Service:** `lpb serve` runs the same engine behind REST, with the routes of its role. Requests are authenticated by the
  authenticator chain. Admin routes need an admin credential: every clearinghouse route, and in the
  work set the key routes, reconciliation and cost sync. A clearinghouse admin is an admin of every
  tenant and a tenant admin of its own ([access](docs/contracts/access.md#defaultpolicy)). A customized service calls
  `livepeer_builder.http.server.serve` (or `build_app`, to mount it elsewhere) with its own parts
  and routes: [extending-the-engine.md](docs/design-docs/extending-the-engine.md#service-mode).

Both modes run the same release and the same code paths.
