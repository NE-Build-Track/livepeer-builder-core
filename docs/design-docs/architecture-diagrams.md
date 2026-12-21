# Architecture diagrams

Mermaid diagrams of the components and the key flows. Every box and message uses a real class,
route or table name, so each diagram leads straight to the code. The database ER diagram is
**generated** from `store/schema.py` into [generated/db-schema.md](../generated/db-schema.md#entity-relationship-diagram),
so it can't drift. Layer rules are in [ARCHITECTURE.md](../../ARCHITECTURE.md#layers).

**Keep these current:** when a change alters a flow drawn here, update the diagram in the same change.
CI renders nothing, but reviewers and agents read these as text.

## 1. System context

Who talks to whom. The engine sits between enterprise applications and Livepeer's network and
payment components. Orchestrators are assumed to exist on the network.

```mermaid
flowchart LR
    subgraph Enterprise["Enterprise (customer-facing)"]
        User(["Customer / agent"])
        App["Enterprise app<br/>accounts, retail pricing, billing"]
        IdP["Enterprise identity provider<br/>(JWT bearer)"]
    end
    subgraph Engine["livepeer-builder (this repo)"]
        API["REST service<br/>lpb serve"]
        Core["BuilderEngine<br/>discovery, jobs, payments, costs, access"]
        DB[("SQLite / PostgreSQL<br/>lpb_ tables")]
    end
    subgraph Payments["Payment operator (Mode A: self-operated)"]
        Signer["livepeer/node<br/>remote signer"]
        Bat["Clearinghouse Batteries<br/>webhook + management API + ledger"]
        Kafka[["Kafka<br/>create_signed_ticket"]]
    end
    subgraph Network["Livepeer network"]
        Orch["Orchestrators"]
        Runner["Live Runners<br/>(runner apps)"]
        Chain[("Arbitrum One<br/>TicketBroker, BondingManager,<br/>AIServiceRegistry")]
    end
    DiscSvc["livepeer/node livepeer-discovery<br/>(GET /discovery)"]
    User --> App
    App -->|"imported (in-process)"| Core
    App -->|"or REST + engine key / JWT"| API --> Core
    IdP -.->|"tokens"| App
    Core --- DB
    Core -->|"sign (SDK)"| Signer
    Core -->|"LPB_DISCOVERY_URL: GET /discovery"| DiscSvc
    DiscSvc -->|"GET /discovery (trusted TLS)"| Orch
    Core -->|"allot, top up, /v1/usage"| Bat
    Core -->|"paid call (adapters/runner_call.py)"| Orch --> Runner
    Signer -->|"authorize webhook"| Bat
    Signer -->|"events (durable outbox)"| Kafka --> Bat
    Signer -.->|"deposit / reserve checks"| Chain
    Orch -.->|"redeem winning tickets"| Chain
```

## 2. Engine components

The layers, and the protocol seams through which enterprises extend the engine. Services call
**only** protocols. Adapters and the store implement them, and the runtime wires one to the other.
Every layer uses the frozen models in `contracts/`.

```mermaid
flowchart TB
    subgraph UI["http/ — REST service ([server] extra)"]
        Work["work routes: /v1/jobs, /v1/offerings, /v1/costs, /v1/keys"]
        Clearinghouse["clearinghouse routes: /v1/clearinghouse/*"]
    end
    subgraph Wiring["runtime/ — app wiring"]
        BE["BuilderEngine.create · start · stop · health"]
    end
    subgraph Services["services/ — business rules"]
        direction LR
        Policy["DefaultPolicy"]
        Keys["KeyService"]
        Disc["DiscoveryService"]
        Jobs["JobService<br/>AdmissionLimiter"]
        Pay["PaymentsService"]
        Costs["CostService<br/>CostSyncWorker"]
        Res["Events feed, sessions<br/>StoreEventFeed, SessionService"]
    end
    subgraph Protocols["protocols/ — extension seams (replace without patching core)"]
        direction LR
        PAuth["Authenticator<br/>AccessPolicy"]
        PSec["SecretStore"]
        PNet["DiscoverySource<br/>SelectionPolicy<br/>RunnerTransport"]
        PPay["AllocationManager<br/>UsageSource"]
        PStore["EngineStore"]
    end
    subgraph Impl["adapters/ and store/ — implementations"]
        direction LR
        AAuth["ApiKeyAuthenticator<br/>AuthenticatorChain"]
        ASec["RoutingSecretStore<br/>(Fernet DB)"]
        ASdk["HttpDiscoverySource<br/>SdkRunnerTransport"]
        ABat["BatteriesClient<br/>BatteriesUsageSource"]
        SQL["SqlStore + Alembic<br/>backup · retention"]
    end
    UI --> Wiring
    Wiring -->|"constructs"| Services
    Wiring -->|"injects"| Impl
    Services -->|"call only"| Protocols
    Impl -.->|"implement"| Protocols
```

## 3. Integration modes

The same release runs in both modes. In imported mode the application builds the `ActorContext`
itself; in service mode the authenticator chain builds it.

```mermaid
flowchart LR
    subgraph A["Variant A: imported"]
        AppA["Enterprise backend"] -->|"ActorContext (built after its own login)"| EngA["BuilderEngine"]
    end
    subgraph B["Variant B: service"]
        AppB["Enterprise backend or client"] -->|"Authorization: Bearer lpk_… or a JWT"| Http["REST service"]
        Http -->|"AuthenticatorChain → ActorContext"| EngB["BuilderEngine"]
    end
    EngA --> Pol["AccessPolicy.check on every operation"]
    EngB --> Pol
```

## 4. Request authentication and authorization

```mermaid
sequenceDiagram
    autonumber
    actor C as Client
    participant H as http/ (a route)
    participant Chain as AuthenticatorChain
    participant K as ApiKeyAuthenticator
    participant S as SqlStore (lpb_access_keys)
    participant Svc as Service (e.g. JobService)
    participant P as DefaultPolicy
    C->>H: GET /v1/jobs/{id} (Authorization: Bearer lpk_…)
    H->>Chain: authenticate(AuthRequest)
    Chain->>K: authenticate(request)
    K->>S: access_key_by_hash(sha256(token))
    alt unknown or revoked key
        K-->>H: NotAuthenticated → 401 + WWW-Authenticate
    else not an lpk_ token
        K-->>Chain: None (try the next authenticator)
    else valid
        K-->>Chain: ActorContext(actor, tenant, permissions, kind)
    end
    H->>Svc: get(actor, job_id)
    Svc->>P: check(actor, JOBS_READ, ResourceRef(owner))
    alt another actor's job
        P-->>Svc: AccessDenied → reported as 404 (existence not revealed)
    else allowed
        Svc-->>C: Job
    end
```

## 5. Explicit allotment (per_actor)

Money moves only on an admin command, with an idempotency key. The key goes straight into the
`SecretStore`; the database stores only a `SecretRef`. The diagram is an engine with both halves. At a
standalone clearinghouse `allot_for_delivery` runs the same steps without the `SecretStore`: the key is
held for the one answer, which hands it to the enterprise's engine, and the actor's row records
`credential_custody: work_engine` ([payments.md](../contracts/payments.md#payment-keys)).

```mermaid
sequenceDiagram
    autonumber
    actor Op as Operator (admin key)
    participant H as REST /v1/clearinghouse/.../allocation
    participant Pay as PaymentsService
    participant B as BatteriesClient
    participant Bat as Batteries management API
    participant Sec as EncryptedDbSecretStore
    participant DB as SqlStore (lpb_actors)
    Op->>H: POST {amount: {amount: "1", currency: "USD"}} (the path names the tenant, and a tenant admin's names none)
    H->>Pay: allot(admin, AllotRequest)
    Pay->>Pay: policy.check(ADMIN_ALLOCATIONS, the tenant)
    Pay->>DB: get_actor(app, actor)
    alt already allotted (under another reference)
        Pay-->>Op: 409 already_allotted, the actor (nothing applied: top it up instead)
    else new
        Pay->>B: create_key_for_grant(the tenant's id, name, Money, Idempotency-Key)
        B->>Bat: POST /v1/api-keys {grant_id, amount_usd}
        Bat-->>B: {allocation_id, id, api_key=lpg_…}
        B-->>Pay: NewAllocationKey (secret is a SecretStr)
        Pay->>Sec: put(name, lpg_…) → Fernet ciphertext in lpb_secrets
        Sec-->>Pay: SecretRef("db:…")
        Pay->>DB: save_actor(allocation_id, api_key_id, secret_ref)
        Pay-->>Op: ActorAllocation (never the key)
    end
```

## 6. A paid immediate job, with failover

The core execution path. The attempt row is written **before** the call. Failover happens only
while nothing has been paid.

```mermaid
sequenceDiagram
    autonumber
    actor A as Actor
    participant J as JobService, Dispatcher (services/dispatch.py)
    participant Adm as AdmissionLimiter
    participant DB as SqlStore
    participant Pay as PaymentsService
    participant T as SdkRunnerTransport (adapters/runner_call.py)
    participant O as Orchestrator / runner
    participant Sg as node signer
    participant Bat as Batteries webhook
    A->>J: run(actor, JobRequest(app, path, payload, operation_ref))
    J->>DB: job_by_operation_ref → 409 if already used
    J->>Adm: admit(app) → NoCapacity 503 if full (before payment)
    J->>DB: create_job(state=running, fingerprint)
    J->>Pay: credential(actor) → PaymentKey(token, allocation_id), or JobFailed(not_provisioned) before any attempt
    loop each candidate (SelectionPolicy order, max_attempts)
        J->>DB: start_attempt(outcome=in_flight)
        J->>T: call(runner, request, credential)
        T->>O: request (no payment)
        O-->>T: 402 challenge (OrchestratorInfo payment params)
        T->>Sg: POST /generate-live-payment (Bearer lpg_…)
        alt signer refuses this orchestrator (400 / 481)
            Sg-->>T: refusal, payment_sent=false
            T-->>J: RunnerCallError(payment_refused)
            J->>DB: finish_attempt → try the next candidate
        else signer authorizes
            Sg->>Bat: authorize webhook (nested Authorization)
            Bat-->>Sg: status 200 + auth_id (or 402 if exhausted → no failover)
            Sg->>Sg: persist create_signed_ticket event (outbox) before replying
            Sg-->>T: payment
            T->>O: request + Livepeer-Payment
            alt runner answers 2xx
                O-->>T: result
                T-->>J: RunnerReply(payments, payment_sent=true)
                J->>DB: finish_attempt(succeeded, allocation_id, sessions) + finish_job(succeeded, ResultRef)
                J-->>A: JobResult (+ Livepeer-Job-Id)
            else timeout or unreachable after payment
                J->>DB: finish_job(uncertain) — never retried
            end
        end
    end
```

## 7. Cost sync, classification and correction

```mermaid
sequenceDiagram
    autonumber
    participant W as CostSyncWorker (when CostSchedule says)
    participant U as BatteriesUsageSource
    participant Bat as Batteries GET /v1/usage
    participant DB as SqlStore
    participant C as CostService
    W->>DB: cost_checkpoint() → resume cursor
    loop pages
        W->>U: page(cursor)
        U->>Bat: GET /v1/usage?cursor=…
        alt cursor rejected (400)
            W->>DB: reset the cursor, resync from the start (known rows skipped)
        else page
            Bat-->>U: items, next_cursor ("" on the last page)
            W->>DB: apply_usage(new rows, checkpoint) in one transaction (evidence version +1: jobs with a new row on a payment session)
        end
    end
    C->>DB: settle_waited(when the read began) (evidence version +1: jobs whose payments wait no longer)
    C->>DB: jobs_for_projection() → the open costs with newer evidence
    loop each of them
        C->>DB: job_for_projection(job id) → the job, its evidence version read first
        C->>DB: usage_for_payment_sessions(payment_session_id)
        C->>C: classify → delivered / failed_after_payment / uncertain / pending
        C->>DB: save_projection(observed, or corrected if the total changed) at that version, never over a newer one. A final one closes the cost
    end
```

## 8. Reconciliation

Batteries is the authority. The engine shows how the provider's figure splits across cost classes.

```mermaid
sequenceDiagram
    autonumber
    actor Op as Operator (admin key)
    participant C as CostService.reconcile
    participant Pay as PaymentsService (AllowanceReader)
    participant DB as SqlStore
    participant Bat as Batteries
    Op->>C: GET /v1/costs/reconciliation?actor_id=alice (optional allocation_id: an earlier allocation)
    C->>Pay: allocation_for(app, actor) → the current allocation
    Note over C,DB: one cost snapshot: a sync committing meanwhile is not seen
    C->>DB: attempt_allocations(app, actor) → which allocation paid each attempt (#115, C9)
    C->>C: the allocation to reconcile: the current one, or the named one if it is the actor's (else 404)
    C->>DB: projections_and_unprojected(app, actor) → fresh projections (each with its job's runner app), jobs none covers (running, ended since, older evidence version)
    C->>C: classify the uncovered jobs live (running ones are pending) → sum by cost_class the attempts that allocation paid
    C->>DB: unattributed_usage(allocation) (rows whose payment session is no job's)
    C->>Pay: read_allowance(allocation)
    Pay->>Bat: GET /v1/allocations/{id} → spent_usd
    C-->>Op: by_class (with pending) + unattributed + balanced (spent == sum) + other_allocations
```

## 9. Restart recovery

```mermaid
sequenceDiagram
    autonumber
    participant BE as BuilderEngine.start
    participant J as JobService.recover_interrupted
    participant DB as SqlStore
    BE->>J: on start, before serving
    J->>DB: jobs_in_state("running")
    loop each interrupted job
        alt an async job with no attempt, fewer than 3 of its claims counted (ISS-26)
            J->>DB: requeue_unstarted: back to queued, nothing went out
        else any attempt in_flight or payment_sent
            J->>DB: finish_job(uncertain, Failure(interrupted))
        else nothing could have paid
            J->>DB: finish_job(failed, Failure(interrupted))
        end
    end
    BE->>DB: sessions.recover: a session a restart left open ends interrupted (ISS-27)
    BE->>DB: queued_stats: what the async worker finds waiting
    BE->>BE: discovery refresh, then the background loops (discovery, cost sync, retention, the async worker)
```

## 10. Persistent session (M4 · ISS-27)

A session is a job that holds one paid reservation (D70). **The engine proxies all session traffic** (D9):
HTTP, server-sent events and WebSocket, the socket framed by the engine's `start` and `end` frames.

```mermaid
sequenceDiagram
    autonumber
    actor C as Client
    participant E as Engine (SessionService)
    participant O as Orchestrator /apps/{runner}/session
    participant Sg as Signer
    C->>E: POST /v1/sessions {app}
    E->>E: limits, job (mode session), manifest stored before signing (D54)
    E->>O: paid reserve (402, signed, POST) → session_id, app_url, control_url
    E->>Sg: renewals while open (the payment loop, funded in the engine process)
    E-->>C: 201 Session(proxy_path): never app_url or control_url
    C->>E: HTTP / SSE on {proxy_path}/{path} (authenticated every request)
    E->>O: forward to app_url + path, the answer streamed back
    C->>E: WebSocket upgrade on {proxy_path}/{path}
    E->>O: ws(s):// app_url + path
    E-->>C: {type: start}, then the app's frames and the caller's, unchanged, then {type: end, reason}
    C->>E: close, idle, max_duration, release or stop → stop funding, POST control_url/stop, job succeeded
```

## 11. State machines

### Job

```mermaid
stateDiagram-v2
    [*] --> queued: submit (async)
    [*] --> running: run (immediate)
    queued --> running: a worker claims it, its gate first (a worker, a slot, the job), then a compare-and-set
    queued --> failed: cancelled, or past the queue's time limit, nothing paid
    running --> queued: restart or stop before its first attempt, three claims at most
    running --> queued: claimed when no runner could take it, given back uncounted
    running --> succeeded: runner 2xx, an async job's answer stored with its end
    running --> failed: refused everywhere, no allocation, runner 4xx/5xx, signer refusal
    running --> failed: an async answer too large to store, paid
    running --> failed: timeout_s up before a further attempt, no runner called
    running --> uncertain: paid, then timeout or unreachable
    running --> uncertain: restart with an in_flight or paid attempt
    running --> failed: restart, nothing could have paid
    succeeded --> [*]
    failed --> [*]
    uncertain --> [*]: reconciled by an operator
```

### Job cost

```mermaid
stateDiagram-v2
    [*] --> pending: the job is running (it may still pay)
    pending --> none: ended, no attempt opened a payment session
    pending --> observed: ended, every paid attempt has rows
    pending --> pending: ended paid, an applied usage row still missing
    observed --> corrected: the total changed after first observed
    corrected --> corrected: changes again
```
