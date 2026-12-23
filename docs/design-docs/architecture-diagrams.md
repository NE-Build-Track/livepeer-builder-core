# Architecture diagrams

Mermaid diagrams of the components and the key flows. Every box and message uses a real class,
route or table name, so each diagram leads straight to the code. The database ER diagram is
**generated** from `store/schema.py` into [generated/db-schema.md](../generated/db-schema.md#entity-relationship-diagram),
so it can't drift. Layer rules are in [ARCHITECTURE.md](../../ARCHITECTURE.md#layers).

**Keep these current:** when a change alters a flow drawn here, update the diagram in the same change. No check
compares a flow with the code, so a reviewer has to. The class diagrams are elsewhere, and are checked:
[interfaces-and-http-servers.md](interfaces-and-http-servers.md) by `tests/structure/test_diagrams.py`.

| To learn | Read |
| --- | --- |
| What the engine is, and what surrounds it | [1](#1-system-context), [12](#12-deployment-topologies), [3](#3-integration-modes) |
| How it is built, and what you can replace | [2](#2-engine-components), then [interfaces-and-http-servers.md](interfaces-and-http-servers.md) and [extending-the-engine.md](extending-the-engine.md) |
| Who may do what | [4](#4-request-authentication-and-authorization) |
| How a job runs | [6](#6-a-paid-immediate-job-with-failover), [13](#13-a-background-job-modeasync), [10](#10-persistent-session), [15](#15-a-job-over-mcp), and its states in [11](#11-state-machines) |
| How it is paid for | [5](#5-explicit-allotment-per_actor), [14](#14-payment-through-a-clearinghouse) |
| What it cost, and how the books are checked | [7](#7-cost-sync-classification-and-correction), [8](#8-reconciliation), and [the data model in brief](../generated/db-schema.md#the-data-model-in-brief) |
| What a restart does | [9](#9-restart-recovery) |

## 1. System context

Who talks to whom. The engine sits between enterprise applications and Livepeer's network and
payment components. Orchestrators are assumed to exist on the network. `LPB_ROLE` decides what one engine
does: `both`, the default, runs jobs and manages allocations; `work` runs jobs and has its allocations from a
clearinghouse; `clearinghouse` manages allocations for other engines and runs no jobs
([section 12](#12-deployment-topologies) shows where each one runs).

```mermaid
flowchart LR
    subgraph Enterprise["Enterprise (customer-facing)"]
        User(["Customer / agent"])
        App["Enterprise app<br/>accounts, retail pricing, billing"]
        IdP["Enterprise identity provider<br/>(JWT bearer)"]
    end
    subgraph Engine["livepeer-builder (this repo)"]
        API["REST and MCP service<br/>lpb serve"]
        Core["BuilderEngine<br/>discovery, jobs, payments, costs, access"]
        DB[("SQLite / PostgreSQL<br/>lpb_ tables")]
    end
    subgraph Payments["Payment operator (the enterprise itself, or a clearinghouse)"]
        CH["Clearinghouse engine<br/>LPB_ROLE=clearinghouse"]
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
    App -->|"or REST or MCP + engine key / JWT"| API --> Core
    IdP -.->|"tokens"| App
    API -.->|"LPB_AUTH=jwt: the provider's public keys"| IdP
    Core --- DB
    Core -->|"sign, with the actor's payment key"| Signer
    Core -->|"LPB_DISCOVERY_URL: GET /discovery"| DiscSvc
    DiscSvc -->|"GET /discovery (trusted TLS)"| Orch
    Core -->|"both: allot, top up, /v1/usage"| Bat
    Core -->|"work: /v1/clearinghouse/*"| CH -->|"allot, top up, /v1/usage"| Bat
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
    subgraph UI["http/ and mcp_server/ — the service ([server] and [mcp] extras)"]
        direction TB
        Work["work half (both, work): /v1/jobs, /v1/sessions,<br/>/v1/offerings, /v1/costs, /v1/events"]
        Mcp["MCP endpoint (both, work)"]
        Clearinghouse["clearinghouse half (both, clearinghouse):<br/>/v1/clearinghouse/*"]
    end
    subgraph Wiring["runtime/ — app wiring"]
        BE["BuilderEngine.create · start · stop · health"]
    end
    subgraph Services["services/ — business rules"]
        direction LR
        Policy["DefaultPolicy"]
        Keys["KeyService"]
        Disc["DiscoveryService"]
        Jobs["JobService, Dispatcher<br/>AdmissionLimiter, OperationLedger"]
        Pay["PaymentsService"]
        Costs["CostService<br/>CostSyncWorker"]
        Res["Events feed, sessions<br/>StoreEventFeed, SessionService"]
    end
    subgraph Protocols["protocols/ — extension seams (replace without patching core)"]
        direction TB
        PAuth["Authenticator<br/>AccessPolicy"]
        PSec["SecretStore"]
        PNet["DiscoverySource<br/>SelectionPolicy<br/>RunnerTransport"]
        PPay["AllocationManager, AllowanceReader<br/>CredentialResolver, UsageSource"]
        PRes["EventFeed<br/>SessionManager"]
        PStore["EngineStore"]
    end
    subgraph Impl["adapters/ and store/ — implementations"]
        direction LR
        AAuth["AuthenticatorChain<br/>JwtBearerAuthenticator<br/>ApiKeyAuthenticator"]
        ASec["RoutingSecretStore<br/>(Fernet DB)"]
        ASdk["HttpDiscoverySource<br/>SdkRunnerTransport"]
        ABat["both, clearinghouse: BatteriesClient,<br/>BatteriesUsageSource"]
        ACh["work: ClearinghouseAllocations,<br/>ClearinghouseAllowances, ClearinghouseUsage"]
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
itself; in service mode the authenticator chain builds it. MCP is a second way into the service, with the
same credentials and the same chain ([section 15](#15-a-job-over-mcp)).

```mermaid
flowchart LR
    subgraph A["Variant A: imported"]
        AppA["Enterprise backend"] -->|"ActorContext (built after its own login)"| EngA["BuilderEngine"]
    end
    subgraph B["Variant B: service"]
        AppB["Enterprise backend or client"] -->|"Authorization: Bearer lpk_… or a JWT"| Http["REST and MCP service"]
        Http -->|"AuthenticatorChain → ActorContext"| EngB["BuilderEngine"]
    end
    EngA --> Pol["AccessPolicy.check on every operation"]
    EngB --> Pol
```

## 4. Request authentication and authorization

Three questions, in this order: who is it, may this listener serve them, and may they do this to that record.
A refusal of the last kind is a 404, so a caller cannot learn that another actor's job exists.

Reading a job's record and reading its result are two rules. By default an admin or an auditor may read the record of
another actor's job in a tenant it may see. The result is for the job's own actor alone: `result()` checks the owner as
well, and answers anyone else 404.

```mermaid
sequenceDiagram
    autonumber
    actor C as Client
    participant H as http/ (a route)
    participant Chain as AuthenticatorChain
    participant W as JwtBearerAuthenticator (LPB_AUTH=jwt)
    participant K as ApiKeyAuthenticator
    participant S as SqlStore
    participant Svc as JobService
    participant P as DefaultPolicy
    C->>H: GET /v1/jobs/{id} (Authorization: Bearer …)
    H->>Chain: authenticate(AuthRequest)
    opt the engine takes JWTs
        Chain->>W: authenticate(request)
        W-->>Chain: ActorContext, or None for a credential that is not its own
    end
    opt no ActorContext yet
        Chain->>K: authenticate(request)
        opt the token begins lpk_
            K->>S: access_key_by_hash(sha256(token))
        end
        K-->>Chain: ActorContext(actor, tenant, permissions, kind), or None
    end
    alt invalid token, unknown or revoked key, or nobody's credential
        Chain-->>C: NotAuthenticated → 401 + WWW-Authenticate
    else authenticated
        Chain-->>H: ActorContext
        H->>H: listener.check(actor) → 403 if this listener does not take such a credential
        H->>Svc: get(actor, job_id)
        Svc->>P: check(actor, JOBS_READ) → 403 without the permission
        Svc->>S: get_job(job_id) → 404 if there is none
        Svc->>P: check(actor, JOBS_READ, ResourceRef(owner))
        alt the policy denies access
            P-->>Svc: AccessDenied → reported as 404 (existence not revealed)
        else the policy allows it: the job's actor, or an admin or auditor who may see the tenant
            Svc-->>C: Job, the record without its result
        end
    end
```

## 5. Explicit allotment (per_actor)

Money moves only on an admin command, and each one names an `operation_ref`: sent again, it gets the first
answer and allots nothing twice. The payment key goes straight into the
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
    participant L as OperationLedger
    participant B as BatteriesClient
    participant Bat as Batteries management API
    participant Sec as RoutingSecretStore (Fernet DB)
    participant DB as SqlStore (lpb_actors)
    Op->>H: POST {operation_ref, amount: {amount: "1", currency: "USD"}} (the path names the tenant, and a tenant admin's names none)
    H->>Pay: allot(admin, AllotRequest)
    Pay->>Pay: policy.check(ADMIN_ALLOCATIONS, the tenant)
    Pay->>L: run("allot", operation_ref, the request)
    alt this reference has finished
        L-->>Op: the first answer, nothing sent
    else new, or interrupted earlier
        Pay->>DB: get_actor(tenant, actor)
        alt already allotted (under another reference)
            Pay-->>Op: 409 already_allotted, the actor (nothing applied: top it up instead)
        else new
            Pay->>Pay: refuse now if the secret store cannot be written
            Pay->>B: create_key_for_grant(the tenant's id, name, Money, Idempotency-Key)
            B->>Bat: POST /v1/api-keys {grant_id, name, amount_usd}
            Bat-->>B: {allocation_id, id, api_key=lpg_…}
            B-->>Pay: NewAllocationKey (secret is a SecretStr)
            Pay->>Sec: put(name, lpg_…) → Fernet ciphertext in lpb_secrets
            Sec-->>Pay: SecretRef("db:…")
            Pay->>DB: allot_actor(allocation_id, api_key_id, secret_ref), only if the actor is still as it was read
            Pay-->>Op: 201 ActorAllocation (never the key)
        end
    end
```

## 6. A paid immediate job, with failover

The core execution path. The attempt's row is written **before** the runner is called, and the payment's
before the signer is asked, so a crash at any point leaves a record of what may have been paid.

A job moves to another runner when this one was busy (503) or its orchestrator refused the request before the app
ran (404, 409), when the signer refused to pay it, or, with nothing paid, when it could not be
reached. After a payment the next runner must be on **another orchestrator**, and a job makes at most
`LPB_MAX_PAID_ATTEMPTS` paid attempts (2 by default). When a paid runner may have done the work, the job ends
`uncertain`, and nobody else is paid ([the rule](../contracts/engine.md#behavior-the-contract-fixes), D52).

```mermaid
sequenceDiagram
    autonumber
    actor A as Actor
    participant J as JobService, Dispatcher (services/dispatch.py)
    participant Adm as AdmissionLimiter
    participant DB as SqlStore
    participant Pay as PaymentsService
    participant T as SdkRunnerTransport (adapters/sdk.py)
    participant O as Orchestrator / runner
    participant Sg as node signer
    participant Bat as Batteries webhook
    A->>J: run(actor, JobRequest(app, path, payload, operation_ref))
    J->>DB: job_by_operation_ref → 409, unless the earlier job never reached a runner
    J->>Adm: admit(app) → NoCapacity 503 if full (before payment)
    J->>DB: create_job(state=running, fingerprint)
    J->>Pay: credential(actor) → PaymentKey(token, allocation_id), or JobFailed(not_provisioned) before any attempt
    loop each candidate (SelectionPolicy order, max_attempts, one timeout_s for them all)
        J->>DB: start_attempt(outcome=in_flight)
        J->>T: call(runner, request, token)
        T->>Sg: POST /sign-orchestrator-info → the payer's address (nothing is signed for payment)
        T->>O: request + Livepeer-Payer-Address
        O-->>T: 402 challenge (payment_params, manifest_id, payment_url)
        T->>DB: the payment about to be asked for (if this fails, nothing is signed)
        T->>Sg: POST /generate-live-payment (Bearer lpg_…)
        Sg->>Bat: authorize webhook (nested Authorization)
        alt the allowance is used up (402)
            T-->>J: RunnerCallError(payment, allowance_exhausted)
            J->>DB: finish_attempt + finish_job(failed): another runner would not help
        else signer refuses this orchestrator
            T-->>J: RunnerCallError(payment_refused), payment_sent=false
            J->>DB: finish_attempt → the next candidate
        else signer authorizes
            Sg->>Sg: persist create_signed_ticket event (outbox) before replying
            Sg-->>T: payment
            T->>O: request + Livepeer-Payment, Livepeer-Segment
            alt runner answers 2xx
                O-->>T: result
                T-->>J: RunnerReply(payments, payment_sent=true)
                J->>DB: finish_attempt(succeeded, sessions) + finish_job(succeeded, ResultRef)
                J-->>A: JobResult (+ Livepeer-Job-Id)
            else it did not do the work (503, 404, 409)
                J->>DB: finish_attempt → the next candidate on another orchestrator, within LPB_MAX_PAID_ATTEMPTS
            else it may have (timeout, unreachable, 502, 504)
                J->>DB: finish_attempt + finish_job(uncertain), never run again by the engine
            else any other answer
                J->>DB: finish_attempt + finish_job(failed)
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
            W->>DB: rows the engine cannot read or store → lpb_usage_set_aside
            W->>DB: apply_usage(new rows, checkpoint) in one transaction (evidence version +1: jobs with a new row on a payment session)
        end
    end
    C->>DB: settle_waited(when the read began) (evidence version +1: jobs whose payments wait no longer)
    C->>DB: jobs_for_projection() → the open costs with newer evidence
    loop each of them
        C->>DB: job_for_projection(job id) → the job, its evidence version read first
        C->>DB: usage_for_payment_sessions(payment_session_id)
        C->>C: classify → delivered / failed_after_payment / uncertain / pending
        C->>DB: save_projection at that version, never over a newer one: pending, none, or final (observed, then corrected if its fees or an attempt's class or fees changed). Any but pending closes the cost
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
    Op->>C: GET /v1/costs/reconciliation?tenant_id=…&actor_id=alice (optional allocation_id: an earlier allocation)
    C->>Pay: allocation_for(tenant, actor) → the current allocation
    Note over C,DB: one cost snapshot: a sync committing meanwhile is not seen
    C->>DB: attempt_allocations(tenant, actor) → which allocation paid each attempt (#115, C9)
    C->>C: the allocation to reconcile: the current one, or the named one if it is the actor's (else 404)
    C->>DB: projections_and_unprojected(tenant, actor) → fresh projections (each with its job's runner app), jobs none covers (running, ended since, older evidence version)
    C->>C: classify the uncovered jobs live (running ones are pending) → sum by cost_class the attempts that allocation paid
    C->>DB: unattributed_usage(allocation) (rows whose payment session is no job's)
    C->>DB: purged_fees(allocation) (what retention removed)
    C->>Pay: read_allowance(allocation)
    Pay->>Bat: GET /v1/allocations/{id} → what it spent
    C-->>Op: by_class (with pending), unattributed, purged, balanced (spent == the sum of those), other_allocations
```

## 9. Restart recovery

The engine never runs a job again that may have paid. Only the last attempt decides: one the job failed over
from is settled (D52).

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
        else the last attempt may hold a payment for work with an unknown outcome, or had succeeded
            J->>DB: finish_job(uncertain, Failure(interrupted))
        else it cannot
            J->>DB: finish_job(failed, Failure(interrupted))
        end
    end
    BE->>DB: sessions.recover: each session found live is stopped at its stored address, then an open one ends interrupted and an opening one open_failed (ISS-27)
    BE->>DB: queued_stats: what the async worker finds waiting
    BE->>BE: discovery refresh, then the background loops (discovery, cost sync, retention, the async worker)
```

## 10. Persistent session

A session is a job that holds one paid reservation (D70). **The engine proxies all session traffic** (D9):
HTTP, server-sent events and WebSocket. The session's `relay` says how a WebSocket carries its start and end:
`verbatim`, the default, adds nothing to the app's own messages, and `frames` adds the engine's two.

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
    alt relay: verbatim
        E-->>C: the ids in the upgrade's headers, the app's messages, the ending in the close code and reason
    else relay: frames
        E-->>C: {type: start}, the app's messages, {type: end, reason}
    end
    Note over C,O: It ends when the caller closes it, or it is idle, reaches max_duration, loses its funding,<br/>is gone at the node (interrupted), or the engine stops
    E->>O: stop funding, POST control_url/stop
    E->>E: session closed with its ending, job succeeded
```

## 11. State machines

### Job

A job that has ended never changes state again. `uncertain` means that the engine lost the outcome of work that
may have been done and paid for. It never runs such a job again by itself: a person decides.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> queued: submit
    [*] --> running: run, stream, open a session
    [*] --> failed: submit, no allocation
    queued --> running: a worker claims it
    running --> queued: given back before any attempt
    queued --> failed: cancelled or too old
    running --> succeeded: the work was done
    running --> failed: it was not
    running --> uncertain: the outcome was lost
    succeeded --> [*]
    failed --> [*]
    uncertain --> [*]
```

| From `running` to | When |
| --- | --- |
| `queued` (background jobs only) | No runner had room when it was claimed, which is not counted as a try. Or the engine stopped before the first attempt: after three such claims the job fails instead |
| `succeeded` | A runner answered 2xx, and for a background job its answer was stored in the same transaction. Or a session that had opened ended, whatever ended it |
| `failed` | No runner was left to try. A runner's 4xx or 5xx was the job's answer. The actor has no allocation, or its allowance is used up. `timeout_s` ran out before the next runner was called. A background job's answer was too large to store. Or a restart found it, and it cannot hold an unresolved payment |
| `uncertain` | It was paid, or may have been, and then timed out, lost the runner (unreachable, 502, 504) or had its stream cut off. Or the runner answered and the job's end could not be written. Or a restart found it in either position |

### Job cost

A cost is worked out again whenever its evidence changes. It is final when no payment of the job still waits for a
charge ([payments.md](../contracts/payments.md#cost-classification)), and a payment found late can make a final
cost wait again. `corrected` means that its fees, or one attempt's class or fees, are not what a final cost last
said.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> pending: the job runs
    pending --> none: ended, nothing signed
    pending --> observed: ended, no charge awaited
    pending --> corrected: final again, changed
    observed --> corrected: changed
    corrected --> corrected: changed
    observed --> pending: late payment
    corrected --> pending: late payment
```

## 12. Deployment topologies

One program, three arrangements. `LPB_ROLE` says which part of the engine a deployment runs
([RELIABILITY.md](../RELIABILITY.md#configuration)), and a job goes straight from the engine that runs it to an
orchestrator in all three. Boxes are containers, ports are the ones inside each project, and an address with
`127.0.0.1` is published on the host only. The Compose projects are in [deploy/](../../deploy/README.md).

### Self-hosted payments

`deploy/dev-stack`: one engine with both halves, beside its own payment stack.

```mermaid
flowchart LR
    Caller(["Your app or a client"])
    subgraph Host["Compose project livepeer-builder-dev"]
        Engine["engine, LPB_ROLE=both<br/>lpb serve :8080"]
        EngineData[("volume engine-data<br/>SQLite: jobs, costs,<br/>encrypted payment keys")]
        subgraph PayNet["one network namespace"]
            Signer["signer (livepeer-signer) :8937<br/>readiness 127.0.0.1:8938"]
            Batteries["clearinghouse (Batteries)<br/>management API :8081, webhook :8080,<br/>Kafka 127.0.0.1:9092"]
        end
        PaidState[("volume paid-state<br/>ledger, signer outbox")]
        Wallet[/"secrets/: wallet keystore,<br/>its password, the RPC address"/]
        subgraph DiscNet["one network namespace"]
            Discovery["discovery (livepeer-discovery) :8939"]
            Onchain["onchain-discovery<br/>127.0.0.1:8941"]
        end
    end
    Orch["Orchestrators and runners"]
    Chain[("Arbitrum One")]
    Caller -->|"127.0.0.1:8080, engine key or JWT"| Engine
    Engine --- EngineData
    Engine -->|"sign, with the actor's payment key"| Signer
    Engine -->|"allot, top up, usage"| Batteries
    Engine -->|"GET /discovery"| Discovery
    Engine ==>|"the job, with its payment"| Orch
    Signer -->|"webhook: may this key pay?"| Batteries
    Signer -->|"signing events"| Batteries
    Signer --- PaidState
    Batteries --- PaidState
    Wallet --> Signer
    Signer -.->|"RPC"| Chain
    Discovery --> Onchain
    Discovery -->|"GET /discovery"| Orch
    Onchain -.->|"RPC"| Chain
```

The signer shares Batteries' network namespace because Kafka listens on that namespace's loopback. The wallet's
key is mounted into the containers of the payment stack and never into the engine's.

### A payment clearinghouse and an enterprise

`deploy/clearinghouse` and `deploy/enterprise`: two companies, two engines. The clearinghouse holds the wallet and
runs no job. The enterprise runs its jobs and holds no wallet. The decisions behind it are D84 to D87 in
[m4-decisions.md](m4-decisions.md).

```mermaid
flowchart LR
    App(["Enterprise app"])
    subgraph Ent["Enterprise: Compose project lpb-enterprise"]
        Work["engine, LPB_ROLE=work<br/>:8080, published on 127.0.0.1:8280"]
        WorkData[("volume engine-data<br/>jobs, results, costs,<br/>encrypted payment keys")]
    end
    subgraph Edge["network lpb-clearinghouse-edge"]
        Public["clearinghouse:8080<br/>the engine's public listener"]
        Relay["signer:8937<br/>signer-relay, one TCP port"]
    end
    subgraph Clr["Clearinghouse: Compose project lpb-clearinghouse, network inside"]
        Clear["engine, LPB_ROLE=clearinghouse<br/>private listener 127.0.0.1:8081"]
        ClearData[("volume engine-data<br/>tenants, allocations,<br/>no payment key")]
        subgraph PayNet["one network namespace"]
            Signer["signer :8937"]
            Batteries["batteries :8081<br/>webhook, ledger, Kafka on loopback"]
        end
        Discovery["discovery :8939"]
        Wallet[/"wallet key folder,<br/>mounted read-only"/]
    end
    Admin(["Clearinghouse admin"])
    Orch["Orchestrators and runners"]
    App -->|"REST or MCP"| Work
    Work --- WorkData
    Work -->|"tenant admin key: allot, allowance,<br/>usage, runner list"| Public
    Work -->|"each payment, with the actor's payment key"| Relay
    Work ==>|"the job, with its payment"| Orch
    Public --> Clear
    Relay --> Signer
    Admin -->|"docker compose run private"| Clear
    Clear --- ClearData
    Clear -->|"grants, allocations, usage"| Batteries
    Clear --> Discovery
    Signer -->|"webhook: may this key pay?"| Batteries
    Wallet --> Signer
    Discovery --> Orch
```

### Embedded in your backend

The engine runs inside your Python process. Either payment arrangement above can stand behind it.

```mermaid
flowchart LR
    Users(["Your users"])
    subgraph Proc["Your backend, one process"]
        App["Your routes, sign-in,<br/>prices and billing"]
        Engine["BuilderEngine"]
        App -->|"ActorContext, JobRequest"| Engine
        Engine -->|"JobResult, JobCost"| App
    end
    DB[("Your SQLite or PostgreSQL<br/>lpb_ tables")]
    subgraph Pay["Payments: self-hosted, or a clearinghouse"]
        Signer["signer"]
        Alloc["Batteries, or the<br/>clearinghouse's engine"]
    end
    Disc["Discovery, or the<br/>clearinghouse's runner list"]
    Orch["Orchestrators and runners"]
    Users --> App
    Engine --- DB
    Engine -->|"sign"| Signer
    Engine -->|"allot, usage"| Alloc
    Engine -->|"GET"| Disc
    Engine ==>|"the job, with its payment"| Orch
```

### Who holds what

| What | Where it is | Where it never goes |
| --- | --- | --- |
| The wallet's key | The payment stack, for the signer | Any engine, any caller |
| An actor's payment key (`lpg_…`) | Encrypted in the secret store of the engine that runs the jobs. Batteries issued it | The caller. A clearinghouse passes it on in its answer and stores none |
| The key that encrypts those (`LPB_SECRET_KEY`) | The settings of the engine that runs the jobs | The database |
| An engine access key (`lpk_…`) | Its holder. The engine stores its hash | The engine's database, logs |
| Prompts and results | The caller, the engine that runs the job, the orchestrator and its runner. A background job's request and result are also stored in that engine's database | The signer, Batteries, the clearinghouse |

With [deploy/postgres](../../deploy/postgres/README.md) an engine keeps its records in a `postgres` service of
the same project instead of a SQLite file. Nothing else in these pictures changes.

## 13. A background job (`mode="async"`)

Submitting a job does not wait for it to run. The queue is a table, so a restart loses no job, and one worker loop in
the engine's process claims from it ([engine.md](../contracts/engine.md#async-jobs)).

**The answer and the work are independent once the job is stored.** The worker may dispatch the job and pay for it even
if the 202 never reaches the caller. After a lost answer, submit again with the same `operation_ref`: a new reference
could pay for the work twice.

**A repeat can queue new work.** It is answered with the job its reference names, unless that job failed before any
runner accepted it **and no attempt sent a payment**. A job cancelled or expired while queued is one of those, so
repeating its submit queues a new job, which is paid for when it runs. A job whose runners all refused it after a payment
is not: the repeat is answered with that job. To learn a job's state without starting anything, read it with
`GET /v1/jobs/{id}` ([idempotency](../contracts/engine.md#idempotency)).

```mermaid
sequenceDiagram
    autonumber
    actor C as Client
    participant J as JobService
    participant DB as SqlStore
    participant W as AsyncJobWorker
    participant D as Dispatcher
    participant O as Orchestrator / runner
    C->>J: POST /v1/jobs {mode: "async"} → submit(actor, request)
    J->>DB: job_by_operation_ref: does a job hold this reference?
    alt it does, and the job is waiting, running, paid for, or may have reached a runner
        J-->>C: 200 with that job, Idempotent-Replayed: true. Nothing is queued
    else no job does, or its job failed before any runner accepted it and no attempt sent a payment
        J->>D: check_allocation(actor)
        alt the actor has no allocation
            J->>DB: create_job(failed, not_provisioned)
            J-->>C: 402 JobFailed. Nothing is queued
        else it has one
            J->>DB: enqueue_job(queued), or NoCapacity 503 at LPB_ASYNC_MAX_QUEUED
            J->>W: queued(job) wakes the loop
            J-->>C: 202 Job(queued) + Location
        end
    end
    Note over C,O: A queued job is stored: the worker runs it whether or not the 202 arrived
    loop while jobs wait
        W->>DB: expire_queued: waited too long, failed (queue_expired), nothing paid
        W->>W: reserve a worker and a slot for the app
        W->>DB: claim_job: queued → running, timeout_s counts from here
        W->>D: dispatch(job, actor, request)
        alt no runner has room now
            D-->>W: NotNow
            W->>DB: requeue_unstarted: back to queued, not counted as a try
        else a runner answers
            D->>O: the paid call of section 6
            O-->>D: result
            W->>DB: finish_job_with_result: the end and the bytes, in one transaction
        else refused, timed out, or cut off
            W->>DB: finish_job(failed or uncertain)
        end
    end
    loop until it has ended
        C->>J: GET /v1/jobs/{id} → state, Retry-After while it has not ended
    end
    C->>J: GET /v1/jobs/{id}/result
    J->>DB: read_result: the job's own actor only
    J-->>C: the runner's bytes, 410 once they expired
```

## 14. Payment through a clearinghouse

Two engines, one payment. The enterprise's engine is handed its actor's payment key once and signs with it at the
clearinghouse's published signer. The clearinghouse's engine is in neither the signing path nor the job's path.

```mermaid
sequenceDiagram
    autonumber
    actor Adm as Tenant admin
    participant E as Enterprise engine (work)
    participant Sec as its SecretStore
    participant CE as Clearinghouse engine
    participant Bat as Batteries
    participant Sg as Published signer
    participant O as Orchestrator / runner
    rect rgb(245, 245, 245)
        Note over Adm,Bat: Once for each actor: an allocation
        Adm->>E: engine.payments.allot(admin, AllotRequest)
        E->>CE: POST /v1/clearinghouse/actors/{actor_id}/allocation (tenant admin key)
        CE->>CE: the key names the tenant, so the route does not
        CE->>Bat: POST /v1/api-keys {grant_id, amount_usd}
        Bat-->>CE: allocation_id, api_key=lpg_…
        CE-->>E: the allocation and its key, this once, Cache-Control: no-store
        E->>Sec: put(lpg_…), encrypted
    end
    rect rgb(245, 245, 245)
        Note over E,O: Every paid job
        E->>O: request
        O-->>E: 402 challenge
        E->>Sg: POST /generate-live-payment (Bearer lpg_…)
        Sg->>Bat: webhook: may this key pay?
        Bat-->>Sg: yes, or the allowance is used up
        Sg-->>E: a signed payment
        E->>O: request + Livepeer-Payment
        O-->>E: result
    end
    rect rgb(245, 245, 245)
        Note over E,Bat: Later: what it cost
        Sg->>Bat: signing event, through Kafka
        E->>CE: GET /v1/clearinghouse/usage (tenant admin key)
        CE->>Bat: GET /v1/usage?grant_id=the tenant's
        Bat-->>CE: rows
        CE-->>E: this tenant's rows only
        E->>E: match each row to its job by payment_session_id
    end
```

## 15. A job over MCP

MCP is a second transport over the same engine: the same authenticators, the same policy and the same `jobs.run` as
REST ([mcp.md](../contracts/mcp.md)). The engine's HTTP app serves it when `LPB_MCP` is on.

```mermaid
sequenceDiagram
    autonumber
    actor M as MCP client (an AI assistant)
    participant G as McpGate
    participant Ch as AuthenticatorChain
    participant T as run_job (mcp_server/tools.py)
    participant J as engine.jobs (JobService)
    M->>G: POST /mcp, tools/call run_job (Authorization: Bearer lpk_… or a JWT)
    G->>G: an Origin that is not allowed → 403
    G->>Ch: authenticate(AuthRequest(endpoint="mcp"))
    alt no credential, or one refused
        Ch-->>G: None or NotAuthenticated
        G-->>M: 401 + WWW-Authenticate (with resource_metadata when LPB_MCP_RESOURCE is set)
    else recognized
        Ch-->>G: ActorContext
        G->>T: the call, its actor on the request scope
        T->>J: run(actor, JobRequest)
        loop every 5 s, for a client that sent a progressToken
            T-->>M: progress "running, Ns"
        end
        alt JobResult
            J-->>T: JobResult
            T-->>M: the job, and the runner's answer as text, image, audio or a blob
        else an EngineError
            J-->>T: raises
            T-->>M: isError: true, with REST's problem and its status
        end
    end
```

An app only persistent runners serve is used through a session ([section 10](#10-persistent-session)). The gate and
the errors are the same, and it also tells `open_session` whether its answer was sent.

```mermaid
sequenceDiagram
    autonumber
    actor M as MCP client (an AI assistant)
    participant T as the session tools (mcp_server/session_tools.py)
    participant S as engine.sessions (SessionService)
    M->>T: open_session(app, first_call)
    T->>S: open(actor, SessionRequest), paid until the session ends
    S-->>T: Session
    opt first_call, and no repeat of an operation_ref
        T->>S: forward(first_call)
        S-->>T: the app's answer
    end
    alt the answer was sent
        T-->>M: the session, with first_answer or first_error
    else the client has gone, and no other call told the session's id
        T->>S: close(session)
    end
    loop until the client has what it needs
        M->>T: call_session(session_id, method, path)
        T->>S: forward(request)
        S-->>T: the app's answer
        T-->>M: the answer as text, image, audio or a blob
    end
    M->>T: close_session(session_id)
    T->>S: close(session)
    T-->>M: Session, as it ended
```
