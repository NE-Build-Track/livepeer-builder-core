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

There is no new service to deploy, and no code changes at the signer, the SDK or Batteries. **The clearinghouse
deployment does change:** Batteries' Kafka moves from loopback to a private address, the signer's `Broker` setting moves
with it, and the engine gets a read-only Kafka user and `sessions.read` ([what it costs](#what-it-costs)). That is for
Mike to allow ([question 2](#to-decide)).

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

Each arrow shows which way the data goes.

```mermaid
flowchart TB
    Signer["livepeer/node signer"] -->|"signing event"| Kafka[["Batteries' Kafka"]]
    Kafka --> Bat["Batteries: accepts the charge"]
    Kafka -->|"signal: a charge is coming"| CH
    Bat -->|"one tenant's accepted charges,<br/>when the engine asks (GET /v1/usage)"| CH["Clearinghouse engine<br/>built-in broker"]
    CH -->|"its charges, on the open<br/>GET /v1/clearinghouse/usage"| WA["Tenant A's engine<br/>built-in broker"]
    CH -->|"its charges, on the same route<br/>with tenant B's auditor key"| SB["Tenant B's billing system"]
    WA -->|"its events, on the open<br/>GET /v1/events"| SA["Tenant A's own systems"]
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
stops. A charge that is accepted later goes out with that tenant's next signal, or when the reader connects again, which
is within the hour.

**Nothing about the signals is stored, so every gap in them is followed by one read.** The engine reads the topic from
its end. Each time it connects to Kafka, for the first time or again, every open stream then reads once from its cursor,
also when the break was too short for health to report it. A new stream is registered for signals first, and then reads
up to the newest row. So a charge whose signal nobody saw is still sent.

### 3. What a reader sees

The two routes keep their JSON answer. With `Accept: text/event-stream` they answer a stream:

| Part | What it is |
| --- | --- |
| `data` | One page, in the JSON of the route: `UsagePage`, or `EventPage`. It has only what this stream has not sent yet, and an empty page is not sent |
| `id` | Where to continue. For usage it is the page's `next_cursor`, or on the last page, where that is empty, the cursor the page was read with. For events it is the page's `epoch` and `next_cursor` |
| `Last-Event-ID` (request header) | The last `id`, to continue after a break. It goes before a cursor in the URL |
| `event: problem` | The last message of a stream that cannot go on (below) |
| A comment, about every 25 s | Keeps proxies from closing an idle connection |

- **Delivery is at least once.** Batteries gives no cursor after its last page. So `id` follows the rule of cost sync
  (`page.next_cursor or cursor`, `services/costs.py`): a reader that connects again gets its last page again, at most
  1,000 rows and never the whole history, and drops the rows it has, by `id`. While the grant has only one page there is
  no cursor yet, and the message has no `id`.
- **The last page grows.** Each signal reads it again, so an open stream remembers the ids of the rows it sent from that
  page, and sends the others.
- **A refusal before the stream opens** is the answer of the JSON route, with its status: 410 `cursor_expired` for
  events, 400 `cursor_mismatch` for a usage cursor that Batteries refuses, 401 or 403 for the key. After a
  `cursor_mismatch` the reader starts from the beginning by its own choice, as cost sync does.
- **A refusal after it has opened** cannot change the status, which was 200. The stream sends one `event: problem`, with
  the problem JSON of the route, and closes. For events that has the `floor`, `resume_after` and `epoch` that a
  [resync](../contracts/events.md#resync) needs. A reader that ignores it and connects again gets the same refusal as a
  status. A page that Batteries fails to answer ends the stream the same way, and the reader connects again.
- **An events position belongs to its reader,** as in the JSON route. One of another reader never shows that reader's
  events. But it is refused only when it is of another `epoch`, before the floor, or past the reader's last event. In
  between it is accepted, and the reader can miss events of its own. A usage cursor of another tenant is always refused.
- **A stream ends after an hour,** and the reader connects again.

### 4. Where it goes in the package

| Part | Half | What it does |
| --- | --- | --- |
| `services/broker.py` (new) | Shared | Keeps the open streams, wakes them by tenant, and reads the next page for each. It knows nothing of HTTP, Kafka, usage or jobs |
| `http/event_stream.py` (new) | Shared | Writes pages as `text/event-stream`, with `Last-Event-ID`, the comment that keeps a connection open, and the problem that ends a stream |
| `UsageSignals` (new optional port) | Clearinghouse | "This session has a charge", one after the other |
| `LiveUsageSource` (new optional port) | Beside `UsageSource` | Usage pages as they come |
| `adapters/batteries_signals.py` (new) | Clearinghouse | `UsageSignals` over Batteries' Kafka |
| `services/usage_stream.py` (new) | Clearinghouse | Finds the tenant of a signal, and wakes the broker. Reads a tenant's usage for a stream, with the rules for its last page: which `id` it has, and which rows were sent |
| `adapters/clearinghouse.py` | Work | `ClearinghouseUsage` is also a `LiveUsageSource` |
| `http/clearinghouse.py`, `http/work.py` | Each its own | The two routes answer a stream when asked for one |

The broker fits both routes, because `TenantUsage.page` and `StoreEventFeed.after` already answer "what comes after this
cursor, for this reader". Only usage needs the rules for a last page, so they are not in the broker. In the `work` role
the signal is local: the store wakes the broker after it has committed an event. No Kafka is involved there.

`tests/structure/test_two_halves.py` names each new module and port, and `test_layers.py` holds the imports. The broker
runs in `lpb serve`. It keeps its streams in memory, which is sound because one engine process owns a database (T44).

### 5. What it does for costs

A tenant's engine keeps one stream open, and stores each page under the cursor that cost sync uses, because it is the
same list. With #309, a job's follow-up looks at the stored charges first, 5 seconds after the job ended. When the
stream has brought them all by then, it makes no request.

**No cost depends on the stream.** When it is closed, the engine reads usage when #309 says: at the follow-up, at the
two retries and then every hour while a cost is open, and every 6 hours when none is.

## When something goes wrong

| Case | What happens |
| --- | --- |
| **Batteries' Kafka cannot be reached** | Open streams stay open and get no news. The engine tries again, and health says so. After every new connection, however short the break, each open stream reads once |
| **Batteries accepts a charge after the 8 seconds** | It goes out with the tenant's next signal, or at the next connection, within the hour. A job's cost does not depend on that: the reads of #309 find the charge too |
| **Batteries sets the event aside** | The stream stops looking after about 8 seconds. Nothing is sent, and the operator sees it at Batteries, as now |
| **The clearinghouse engine restarts** | Readers connect again and continue from their last `id` |
| **A reader is slow** | It reads the next page when it has taken the last. Nothing queues in the engine, and no other reader waits |
| **A key is revoked** | The key is checked again before each page, so none follows: the stream ends with a 401 problem |
| **Retention passes a slow reader's position** (events) | The stream ends with the 410 problem, and the reader does a resync |

## Security

- **The tenant comes from the key, and never from the request.** The stream goes through the checks of the JSON route
  (`own_grant_tenant`).
- **The Kafka credential can read every tenant's events.** It is read-only, and only the clearinghouse engine holds
  it. That engine stays the only way to Batteries for a tenant (D85 point 1). But it holds one credential more, and
  Batteries' Kafka leaves loopback.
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
- [ ] A usage cursor or `Last-Event-ID` of another tenant is refused with 400, and the stream does not open.
- [ ] An events position of another reader: none of that reader's events is ever sent. One of another `epoch`, or past
      the reader's last event, is refused with 410.
- [ ] A signal for the wrong tenant: its stream wakes and sends nothing.
- [ ] A charge reaches an open stream without a request from the reader. An hour without charges causes none.
- [ ] A charge that is accepted within 8 seconds after its signal is sent at once. One that is accepted later is sent
      with the next signal or connection. One that is set aside: the looking ends.
- [ ] The engine loses Kafka for a moment, and a charge is made in the gap: it is sent without another signal.
- [ ] A reader that breaks off and continues misses nothing, also when the engine restarted. With several pages of
      usage, it gets only the last page again.
- [ ] A charge is added to a page that was sent in part: only the new row is sent.
- [ ] A revoked key gets no further page, and the stream ends with the 401 problem.
- [ ] A slow reader delays no other, and the engine's memory does not grow.
- [ ] The stream is off: every cost is the same.
- [ ] `/v1/events` through the same broker: an actor gets its own events, and an auditor its tenant's. An expired
      position is a 410 before the stream opens. After that it is a problem message with `floor`, `resume_after` and
      `epoch`.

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
