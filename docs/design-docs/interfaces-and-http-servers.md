# Interfaces and the HTTP servers

Class and sequence diagrams of the engine's interfaces and of the REST service (`lpb serve`, `http/`).
Every box and message is a real class, method, route or setting, so each diagram leads to the code.
The discovery inventory is not served by a package in this repository
([contract](../contracts/discovery.md)).

This document is for reviewing the shapes. Other documents cover the rest:
- the flows between components (authentication, allotment, a paid job with failover, cost sync,
  reconciliation, recovery): [architecture-diagrams.md](architecture-diagrams.md);
- every interface's full method list, generated from the code: [generated/interfaces.md](../generated/interfaces.md);
- how to replace a default, with runnable examples: [extending-the-engine.md](extending-the-engine.md).

**Notation.** `<<interface>>` is a `typing.Protocol`. Implementations match it structurally and never
inherit from it, so `..|>` means "satisfies", checked by mypy and `tests/structure/test_conformance.py`.
`-->` means "holds", `..>` means "calls", `X?` is optional and `X[]` a sequence. A box that ends in `_py` is a
module of `http/`. `tests/structure/test_diagrams.py` fails when a class or module drawn here no longer matches the
code; the sequence diagrams have no such check.

## The two kinds of interface

The engine has two sets of interfaces, and they point in opposite directions:

| Set | Module | Who implements it | Who calls it |
| --- | --- | --- | --- |
| What the engine **offers** | `api.py` (`ActorApi`, `WorkApi`, `ClearinghouseApi`, `EngineApi`) | `BuilderEngine` (and `FakeEngine` for `ActorApi`) | applications in-process, and `http/` |
| What the engine **needs** | `protocols/` (ports) | adapters, the store, or the enterprise | services only |

```mermaid
classDiagram
    direction LR
    class EngineApi {
        <<interface>>
        api.py
    }
    class BuilderEngine {
        runtime/engine.py
    }
    class Services {
        DiscoveryService
        JobService
        PaymentsService
        CostService
        KeyService
    }
    class Ports {
        <<interface>>
        protocols/
    }
    class Adapters {
        adapters/ and store/
    }
    class RestService {
        http/create_app
    }
    class Application {
        imported mode
    }
    Application ..> EngineApi : calls
    RestService ..> EngineApi : calls
    BuilderEngine ..|> EngineApi
    BuilderEngine --> Services : holds
    Services ..> Ports : call only
    Adapters ..|> Ports
```

## What the engine offers: the facade

`api.py` splits the engine into its two halves (D84). An application that only runs jobs types against
`ActorApi`. `WorkApi` is the work half: the actor API, and the engine's own access keys, reconciliation
and cost sync. `ClearinghouseApi` is the clearinghouse half: tenants and their grants, allotment and top-ups. In
`http/` each set of routes is typed against its half, and `create_app` against `EngineApi`, which is both. Optional capabilities are `X?` members decided once at construction:
`jobs.streaming` (the transport can stream), `keys` (engine API keys are on), `payments.tenants`
(the tenant desk is on), `payments.usage` (the usage source reads one tenant's records), `payments.wallet`
(the grants manager reports the escrow and the transport can ask the signer) and `runner_list` (the
discovery source holds the document it read). Callers check for `None`; nothing probes with `hasattr`.

```mermaid
classDiagram
    direction TB
    class ActorApi {
        <<interface>>
        +jobs JobsApi
        +costs CostsApi
        +discovery DiscoveryApi
        +payments AllowanceApi
        +events EventFeed
        +sessions SessionManager
        +async whoami(actor) Me
        +health() EngineHealth
        +async start() None
        +async stop() None
    }
    class WorkApi {
        <<interface>>
        +costs EngineCostsApi
        +keys KeysApi?
        +authenticator Authenticator
    }
    class ClearinghouseApi {
        <<interface>>
        +payments PaymentsAdminApi
        +keys KeysApi?
        +runner_list RunnerListApi?
        +authenticator Authenticator
        +async whoami(actor) Me
        +health() EngineHealth
        +async start() None
        +async stop() None
    }
    class EngineApi {
        <<interface>>
        +payments PaymentsApi
        +role Role
    }
    class JobsApi {
        <<interface>>
        +async run(actor, request) JobResult
        +async submit(actor, request) Job
        +async get(actor, job_id) Job
        +async list_jobs(actor, limit, before, cursor) Job[]
        +async result(actor, job_id) JobResult
        +async cancel(actor, job_id) Job
        +async report_usage(actor, job_id, quantities) Job
        +streaming StreamingApi?
    }
    class StreamingApi {
        <<interface>>
        +async stream(actor, request) JobStreamApi
    }
    class JobStreamApi {
        <<interface>>
        +job Job
        +status_code int
        +headers (str, str)[]
        +content_type str
        +finished bool
        +async for chunk in it
        +async complete() None
        +async aclose() None
        +async disconnected() None
    }
    class DiscoveryApi {
        <<interface>>
        +offerings(app) Offering[]
        +runners(actor, app) Runner[]
        +candidates(app) Runner[]
    }
    class CostsApi {
        <<interface>>
        +async for_job(actor, job_id) JobCost
        +async summary(actor, start, end, actor_id) CostSummary
    }
    class CostsAdminApi {
        <<interface>>
        +async recent(actor, limit, cursor) JobCost[]
        +async reconcile(admin, tenant_id, actor_id, allocation_id) Reconciliation
        +async sync_now(admin) SyncReport
    }
    class AllowanceApi {
        <<interface>>
        +async allowance(actor, actor_id) Allowance
    }
    class PaymentsAdminApi {
        <<interface>>
        +async allot(admin, request) ActorAllocation
        +async allot_for_delivery(admin, request) DeliveredAllocation
        +async top_up(admin, tenant_id, actor_id, request) ActorAllocation
        +async set_status(admin, tenant_id, actor_id, status) ActorAllocation
        +async rotate_payment_key(admin, tenant_id, actor_id, operation_ref) ActorAllocation
        +async rotate_for_delivery(admin, tenant_id, actor_id, operation_ref) DeliveredAllocation
        +async revoke(admin, tenant_id, actor_id) ActorAllocation
        +async top_up_grant(admin, tenant_id, request) None
        +async list_actors(admin, tenant_id, ...) KnownActor[]
        +async get_actor(admin, tenant_id, actor_id) ActorAllocation
        +async get_allocation(admin, tenant_id, actor_id) AllocationRead
        +tenants TenantsApi?
        +usage TenantUsageApi?
        +wallet WalletApi?
    }
    class TenantsApi {
        <<interface>>
        +async onboard(admin, name, amount, operation_ref, admin_actor_id) OnboardedTenant
        +async list_tenants(admin) TenantGrant[]
        +async grant(admin, tenant_id) TenantGrant
        +async set_status(admin, tenant_id, status, operation_ref) TenantState
    }
    class KeysApi {
        <<interface>>
        +async issue(admin, kind, actor_id, tenant_id, permissions, label, operation_ref) IssuedKey
        +async list_keys(admin, tenant_id) AccessKey[]
        +async get(admin, key_id, tenant_id) AccessKey
        +async rotate(admin, key_id, label, operation_ref, tenant_id) IssuedKey
        +async revoke(admin, key_id, tenant_id) None
        +async bootstrap_admin(label) IssuedKey
    }
    class TenantUsageApi {
        <<interface>>
        +async page(reader, tenant_id, cursor, limit) UsagePage
    }
    class WalletApi {
        <<interface>>
        +async report(admin) WalletReport
    }
    class RunnerListApi {
        <<interface>>
        +document(reader) bytes?
    }
    class BuilderEngine
    class FakeEngine
    ActorApi <|-- WorkApi
    WorkApi <|-- EngineApi
    ClearinghouseApi <|-- EngineApi
    ActorApi --> JobsApi
    ActorApi --> CostsApi
    ActorApi --> DiscoveryApi
    ActorApi --> AllowanceApi
    JobsApi --> StreamingApi
    StreamingApi ..> JobStreamApi : returns
    WorkApi --> KeysApi
    WorkApi --> CostsAdminApi
    ClearinghouseApi --> PaymentsAdminApi
    ClearinghouseApi --> KeysApi
    ClearinghouseApi --> RunnerListApi
    PaymentsAdminApi --> TenantsApi
    PaymentsAdminApi --> TenantUsageApi
    PaymentsAdminApi --> WalletApi
    BuilderEngine ..|> EngineApi
    FakeEngine ..|> ActorApi
```

`EngineCostsApi` is `CostsApi` and `CostsAdminApi` together, and `PaymentsApi` is `AllowanceApi` and
`PaymentsAdminApi`.

Behind the facade, each member is one concrete service: `jobs` is `JobService` (with `Streaming` and
`JobStream`), `sessions` is `SessionService`, `events` is `StoreEventFeed`, `discovery` is `DiscoveryService`,
`payments` is `PaymentsService` (with `TenantDesk`, `TenantUsage` and `Wallet`), `costs` is `CostService`,
`keys` is `KeyService`, `runner_list` is `RunnerList`, and `authenticator` is `AuthenticatorChain` inside a
`SightingRecorder`, which notes the people an identity provider signs in (D48).

## What the engine needs: the ports

Services receive ports and call nothing else: no database, HTTP client or SDK. Each diagram below shows
the services of one concern, the ports they hold, and the default implementations. A service depends
on the narrowest port it needs; `JobService` holds a `JobRepo`, not the whole `EngineStore`.

### Access

```mermaid
classDiagram
    direction LR
    class Authenticator {
        <<interface>>
        +async authenticate(request) ActorContext?
        +challenge() str?
    }
    class AccessPolicy {
        <<interface>>
        +check(actor, operation, resource) None
    }
    class KeyRepo {
        <<interface>>
        +async insert_access_key(key, token_hash, operation) bool
        +async access_key_by_hash(token_hash) AccessKey?
        +async get_access_key(key_id) AccessKey?
        +async rotate_access_key(old_key_id, new_key, new_token_hash, revoked_at, operation) bool
        +async revoke_access_key(key_id, revoked_at) bool
        +async list_access_keys(tenant_id) AccessKey[]
        +async count_active_admin_keys() int
        +async get_operation(tenant_id, actor_id, operation_ref) OperationRecord?
    }
    class AuthenticatorChain {
        -authenticators Authenticator[]
        first ActorContext wins
        NotAuthenticated stops the chain
    }
    class SightingRecorder {
        records who an identity provider signed in
    }
    class JwtBearerAuthenticator {
        LPB_AUTH=jwt, tokens of one issuer
        -keys JwksCache
    }
    class ApiKeyAuthenticator {
        Bearer lpk_ only
        -store KeyRepo
        -realm str
    }
    class DefaultPolicy {
        clearinghouse_admin: any tenant
        tenant_admin: its own tenant
        auditor: reads in its own tenant
        others: permission, then ownership
    }
    class KeyService {
        +async issue(admin, ...) IssuedKey
        +async list_keys(admin, tenant_id) AccessKey[]
        +async get(admin, key_id, tenant_id) AccessKey
        +async rotate(admin, key_id, ...) IssuedKey
        +async revoke(admin, key_id, tenant_id) None
        +async bootstrap_admin(label) IssuedKey
    }
    class EnterpriseAuthenticator {
        yours, tried before API keys
    }
    Authenticator <|.. AuthenticatorChain
    Authenticator <|.. SightingRecorder
    Authenticator <|.. JwtBearerAuthenticator
    Authenticator <|.. ApiKeyAuthenticator
    Authenticator <|.. EnterpriseAuthenticator
    SightingRecorder --> AuthenticatorChain : wraps
    AuthenticatorChain o-- Authenticator : in order
    ApiKeyAuthenticator --> KeyRepo
    KeyService --> KeyRepo
    KeyService --> AccessPolicy
    AccessPolicy <|.. DefaultPolicy
```

Every service holds the same `AccessPolicy` and calls `check` before it reads or writes. A policy
refusal on another actor's record is reported as `NotFound`, so existence is not revealed.

### Discovery and runner transport

```mermaid
classDiagram
    direction LR
    class DiscoverySource {
        <<interface>>
        +async fetch() Runner[]
    }
    class SelectionPolicy {
        <<interface>>
        +order(candidates, request) Runner[]
    }
    class RunnerTransport {
        <<interface>>
        +async call(runner, request, credential, on_signed) RunnerReply
    }
    class StreamingRunnerTransport {
        <<interface>>
        +async open(runner, request, credential, on_signed) RunnerStream
    }
    class RunnerStream {
        <<interface>>
        +status_code int
        +headers (str, str)[]
        +content_type str
        +payments PaymentReport[]
        +payment_sent bool
        +released bool
        +async for chunk in it
        +async aclose() None
    }
    class DiscoveryService {
        -source DiscoverySource
        +snapshot DiscoverySnapshot
        +async refresh() DiscoverySnapshot
        +async run(stop) None
        +candidates(app) Runner[]
        +runners(actor, app) Runner[]
        +offerings(app) Offering[]
    }
    class JobService {
        -dispatcher Dispatcher
        -transport RunnerTransport
        -store JobRepo
        -admission AdmissionLimiter
        +streaming Streaming?
        +worker AsyncJobWorker
        +async run(actor, request) JobResult
        +async recover_interrupted() int
        +async close_streams() None
    }
    class Dispatcher {
        the paid call, one for every way a job runs
    }
    class Streaming {
        +async stream(actor, request) JobStream
    }
    class JobStream {
        owns RunnerStream, slot, attempt
    }
    class HttpDiscoverySource {
        GET LPB_DISCOVERY_URL
        reads the fields it stores
    }
    class MostCapacityFirst
    class SdkRunnerTransport {
        own paid call, SDK signer client, signer bearer lpg_
    }
    class SdkRunnerStream
    RunnerTransport <|-- StreamingRunnerTransport
    DiscoverySource <|.. HttpDiscoverySource
    SelectionPolicy <|.. MostCapacityFirst
    StreamingRunnerTransport <|.. SdkRunnerTransport
    RunnerStream <|.. SdkRunnerStream
    DiscoveryService --> DiscoverySource
    JobService --> Dispatcher
    JobService --> RunnerTransport : streams through it
    Dispatcher --> DiscoveryService : through JobRunners
    Dispatcher --> SelectionPolicy : through JobRunners
    Dispatcher --> RunnerTransport
    JobService --> Streaming : only if the transport has open
    Streaming ..> JobStream : returns
    JobStream --> RunnerStream
```

`JobService.streaming` exists only when the transport is a `StreamingRunnerTransport`; that is decided
once, in the constructor (D33). `on_signed` is the callback a transport calls each time the signer signs
a session, before the paid request goes out, so the evidence is stored first (D42).

### Payments and costs

```mermaid
classDiagram
    direction LR
    class CredentialResolver {
        <<interface>>
        +async credential(actor) PaymentKey
    }
    class AllowanceReader {
        <<interface>>
        +async allocation_for(tenant_id, actor_id) str?
        +async read_allowance(allocation_id) Allowance
    }
    class AllocationManager {
        <<interface>>
        +async create_key_for_grant(grant_id, name, amount, idempotency_key) NewAllocationKey
        +async create_key(allocation_id, name, idempotency_key) NewAllocationKey
        +async top_up_allocation(allocation_id, amount, idempotency_key) None
        +async top_up_grant(grant_id, amount, idempotency_key) None
        +async set_allocation_status(allocation_id, status) None
        +async revoke_allocation(allocation_id) None
        +async revoke_key(api_key_id) None
        +async read_allocation(allocation_id) Allowance
        +async list_grants() GrantRecord[]
        +async grant_page(cursor) GrantPage
        +async create_grant(name, amount, metadata) GrantRecord
        +async read_grant(grant_id) TenantGrant
        +async grant_balances() TenantGrant[]
        +async set_grant_status(grant_id, status) None
    }
    class UsageSource {
        <<interface>>
        +async page(cursor, limit) UsagePage
    }
    class SecretStore {
        <<interface>>
        +async put(name, secret) SecretRef
        +async get(ref) str
        +async delete(ref) None
    }
    class PaymentsService {
        -manager AllocationManager?
        -secrets SecretStore
        -store ActorRepo
        -allowances AllowanceReader?
        +tenants TenantDesk?
        +usage TenantUsage?
        +wallet Wallet?
    }
    class TenantDesk {
        -manager AllocationManager
        -keys KeyService?
    }
    class CostService {
        -store CostStore
        -worker CostSyncWorker?
        -allowances AllowanceReader
        +async for_job(actor, job_id) JobCost
        +async reconcile(admin, tenant_id, actor_id, allocation_id) Reconciliation
        +async sync_now(admin) SyncReport
        +async run(stop) None
    }
    class CostSyncWorker {
        -source UsageSource
        -store CostRepo
        +async sync_once() SyncReport
    }
    class BatteriesClient {
        engine token, or grants token for the tenant desk
    }
    class BatteriesUsageSource {
        GET /v1/usage
    }
    class ClearinghouseAllocations {
        LPB_ROLE=work, allots at the clearinghouse
    }
    class ClearinghouseAllowances
    class ClearinghouseUsage {
        GET /v1/clearinghouse/usage
    }
    class RoutingSecretStore
    class EncryptedDbSecretStore {
        Fernet, lpb_secrets
    }
    class JobService
    PaymentsService ..|> CredentialResolver
    PaymentsService ..|> AllowanceReader
    PaymentsService --> AllocationManager
    PaymentsService --> SecretStore
    PaymentsService --> TenantDesk
    PaymentsService --> AllowanceReader : one supplied, or its own records
    TenantDesk --> AllocationManager
    CostService --> CostSyncWorker
    CostService --> AllowanceReader : the PaymentsService
    CostSyncWorker --> UsageSource
    JobService --> Dispatcher
    Dispatcher --> CredentialResolver : through JobRunners
    AllocationManager <|.. BatteriesClient
    AllocationManager <|.. ClearinghouseAllocations
    AllowanceReader <|.. ClearinghouseAllowances
    UsageSource <|.. BatteriesUsageSource
    UsageSource <|.. ClearinghouseUsage
    SecretStore <|.. RoutingSecretStore
    RoutingSecretStore o-- EncryptedDbSecretStore
```

An engine in its `work` role gets the three `Clearinghouse…` adapters and nothing of Batteries
(`runtime/payment_defaults.py`); in the other two roles it is the reverse. No service knows which it has.

`CredentialResolver` and `AllowanceReader` are seams between services: `PaymentsService` implements
them, and the job service's `Dispatcher` (`services/dispatch.py`, which holds discovery, the transport,
selection and the credentials since ISS-26) and `CostService` hold only the port. A test, or an enterprise, can then give
the job service credentials without the payments service.

### Persistence

```mermaid
classDiagram
    direction TB
    class EngineStore {
        <<interface>>
        +maintenance StoreMaintenance?
        +async close() None
    }
    class ActorRepo {
        <<interface>>
        get_actor, save_actor, list_actors
        save_sighting, get_sighting, list_sightings
    }
    class KeyRepo {
        <<interface>>
        access keys by hash
    }
    class JobRepo {
        <<interface>>
        create_job, start_attempt, record_payment_evidence
        finish_attempt, finish_job, jobs_in_state, ...
    }
    class OperationRepo {
        <<interface>>
        begin_operation, resume_operation, remember_operation
        complete_operation, abandon_operation, get_operation
    }
    class SessionRepo {
        <<interface>>
        create_session, save_session, live_sessions, ...
    }
    class EventRepo {
        <<interface>>
        events_after, purge_events, new_epoch
    }
    class CostRepo {
        <<interface>>
        cost_checkpoint, apply_usage, settle_waited
        jobs_for_projection, save_projection, cost_snapshot, ...
    }
    class SecretRepo {
        <<interface>>
        put_secret, get_secret, delete_secret
    }
    class CostSnapshot {
        <<interface>>
        one read transaction for cost reads
    }
    class StoreMaintenance {
        <<interface>>
        +async purge(now, jobs_days, usage_days) PurgeReport
        +async schema_revision() str?
    }
    class SqlStore {
        SQLite or PostgreSQL, Alembic
    }
    class SqlCostSnapshot
    class SqlMaintenance
    ActorRepo <|-- EngineStore
    KeyRepo <|-- EngineStore
    JobRepo <|-- EngineStore
    OperationRepo <|-- EngineStore
    CostRepo <|-- EngineStore
    SecretRepo <|-- EngineStore
    EngineStore --> StoreMaintenance
    CostRepo ..> CostSnapshot : cost_snapshot()
    EngineStore <|.. SqlStore
    SessionRepo <|.. SqlStore
    EventRepo <|.. SqlStore
    CostSnapshot <|.. SqlCostSnapshot
    StoreMaintenance <|.. SqlMaintenance
```

`SessionRepo` and `EventRepo` are outside `EngineStore`: a store of your own can leave them out, and that engine
then has no sessions or no event feed.

Who holds which repository: `JobService`, `Dispatcher` and `AsyncJobWorker` a `JobRepo`; `SessionService` a
`JobRepo` and a `SessionRepo`; `StoreEventFeed` an `EventRepo`; `PaymentsService` an `ActorRepo`;
`OperationLedger` an `OperationRepo`; `KeyService` and `ApiKeyAuthenticator` a `KeyRepo`; `CostService` a
`CostStore` (`JobRepo` and `CostRepo`); `EncryptedDbSecretStore` a `SecretRepo`. The full method lists are in
[generated/interfaces.md](../generated/interfaces.md#persistence-sub-interfaces).

## Composition: supply, decorate, assemble

`BuilderEngine.create` builds the engine in three stages (`runtime/assembly.py`). There is no DI
container: construction is data (`EngineSupply`, `EngineParts`) and two functions.

```mermaid
classDiagram
    direction LR
    class EngineSupply {
        every field UNSET by default
        None turns an optional part off
        +store, clock, policy, authenticators
        +api_keys, transport, selection
        +allocation_manager, grants_manager, usage_source
        +secret_store, events, sessions
        +credentials, allowances
    }
    class EngineParts {
        frozen, every port resolved
        change one with dataclasses.replace
    }
    class Decorate {
        <<type alias>>
        EngineParts to EngineParts
    }
    class EngineServices {
        store, clock, policy, authenticator
        discovery, jobs, payments, costs, keys
        runner_list, admission, events, sessions
        own_authenticators
    }
    class BuilderEngine {
        +async create(settings, supply, decorate)$ BuilderEngine
        +async start() None
        +async stop() None
        +health() EngineHealth
        -resources AsyncExitStack
    }
    class EngineSettings {
        LPB_ settings, tuning values only
    }
    EngineSupply ..> EngineParts : default_parts fills the rest
    Decorate ..> EngineParts : wraps
    EngineParts ..> EngineServices : assemble, no I/O
    BuilderEngine ..> EngineServices : takes each service
    BuilderEngine --> EngineSettings
```

```mermaid
sequenceDiagram
    autonumber
    actor App as Application or lpb serve
    participant BE as BuilderEngine
    participant B as assembly.build
    participant DP as default_parts
    participant Stack as AsyncExitStack
    participant D as decorate (yours)
    participant A as assemble
    App->>BE: create(settings, supply, decorate)
    BE->>B: build(settings, supply, decorate)
    B->>DP: default_parts(settings, stack, supply)
    Note over DP: builds only what was not supplied, in dependency order
    DP->>Stack: own each thing it opens: SqlStore, the JWT bearer (LPB_AUTH=jwt),<br/>the Batteries clients or the clearinghouse's (LPB_ROLE=work), HttpDiscoverySource
    DP-->>B: EngineParts
    opt decorate given
        B->>D: decorate(parts)
        D-->>B: EngineParts (e.g. replace(parts, policy=Audited(parts.policy)))
    end
    B->>B: an engine that runs jobs can store payment keys, or ValueError (LPB_SECRET_KEY)
    B->>A: assemble(settings, parts)
    A-->>B: EngineServices (ApiKeyAuthenticator appended after your authenticators)
    B-->>BE: services, resources
    BE-->>App: BuilderEngine
    App->>BE: start()
    BE->>BE: refuse without LPB_DISCOVERY_URL, or on a schema that is not this release's
    opt it runs jobs (LPB_ROLE is not clearinghouse)
        BE->>BE: jobs.recover_interrupted(), sessions.recover(), worker.count_queue()
    end
    BE->>BE: discovery.refresh(), then the task lpb-discovery
    opt it runs jobs
        BE->>BE: tasks lpb-cost-sync, lpb-retention, lpb-async-jobs
    end
    App->>BE: stop()
    BE->>BE: worker.close(), jobs.close_streams() (drain, then abandon), sessions.drain(), worker.drain()
    BE->>BE: cancel the tasks
    BE->>Stack: aclose() (clients before the store, failures logged)
```

A part you supply is borrowed: the engine never closes it. A failure part-way through `build` closes
whatever was already opened; a failure in `start` stops the engine.

## A paid job through the ports

The same path as [architecture-diagrams.md](architecture-diagrams.md#6-a-paid-immediate-job-with-failover),
drawn at the level of the ports, with the evidence write at signing (D42).

```mermaid
sequenceDiagram
    autonumber
    actor Caller as Application or http
    participant J as JobService, Dispatcher (services/dispatch.py)
    participant P as AccessPolicy
    participant R as JobRepo
    participant Adm as AdmissionLimiter
    participant D as DiscoveryService
    participant C as CredentialResolver
    participant S as SelectionPolicy
    participant T as RunnerTransport
    participant Rec as SignedSessionRecorder
    Caller->>J: run(actor, JobRequest)
    J->>P: check(actor, JOBS_RUN)
    J->>R: job_by_operation_ref(...) (OperationExists, OperationInProgress or OperationConflict if used)
    J->>Adm: admit(app) (NoCapacity before anything is written)
    J->>R: create_job(job, fingerprint)
    J->>D: candidates(app) (none: job failed no_offering)
    J->>C: credential(actor) (NotProvisioned: job failed not_provisioned)
    Note over J: to pay, and every runner advertises no room: job failed no_capacity
    J->>S: order(candidates, request), cut to max_attempts
    loop each runner, until one answers or the job ends
        J->>R: start_attempt(in_flight)
        J->>T: call(runner, request, credential.token, on_signed=Rec)
        opt the runner asks for payment
            T->>Rec: remember(payment), before the signer is asked
            Rec->>R: record_payment_evidence(attempt)
            Note over T: the signer signs
            T->>Rec: on_signed(payment), before the paid request goes out
            Rec->>R: record_payment_evidence(attempt) (shielded)
        end
        alt reply
            T-->>J: RunnerReply(payments, payment_sent)
            J->>R: finish_attempt(succeeded), finish_job(succeeded)
            J-->>Caller: JobResult
        else RunnerCallError, attempt_verdict is failover
            J->>R: finish_attempt(outcome)
            Note over J: the next runner, on another orchestrator once this one was paid,<br/>within LPB_MAX_PAID_ATTEMPTS
        else RunnerCallError, any other verdict
            J->>R: finish_attempt, finish_job(uncertain or failed)
            J-->>Caller: JobFailed(job)
        end
    end
    opt no runner is left to try
        J->>R: finish_job(failed)
        J-->>Caller: JobFailed(job)
    end
```

A streamed job follows the same steps up to the runner's answer, through `StreamingRunnerTransport.open`,
and then hands the open `RunnerStream` to a `JobStream` ([the streamed request](#a-streamed-request)).

## Discovery: the engine side

The engine reads runners through one port, `DiscoverySource`. `default_parts` installs
`HttpDiscoverySource` (`NoDiscoveryAddress` without `LPB_DISCOVERY_URL`, which `start()` refuses), which `GET`s `LPB_DISCOVERY_URL`, reads the fields the engine stores and skips a
record it cannot use ([contract](../contracts/discovery.md); D63 (3): no vendored schema). `DiscoveryService` keeps the last good snapshot,
builds offerings, and answers the `Dispatcher`'s question, who can run this app; the `Dispatcher` then asks
`SelectionPolicy` for the order. An enterprise filter wraps that source through
`decorate`. Tests use `FakeDiscoveryService`, which serves a node-format document to the same reader.

```mermaid
classDiagram
    direction LR
    class HttpDiscoverySource {
        GET LPB_DISCOVERY_URL
        read each record
    }
    class DiscoveryService {
        +snapshot DiscoverySnapshot
        +async refresh() DiscoverySnapshot
        +offerings(app) Offering[]
        +candidates(app) Runner[]
    }
    class SelectionPolicy {
        <<interface>>
        +order(candidates, request) Runner[]
    }
    class Decorate {
        wrap discovery_source
    }
    class FakeDiscoveryService {
        testing only
        serves a node-format document
    }
    class Dispatcher
    DiscoveryService --> HttpDiscoverySource
    Dispatcher ..> DiscoveryService : candidates
    Dispatcher ..> SelectionPolicy : then order
    Decorate ..> HttpDiscoverySource : wraps
    FakeDiscoveryService ..> HttpDiscoverySource : in-memory GET
```

```mermaid
sequenceDiagram
    autonumber
    participant DS as DiscoveryService
    participant H as HttpDiscoverySource
    participant Svc as GET LPB_DISCOVERY_URL
    loop every LPB_DISCOVERY_INTERVAL_S
        DS->>H: fetch()
        H->>Svc: GET (no redirects, a credential only to a clearinghouse's runner list)
        Svc-->>H: JSON array, or an error
        Note over H: keep each runner it can read and call, skip the rest
        H-->>DS: Runner[] (a failed refresh keeps the last snapshot)
    end
    DS->>DS: offerings and candidates from the snapshot
```

## The REST service (`http/`)

`http/` is the only package that imports FastAPI, and `http/server.py` the only one that imports
uvicorn. It depends on `EngineApi`, never on `BuilderEngine`, so any object that satisfies the facade can
be served.

### Classes

```mermaid
classDiagram
    direction LR
    class server_py {
        <<module>>
        +async serve(settings, supply, decorate, extend) None
        +async build_app(settings, supply, decorate, extend) FastAPI
        -_app(engine, settings, extend, listener, ...) FastAPI
    }
    class Extend {
        <<type alias>>
        FastAPI and EngineApi to None
    }
    class app_py {
        <<module>>
        +create_app(engine, manage_lifecycle, max_request_bytes, listener) FastAPI
        +shared_app(engine, manage_lifecycle, max_request_bytes) FastAPI
        -_install_error_handlers(app, engine) None
    }
    class listeners_py {
        <<module>>
        +mount_listener_routes(app, engine, name, deliver_allocation_keys) None
    }
    class mcp_py {
        <<module>>
        +mount_mcp(app, engine, settings, tools) None
    }
    class work_py {
        <<module>>
        +mount_work_routes(app, engine) None
    }
    class clearinghouse_py {
        <<module>>
        +mount_clearinghouse_routes(app, engine, deliver_allocation_keys) None
    }
    class auth_py {
        <<module>>
        +actor_dependency(engine) Dependency
        +async socket_actor(engine, websocket) ActorContext
        -async _authenticated(engine, request, method) ActorContext
    }
    class streaming_py {
        <<module>>
        +async stream_response(stream, headers) Response
    }
    class _AbortableStreamingResponse {
        -job_stream JobStreamApi
        +async stream_response(send) None
    }
    class StreamingResponse {
        starlette
    }
    class RequestBodies {
        IssueKeyBody, AllotBody, OnboardBody, TenantStatusBody
        TenantKeyBody, StatusBody, RotateKeyBody, RotateBody, UsageBody
    }
    class FastAPI
    class EngineApi {
        <<interface>>
    }
    class WorkApi {
        <<interface>>
    }
    class ClearinghouseApi {
        <<interface>>
    }
    class BuilderEngine
    class HTTPBearer {
        declares the lpk_ or JWT scheme in OpenAPI only
    }
    server_py ..> BuilderEngine : create
    server_py ..> app_py : create_app
    server_py ..> mcp_py : mount_mcp, with LPB_MCP
    server_py ..> Extend : calls extend(app, engine)
    app_py ..> FastAPI : builds
    app_py ..> listeners_py : mount_listener_routes
    listeners_py ..> work_py : by role
    listeners_py ..> clearinghouse_py : by role and listener, group by group
    work_py ..> WorkApi : one call per route
    clearinghouse_py ..> ClearinghouseApi : one call per route
    WorkApi <|-- EngineApi
    ClearinghouseApi <|-- EngineApi
    work_py ..> auth_py
    clearinghouse_py ..> auth_py
    auth_py ..> HTTPBearer : with keys on, or a chain that asks for Bearer
    work_py ..> RequestBodies
    clearinghouse_py ..> RequestBodies
    work_py ..> streaming_py : streamed jobs
    streaming_py ..> _AbortableStreamingResponse
    StreamingResponse <|-- _AbortableStreamingResponse
    BuilderEngine ..|> EngineApi
```

The routes are two sets (D84). `mount_work_routes` adds the work half's routes to an app and
`mount_clearinghouse_routes` the clearinghouse half's, each typed against its half of the facade.
`shared_app` builds the app both need: the lifecycle, the error answers, the request limit and health.
`create_app` mounts the groups of routes the engine's role serves on that listener
(`mount_listener_routes`), with `deliver_allocation_keys=delivers_allocation_keys(engine.role)`: an
engine with both halves stores each payment key and returns none. Mounted by itself with
`deliver_allocation_keys=True`, that set hands each key to the caller once. The keyword is required
([payments.md](../contracts/payments.md#payment-keys)). Every route is a closure over `engine`: nothing is looked up from a
global or from `app.state`. `actor_dependency(engine)` is the authentication dependency, and routes you
add with `extend` use the same one. Each function that adds the engine's routes is marked
`@engine_routes` (`http/query_names.py`), so every route it adds is an `EngineRoute`, which refuses a
query name it does not declare with a 422 (#158, [access.md](../contracts/access.md#answers)). The
routes you add are not.

A mount function adds its routes to an app directly, and takes the app by position or by keyword
(`mount_work_routes(app=app, engine=engine)`). The app may be your own:

- A dependency you declared on the app before the mount (`FastAPI(dependencies=[Depends(trace)])`) is
  read when each route is built. Its query parameters are names the engine's routes take: a parameter
  under the name it has in a query string, a query parameter model (`Annotated[Filters, Query()]`) under
  each of its fields' names, and an API key that `APIKeyQuery` reads from the query under the scheme's
  name.
- A route class you set on the app (`app.router.route_class`) is kept: the engine's routes there are
  both your class and `EngineRoute`, so what your class does in `get_route_handler()` is done for them.
- **Not supported:** including the engine's routes under a parent router whose dependencies read a
  query (`host.include_router(sub.router, dependencies=[Depends(trace)])`). The dependency is added
  after the routes were built: the schema publishes its query parameter for the engine's routes, and
  they refuse it with the 422. Declare such a dependency on the app the routes are mounted on.

### Routes

Each route authenticates, then makes one engine call. Authorization happens in the services. Health and
`GET /v1/offerings` are public (D51); `GET /livez`, outside the schema, answers `{"status": "ok"}`.
Health belongs to the app both halves share; the work set and the clearinghouse set are mounted by role.

Every operation, with the facade call it makes, the permission the service checks, where it is served and
what it answers, is in the [REST contract](../contracts/rest.md). `tests/structure/test_rest_coverage.py`
keeps that list equal to the routes each role serves and to the facade, so it is the one to read. The
generated schema is [generated/openapi.json](../generated/openapi.json); CI fails when it drifts.

### Errors and their statuses

Services raise `EngineError`s. One handler answers each with its problem (`problems.describe`, ISS-29;
[engine.md](../contracts/engine.md#problems)), so no route catches
anything.

```mermaid
classDiagram
    direction LR
    class EngineError
    class NotAuthenticated {
        401 + WWW-Authenticate from the chain
    }
    class AccessDenied {
        403
    }
    class NotFound {
        404
    }
    class InvalidRequest {
        400
    }
    class InvalidCursor {
        400 invalid_cursor
    }
    class CursorMismatch {
        400 cursor_mismatch
    }
    class CursorExpired {
        410 cursor_expired
        + floor, resume_after, epoch
    }
    class NotProvisioned {
        402
    }
    class AlreadyAllotted {
        409 already_allotted + actor
    }
    class OperationExists {
        409 operation_exists
        + job and Livepeer-Job-Id, or operation
    }
    class OperationInProgress {
        409 operation_in_progress
        + Retry-After
    }
    class OperationConflict {
        409 operation_conflict
        + Livepeer-Job-Id, or operation
    }
    class JobNotFinished {
        409 job_not_finished
        + job, Retry-After
    }
    class JobNotQueued {
        409 job_not_queued + job
    }
    class ResultExpired {
        410 result_expired + job
    }
    class NoCapacity {
        503 + Retry-After
    }
    class SessionAppUnavailable {
        502 session_app_unavailable
    }
    class ProviderUnavailable {
        503 + Retry-After 5
        nothing was sent
    }
    class IdentityUnavailable {
        503 identity_unavailable
        + Retry-After 5
    }
    class ProviderOutcomeUnknown {
        503 provider_outcome_unknown
        it may have been applied
    }
    class ProviderError {
        provider 400, 404, 409, 422 pass through
        else 502
    }
    class SecretReferenceNotKept {
        500 secret_reference_not_kept
    }
    class NotImplementedInMilestone {
        501 + milestone + ticket
    }
    class JobFailed {
        status by failure.kind
        + Livepeer-Job-Id + job
        + Retry-After when recovery is retry
    }
    EngineError <|-- NotAuthenticated
    EngineError <|-- AccessDenied
    EngineError <|-- NotFound
    EngineError <|-- InvalidRequest
    InvalidRequest <|-- InvalidCursor
    EngineError <|-- CursorMismatch
    EngineError <|-- CursorExpired
    EngineError <|-- NotProvisioned
    EngineError <|-- AlreadyAllotted
    EngineError <|-- OperationExists
    OperationExists <|-- OperationInProgress
    EngineError <|-- OperationConflict
    EngineError <|-- JobNotFinished
    EngineError <|-- JobNotQueued
    EngineError <|-- ResultExpired
    EngineError <|-- NoCapacity
    EngineError <|-- SessionAppUnavailable
    EngineError <|-- ProviderUnavailable
    ProviderUnavailable <|-- IdentityUnavailable
    ProviderUnavailable <|-- ProviderOutcomeUnknown
    EngineError <|-- ProviderError
    EngineError <|-- SecretReferenceNotKept
    EngineError <|-- NotImplementedInMilestone
    EngineError <|-- JobFailed
```

Two more never answer a request: `RunnerCallError`, which the job service turns into a `JobFailed`, and
`UnsupportedForBackend`, which only `lpb backup` raises.

A failed job answers with `Retry-After` only when its `recovery` is `retry`: nothing was paid, and no runner took
the work, so the same request may be sent again.

| `JobFailed` kind | Status | `Retry-After`, when `recovery` is `retry` |
| --- | --- | --- |
| `no_offering` | 404 | 5 |
| `not_provisioned` | 402 | |
| `no_capacity`, `refused`, `unreachable` | 503 | 5 |
| `payment`, reason `not_authorized` | 403 | |
| `payment`, reason `allowance_exhausted` | 402 | |
| `abandoned`, reason `cancelled` (a queued job its owner cancelled) | 410 | |
| `payment`, any other reason or none | 503 | 10 |
| `payment_unknown` | 503 | |
| `timeout` | 504 | |
| `runner_rejected` | the runner's own status, else 422 | |
| `runner_error`, `interrupted`, anything else | 502 | |

A request body that fails validation never reaches the engine: FastAPI answers `422`. A `/v1/` body over
`LPB_HTTP_MAX_REQUEST_BYTES` is `413` with code `request_too_large` (D59), before it is held in memory.

### Startup and shutdown

```mermaid
sequenceDiagram
    autonumber
    actor Op as Operator
    participant CLI as cli._serve
    participant Srv as http.server.serve
    participant BE as BuilderEngine
    participant App as create_app
    participant U as uvicorn.Server
    participant LS as lifespan
    Op->>CLI: lpb serve
    CLI->>Srv: serve(EngineSettings.from_env())
    Srv->>Srv: refuse without LPB_DISCOVERY_URL, before the store is opened
    Srv->>Srv: configure_logging(json_lines)
    Srv->>BE: create(settings, supply, decorate)
    Srv->>App: create_app(engine)
    App-->>Srv: FastAPI (routes, error handlers, lifespan)
    opt LPB_MCP, and the listener serves the work routes
        Srv->>Srv: mount_mcp(app, engine, settings)
    end
    opt extend given
        Srv->>Srv: extend(app, engine)
    end
    Srv->>U: serve() on LPB_HTTP_HOST, LPB_HTTP_PORT
    U->>LS: startup
    LS->>BE: start() (recover, first discovery, background loops)
    Note over U: serving requests
    Op->>U: SIGTERM
    U->>LS: shutdown
    LS->>BE: stop()
    Note over Srv,U: With LPB_HTTP_PRIVATE_PORT set, serve() builds two apps (public, private), binds both addresses,<br/>starts the engine once, runs a server for each, and stops the engine when both have ended (#167)
    U-->>Srv: returns
    Srv->>BE: stop() again in finally (idempotent, covers a server that never started)
```

`build_app` does the same without uvicorn and without logging, for your own ASGI stack; the app's
lifespan still starts and stops the engine. To hold the engine yourself, call `create_app(engine,
manage_lifecycle=False)`.

### A buffered request

```mermaid
sequenceDiagram
    autonumber
    actor C as Client
    participant F as FastAPI
    participant Dep as actor_dependency
    participant Ch as engine.authenticator (SightingRecorder, AuthenticatorChain)
    participant R as route run_job
    participant J as engine.jobs (JobService)
    participant EH as error handlers
    C->>F: POST /v1/jobs (Bearer lpk_..., JobRequest JSON)
    F->>F: parse the body (422 if it is not JSON)
    F->>Dep: resolve Actor
    Dep->>Ch: authenticate(AuthRequest(method, path, headers, client_address))
    alt no authenticator recognizes it
        Ch-->>Dep: None
        Dep->>EH: NotAuthenticated
        EH-->>C: 401 + WWW-Authenticate (challenge from the chain)
    else recognized
        Ch-->>Dep: ActorContext
        Dep->>Dep: listener.check(actor) → 403 if this listener does not take the credential
        Dep-->>F: actor
        F->>F: validate the body as JobRequest (422 if invalid)
        F->>R: run_job(actor, body)
        R->>J: run(actor, body)
        alt result
            J-->>R: JobResult
            R-->>C: runner status, content type and body + Livepeer-Job-Id
        else JobFailed, NoCapacity, OperationExists, AccessDenied, ...
            J-->>EH: raises
            EH-->>C: its status + application/problem+json (+ job, Livepeer-Job-Id, Retry-After)
        end
    end
```

### A streamed request

The response headers wait for the runner's first chunk. Until then, a failure is an ordinary error
response, exactly like a buffered job. After it, a failure cuts the connection, because the engine never
writes into a stream whose format it does not know (D29, D37).

```mermaid
sequenceDiagram
    autonumber
    actor C as Client
    participant R as route run_job
    participant St as engine.jobs.streaming (Streaming)
    participant JS as JobStream
    participant SR as stream_response
    participant AR as AbortableStreamingResponse
    participant EH as error handlers
    C->>R: POST /v1/jobs?stream=true
    alt engine.jobs.streaming is None
        R-->>C: 400 InvalidRequest
    else the transport can stream
    R->>St: stream(actor, body)
    Note over St: run's steps up to the runner's answer, then open()
    St-->>R: JobStream (job bound to one runner)
    R->>SR: stream_response(stream, Livepeer-Job-Id, no-cache)
    SR->>JS: first chunk
    alt JobFailed before the first chunk
        JS-->>EH: raises
        EH-->>C: 502, 504, ... + job (an ordinary error)
    else empty body
        SR-->>C: runner status, empty body
    else first chunk
        SR-->>AR: response
        AR->>C: http.response.start (runner status and type)
        loop each chunk
            AR->>C: body chunk
        end
        alt runner ends the stream
            JS->>JS: job succeeded
            AR->>C: final empty body
        else JobFailed after the first chunk
            AR--xC: connection closed without the final message
        else client disconnects (send fails)
            AR->>JS: disconnected() (runner gets LPB_STREAM_SETTLE_S, else abandoned)
        end
        AR->>JS: aclose the iterator (finally)
    end
    end
```

### Customizing the server

The REST service is customized like the embedded engine, plus `extend` for routes. `extend` receives
the engine, so a new route needs no lookup:

```python
def extend(app: FastAPI, engine: EngineApi) -> None:
    Actor = Annotated[ActorContext, Depends(actor_dependency(engine))]

    @app.get("/v1/corp/whoami")  # the engine serves /v1/me itself
    async def corp_whoami(actor: Actor) -> dict[str, str]:
        return {"actor_id": actor.actor_id}


asyncio.run(serve(EngineSettings.from_env(), supply=..., decorate=..., extend=extend))
```

A runnable version is in [extending-the-engine.md](extending-the-engine.md#service-mode).

## Questions for the review

Points worth deciding, noticed while drawing these:

1. **`DiscoveryApi.candidates` checks no permission.** `runners` checks `DISCOVER` (`offerings` is
   public, D51, proposed); `candidates` does not, because the job service calls it after its own check. It is
   still on the public `ActorApi`, and ChatLPT and inference-gateway call it for readiness. Keep it public and
   document that, or move readiness to a policy-checked call?
2. **`ProviderError` passes some provider statuses through.** A Batteries `400`, `404`, `409` or `422`
   becomes the engine's own status, so a client cannot tell a provider rejection from an engine one.
3. **Route naming.** Settled by #165: a grant is its tenant's, and both are named in the path
   (`/v1/clearinghouse/tenants/{tenant_id}/grant/top-up`). Grants were `/v1/clearinghouse/grants`, and
   topping one up `/v1/clearinghouse/grant/top-up`, with no grant id in the path.
4. **Reserved members.** Settled: `EngineApi.events`, `sessions` and `jobs.result` were on the facade and
   answered `501` until they were built (ISS-46, ISS-27, ISS-26). `events` and `sessions` still answer 501
   on an engine whose parts cannot hold them (`services/reserved.py`).
5. **Ports that services implement.** `CredentialResolver` and `AllowanceReader` are implemented by
   `PaymentsService`, not by an adapter. That keeps `JobService` and `CostService` testable alone.
   Settled by #168: an enterprise can supply them through `EngineSupply.credentials` and
   `EngineSupply.allowances`.
