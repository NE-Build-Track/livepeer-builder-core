# A built-in usage stream for tenants

**Status:** proposed on 16 December 2026 by John, for Mike. Nothing here is built.
**Would touch:** D75 point 1 (the events feed is pulled), D84 point 3 (how a tenant's engine reads usage) and D85
point 1 (who reaches Batteries) ([decisions](m4-decisions.md)).
**Builds on:** one cost follow-up for each job, proposed in #309.
**Read at:** `releases/m4` `6a1a1683`, Batteries `3ce0471`, livepeer/node `7fafb26` (v1.0.13).

## In short

A tenant's engine asks the clearinghouse for usage over HTTPS. Nothing tells it, or the tenant's own systems, that a
charge has arrived.

Batteries has a Kafka topic, but a tenant cannot read it. Its events name no tenant, and Batteries has not accepted them
yet. So the clearinghouse engine gets a small broker of its own, inside its API:

- a reader opens the usage route that exists, with the auditor key that exists, and keeps it open;
- the engine sends each new charge of that tenant, and nothing of another's;
- the same part serves the events feed of a tenant's own engine.

There is no new service to deploy, and no change is needed at the signer, the SDK or Batteries.

## Today

1. The signer writes one event for each signing to Batteries' Kafka topic (`livepeer-signing`).
2. Batteries reads it. It accepts the event and charges the allocation, or sets it aside (`internal/store/ingest.go`).
3. A tenant's engine reads its usage at `GET /v1/clearinghouse/usage`. The clearinghouse engine asks Batteries for that
   tenant's rows only, and keeps no copy (`services/tenant_usage.py`).

**Why a tenant cannot read Batteries' Kafka:**

| Problem | Source |
| --- | --- |
| An event names the payment session (`auth_id`), and no tenant, grant or allocation | `signer/events.go` (livepeer/node) |
| It is not a charge yet. Batteries can still set it aside, for example when it does not match its session | `internal/store/ingest.go` |
| The embedded broker gives a user rights on one topic, the one with every tenant's events | `internal/kafka/security.go` |
| A new user or permission needs a restart | minikafka's README |
| It listens on a loopback or private address only, and has no TLS of its own | `internal/app/server.go`, `SECURITY.md` |

## The design

```mermaid
flowchart TB
    Signer["livepeer/node signer"] -->|"signing event"| Kafka[["Batteries' Kafka"]]
    Kafka --> Bat["Batteries: accepts the charge"]
    Kafka -->|"signal: a charge is coming"| CH
    Bat -->|"GET /v1/usage, one tenant"| CH["Clearinghouse engine<br/>built-in broker"]
    CH -->|"GET /v1/clearinghouse/usage, held open"| WA["Tenant A's engine<br/>built-in broker"]
    CH -->|"the same route, tenant B's auditor key"| SB["Tenant B's billing system"]
    WA -->|"GET /v1/events, held open"| SA["Tenant A's own systems"]
```

### 1. It works like Kafka, over the API that exists

| Kafka | Here |
| --- | --- |
| A topic for each tenant | The route. The key names the tenant, so no request can ask for another's |
| Users and permissions | The tenant's auditor or admin key |
| Offset and replay | The cursor of the route. A reader keeps its own, and can start again from the beginning |
| A fetch that waits | One response that stays open (`Accept: text/event-stream`). An idle reader sends no request |
| The stored log | Batteries' usage list, and the engine's event log. A charge is not stored a second time |
| Groups that share the work | None. Each reader reads everything |

**It does not speak Kafka's protocol.** For that we would write and secure a Kafka server in Python, with a second
port, a certificate and another kind of password. A tool that reads only Kafka needs a small bridge, which reads the
stream and writes to the tenant's own Kafka.

### 2. How a charge reaches its tenant

1. The clearinghouse engine reads the signing event from Batteries' Kafka.
2. It finds the tenant: the session's allocation (`GET /v1/sessions/{id}`), and the allocation's grant
   (`GET /v1/allocations/{id}`). The grant's id is the tenant's id (D83). Neither link changes, so it keeps the answer
   in memory.
3. It wakes the open streams of that tenant. When there is none, it does nothing.
4. Each stream reads the tenant's usage from its own cursor (`TenantUsageSource.tenant_page`), and sends what is new.

**The event is only a signal, and is never passed on.** What a tenant gets is always a row from Batteries' own tenant
filter. So a mistake in step 2 can wake the wrong stream, and cannot show it another tenant's charge.

**The signal can come before Batteries has accepted the charge.** The event's id is also on the usage row
(`event_id`), so the stream knows which row it waits for. It looks again a few times, for about 8 seconds, and then
stops. A charge that comes after that goes out with the next signal or when the reader connects again.

**Nothing about the signals is stored.** The engine reads the topic from its end. A stream reads up to the newest row
when it opens, so a signal that was missed while the engine was down costs nothing.

### 3. What a reader sees

The two routes keep their JSON answer. With `Accept: text/event-stream` they answer a stream:

| Part | What it is |
| --- | --- |
| `data` | One page, the same JSON as without the stream: `UsagePage`, or `EventPage` |
| `id` | Where to continue. For usage it is the cursor, and for events the log's `epoch` and the `sequence` |
| `Last-Event-ID` (request header) | The last `id`, to continue after a break |
| A comment, about every 25 s | Keeps proxies from closing an idle connection |

- **Delivery is at least once.** Batteries gives no cursor after its last page, so a reader that connects again gets
  that page again, and drops the rows it has, by `id`. Cost sync does this already.
- **A cursor that can no longer be used** ends the stream with the problem the JSON route answers: 410 for events
  ([events.md](../contracts/events.md#when-a-cursor-expires)), and a start from the beginning for usage.
- **A stream ends after an hour,** and the reader connects again.

### 4. Where it goes in the package

| Part | Half | What it does |
| --- | --- | --- |
| `services/broker.py` (new) | Shared | Keeps the open streams, wakes them by tenant, and reads the next page for each. It knows nothing of HTTP, Kafka, usage or jobs |
| `http/event_stream.py` (new) | Shared | Writes pages as `text/event-stream`, with `Last-Event-ID` and the comment that keeps a connection open |
| `UsageSignals` (new optional port) | Clearinghouse | "This session has a charge", one after the other |
| `LiveUsageSource` (new optional port) | Beside `UsageSource` | Usage pages as they come |
| `adapters/batteries_signals.py` (new) | Clearinghouse | `UsageSignals` over Batteries' Kafka |
| `services/usage_stream.py` (new) | Clearinghouse | Finds the tenant of a signal, and wakes the broker |
| `adapters/clearinghouse.py` | Work | `ClearinghouseUsage` is also a `LiveUsageSource` |
| `http/clearinghouse.py`, `http/work.py` | Each its own | The two routes answer a stream when asked for one |

The broker fits both routes as it is, because `TenantUsage.page` and `StoreEventFeed.after` already answer "what comes
after this cursor, for this reader". In the `work` role the signal is local: the store wakes the broker after it has
committed an event. No Kafka is involved there.

`tests/structure/test_two_halves.py` names each new module and port, and `test_layers.py` holds the imports. The broker
runs in `lpb serve`. It keeps its streams in memory, which is sound because one engine process owns a database (T44).

### 5. What it does for costs

A tenant's engine keeps one stream open, and stores each page under the cursor that cost sync uses, because it is the
same list. With #309, a job's follow-up looks at the stored charges first. A minute after the job they are there, and
it makes no request.

**No cost depends on the stream.** When it is closed, the follow-up and the 6-hour sweep do what #309 says.

## When something goes wrong

| Case | What happens |
| --- | --- |
| **Batteries' Kafka cannot be reached** | Open streams stay open and get no news. The engine tries again, and health says so. When it is back, every open stream reads once |
| **Batteries accepts a charge late** | It goes out with the next signal or connection. A job's cost comes from its follow-up or the sweep |
| **Batteries sets the event aside** | The stream stops looking after about 8 seconds. Nothing is sent, and the operator sees it at Batteries, as now |
| **The clearinghouse engine restarts** | Readers connect again and continue from their last `id` |
| **A reader is slow** | It reads the next page when it has taken the last. Nothing queues in the engine, and no other reader waits |
| **A key is revoked** | The key is checked again before each page, so none follows |

## Security

- **The tenant comes from the key, and never from the request.** The stream goes through the checks of the JSON route
  (`own_grant_tenant`).
- **The Kafka credential can read every tenant's events.** It is read-only, and only the clearinghouse engine holds
  it. D85 stays true: that engine is the only way to Batteries. But it now holds one credential more.
- **The number of open streams is limited for each tenant,** so that one cannot use up the engine.
- **A stream says when a charge was made,** and only to its own tenant. It shows nothing of how busy the others are.

## What it costs

| Where | What |
| --- | --- |
| Package | An optional Kafka client (`aiokafka`, Apache-2.0), as an extra (`[kafka]`), for the clearinghouse role. Without it the JSON routes work as today, and a usage stream gets news only when it connects |
| Deployment | Batteries' Kafka moves from loopback to a fixed private address on the `inside` network, and the signer's `Broker` setting with it. Its port stays unpublished. [Why no relay](#checked) |
| Credentials | A read-only Kafka user for the engine, and `sessions.read` for its Batteries token (`deploy/clearinghouse/config/init-secrets.py`) |
| Network | One connection for each reader. A proxy in front of the engine must allow a long response |

**A tenant should bill from its own engine's cost events,** and use the usage stream to check them. A charge alone
does not say whether the job was delivered, or was paid twice after a failover (#86).

## What is left out

- **Kafka's protocol, and groups of readers.** To add when a tenant has a tool that cannot use HTTPS.
- **Posting events to a tenant's URL** (#124).
- **A stream for the `both` role's own cost sync.** That engine is beside Batteries, and the follow-up in #309 is
  enough.
- **A cost before the minute,** as soon as the last charge has come. It can follow when the stream has proved itself.

## Checked

On 16 December 2026, on one host, with Batteries built from `3ce0471` and `aiokafka` 0.15.0. Test events and throwaway
credentials: no signer, no wallet and no payment.

| Question | Result |
| --- | --- |
| Can a Python client read the embedded broker? | Yes, with SCRAM-SHA-512 and without a group, from the topic's end. `confluent-kafka` 2.16.2 reads it too |
| How fast is the signal? | About 1 ms, over 200 events |
| Is the charge accepted by then? | It was there at the first look for 199 of 200. The other took 43 ms. A busy host can be slower |
| Is the tenant found? | Yes, for two tenants: session, allocation, grant. Neither's usage had a row of the other's |
| Does a rejected event show? | On the raw topic yes, in the tenant's usage no |
| After 45 s idle, or a restart of the broker? | The same reader went on |
| Can the engine's user write? | No. A wrong password is refused too |

**Why no relay.** A Kafka broker tells each client which address to use, and Batteries has one address for all. Left on
loopback, it sends the engine to the engine's own loopback. Set to a relay's address, it sends the signer there too. With
the relay down, the signer's side could not write in the test. Charges would then wait at the signer, and Batteries' lag
check would not see it, because it covers only events that reached Kafka. With a private address that both reach, neither
happens: a reader in a container got its events that way, and the broker's host wrote to the same address.

**Not checked:** the real signer against that address, the full Compose project, and a broker under load.

## Tests that decide it

- [ ] The clearinghouse deployment with Batteries' Kafka on a fixed private address: the signer writes, the engine reads,
      and nothing outside the project reaches the port.
- [ ] Two tenants with open streams that pay at once: each gets its own charges, and no other.
- [ ] A cursor or a `Last-Event-ID` of another tenant is refused.
- [ ] A signal for the wrong tenant: its stream wakes and sends nothing.
- [ ] A charge reaches an open stream without a request from the reader. An hour without charges causes none.
- [ ] A signal that comes before the charge is accepted: the charge is sent. One that is set aside: the looking ends.
- [ ] A reader that breaks off and continues misses nothing, also when the engine restarted.
- [ ] A revoked key gets no further page.
- [ ] A slow reader delays no other, and the engine's memory does not grow.
- [ ] The stream is off: every cost is the same.
- [ ] `/v1/events` through the same broker: an actor gets its own events, and an auditor its tenant's. An expired cursor
      ends the stream with a 410 problem.

## Decided

| Question | Answer (John, 16 December 2026) |
| --- | --- |
| Who reads? | Tenants' engines, and tenants' own billing and analytics systems |
| What is the broker? | Built into the engine's API, read with an auditor key, with nothing for a tenant to set up |
| Where does it run? | In the clearinghouse role and in the `work` role, from one part |
| What says that a charge is coming? | Batteries' Kafka topic |

## To decide

1. **For Mike:** is a stream over HTTPS enough for tenants' own systems, or must it speak Kafka's protocol?
2. **For Mike:** may the clearinghouse engine hold a read credential for Batteries' Kafka? Without it there is no change
   to Batteries' address, no Kafka client and no credential, and the engine asks Batteries every 2 seconds, once for
   all tenants.
3. **For Mike:** does this replace #124, or stand beside it?
