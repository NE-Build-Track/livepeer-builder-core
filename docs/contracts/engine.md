# Engine contract: discovery, jobs, results, usage

**Ticket:** ISS-02 (streaming: M3, [plan](../exec-plans/completed/streaming-jobs.md); async jobs: M4, ISS-26;
persistent sessions: M4, ISS-27) · **Code:** `contracts/discovery.py`, `contracts/jobs.py`,
`contracts/sessions.py`, `services/discovery.py`, `services/jobs.py`, `services/dispatch.py`,
`services/async_jobs.py`, `services/sessions.py` · **Status:** immediate, streamed, async and session
execution implemented.

Every model is a frozen pydantic v2 class. The same class is used in-process and as the REST
schema ([generated/openapi.json](../generated/openapi.json)), so the two integration modes cannot
drift. Times are UTC. Money is `Decimal`. Engine IDs are UUIDs.

## Discovery

`DiscoveryService` keeps a snapshot of advertised runners from its `DiscoverySource`. It is refreshed every
`discovery_interval_s` and counts as stale after three missed intervals. The source is
`HttpDiscoverySource`, which reads livepeer/node's `/discovery` contract from `LPB_DISCOVERY_URL`
([discovery.md](discovery.md)). An engine does not start without that URL; settings without it are read
([discovery.md](discovery.md#what-the-engine-reads)). The signer only signs; it is not a discovery source
(D43, superseded by D63 except for that). An enterprise changes which runners are visible by wrapping the
source through `decorate`.

`offerings(app=None)` is public: it takes no actor and checks no permission, and `GET /v1/offerings`
needs no key (D51, proposed, [#5](https://github.com/NE-Build-Track/livepeer-builder-core/issues/5)).
The handler returns the full `Offering`: modes, the rate range with each rate's source and age, whether
a rate is missing or stale, `runner_count` and `ready_count`. It has no runner URL. `runners(actor, app)`
returns runner URLs and still checks `discover`.

| Model | Meaning |
| --- | --- |
| `Runner` | One advertised runner: `url`, `app`, `mode` (`single-shot` or `persistent`), `orchestrator_url`, `capacity`, `capacity_used`, `capacity_available`, `price_info` as advertised, `observed_at`, and what the runner registered: `version`, `metadata`, `gpu` and `openapi_url`. The engine never interprets `metadata` and never fetches `openapi_url` |
| `NetworkRate` | A wholesale network rate exactly as advertised: `amount`, `currency`, `unit`, `price_usd`, `source`. `amount` is `0` (free) or from `1e-300` to below `1e300` from any source, so the engine can always pad a positive amount into a positive float ceiling above the price; it never signs for `0`. Not a job quote and not a retail price ([Rates](#rates-iss-10)) |
| `ObservedRate` | A `NetworkRate` as the catalog serves it, plus `observed_at` and `observed_by` |
| `Offering` | One runner app in one `(currency, unit)`: its modes, the cheapest and dearest rate (`rate_low`, `rate_high`), `rate_status`, `stale`, runner and ready counts, and `observed_at` (the engine's last good poll). An app advertised in two units is two offerings. Its runners with no rate are one more offering, after those, with no range (`rate_low` and `rate_high` are `null`) and `rate_status` `missing`: they still serve jobs, so every app is listed |

### Rates (ISS-10)

The engine reports each rate as the orchestrator advertised it. It never converts a currency, quotes a
job total or applies a margin ([payments.md](payments.md#pricing-assumptions)).

**Parsing.** The reader keeps `price_info` as advertised and makes no price judgement (D63).
`payable_rate` is what the catalog and the signer use. It returns a `NetworkRate` only when `price`,
`currency` and `unit` are present and the price is `0` or from `1e-300` to below `1e300`. Anything else
is not payable. A `price_usd` token `Decimal` cannot hold is absent on `price_info`. The runner is still
kept, and a wei price that `payable_rate` accepts is still paid. A token that does not fit never fails
the rest of the document.

The floor for a positive price is `1e-300`, inside the normal float range. Below it, `1E-400` and
`1E-999999` pad to the float `0.0`, and near the bottom of the range the 1.2% pad can land under the
price (`7e-324` becomes `5e-324`). Every positive amount the contract keeps pads to a positive float
strictly above the price. `0` itself is a rate: free. It needs no ceiling, and a `0.0` ceiling is a signer
400, so a runner priced at `0` that asks for payment is refused before the signer is asked.
A price from `1e300` up, including `1E+1000000`, is not a rate, so `max_price` does not raise
`decimal.Overflow` inside the paid call.

Before ISS-10 a price with no currency or unit was labelled `usd` per `hour`. No released livepeer-node
or go-livepeer advertises such a price, so the label only ever hid a malformed inventory.

`price_usd` is livepeer-node's figure: the runner's registered USD price per the same unit (USD/3600 for
an hourly registration, which is metered in `seconds`). It is not a conversion by the engine, and the wei
`amount` is what is paid.

**Currencies and units.** The node signer takes a ceiling only in `wei`, per `seconds` for a live payment
or per `fixed` request (`checkMaxPrice` in `signer/service.go`); anything else is a 400. That is what
livepeer-node advertises on-chain, and the only rate the engine pays. Any other rate is kept as advertised,
its offering is `missing`, and a paid call to its runner is `payment_refused` before any signing:
the registration unit `hour` (no released orchestrator advertises it; the SDK still signs it as `live`,
T23), and any currency but `wei`. The unit and the currency are checked only when the runner asks for
payment (a 402): a runner priced in `hour` that answers without asking serves a credentialed call.

**Age (`services/discovery.py`).** livepeer-node stamps each runner with `observed_at`, an
[RFC 3339](https://www.rfc-editor.org/rfc/rfc3339) time, from the `v1.0.3` tag (first released in
`v1.0.4`). The stamp is the orchestrator's **response time**. Read directly from an orchestrator it is
about the engine's poll time. Read through a cache (livepeer/node's `livepeer-discovery`, or another
process that serves the same contract) it is when that cache last read the orchestrator, which is the
age the catalog needs. Each served rate says which clock it used:

| Runner stamp | `observed_at` | `observed_by` |
| --- | --- | --- |
| present and at most 30 s after the poll | the stamp | `orchestrator` |
| absent, unreadable, or more than 30 s ahead | the poll time | `engine` |

The 30 s bound is livepeer/node's own (`ClockSkew` in `discovery/shared/inventory.go`). The HTTP reader
skips a runner with no `observed_at`, or one whose stamp it cannot convert to UTC.
The poll-time row is for a stamp the catalog cannot use, including one a custom source handed over.

**Offering status.**

| Field | Meaning |
| --- | --- |
| `rate_status` | `available` when the offering has a rate range in a currency and unit the signer takes a ceiling in (`wei` per `seconds` or `fixed`); otherwise `missing`: no readable rate (no `price_info`, or one that is not a rate), or a unit or currency such as `hour` or `usd` |
| `stale` | `true` when the snapshot is not fresh (three missed polls), or when the oldest rate in the range is older than `LPB_RATE_MAX_AGE_S` (default 600 s: two of livepeer-node discovery's default 5-minute refreshes). An offering with no range is stale only with the snapshot |

Staleness is information, never a payment gate. Payment always uses the advertised wei rate with its
ceiling ([payments.md](payments.md#pricing-assumptions)).

### go-livepeer compatibility (until retired, D2)

livepeer/node replaced go-livepeer (D2) in our stacks, but runner-app-examples run go-livepeer `v0.9.1`,
and the public orchestrators sampled on 29 October serve go-livepeer's inventory. Their `/discovery` (`ai/runner/live_runner.go`, `v0.9.0` to master) differs from
livepeer-node's, and the engine reads it as follows. No rule is go-livepeer-specific: each difference
falls under a rule above, and its tests (`test_rates.py`, `test_runner_call.py`) pin it. Delete this
section when go-livepeer is retired (D2).

| go-livepeer `/discovery` | What the engine does |
| --- | --- |
| `price` always wei, `currency` always `wei`, **no `price_usd`** (the field exists from `v0.9.3`, but only go-livepeer's remote signer fills it, with its own wei-to-USD conversion) | `price_usd` is `None`. go-livepeer keeps the registered USD price internally; no upstream change is planned (go-livepeer is deprecated) |
| no `observed_at` | the reader skips the runner, so `HttpDiscoverySource` does not keep it |
| an on-chain runner listed with **no `price_info`** while its price feed is not ready | `price_info` is absent. If it asks for payment, the engine refuses before signing (it never signs without a ceiling) |
| wei rounded down (livepeer-node rounds up) | Nothing: the 1.2 % ceiling padding covers one wei |

Capability → app resolution (descriptor or configuration table) is a later contract. In M2 the caller
names the runner `app`; `capability` and `model` are labels only.

## Jobs and attempts

`JobRequest`: `app`, `path`, `method`, `payload`, `operation_ref`, `mode`, `max_attempts`,
`timeout_s` (the whole job, one deadline for all its attempts: [behavior](#behavior-the-contract-fixes), 6), `first_byte_timeout_s` and `idle_timeout_s` (streams only, 60 s each; see
[Streaming](#deadlines-d35)), plus the labels `capability` and `model`. The SDK transport sends a
missing `payload` as the JSON object `{}` (D41).

**`path` is appended to the runner URL as written (#113, C3).** A runner URL names one app on an
orchestrator, so a path that a client or server would normalize could reach another app. The contract
refuses a path that is not already normal, with a 422 (a `ValidationError` in process) before anything
is written: a `.` or `..` segment, literal or percent-encoded in any case (`%2e`, `%2E`), an empty
segment (`//`), an encoded separator (`%2F`, `%5C`), and a backslash, a control character, a lone
surrogate or a fragment (`#`) anywhere. An encoded separator is refused because livepeer/node decodes the
path before it forwards it, so `%2F` reaches the runner as a separator: `/a%2F%2Fb` arrives as `/a//b`
and `/a%2F.%2Fb` as `/a/./b`, the empty and `.` segments this rule refuses as written. `..%2Fother` is
not the reason: the node answers any decoded `..` segment with 400 `invalid path` before it routes, so it
reaches no runner. The node passes `%5C` on as `%5C`; it is refused because it decodes to the backslash,
which the contract refuses as written. A lone surrogate is half of a UTF-16 pair, which JSON can write
(`"\ud800"`) and no request target can encode; the 422 repeats it as that escape. A trailing `/` and a
query string stay allowed; a query's slashes, dots and escapes are data. An empty path is the runner URL
itself, and a path that is set must start with `/` (400). Every path with no leading `/` gets
that 400, whatever its segments (`run`, `a//b`, `../run` and `a%2Fb` alike); only a backslash, a control
character, a lone surrogate or a fragment in it is a 422. The transport then sends the address
without re-normalizing it: it percent-encodes only what a request target cannot hold as written (a space,
a non-ASCII character), decodes nothing, and refuses, unpaid and before any request, an address that no
longer begins with the runner's (the same scheme, host and port, and a path at or under the runner's)
or that it cannot encode (a lone surrogate that got past the contract).
The one exception is the `?` of an empty query: `/run?` is accepted, and the runner receives `/run`,
because the HTTP client leaves an empty query out of the request target (`/run?x=` and `/run?&` arrive
as written).
The runner URL's own path is encoded by the same rule, so a runner URL may hold a space or a non-ASCII
character in its path: escapes it already holds are kept, and a `%` that begins none is sent as `%25`.
Its scheme, host and port go out as written, except a host that is not ASCII, which is sent by its IDNA
name. The payment-origin check names every host that way too, so a 402 whose `payment_url` writes the
same host in Unicode still matches the runner. Discovery keeps no runner whose URL the engine cannot
call, whichever source handed it over, and none whose host is not ASCII: a source writes such a host by
its IDNA name ([discovery.md](discovery.md#the-rules-hold-for-any-source)). The transport checks again
what it is handed: a runner URL it cannot read, which can reach it from a caller of the transport itself
or from a `SelectionPolicy` that returns a runner discovery did not list, fails that attempt, unpaid, as
`invalid runner URL`, like any other runner failure.

| State | Meaning |
| --- | --- |
| `queued` | An async job waiting for a worker: nothing was dispatched or paid yet ([async jobs](#async-jobs)) |
| `running` | Dispatching. A restart resolves leftover `running` jobs on start |
| `succeeded` | A runner answered 2xx |
| `failed` | It ended with a known outcome: nothing went out that might have run the work, or the runner answered with an error. After failing over, the failure is the last runner's. `failure.payment_sent` says whether any attempt was paid |
| `uncertain` | Payment went out (or may have) and the outcome is unknown. Never retried automatically |

An `Attempt` is one runner call. It records `allocation_id` (the allocation whose key paid),
`sessions` (one entry per session the signer signed, in order, each with a `manifest_id` and a
match of `matched` once its payment session is known, else `unmatched`), `payment_sent`, `outcome` (`in_flight`,
`succeeded`, `refused`, `unreachable`, `not_connected`, `payment_refused`, `payment`, `timeout`, `http`,
`abandoned`, `payment_unknown`), the status
code and timestamps. The cost key is the `payment_session_id`, not the manifest.

An attempt also records `timings`, where the call's time went before the runner answered, in
milliseconds: `challenge_ms` (the unpaid requests, until their 402s), `signing_ms` (the signer) and
`response_ms` (the request the runner answered, until its response headers). A step the call never
reached is `null`, each step adds up its repeats, and `timings` is `null` when the
transport doesn't measure. Each call also logs them as
`runner.call_timings`.

### Behavior the contract fixes

1. **Fail over when another runner can do what this one did not (D52).** Runners are tried in
   selection order, at most `max_attempts` of them. On a paid job (the actor's credential has a signer
   bearer, and the transport pays: `LPB_SIGNER_URL` is set), free runners (a price of `0`) and the runners
   the signer takes a ceiling for come first, in the policy's order; the rest (no rate, or a currency or
   unit the signer refuses) are the last resort, since a 402 from them is refused (D62). A free runner that
   answers 402 is refused too, but it advertised that it would not ask. An unpaid job keeps the policy's
   order. A failed attempt decides what happens
   next (`services/failover.py`):

   | Attempt | Outcome | Next |
   | --- | --- | --- |
   | Not paid | `refused`, `unreachable`, `not_connected`, `payment_refused`, or `http` 404 or 409 | Fail over |
   | Not paid | Anything else | `failed` |
   | Paid | `refused` (503), `payment_refused`, or `http` 404 or 409 | Fail over to **another orchestrator** |
   | Paid | `timeout`, `unreachable`, `not_connected`, or `http` 502 or 504 | `uncertain`: the runner may have run the work. A paid `not_connected` attempt (the signer signed, then the paid request could not connect) is kept with them: how a signed payment is treated is unchanged by ISS-28 |
   | Paid | `http` 500 or any other status, `payment` | `failed`: the runner ran and failed, or the request would fail, and be charged, everywhere |
   | Any | The signer gave no validated answer (`payment_unknown`) | `uncertain`: the signer may have charged, so no one else is paid |

   - **Another orchestrator.** After a paid failover, the engine skips every later runner on the
     orchestrator that took the payment, so a job never pays one orchestrator twice. A runner without
     an `orchestrator_url` is matched by its own URL's origin, since a Live Runner is reached through
     its orchestrator. A skipped runner does not count against `max_attempts`.
   - **The operator caps paid failover (D55).** `LPB_MAX_PAID_ATTEMPTS` (default 2, 1 to 10) is how many
     paid attempts a job may fail over from. Once that many have, no further attempt starts, because
     the next could be paid too: the job is `failed` with the last runner's words, and
     `jobs.paid_attempt_cap` is logged. Each of those payments is `failed_after_payment`, never
     billable, so the operator pays for them; the caller's `max_attempts` cannot raise the cap. Unpaid
     failovers do not count. `1` turns paid failover off.
   - **404, 409 and 503** come from the orchestrator refusing the request before the app ran: the
     runner is gone or stopped its session (livepeer-python-gateway#83), the session already exists, or
     the capacity was taken ([sdk-gateway.md](../references/sdk-gateway.md#runner-session-stop-83)). A
     500 is the app's own error after it ran; a 502 or 504 from the orchestrator's proxy can come while
     the app still runs. Neither runs the work again.
   - **The charge stays attributed.** A paid attempt the job failed over from keeps its sessions and is
     `failed_after_payment`: the allocation paid it, and it is never `billable`
     ([payments.md](payments.md#cost-classification)).
   - **Advertised capacity is a hint (#114, C17).** A runner that advertises zero free capacity stays a
     candidate. The default selection tries it after every runner with room: the advertisement is as
     old as the discovery snapshot. On a job that pays, "after" holds within the runners the signer can
     pay (and free ones) and within the rest, since those are moved ahead of the rest: a priced
     zero-capacity runner is tried before a runner with room and no payable price. When every runner for the app advertises zero, the engine tries only
     the runners an attempt signs no payment for, which on an unpaid job is all of them. An attempt
     on a full priced runner can cost a ticket when the signer returns one: a livepeer/node without
     the capacity check (node #67) asks for payment before it looks at capacity, and with the check
     a slot can still be taken between the challenge and the paid request. A price above the ceiling
     is refused (481) with nothing signed. That cost is accepted when any runner for the app advertises room or an unknown capacity: every
     runner then stays a candidate, a priced runner that advertises zero among them. Mike decided on
     26 November 2026 to keep this rule, and not to extend the rule for an app whose every runner
     advertises zero to it (#158): a capacity figure is a hint that can lag behind the runner, so a
     runner that advertises zero is tried last and is not ruled out while others have room. Its
     attempt goes out with the job's payment key and is signed for when the runner asks for payment
     and the signer returns a ticket, so a job whose other runners failed can reach it and pay for
     its refusal
     ([discovery.md](discovery.md#advertised-capacity) says when a full runner asks). "Last" is last of the free runners and
     the runners the job pays: a free runner with room is tried before it, with nothing signed. A
     runner with room whose price the signer does not take (no rate, or a currency or unit it
     refuses) is behind it, as above, so when every runner with room is of that kind the priced
     zero-capacity runner is the first runner tried. An immediate
     job, a stream and a queued job follow this one rule (`JobRunners.choose` in
     `services/job_runners.py`; `tests/unit/test_zero_capacity.py`, and
     `tests/unit/test_async_waiting.py` for a queued job). If
     the runners tried all refuse, the job fails `refused` like any other job whose runners all refused.
     A job that would pay every one of them fails `no_capacity` before any attempt, with nothing signed
     ([discovery.md](discovery.md#advertised-capacity)).
   - **Every runner failed over.** The job is `failed` with the last runner's status code and body. A
     404 or 409 is reported as `refused` (503, retry later), so the caller never reads an orchestrator's
     refusal as its own not-found or conflict.
   - **`failure.payment_sent`** is true when any attempt of the job was paid, not only the last.
   - **A restart or an engine error** leaves the job `uncertain` only when its last attempt was still in
     flight, ended `payment_unknown`, or was paid and did not fail over. Attempts it failed over from ended with a known outcome.
     An attempt still in flight whose stored manifests were all refused, with nothing paid, is the
     exception (D54): the job is `failed`. An attempt in flight with no stored manifest stays
     `uncertain`, because it may predate D54.
   - **A cancel while a refusal is being stored** (the caller went away just after the signer refused)
     ends the job `failed`, its cost `none` and the manifest `unpaid`, which is all correct. The
     job's `failure` still reads `runner_error` ("engine error: CancelledError"), and the attempt stays
     `in_flight`, because the refusal never reached the attempt's own record.
   - **No runner selected.** A `SelectionPolicy` that returns no runner fails the job `no_offering`,
     before any payment.
   - **`payment_refused`:** the signer refused to pay *this orchestrator*. The signer statuses are 400
     (incomplete or expired payment params) and 481 (price above the session ceiling). The engine
     refuses the same way, before the signer is asked, a runner with no usable rate and a challenge
     whose `manifest_id` it cannot record (over 200 characters, a control character or a lone surrogate;
     #114, C13; [payments.md](payments.md#correlation)). A
     `SignerRefreshRequired` (HTTP 480) that uses up the payment retry budget is the same refusal:
     unpaid, and not `payment_unknown`. A refresh that still has budget asks the runner for a fresh
     challenge and does not fail the attempt. Another orchestrator may succeed.
     The runner's HTTP 402 payment challenge flow has two separate budgets per call.
     It can sign at most `LPB_MAX_PAYMENT_CHALLENGE_RETRIES` + 1 challenge payments
     (4 at the default of 3) and send at most the same number of unsigned requests,
     including the initial request. A signer HTTP 480 uses the unsigned-request
     budget when it triggers a fresh challenge request. If the runner returns HTTP
     402 after the last permitted challenge payment, the attempt ends as paid with
     `http` (402), and the final challenge remains unsigned. Metered live sessions
     sign renewal payments separately, outside the challenge signature cap.
   - **`payment`:** caller- or signer-side refusals: 401 or 403 (`not_authorized`) and 402
     (`allowance_exhausted`). The stored manifest becomes `unpaid` (D54), so it is never
     billed, and the job ends `failed`. They do **not** fail over, because every orchestrator would
     fail the same way. A signer that cannot be reached, or fails, before anything is signed is
     `payment` too (`signer_unavailable`, D58): a refused connection or a DNS failure on any signer
     call, since such a request never reached the signer, or a 5xx, timeout or dropped connection at
     `/sign-orchestrator-info`, which signs nothing. Every runner shares the signer, so it does not
     fail over either. A failed write of the manifest before signing is also `payment`: nothing was
     signed. A signer 5xx, timeout or lost reply **while signing** is not a refusal: it is
     `payment_unknown` (`signer_unknown`), the manifest stays `unknown`, and the job ends
     `uncertain`, and so is its cost: with no id, no charge can be told to be this job's.
2. **At most one dispatch per operation.** One `(tenant_id, actor_id, operation_ref)` dispatches at
   most one job that reaches a runner. A job that failed before any runner accepted the work may be
   dispatched again under the same reference (see [idempotency](#idempotency)).
3. **The attempt row is written before the call** (`in_flight`) and updated after it. **The manifest is stored before
   signing** (D54): the Live Runner transport calls the recorder's `remember(payment)` with the
   challenge's manifest, which stores it on the attempt as a session whose `payment_state` is
   `unknown`, in a write the caller cannot cancel. If that write fails, nothing is signed: the attempt
   ends unpaid (`payment`) and the job is `failed`. A cancel or the open deadline during that write
   signs nothing either: once the write ends, the session is stored `unpaid`, so the job is `failed`
   with no cost. **`on_signed` makes the session `paid`** once the
   signer validates the manifest, before the paid request goes out, and the engine stores
   `payment_sent` then (D42). An expired challenge (a 480 refresh), `SkipPaymentCycle`, and a signer
   400, 401, 402, 403 or 481 make it `unpaid`: it costs nothing, so a
   debit on it stays unattributed on the allocation and is never billed. So does a connection the
   signer refused, or a signer name that did not resolve (D58, Q3): aiohttp fails those before a
   byte of the request is written. A lost reply, a timeout, a dropped connection, a signer 5xx,
   or a cancel during `get_payment` is not a refusal: the session stays `unknown`, and the job pays no
   other orchestrator. The attempt's cost is `uncertain`, and a charge there may have been stays
   `unattributed` (D88). This holds across a crash, because the `unknown` session is stored before the signer
   is asked: a restarted job is `uncertain`, and so is its cost, never `none` at 0.
   **The end of a job stores what it paid, in the same transaction** (D88): the payment provider's id of each
   session, how many signings were `answered` and `unanswered`, and that the job's cost is open. If they
   cannot be written, the job has not ended, so no delivered job is left with unknown counts.
   A cancel, a disconnect or a crash during
   the paid request, after `on_signed`, keeps the charge attributed to its job. If that write fails, the call goes on, and the write after the call, or the
   close after an error or cancel, stores the same sessions again. A report that arrives after the job
   ended increments the job's evidence version, so its stored cost projection is out of date and the
   next read and sync count it. If the engine dies mid-call, `recover_interrupted()` marks the job
   `uncertain` when anything may have paid, and `failed` otherwise.
4. **Admission and allotment are checked before any payment.** The admission limits
   (`max_concurrent_jobs`, `max_concurrent_jobs_per_app`) refuse with 503 and `Retry-After`. An
   actor with no allocation fails with `not_provisioned`.
5. **A cost that hasn't arrived is `pending`.** So is a job still running, which may yet pay. Only a job
   that ended without reaching payment has cost status `none`.
6. **`timeout_s` is the whole job, and one deadline.** It counts from the job's start, once for all its
   attempts: from the call to `jobs.run` for an immediate job, and from the claim for an async job,
   which has not started while it is queued ([async jobs](#running)). Each attempt is called with the
   time that is left as its `timeout_s`, so a job that fails over is not given `timeout_s` again for
   every runner it tries. When the time is up before a further attempt, no runner is called or paid
   again: the job ends `failed`, `timeout`, and `failure.payment_sent` says whether an earlier attempt
   was paid. It is `failed`, not `uncertain`, because every attempt that was called failed over, so
   none left the work in doubt. What decides a failover is as in rule 1: a paid attempt that itself
   timed out ends the job `uncertain` and is never failed over. A stream has one deadline too, counted
   from the call to `jobs.streaming.stream` ([deadlines](#deadlines-d35)).

   The time left is measured twice for each attempt: before the attempt's row is written (rule 3), so
   that no row is written for a call that will not be made, and again once it is written, because the
   write takes time and a transport counts its timeout from the call. When the write used up what was
   left, the runner is not called, so no call begins after the deadline. The row that was written is
   then ended `refused`, with `payment_sent` false and no status code, session or timings: the engine
   refused the call itself, and what `refused` tells a reader holds, which is that nothing ran,
   nothing was paid and the same `operation_ref` may run again ([the closed list](#idempotency)). The
   job's failure says what happened: `timeout`, "timeout_s ran out before a runner was called".

### Idempotency

Final rules (D57; they replace D11's interim 409). A repeat is identified by
`(tenant_id, actor_id, operation_ref)`. The request's fingerprint covers `app`, `path`, `method`,
`payload` (or the raw body), `capability`, `model`, `content_type`, `headers` and `return_http_errors`.
Limits such as `timeout_s` and `max_attempts` may differ between repeats.

A job's `operation_ref` is the admin commands' `OperationRef`: 1 to 200 characters, no NUL. An empty
string is a 422 that names the field (a `ValidationError` in process), before anything is written
(#113, C19). Send a real reference, or leave the field out.

| The reference names a job that… | Answer | Dispatched? |
| --- | --- | --- |
| does not exist | Runs it | yes |
| exists with a different fingerprint, or is an async job or a session's | 409 `OperationConflict`, `code: operation_conflict` | no |
| is `running` | 409 `OperationInProgress`, `code: operation_in_progress`, `Retry-After: 1`, the job in the body | no |
| `succeeded`, or ended `uncertain` | 409 `OperationExists`, `code: operation_exists`, the job in the body | no |
| `failed`, and never reached a runner (below) | Runs a **new job** under the same reference | yes |
| `failed` in any other way | 409 `OperationExists`, `code: operation_exists`, the job in the body | no |
| no reference given | Runs it | yes |

Every 409 for a job carries the job's id in `Livepeer-Job-Id`. Admin commands (allot, top up,
grants, rotations) use the same codes, with the command in the body instead of a job: see
[payments.md](payments.md#repeat-safe-commands). Key issue and rotate write their record `done` in
one transaction, so a different body is `operation_conflict` only. `OperationInProgress` is an `OperationExists`, so
a caller that catches `OperationExists` keeps working; branch on `code` to tell them apart.

**Never reached a runner** is a closed list. The job failed before dispatch (`no_offering`,
`no_capacity`, `not_provisioned`), or was `interrupted` by a restart before its first attempt (an attempt
is written before any runner is called), or every attempt was refused before the app ran: `refused` (the
orchestrator answered 503), an orchestrator 404 or 409, a signer refusal (`payment`, or
`payment_refused` for this orchestrator), or a runner the engine could not connect to (`not_connected`,
D71 Q2: its name did not resolve, the connection was refused, the TLS handshake failed, or a stream's
connect timed out, so no byte of the request was written). No attempt has `payment_sent`. `unreachable`
and an unpaid `timeout` are **not** on the list: a disconnect after the request went out is
`unreachable`, a timeout of the whole call may follow a request that was sent, and a free runner may have
run the work.

**Why a job that ran answers 409, not its result.** Immediate output is returned inline and not
retained ([results](#results)), so the engine cannot replay the first answer, and a 2xx with another
body would break a client that parsed the first. Read the job in the body (or `GET /v1/jobs/{id}`)
instead.

**Streaming** follows the same table. A repeat never streams again: while the stream is open the job
is `running`, and once it ended the job ran.

**How the store keeps it.** A partial unique index holds one job per reference among the jobs no retry
superseded, so concurrent duplicates are refused where the job is written, and a duplicate with
another body is `OperationConflict` there too. A re-dispatch is one transaction: a compare-and-set
marks the failed job `superseded_by` the new one (only if it is still `failed` and not superseded),
then inserts the new job with `retry_of` the old one. The old job keeps its reference for history. When
two repeats race, one wins and the other is answered from the winner (normally
`OperationInProgress`).

**Lifetime.** A reference lives as long as its job. `LPB_RETENTION_JOBS_DAYS` purges `succeeded` and
`failed` jobs, which frees their references; `uncertain` jobs are kept. A reference older than the
retention window may dispatch again, so use UUIDs or ULIDs.

### Failures

`Failure` has `kind`, `message`, `status_code`, `body`, `payment_sent` and, where the kind alone does not
say why, `reason` (D58, D69, D71). **Branch on `kind` for behavior** (it decides failover and cost) and on
`reason` for what to tell the builder. Each reason belongs to one kind: `not_authorized`,
`allowance_exhausted` and `signer_unavailable` to `payment`; `signer_unknown` to `payment_unknown`;
`cancelled` (a queued async job its owner cancelled, ISS-26) and `released` (T17) to `abandoned`; `restart`
and `final_save_failed` to `interrupted`; `queue_expired` to `no_capacity`; `not_connected` to
`unreachable`. Jobs stored before D58 have none. Its type is `FailureReason`: `PaymentReason`'s four values
and those six. For a payment failure `message` is the engine's own words ("the signer refused payment:
allowance exhausted (HTTP 402)") and `status_code` is the signer's status, when it answered; the
signer's URL and its own text go to the engine log only, and `body` is never the signer's
([payments.md](payments.md#who-answers-what)).

`body` is the first 4096 characters of a runner's error answer. The engine reads no more of an error
answer than the 16 KiB that hold them, for immediate jobs, async jobs and streams alike, so a runner
cannot make a call hold a long error. A runner's 402 payment challenge is read whole up to 64 KiB, many
times the size of a real one (about 1 KiB). A longer 402 is not parsed and nothing is signed: the attempt
fails `http` (402), unpaid, as a challenge the engine cannot read does.

A job's `failure` is its **last** attempt's. A job that failed over keeps every attempt, and whether
the same `operation_ref` runs again depends on all of them ([the closed list](#idempotency)), not on
the last kind alone.

| `Failure.kind` | `reason` | Payment possible? | REST status | What it means · what to do |
| --- | --- | --- | --- | --- |
| `no_offering` | | no | 404 + `Retry-After` | No runner serves the app, or only persistent runners do: a job is never sent to a persistent runner, whose address reserves a paid session, so a job for such an app is not served yet: use a [session](#persistent-sessions) (ISS-27). Check the name against `GET /v1/offerings`; nothing ran, so retry after the header and the same `operation_ref` runs again. A queued async job is not failed because no runner that takes jobs is listed when a worker reaches it: it waits ([running](#running)) |
| `no_capacity` | | no | 503 + `Retry-After` | Every runner for the app advertises zero capacity, and the job would pay each of them. Nothing was tried and nothing was signed: an attempt on a full priced runner can cost a ticket when the signer returns one, because a livepeer/node without the capacity check (node #67) asks for payment before it looks at capacity, and with the check a slot can be taken between the challenge and the paid request (#114, C17; [discovery.md](discovery.md#advertised-capacity)). Retry after the header, with the same `operation_ref`. An unpaid job tries such runners anyway, since advertised capacity can lag, and fails `refused` if they all refuse. The engine's own admission limits are not this kind: a full engine or app raises `NoCapacity`, 503 + `Retry-After`, before any job is written. A queued async job is not failed for this either: it waits, and `no_capacity` is how it ends when it was not dispatched within `LPB_ASYNC_QUEUE_TTL_S`, whatever it waited for ([running](#running)) |
| `not_provisioned` | | no | 402 | The actor has no allocation. An operator allots one; retrying alone does not help. Then the same `operation_ref` runs again |
| `unreachable` (no runner could be connected to) | `not_connected` | no | 503 + `Retry-After` | Every attempt failed to connect: a name that did not resolve, a refused connection, a failed TLS handshake or a stream's connect timeout (D71 Q2). Nothing was sent, so nothing ran, and the same `operation_ref` dispatches again. The attempts' outcome is `not_connected`. When any attempt may have sent its request (`unreachable`, `timeout`), the job has no reason and reads as the next row. Jobs from before ISS-28 read `unreachable` with no reason |
| `refused` (nothing paid, every attempt refused before the app ran) | | no | 503 + `Retry-After` | Every runner tried refused before the app ran. Nothing ran. Retry after the header: the same `operation_ref` runs again, because the job never reached a runner ([the closed list](#idempotency)) |
| `refused` (after a paid failover, or after an unpaid `unreachable` or `timeout`) | | maybe | 503, no `Retry-After` | A later refusal after a paid attempt is `final`; after an unpaid `unreachable` or `timeout` it is `check`. There is no header. A repeat under the same reference is 409: read the job's `attempts` and send a new reference |
| `unreachable` (a request may have been sent) | | maybe | 503, no `Retry-After` | A disconnect after the request went out, or any attempt other than `not_connected`. The request may have reached a free runner, so recovery is `check`. Read the job and send a new reference |
| `payment` | `not_authorized` | no | **403**, no `Retry-After` | The signer refused the payer: Batteries answered 401 (invalid or revoked key) or 403 (grant or allocation inactive, paused included, or a session binding mismatch). The manifest is `unpaid`. An operator checks the actor's allocation and key; retrying before that does not help. Once it is fixed, the same `operation_ref` runs again only if the job never reached a runner ([the closed list](#idempotency)): after failover, an earlier `unreachable` or unpaid `timeout` attempt makes a repeat 409, so read the job's `attempts` first |
| `payment` | `allowance_exhausted` | no | **402**, no `Retry-After` | The signer refused because the allocation is spent (Batteries 402). The manifest is `unpaid`. An operator tops up the allocation; then the same `operation_ref` runs again only if the job never reached a runner ([the closed list](#idempotency)): after failover, an earlier `unreachable` or unpaid `timeout` attempt makes a repeat 409, so read the job's `attempts` first |
| `payment` | `signer_unavailable` | no | 503 + `Retry-After: 10` only when `recovery` is `retry` | The signer could not be reached, or failed, before anything was signed: a refused connection or a DNS failure on any signer call (Q3), or a 5xx, a timeout or a dropped connection at `/sign-orchestrator-info`. A manifest already stored becomes `unpaid`. No other runner is tried, because they all share the signer. When `recovery` is `retry`, retry after the header and the same `operation_ref` runs again ([the closed list](#idempotency)). After an earlier `unreachable` or unpaid `timeout`, `recovery` is `check` (unpaid) or `final` (paid): no header, and a repeat is 409, so read the job's `attempts` first. An operator checks the signer if it lasts |
| `payment` | none | no | 503 + `Retry-After: 10` only when `recovery` is `retry` | Any other payment failure: the manifest could not be stored before signing (nothing was signed), every runner was `payment_refused` (a signer 400 or 481, a refresh past its budget, or a challenge whose manifest id the engine cannot record), the signer refused with another status, or its identity reply was malformed. When `recovery` is `retry`, retry after the header and the same `operation_ref` runs again ([the closed list](#idempotency)). After an earlier `unreachable` or unpaid `timeout`, `recovery` is `check` (unpaid) or `final` (paid): no header, and a repeat is 409, so read the job's `attempts` first |
| `payment_unknown` | `signer_unknown` | maybe | 503, no `Retry-After` | The signer was asked and gave no validated answer while signing (a 5xx, a timeout, a dropped or malformed reply): it may have charged. The job is `uncertain` and the cost `pending` until usage settles it. Do not retry blindly: a repeat under the same `operation_ref` is 409, and a new one could pay twice |
| `timeout` | | maybe → `uncertain` when paid, else `failed` | 504 | The runner did not answer in time; it may still have run the work. Read the job: when `uncertain`, wait for its cost before running it again. A repeat under the same `operation_ref` is 409, so a new attempt needs a new reference. It is also the end, `failed`, of a job whose `timeout_s` was up before a further attempt after a failover: no runner was called then ([behavior](#behavior-the-contract-fixes), 6) |
| `runner_rejected` (4xx) | | yes | the runner's own 4xx | The runner ran and refused the request; `failure.body` holds its words. Fix the request and send it with a new `operation_ref`. A paid attempt is `failed_after_payment`, never billable ([payments.md](payments.md#cost-classification)) |
| `runner_error` (5xx) | | yes | 502 | The runner failed after it ran, or the engine did (`engine error: …`). Not run again automatically: try later with a new `operation_ref`. Every `runner_error` answers HTTP 502; the runner's own status is `failure.status_code`. A paid runner **500** ran and is `failed_after_payment`, never billable, and the job is `failed`. A paid runner **502 or 504** may still be running behind the orchestrator's proxy, so that attempt is `uncertain` until usage settles it (D52). Read `job.state`: when it is `uncertain`, wait for the cost before running it again |
| `interrupted` | `restart` | maybe | 502 | The engine stopped while the job ran; the next start resolves it `uncertain` when anything may have paid, else `failed`. Read the job: the same `operation_ref` runs again only if the job never reached a runner ([the closed list](#idempotency)): no attempt, or every attempt refused before the app ran with nothing paid, as after a restart mid-failover. Otherwise treat it as `timeout`. An async job the engine's stop found on its third claim, before its first attempt, ends so too, `failed` ([restart and stop](#restart-and-stop)). Jobs resolved before ISS-28 have no `reason`. A session job ends so when a restart found its session open (ISS-27), `uncertain` when it was paid |
| `interrupted` | `final_save_failed` | yes, when the runner was paid | 502 | The runner answered, and the engine stopped, or failed to write the job's end, before it recorded it: the next start resolves the job `uncertain`, never `succeeded`, because the caller may never have had the answer (ISS-28, G3). The last attempt keeps its outcome `succeeded` and its payment, and the cost follows the job: the charge is `uncertain`, not `delivered` (D71 (1); [payments.md](payments.md#cost-classification)). Read the job and its cost; a new `operation_ref` is new paid work |
| `abandoned` (the caller stopped reading a stream) | | maybe → `uncertain` when paid, else `failed` | n/a: the response had already started | The caller left the stream before its end ([how a stream ends](#how-a-stream-ends)); the bytes it did not read are gone. Read the job for the outcome and cost. To get the result, run it again with a new `operation_ref` |
| `no_capacity` (an async job never dispatched) | `queue_expired` | no | 503 + `Retry-After` from `GET /v1/jobs/{id}/result` | It waited `LPB_ASYNC_QUEUE_TTL_S` for a worker, a listed runner or one with room, and was never dispatched ([running](#running)). Nothing ran and nothing was paid: submit it again, under the same `operation_ref` if you like. Jobs that expired before ISS-28 have no `reason` |
| `abandoned` (an async job cancelled while queued) | `cancelled` | no | 410 from `GET /v1/jobs/{id}/result` | Its owner cancelled it before a worker claimed it ([cancel](#cancel)): nothing ran, nothing was paid, and its cost is `none`. Submit it again to run it: the same `operation_ref` queues a new job, since it never reached a runner |
| `abandoned` (a metered stream the orchestrator released) | `released` | yes → `uncertain` | n/a: the response had already started | A renewal of the stream's paying session answered 404 while it ran (T17), or as the runner ended the stream: the work may not have run to its end, however cleanly the runner ended it. The attempt is `abandoned`; the caller received every byte the runner sent, and the stream then fails (`JobFailed`; over REST the transfer is cut short). Check before running it again. A stream from before ISS-28's T17 fix that ended so reads `succeeded` |
| `result_not_stored` (async) | | yes | 502 | The runner answered an async job and was paid, and the answer was larger than `LPB_ASYNC_RESULT_MAX_BYTES`, so the engine kept none of it ([results](#results-of-an-async-job)). The job's `ResultRef` keeps the answer's size and `sha256`. The payment is `failed_after_payment`, never billable. Ask for a smaller answer (a runner's own option, a smaller output), or run it as an immediate job, whose answer is returned inline. A repeat under the same `operation_ref` answers with this job |

`not_provisioned` and `allowance_exhausted` are both 402: `kind` tells them apart. A 403 from
`POST /v1/jobs` is either the access policy (`AccessDenied`, no job in the body) or `not_authorized`
(the job in the body).

### Category and recovery

Every `Job` carries two fields read from its own record (ISS-28, D71): `category`, what a failure is
about, and `recovery`, what is safe next. They are computed whenever a job is read, in-process, over
REST and from the FakeEngine, and never stored, so a rule corrected later corrects every job read after
it. A job read back from its own JSON computes them again. **Branch on `recovery` for what to do next**,
and on `kind` and `reason` for the detail.

| `recovery` | Meaning | Who acts |
| --- | --- | --- |
| `retry` | Nothing reached a runner and nothing was paid. The same `operation_ref` dispatches again | The caller, after any `Retry-After` |
| `resume` | The job is queued; the engine runs it by itself | Nobody |
| `check` | It may have run or been paid. Read the job and its cost before sending anything again; a new `operation_ref` is new paid work | The caller, then an admin if the cost stays `uncertain` |
| `fix_request` | The runner refused the request. A 401, 403 or 404 with no job uses the same value to mean change the credential or the request, not that a runner rejected it | The caller |
| `admin` | An admin must act first: allot or top up an allocation, re-authorize. `reason` says which | The tenant admin, or the clearinghouse admin for a paused tenant or an empty grant |
| `final` | It ran and failed, or it was given up. New work is the caller's choice | The caller |

A running or succeeded job has neither field (`null`), and a queued one has `recovery` `resume` only.

| `kind` (`reason`) | `category` | `recovery` |
| --- | --- | --- |
| `no_offering`, `no_capacity` (`queue_expired` too) | `capacity` | `retry` |
| `refused`: nothing paid, every attempt refused before the app ran | `capacity` | `retry` |
| `refused` after a paid failover | `capacity` | `final` |
| `refused` after an unpaid `unreachable` or `timeout` attempt | `capacity` | `check` |
| `unreachable` (`not_connected`): nothing paid, no runner could be connected to | `execution` | `retry` |
| `unreachable`, `timeout` | `execution` | `check` |
| `runner_rejected` (a runner's own 4xx) | `validation` | `fix_request` (D71 (3): also after payment, until the runner standard, ISS-48) |
| `runner_error` | `execution` | `final` |
| `abandoned`, `interrupted` (`restart`, `cancelled`, `released`) | `execution` | `check` when anything was paid, else `final` |
| `interrupted` (`final_save_failed`) | `reporting` | `check` |
| `result_not_stored` | `reporting` | `check` |
| `not_provisioned`; `payment` (`not_authorized`, `allowance_exhausted`) | `payment` | `admin` |
| `payment` (`signer_unavailable`, or none: the signer refused every orchestrator) | `payment` | `retry` when the job never reached a runner; otherwise `check` (unpaid) or `final` (paid) |
| `payment_unknown` (`signer_unknown`) | `payment` | `check` |
| Any job left `uncertain` | as its kind | `check` |

Three rules hold for every job, and are tested as properties: a job anything was paid for is never
`retry`; an `uncertain` job is always `check`; and a `retry` job never reached a runner, so its
reference dispatches again ([the closed list](#idempotency)). The converse of the last does not hold: a
job an admin must act on first never reached a runner either, and its reference dispatches again once
the admin has acted. `recovery` is advice; the repeat rule is still the closed list.

## Problems

Every error answer is an RFC 9457 problem, sent as `application/problem+json` (ISS-29, D72), and the
MCP adapter (ISS-30) answers with the same body. `problems.describe` maps each engine error to its
problem, so the adapters cannot drift.

| Member | Always | What it holds |
| --- | --- | --- |
| `type` | yes | `urn:livepeer-builder:problem:<code>`: an identifier, not an address; nothing is served there |
| `title` | yes | A short summary of the code, the same for every problem with it |
| `status` | yes | The HTTP status |
| `detail` | yes | The words for the caller: what happened and what to do. For `internal`, only that the engine failed: the error's own text may name an address, so it is in the engine's log |
| `code` | yes | **What to branch on**: a stable, open set. A client tolerates a code and a member it does not know |
| `category`, `recovery` | by code | What a failure is about and what is safe next ([category and recovery](#category-and-recovery)): on a failed job's problem, and on an error with no job record that says what to do next |
| `job`, `kind`, `reason` | `job_failed` | The job, and its failure's kind and reason |
| `errors` | `validation_failed` | Each field a 422 refused, as FastAPI reports it (`type`, `loc`, `msg`, `input`) |
| `job`, `operation`, `actor`, `milestone`, `ticket`, `limit_bytes`, `floor`, `resume_after`, `epoch` | by code | What the code names: the job holding a reference, the admin command holding it, the actor already allotted, the milestone of a reserved feature, the request size limit, and where an expired events cursor resumes |

A failed job has **`Retry-After` exactly when its `recovery` is `retry`**: 10 seconds for a `payment`
failure (the signer was unavailable, or refused every orchestrator), 5 otherwise. A job that may have
run (`check`), that an admin must act on, or that ran and failed asks nobody to come back.
`no_capacity` (a full engine), `operation_in_progress` and `job_not_finished` keep their own
`Retry-After`.

| `code` | Status | When |
| --- | --- | --- |
| `not_authenticated` | 401 + `WWW-Authenticate` | No credential, or one the authenticators refuse |
| `access_denied` | 403 | The credential may not do this |
| `not_found` | 404 | Not found, or not the caller's (D44) |
| `invalid_request` | 400 | A request the engine refuses before anything is written |
| `invalid_cursor` | 400 | A paging cursor the engine did not write, wrote for another list, or that names an item not in the caller's list: of another tenant or actor, or deleted. A filter such as `before` is not part of the check ([job history](#job-history)) |
| `validation_failed` | 422 | A request FastAPI could not read: `errors` lists each field |
| `request_too_large` | 413 | A body over the limit; `limit_bytes` says it |
| `job_failed` | by `kind` ([failures](#failures)) | The job failed; its `kind`, `reason`, `category` and `recovery` are in the problem |
| `operation_exists`, `operation_in_progress`, `operation_conflict` | 409 | A repeated `operation_ref` ([idempotency](#idempotency)) |
| `job_not_finished`, `job_not_queued` | 409 | A result asked for too early; a cancel of a job that is not queued |
| `result_expired` | 410 | A result that is gone, or was never kept |
| `cursor_expired` | 410 | The events feed cannot go on from this cursor; `floor`, `resume_after` and `epoch` say where to resume. `category` `validation`, `recovery` `fix_request` ([events.md](events.md#resync)) |
| `not_provisioned` | 402 | The actor has no allocation |
| `already_allotted` | 409 | An allotment for an actor that has an allocation |
| `no_capacity` | 503 + `Retry-After` | The engine's own admission limits are full |
| `session_app_unavailable` | 502 | (`SessionAppUnavailable` in process) A session's app could not be reached through its proxy; the session stays open, so sending again may work. `category` `execution`, `recovery` `retry`, or `check` when the request was sent and the app may have acted on it (`may_have_acted`): any method but `GET`, when the app was connected to and gave no answer, or, over MCP, no whole one ([persistent sessions](#persistent-sessions)) |
| `cursor_mismatch` | 400 | A usage cursor the provider refuses for this tenant. `category` `validation`, `recovery` `fix_request`: read the feed again |
| `identity_unavailable` | 503 + `Retry-After` | The identity provider's signing keys cannot be read. Nothing was sent. `category` `access`, `recovery` `retry`. Not a payment failure |
| `provider_unavailable` | 503 + `Retry-After` | The payment provider could not be reached. Nothing was sent: `category` `payment`, `recovery` `retry` |
| `provider_outcome_unknown` | 503, no `Retry-After` | A command was sent and no answer says whether it was applied. `category` `payment`, `recovery` `check`: repeat the same `operation_ref`; a new one can apply it twice |
| `provider_rejected` | the provider's 400, 404, 409 or 422 | The payment provider refused the request |
| `provider_error` | 502 | Any other provider answer the engine cannot use |
| `secret_reference_not_kept` | 500 | The secret store's reference cannot be stored; `detail` says what to do ([payments.md](payments.md#the-key-an-enterprises-engine-is-handed)) |
| `runner_list_unread` | 503 + `Retry-After` | A clearinghouse that has read no runner list yet. `category` `capacity`, `recovery` `retry` |
| `not_implemented` | 501 | (`NotImplementedInMilestone` in process) A reserved feature, or one this engine's parts cannot run (the events feed or sessions over a supplied store or transport that cannot hold them, or in the `clearinghouse` role); `milestone` and `ticket` name the ticket that built it, and `detail` why this engine does not offer it |
| `internal` | 500 | An engine error that never leaves the services reached a route |

A route FastAPI itself answers (a path no route has, a method a route does not take) keeps FastAPI's
own body, `{"detail": "Not Found"}`. The published schema declares a `ProblemBody` for every
operation's 4XX and 5XX answers ([openapi.json](../generated/openapi.json)). Two answers are not
that body. `GET /readyz` returns 503 as `EngineHealth`. A streamed `POST /v1/jobs` with
`return_http_errors` returns the runner's status, headers and original bytes when the engine stops
on a status of 300 or more, and the job is recorded failed beside it
([streaming](#streaming)): that operation's 4XX and 5XX allow the runner's body as well as a problem.

## Streaming

`jobs.streaming.stream(actor, request)` dispatches the same immediate job as `jobs.run` and hands the runner's
response back **as it arrives**: a `JobStream` with the `Job` (state `running` until the stream
ends), the runner's `status_code` and `content_type`, and an async iterator of `bytes`. The engine
moves bytes; it never interprets them, so server-sent events, ndjson and audio all ride the same
path (D29). Streaming is a delivery choice, not an execution mode: `mode` stays `immediate`.
`jobs.streaming` is `None` when the configured transport cannot stream (D33); the REST route then
answers 400.

```python
stream = await engine.jobs.streaming.stream(
    actor, JobRequest(app="example/chat", path="/v1/chat/completions")
)
async with stream:  # leaving the block ends the stream, however the block ends
    async for chunk in stream:
        if my_format_says_done(chunk):
            await stream.complete()  # the job succeeded; stop the runner now
            break
        forward(chunk)
```

Everything up to the runner's answer is `run`: admission, idempotency, allotment, failover (a paid
refusal at open moves to another orchestrator, as for `run`). The
transport's `open` pays the 402 challenge before any byte flows, so `payment_sent` and the payment
session are known when the stream opens and are **written on the attempt before the first
byte** (outcome `in_flight`, D31). Only validated signatures are. Ending the stream
keeps the sessions the recorder already merged, appends any other, and stores their final counts of
signings, which grow with each renewal until the stream is closed (D88). A restart mid-stream therefore resolves the job as `uncertain`.
The admission slot is held until the stream ends.

### Deadlines (D35)

| Field | Default | What it bounds |
| --- | --- | --- |
| `timeout_s` | 300 s | The whole job, from the call to `jobs.streaming.stream` to the runner's last byte. It also ends a stream that nobody reads. Once the runner has ended the stream it no longer applies: a caller still handling the last chunks reads them and the end, and the job succeeds. |
| `first_byte_timeout_s` | 60 s | From each runner request to its first body chunk: payment, headers and the first chunk. Capped at `timeout_s`; setting it higher is rejected (422). |
| `idle_timeout_s` | 60 s | The longest gap between chunks once data flows. `null` turns it off. |

`first_byte_timeout_s` and `idle_timeout_s` measure the runner's silence, so they count only while
the caller waits for data; a slow reader is not the runner's fault. A timeout after a connection
exists never fails over to another runner, paid or not, exactly as for `run`. A first-byte deadline
that fires before any connection exists is `not_connected` and does fail over
([failures](#failures), D71 Q2). The Live Runner transport enforces the first-byte
limit itself and keeps the sessions signed so far: a timeout after the signer's payment was validated
has `payment_sent=True` (job `uncertain`). A timeout or other non-refusal during signing leaves the
stored session `unknown`, and the cost `uncertain`; the job is
`uncertain` (D53, D54). An explicit signer refusal makes it `unpaid`, which costs nothing, and so
does a timeout while the manifest is being stored, before the signer is asked (job `failed`). The engine
stops a transport that
runs `LPB_STREAM_OPEN_GRACE_S` (default 5 s) past the limit and treats the payment as sent, because it
cannot know.

### How a stream ends

| Event | Attempt outcome | Job state |
| --- | --- | --- |
| The runner closes the stream normally | `succeeded` (a `ResultRef` for the bytes received) | `succeeded` |
| The runner closes the stream after the orchestrator released its paying session (a renewal 404, T17) | `abandoned`, reason `released` | `uncertain`; the caller received every byte, and the stream raises `JobFailed` (over REST, the transfer is cut short, with no closing chunk) |
| The caller calls `complete()` (D38) | `succeeded` (a `ResultRef` for the bytes the caller read, not the engine's read-ahead) | `succeeded` |
| The runner fails mid-stream (reset, 5xx trailer) | `http` or `unreachable`, `payment_sent` as known | `uncertain` when paid, else `failed` |
| A deadline above runs out after a connection exists | `timeout`; `payment` / `signer_unavailable` when the first-byte deadline runs out during signer identity, before any runner is asked (nothing was signed, D58 (4)); `payment_unknown` when it runs out while signing | `uncertain` when paid or `payment_unknown`, else `failed`. No failover |
| The first-byte deadline fires before a connection exists | `not_connected` | Unpaid: fail over. The job is `unreachable` / `not_connected` and `retry` when every attempt is that. Paid: `uncertain`, and it is not tried again (D71 Q2) |
| The caller calls `aclose()`, leaves `async with` before the end, or stops iterating (`break`, `return`, an error in the loop) | `abandoned`, at once | `uncertain` when paid, else `failed` (D30, D40) |
| The caller is cancelled, or calls `disconnected()` because its HTTP client went away | `succeeded` if the runner ends the stream within `LPB_STREAM_SETTLE_S` (the `ResultRef` then includes what it sent in that window); `http` or `unreachable` if the runner fails inside that window; else `abandoned` | `succeeded`; for a runner failure or `abandoned`, `uncertain` when paid, else `failed` (D38) |
| `engine.stop()` while the stream is open | `abandoned` after `LPB_STREAM_DRAIN_TIMEOUT_S`; ends already being written finish first (D36) | `uncertain` when paid, else `failed` |
| The engine dies mid-stream | `recover_interrupted()` as today | `uncertain` |

The end is recorded **exactly once, by a task the caller's cancellation cannot stop** (D34), so a
disconnect under Starlette or anyio still writes the job and releases the slot. The writes have
`LPB_STREAM_FINALIZE_TIMEOUT_S`; if the store fails, the slot is released anyway, the job stays
`running`, and the next start resolves it. Reading a stream that has already ended yields nothing
when it succeeded or the caller stopped it, and raises `JobFailed` otherwise.

Session rows are append-only (D39): the end-of-stream write adds manifests signed after the first
byte and never takes back what is known of a payment. A stream funded in several rounds
logs every round under one `payment_session_id`, as a buffered job does (20 October evidence: 16
rows for one 55 s stream, matched mid-stream and still matched after the end).

### REST (D37)

`POST /v1/jobs` with `Accept: text/event-stream` or `?stream=true` (not a body field) streams the
runner's body unbuffered, with `Livepeer-Job-Id` in the headers.

- **The headers wait for the runner's first chunk.** Any failure before it is an ordinary error
  response from the failure mapping above (504 for a timeout, 502 for a runner error) with the job.
  An empty body from the runner is a 200 with an empty body.
- **A failure after the first chunk aborts the connection**: the response never sends its closing
  chunk, so clients see a cut-off transfer (`fetch` rejects, curl reports a partial transfer, HTTP/2
  resets the stream). `GET /v1/jobs/{id}` carries the outcome. The engine writes nothing into the
  stream itself, because it does not know the format. uvicorn logs one line for the abort.
- A client disconnect gets the settle window: the REST layer calls `JobStream.disconnected()` when a
  send fails or is cancelled, however the server reports it (D40), the send of the response headers
  included (#113, C27). An app serving a stream over its own HTTP layer should do the same; without it,
  a closed iterator is the caller stopping.
- **The runner's `Content-Type` goes out unchanged**, streamed, buffered or read back as a stored
  result (`GET /v1/jobs/{id}/result`, [async jobs](#async-jobs)) (#113, C27): its parameters
  (`charset`, `profile`, `boundary`) are kept, and the engine adds none, not even a `charset` to a
  `text/` type. A runner that sends none is `application/octet-stream`. `RunnerReply.content_type`,
  `JobStream.content_type` and the stored `ResultRef.content_type` are that same header value.
  Unchanged means byte for byte. The SDK transport reads the header's bytes as Latin-1, the encoding an
  HTTP server writes a header in, so a value that is not ASCII goes out as the bytes the runner sent,
  whatever encoding the runner meant. In those three fields such a value is its bytes read as Latin-1: a
  parameter the runner wrote in UTF-8 (`title="é"`, bytes `C3 A9`) reads there as `Ã©`. A value that
  holds a control character, which a header may not, is replaced by `application/octet-stream`. The only
  length limit is the HTTP client's for one header, 8190 bytes; a longer one fails the call as a runner
  error.

  A transport you supply is held to the same rule (#158). The engine keeps the `content_type` it reports
  when a response header can hold it: at least one character, each a tab, a space, visible ASCII or
  U+0080 to U+00FF, with no tab or space first or last (the server cannot write such a header, and the
  answer of a job that had run would be lost). Any other value is `application/octet-stream`, in `JobResult.content_type`,
  `JobStream.content_type`, the stored `ResultRef.content_type` and the REST answer alike; the job
  succeeds and its body is unchanged.

  The value carries whatever parameters the runner sent (`application/json; charset=utf-8`), so do not
  compare it with a bare type: read the media type as the part before the first `;`, without regard to
  case.

**Transports:** streaming needs a `StreamingRunnerTransport` (`open` beside `call`). The SDK
transport implements it. With a transport that has no `open`, `jobs.streaming` is `None` in-process and
the REST streaming route answers 400 (D33).
`open` must honour `request.first_byte_timeout_s` and raise `RunnerCallError("timeout")` once a
connection exists, or `RunnerCallError("not_connected")` when that deadline fires before any
connection exists, with the payment evidence so far; a deadline during signer identity, before the
runner is asked, is `payment` / `signer_unavailable` instead.

## Inputs and results in M3

What a builder sends, what comes back, and what the engine keeps (D59). The engine moves bytes between
the caller and a runner: it hosts no media, and keeps no result of an immediate or streamed job. An
async job's request is kept while it waits and its result is stored (M4, ISS-26: [async
jobs](#async-jobs)).
The REST path through this section is [guides/rest-builder.md](../guides/rest-builder.md).

### Inputs

- A JSON `payload` (an object), or a `raw_body` of up to 8 MiB with its `content_type`
  ([opaque request bodies](#opaque-request-bodies-and-stream-headers)). **The whole request is
  limited** over REST: a `/v1/` body over `LPB_HTTP_MAX_REQUEST_BYTES` (default 16 MiB, which fits an
  8 MiB `raw_body` as base64) is refused with 413, `code: request_too_large` and `limit_bytes`, before
  the engine reads it into memory or checks the credential, whether it declares its `Content-Length` or
  streams without one. Routes outside `/v1/` (an operator's own, a persistent endpoint's proxy) are not
  limited by the engine. Embedded callers pass a `JobRequest` and are not limited.
- **A URL inside a payload is passed to the runner unchanged, and the runner fetches it.** The engine
  does not fetch, host, validate or rewrite media. The URL must be reachable from the runner, and stay
  so until the runner has read it (a signed URL's expiry included).
- Neither is kept for an immediate or streamed job: the job records a fingerprint of the request for
  [idempotency](#idempotency), not its body. An async job's request is kept until the job ends
  ([submit](#submit)).

### Results

Immediate results are returned inline, **once**, and **not retained**. The job records a `ResultRef`
(`storage="inline"`, `content_type`, `size_bytes`, and the `sha256` of the bytes returned), so a
builder can check a copy it saved: hash the saved bytes and compare. A stream's `ResultRef` covers the
bytes the caller received ([how a stream ends](#how-a-stream-ends)). Save the result when the job
returns; the engine cannot give it again.

`storage="stored"`, with a `location` to read it from and an `expires_at`, is an async job's result
([results of an async job](#results-of-an-async-job)). For an immediate job, `GET /v1/jobs/{id}/result` checks the
permission (403) and the owner (404 for a missing job and for anybody but the actor the job belongs
to), then answers 410, `code: result_expired`, with the job: its result was returned once and never
kept. Until ISS-26 it answered 501.

### Provider-hosted assets

Some runners answer with a URL to a file the model provider hosts, not the file itself: the FLUX
schnell runner returns `output.images[0].url`, a temporary fal URL. That URL belongs to the provider.
It expires on the provider's schedule, and the engine cannot reissue it: the engine never fetched the
file, and the `ResultRef` hashes the runner's answer (the JSON holding the URL), not the image. Once
the URL has expired:

- the job still reads `succeeded`, and its cost stands (the attempt is `delivered`);
- fetching the URL returns the provider's own error, not the engine's;
- nothing in the engine can reproduce the file.

**Save the asset when the job returns, or ask the runner for inline output where it offers one.** For
FLUX schnell, `sync_mode: true` in the payload returns the image as a data URI inside the answer, so
the `ResultRef` covers it and it lasts as long as your copy. An application that shows such a URL
should handle a failed load ("the provider no longer serves this file") instead of a broken image.

### Job history

`GET /v1/jobs` (`jobs.list_jobs` in-process) lists jobs **newest first**, by `created_at` and then by
id: an actor's own; for an admin or an auditor, every actor's in its tenant
([access.md](access.md#answers)). `limit` is a whole number from 1 to 500 (default 50), over REST and
in-process alike: in process, one outside it, or one that is no `int` (`1.5`, `True`), is `InvalidRequest`
(400), after the permission. The sessions list holds its
`limit` to the same bound, the cost projections to 1 to 25, an admin's actors list and a tenant's usage
page to 1 to 1000.

**Paging** (ISS-29, D72 point 3). A page that holds `limit` jobs has a `Link: <...>; rel="next"` header:
the same list, with every other parameter as sent, and a `cursor` that continues after the page's last
job. Follow it until a page has no `Link`; a page with fewer than `limit` jobs is the last, and a page
after a full last one is empty. Jobs created in the same instant are neither skipped nor repeated. The
cursor is opaque: pass it back as it was given. One the engine did not write, one written for another
list (sessions, cost projections), and one naming a job that is not in the caller's list
are 400 `invalid_cursor`: list again from the first page. The caller's list here is the jobs of its
tenant, and of its own actor unless it is an admin or an auditor: a job of another tenant or another
actor, or one retention deleted, is not in it. The cursor is checked against that scope only, not
against `before`: a page continues after the cursor's job among the jobs `before` lets through, so a
cursor from a page read with another `before` is no `invalid_cursor`. With a `before` earlier than the
cursor's job, that page is the first page of the narrower list. In-process, `jobs.list_jobs(actor,
cursor=...)` takes the same cursor, and `livepeer_builder.job_cursor(job.id)` writes one.
`GET /v1/costs/projections` (`costs.recent`) and an admin's actors lists (`payments.list_actors`, by
tenant and actor) page the same way, each with a cursor of its own.

`before` narrows the list to jobs created before it, as an ISO-8601 time with its offset (`Z` or
`+00:00`; percent-encode `+` in a URL). A time without an offset is 422, and so is one that UTC cannot
hold ([access.md](access.md#answers)). It was how a client paged before ISS-29, and it still works with a
cursor beside it. `GET /v1/jobs/{id}` returns one job; another actor's job, or a missing one, is 404.

**Who is asking.** `GET /v1/me` (`whoami` in-process, on either half) answers the caller's `Me`: its
`actor_id`, `tenant_id`, the `kind` of its credential and its sorted `permissions`, and never the
credential itself.

A job records its `state`, `failure`, `result` (a `ResultRef`, on success), reported `usage`, its
labels and its times. Each attempt records the runner and orchestrator it called, the allocation that
paid, the sessions the signer signed, `payment_sent`, its `outcome`, the status code and its times
([jobs and attempts](#jobs-and-attempts)). Neither records the request body or the result's bytes; an
async job's are kept apart from its record, for a time ([async jobs](#async-jobs)). The cost is read
beside the job (`GET /v1/jobs/{id}/cost`). `LPB_RETENTION_JOBS_DAYS` purges `succeeded`
and `failed` jobs; `uncertain` ones are kept ([persistence.md](persistence.md#retention)).

## Measured usage

Usage is the work done, in units the capability defines. The default in M2 is **app-reported**:
`report_usage(actor, job_id, quantities)`. It is stored once per job, only from the job's owner, and
only for a succeeded job. The value keeps its source (`app_reported`). Usage is never confused with
cost. Engine-side meters (`engine_meter`) are a later extension.

**A repeated report (#115, C20).** The store writes usage only where the job has none and is
`succeeded`, in one statement, so of two reports at the same moment one is stored.

| A report for a job that already has usage | Answer |
| --- | --- |
| the same quantities (a retry after a lost answer, or the slower of two identical reports) | 200 with the job and the **stored** usage, its `reported_at` included. Nothing is written |
| other quantities | refused: `InvalidRequest` (HTTP 400), "usage was already reported for this job". The stored usage stays |

`FakeEngine` (`livepeer_builder.testing`) answers by the same rule, from the engine's own function:
it keeps the usage on its job and answers a repeat as the table says.

The fake refuses what the engine refuses, in the engine's words: a report with no quantities (`{}`) or a
negative one ("usage needs at least one non-negative quantity"), and a second report with other
quantities.

The conditional write is optional for a store (`UsageOnceRepo.set_usage_once` in `protocols`). The
packaged SQL store has it. With a supplied store without it, the engine checks the job it read and
calls `set_usage`, which updates unconditionally: a repeat is answered as in the table, but two reports
at the same moment can still both succeed, the later write replacing the earlier.

## Async jobs

A job that outlives the request that created it (D69, ISS-26). `jobs.submit(actor, request)` with
`mode="async"` (REST: `POST /v1/jobs` with `"mode": "async"`) stores the job `queued` and returns it at
once. A worker in the engine's own process claims it and runs the paid call `jobs.run` runs: the same
discovery, selection, failover (D52), paid-attempt cap (D55), attempt written before the call and manifest
stored before signing (D54). The owner reads the job back by id and, once it has succeeded, its stored
result. Async jobs belong to the work half: an engine in its `clearinghouse` role refuses `jobs.submit`
(`InvalidRequest`) and runs no worker ([RELIABILITY.md](../RELIABILITY.md#roles)).

`jobs.run`, `jobs.streaming.stream` and the REST stream refuse `mode="async"` with 400 (`InvalidRequest`),
and `jobs.submit` refuses any other mode. Until ISS-26 `mode="async"` answered 501.

### Submit

`jobs.submit` checks what does not change while the job waits, before anything is stored: the
`jobs.run` permission, the request and its path, the [repeat rules](#a-repeated-submit), and that the
actor has an allocation. It discovers nothing, pays nothing and takes no admission slot.

| Submit | Answer |
| --- | --- |
| Accepted | The job, `queued`. REST: **202**, the job, `Location: /v1/jobs/{id}` and `Livepeer-Job-Id`. `Location` is below the path the submit was sent to, so a mount's or a proxy's prefix is kept, as a list's `Link` keeps it |
| The reference names an existing job | That job, in whatever state it is. REST: **200**, `Idempotent-Replayed: true`, `Location` and `Livepeer-Job-Id` ([below](#a-repeated-submit)) |
| `return_http_errors`, or a stream (`?stream=true`, `Accept: text/event-stream`) | 400 `InvalidRequest`: only a stream hands back a runner's error answer, and an async job's answer is read once it has ended |
| The actor has no allocation | The job is recorded `failed`, `not_provisioned`, and raised as `JobFailed` (402), as `jobs.run` fails it. Nothing is queued |
| `LPB_ASYNC_MAX_QUEUED` jobs are already queued | `NoCapacity`, 503 + `Retry-After`. Nothing is stored. The limit is asked in the transaction that stores the job, so submits at the same moment never pass it between them. A job the worker has claimed and may still give back, one with no attempt yet, keeps its place. A repeat that lost the last place to the first submit of its reference is answered with that job, as any repeat is |

The job is stored with what it will run with, in one transaction: its request (a `raw_body` as its bytes)
and a snapshot of the actor it was authorized for: `actor_id`, `tenant_id`, `permissions`,
`credential_kind` and `attributes`, never `auth` or `display_name`. **Authorization is decided at
submit** (D69 (8)): an access key revoked while the job waits does not stop it, because the job belongs to
the actor, not to the access key. The allocation is read again at dispatch, so spending still stops: an
allocation revoked while the job waited fails it `not_provisioned`, and one that is spent fails it
`payment` with the signer's reason, each with nothing paid. With a payment clearinghouse
(`LPB_ROLE=work`), `not_provisioned` means the actor has no allocation there.

### Running

- **One gate, then a claim.** Before it claims a job the worker takes, in one step that nothing can
  come between, a worker (`LPB_ASYNC_WORKERS`), an admission slot (`LPB_MAX_CONCURRENT_JOBS` and
  `LPB_MAX_CONCURRENT_JOBS_PER_APP`, shared with immediate jobs and streams) and the job itself. Then
  it claims the job with one conditional write (`queued` to `running`). A claim that finds the job
  gone (a cancel, the queue's time limit) gives all three back. So no async job runs outside the
  admission limits, at most `LPB_ASYNC_WORKERS` of them run at once, and no two steps of the worker
  go for the same job, also when the queue is driven by hand (`run_once()`) beside the worker's own
  loop. A job keeps what it took until its end is written.
- **Every write after the claim checks the claim.** A claim has a number, the job's count of claims
  once it is made. The first attempt, a return to the queue and the end of the job are each written
  only while the job is `running` under that number. A worker that no longer holds the job, because it
  was put back and claimed again or ended by another writer, writes nothing more for it, calls and
  pays no runner if it had not yet, and does not end it (`jobs.async_claim_lost` in the log). A
  number is issued once: the count only grows, also when a claim is given back, so each claim of a
  job has a higher number than every claim before it.
- **Oldest first**, leaving out a runner app at its per-app limit and one that no runner can take
  now, so one busy or absent runner app does not hold up the others.
- **A job waits through what may pass.** A queued job is not failed because, when a worker reaches
  it, no runner is listed for its app (after a restart whose first discovery read failed, for
  example), every runner it would pay advertises no room, or the actor's credential could not be read
  (any error but "no allocation"). It is given back with nothing attempted, and its claim does not
  count toward [the three](#restart-and-stop), though its number is spent; it is not claimed again
  before `LPB_ASYNC_POLL_S` has passed, and each time it is given back again it waits twice as long,
  up to 32 poll intervals.
- **What a queued job is asked, in order.** First its actor: an actor with no allocation fails the
  job `not_provisioned`, unpaid, whatever the runners say, so an allocation revoked after the submit
  ends the job also while its app has no runner. A credential that cannot be read makes the job wait.
  Then its runners: none listed makes it wait. Then, only for a job that pays (its credential has a
  key, and the transport pays), every priced runner advertising no room makes it wait. One runner
  with room is enough for it not to wait: every runner is then a candidate, and a priced runner that
  advertises none is tried last of the runners the job pays, and paid, as for an immediate job
  ([behavior](#behavior-the-contract-fixes), 1; #158). A job that does
  not pay goes on to its runners, full or not, as an immediate job does: its refusal costs nothing,
  and advertised capacity is a hint ([behavior](#behavior-the-contract-fixes), 1). A payment the
  signer refused (`payment`) and a `SelectionPolicy` that selects no runner (`no_offering`) fail the
  job, unpaid, as they fail any job. An immediate job and a stream are asked in the other order: runners
  first, so `no_offering` comes before `not_provisioned`, and nothing makes them wait.
- **An app nobody can run now is set aside, and still looked at.** An app with no runner listed, or
  whose priced runners are all full where the transport pays, is left out of a step as an app at its
  limit is, but not before one of its due jobs is claimed, at most once in `LPB_ASYNC_POLL_S` for each
  such app, however often the worker is woken. That claim is how the questions above reach the job: a
  revoked actor's job fails, a job that does not pay runs, and a job that has to wait is given back
  and left alone for longer each time, so the next look takes the job behind it and every waiting job
  is looked at in turn. A queue of waiting jobs therefore costs one claim and one return an app in a
  poll interval, whatever its length. When the job that was looked at did not have to wait, the next
  job of its app is looked at at once. The look takes a worker for the moment of the claim and its
  return: with one worker, another app's job behind it is claimed in the step that follows at once.
- **The queue's time limit.** A job still `queued` `LPB_ASYNC_QUEUE_TTL_S` after it was submitted ends
  `failed`, `no_capacity`, with no attempt: nothing was paid, and its cost is `none`. That is the end
  of a job that waited for a worker and of one that waited for a runner or a credential alike.
- **When.** A submit wakes the worker at once, and so does the end of a job of its own: a woken worker
  looks at the queue once, whatever it last counted. While jobs wait it also looks every
  `LPB_ASYNC_POLL_S`. An engine nobody submits to makes no query for the queue. The worker's count of
  the queue is a memory, and the queue is in the database: a count that was being read while a job was
  queued never takes that job back out of what the worker knows, so `queued_jobs` does not say the
  queue is empty with a job in it. A step that fails (the database is away, a claim raises) is logged
  (`jobs.async_step_failed`) and tried again after `LPB_ASYNC_POLL_S`, not sooner, whatever wakes the
  worker meanwhile. A job whose claim raises is set aside as one given back is, and the jobs behind it
  are claimed in the same step. A job claimed before the step failed is started all the same: no job
  is left `running` with nobody running it.
- **`timeout_s` counts from the claim**, which `Job.started_at` records, once for all the job's
  attempts ([behavior](#behavior-the-contract-fixes), 6). `started_at` is `null` while the job is
  queued, and for an immediate job, which starts when it is created. The time a job waits in the queue
  is not part of it. The worker also stops a paid call that runs 5 seconds past the job's deadline,
  which a transport that keeps to `timeout_s` never does: the job then ends as one the engine stopped,
  `runner_error` ("engine error: TimeoutError"), `uncertain` when it may have paid, and its worker
  and slot are free again.
- **A client that goes away changes nothing.** The job belongs to the worker, not to the request that
  submitted it. That holds from the moment the job is stored: a request cancelled just after that
  write still wakes the worker, in a task the caller's cancellation cannot stop.

| State | An async job |
| --- | --- |
| `queued` | Waiting for a worker. Nothing was dispatched or paid. Its cost is `pending`, never `none`: it may yet pay |
| `running` | A worker claimed it (`started_at`) and runs the paid call |
| `succeeded` | A runner answered 2xx and the answer is stored |
| `failed` | As for `jobs.run`, and also: cancelled while queued, past the queue's time limit, or a paid answer the engine could not store |
| `uncertain` | As for `jobs.run` |

### Results of an async job

A succeeded async job's answer is stored in `lpb_job_results`, in the transaction that ends the job, so
a job is never `succeeded` without its bytes. Its `ResultRef` is `storage="stored"`, with the
`content_type` the runner sent (`application/octet-stream` in place of one no response header can
hold, by [the one rule](#rest-d37) for a runner's content type), `size_bytes`, `sha256`, `location`
(`/v1/jobs/{id}/result`) and `expires_at`, when the bytes go (`LPB_RETENTION_RESULTS_DAYS` after the
job ended; `null` keeps them as long as the job).

**Only the job's owner reads its result.** `jobs.result(actor, job_id)` (REST:
`GET /v1/jobs/{id}/result`) checks the permission first (`jobs.read`, 403), then the job (404 for a
missing one, and for one the [access policy](access.md#answers) does not let the caller read), and
then that the caller is the actor the job belongs to, in its tenant. Anybody else gets the same 404,
whatever their kind of credential: an auditor, a tenant admin and a clearinghouse admin read another
actor's job as a record (`GET /v1/jobs/{id}`) and never its result. That last check is the engine's
own, made after the policy's, so a supplied `AccessPolicy` can narrow it and cannot widen it. The
owner is then answered:

| The job | `jobs.result` | REST |
| --- | --- | --- |
| `succeeded`, its result stored | `JobResult`: the bytes, the content type on the job's `ResultRef`, and `data` when they are a JSON object | 200, the bytes, with that content type as the `Content-Type`: the runner's, or `application/octet-stream` where the engine replaced it |
| `queued` or `running` | `JobNotFinished` | 409, `code: job_not_finished`, `Retry-After: 1`, the job in the body |
| `failed` or `uncertain` | `JobFailed`, as `jobs.run` would have raised it | The failure's status from [the failure table](#failures), the job in the body |
| `succeeded`, its stored result past `expires_at` or purged | `ResultExpired` | 410, `code: result_expired`, the job in the body: its `ResultRef` still says what the result was |
| `succeeded`, an immediate job | `ResultExpired` | 410, `code: result_expired`: an immediate result is returned once and never kept ([results](#results)) |

**A paid answer the engine could not store.** An answer larger than `LPB_ASYNC_RESULT_MAX_BYTES` is not
stored: the job ends `failed`, `result_not_stored`, and its `ResultRef` keeps the answer's `size_bytes`
and `sha256` with no `location`. The attempt keeps outcome `succeeded` and its payment, and its cost class
is `failed_after_payment`, never billable: the cost follows the job (D69 (4)). When the transaction
that ends the job fails, no bytes are stored and the job is never `succeeded`. That lost end is the
same one an immediate job records, and the same one the next start records when the engine stops
between the runner's answer and that transaction: `interrupted` / `final_save_failed`, `uncertain`
even when nothing was paid (G3, D71).

**The cost rule.** An async job's owner reads the answer from where the engine stored it. So a
`succeeded` attempt of an async job is `delivered` only when the job itself ended `succeeded`. When
the answer was too large to store, the charge is `failed_after_payment`: the runner answered and was
paid, so nothing about it is in doubt. When the job's end was lost (`final_save_failed`), the charge
is `uncertain`, for an async job as well as an immediate one: the caller may never have had the answer
(D71 (1), [payments.md](payments.md#cost-classification)).

**A job's end that could not be written.** The end of a claimed job is the worker's to write. When the
store refuses it (the database is away as the job finishes), the worker keeps the job, with its worker
and its slot, and writes the end again at its next steps, every `LPB_ASYNC_POLL_S`, until it is
written (`jobs.async_end_failed` in the log each time it is not). No restart is needed, and the job
is not left `running` once the store answers again. The worker keeps the job and its attempts for
this, at most `LPB_ASYNC_WORKERS` of them, and never the runner's answer: an answer whose storing
transaction failed is dropped, and the job ends `uncertain`, `interrupted` / `final_save_failed`, as
said above.

**What the worker holds of an answer.** `LPB_ASYNC_RESULT_MAX_BYTES` also bounds the memory an async
job's answer takes. The worker hands the limit to a transport that is a `BoundedRunnerTransport`
(`call_bounded` beside `call`; the SDK transport is one). That transport reads the answer in pieces as it
arrives, counts and hashes all of it, and keeps the pieces only while the answer is within the limit: an
answer that grows past it is read to its end, none of it is kept, and the job ends `result_not_stored`
with the `size_bytes` and `sha256` of the whole answer. The job's `timeout_s` bounds that read as it
bounds any call. A transport without `call_bounded` is called with `call`, which reads the whole answer
before the limit is applied, as every transport did before. An immediate job is always read whole: its
caller waits for all of it.

**What is stored, and for how long.** A queued job's request is kept until the job ends, in the same
transaction that ends it. A stored result is kept until `expires_at`, and the job's record until
`LPB_RETENTION_JOBS_DAYS` purges it ([persistence.md](persistence.md#retention)). Neither is encrypted
by the engine (D69 (5)): the deployment protects the database. The worst case for queued inputs is
`LPB_ASYNC_MAX_QUEUED` requests at the request limit: about 16 GiB at the defaults (1000 jobs, 16 MiB). A
stored result is at most `LPB_ASYNC_RESULT_MAX_BYTES` (16 MiB), for as long as it is kept. A result's
bytes, and any URL inside them, go only to the job's owner and never into a log.

### Cancel

`jobs.cancel(actor, job_id)` (REST: `POST /v1/jobs/{id}/cancel`) cancels a job that is still `queued`
(D69 (3)). **Who may cancel** is who may run the job, by the two checks of `POST /v1/jobs/{id}/usage`:
the `jobs.run` permission (403), then the [access policy](access.md#answers) on the job (404). With
the default policy that is the job's owner, a tenant admin of the job's tenant and a clearinghouse
admin; an auditor, which only reads, gets 403. Unlike the result, a cancel is not kept to the owner
by a rule of the engine's own. One conditional write ends the
job `failed`, with kind `abandoned` and reason `cancelled`: nothing was dispatched or paid, and its cost
is `none`. Cancelling a cancelled job again answers with it, 200, and writes nothing. A job a worker has
claimed, or one that ended another way, is not cancelled: `JobNotQueued`, 409, `code: job_not_queued`,
the job in the body. A cancelled job's result is 410. The [events feed](events.md) reports a
cancel as `job.finished` with reason `cancelled`.

### A repeated submit

The reference rules of [idempotency](#idempotency), for an async request (D69 (1)). The fingerprint gains
`mode` only when it is `async`, so the fingerprints of immediate requests are unchanged.

| The reference names a job that… | Answer | Queued? |
| --- | --- | --- |
| does not exist | Queues it | yes |
| is an immediate job, or has a different fingerprint | 409 `OperationConflict`: an immediate and an async request under one reference are two requests | no |
| failed and never reached a runner ([the closed list](#idempotency); a cancelled job, one past the queue's time limit, and one that ended before its first attempt are on it) | Queues a **new job** under the same reference, with `retry_of` the old one | yes |
| exists in any other state, `queued` and `running` included | **That job**: 200 with `Idempotent-Replayed: true` over REST | no |

Two submits of one reference at the same moment meet at the unique index: one job is stored, and the
other is answered with it.

### Restart and stop

| Left behind | On start | Why |
| --- | --- | --- |
| `queued` | Stays queued; the worker takes it | Nothing went out |
| `running`, **no attempt** | Back to `queued` while fewer than 3 of its claims count; then `failed`, `interrupted` | The attempt row is written before any runner call, so nothing went out. The count stops a job that brings the engine down before its first attempt from being claimed for ever. A claim given back by a job that only had to [wait](#running) does not count |
| `running`, with an attempt | `uncertain` or `failed`, as for any job ([behavior](#behavior-the-contract-fixes), 3) | It may have run or paid. The engine never runs it again (no replacement execution) |

`engine.stop()` first closes the worker's gate, before it waits for anything: from that call on no job
is claimed, also not by a step that is half way through a page of the queue, and not while open
streams are given their time to end. Nor is a job started that was claimed and not yet started when the
gate closed, or whose claim was still being written: it goes back to the queue, as a job stopped
before its first attempt does, so no paid call begins once the engine stops. A submit is still
accepted, and its job waits for the next start.
Then it lets running async jobs end for up to `LPB_ASYNC_DRAIN_TIMEOUT_S` and cancels the rest: one
stopped before its first attempt goes back to the queue, or, on the third claim that counts, ends `failed`,
`interrupted`, as the next start would end it; any other ends as a cancelled immediate job does,
`uncertain` when it may have paid. A step of the worker that is under way gets the same time and is
then cancelled, the worker's own and one a caller drives with `run_once()` alike: what it claimed goes
back to the queue, a claim it was writing is resolved as below, and its `run_once()` answers 0, without
cancelling its caller. `stop()` returns once no step is under way and every write of an end has ended,
also one whose task was cancelled while it wrote, so nothing of the worker writes to the store after it.

A claim is committed before the worker has its answer. A step that is cancelled in between, or whose
claim fails after its commit, does not leave the job `running` with nobody running it: the job was the
step's from before its claim, so no other step touches it, and nothing went out for it. It is
resolved at once as a job stopped before its first attempt is, back to `queued` while fewer than 3
of its claims count, then `failed`, `interrupted`. The worker is woken, so a job put back is looked at
again. If that write fails too, the worker keeps the job and resolves it at a later step, as it does
[an end it could not write](#results-of-an-async-job).

### Polling

Polling is the only way to learn that a job ended (D69 (7)): `GET /v1/jobs/{id}` carries `Retry-After: 1`
while the job is `queued` or `running`. There is no long poll and no webhook. `GET /readyz` reports
`queued_jobs` and `oldest_queued_s`: alert on the age of the oldest job, not on the depth of the queue.

**Where the runner standard plugs in later.** A runner's own submit and poll routes, and a provider
request id that lets a late result be collected, are ISS-48's. The job record and the `ResultRef` leave
room for that id without a new table.

## Persistent sessions

A session (ISS-27, D70) is a job that holds one paid reservation of a persistent runner. The engine
reserves it, keeps it funded, proxies its traffic and ends it; a caller holds the `Session` and its
`proxy_path`, never the runner's `app_url` or `control_url` (D9, P2). Persistent sessions are distinct
from continuous media streaming, which is stretch scope.

The runner's reserve answer names those two addresses, and they may be on any host (#366): an orchestrator
may give each session a host of its own, so a runner at `api.node.livepeer.vip` may answer with
`session-1.node.livepeer.vip`. An `https` runner may name only `https` addresses, or its orchestrator's own
origin. A reserve that names an address the engine may not call is a paid failure, and what it reserved is
stopped when its stop address may be called. The engine sends no payment and no credential of its own to
either address; a payment's address is still held to the runner's origin or its orchestrator's. It does not
check whether a host is on a private network: keep that apart with the network the engine runs in.

| Mode | How a caller runs it | What it holds | Ends |
| --- | --- | --- | --- |
| Immediate (`jobs.run`) | One request, one answer | Nothing after the answer | When the runner answers |
| Streamed (`jobs.streaming.stream`, D29) | One request, an answer as it arrives | The open response | When the stream ends |
| Async (`jobs.submit`, ISS-26) | Queued; the result is read back by id | A stored result | When a worker has run it |
| Session (`sessions.open`, ISS-27) | Many requests to one app, through `proxy_path` | One paid reservation, funded while open | At its first ending, below |
| Continuous media | Stretch scope | | |

The engine builds its session service (`services/sessions.py`) when it runs jobs, its transport reserves
persistent runners and its store keeps sessions; otherwise `sessions` answers 501 after the permission
(an engine in its `clearinghouse` role, or one with a supplied transport or store that cannot). It is on
the facade every application has (`ActorApi.sessions`), and the FakeEngine has it too, with the same
rules (`testing.FakeSessions`).

**Opening.** `sessions.open(actor, SessionRequest)` needs `jobs.run`. Before anything is written or paid,
it refuses a `max_duration_s` past `LPB_SESSION_MAX_DURATION_S` and an `idle_timeout_s` past
`LPB_SESSION_MAX_IDLE_S` (400), and a session past `LPB_MAX_SESSIONS` or the actor's
`LPB_MAX_SESSIONS_PER_ACTOR` (`NoCapacity`, 503). A repeated `operation_ref` answers the session it
names, in any state (D70 point 5), with `Idempotent-Replayed`, also when two opens of it race; another
request under it (other limits, another `keepalive_path` or `relay`) is `operation_conflict`, one that never reached
a runner is superseded (D57), and one whose session row is not written yet is `operation_in_progress`. A
session row that cannot be written ends its job as a failed reserve does. The job is written with
mode `session` (its id is the session's) and the session `opening`; then the engine reserves one of the
app's persistent runners through its own paid call (`adapters/reservation.py`): the attempts, the
payment evidence stored before signing (D54), the refusals that fail over to another orchestrator (D52)
and the cap on paid failover (D55) are a job's. The attempt that reserved stays `in_flight` while the
session is open and ends `succeeded` with it, so a restart finds an open session in progress
(`interrupted` / `restart`, `uncertain` once it paid), not a lost final save. A session that ended and
whose job end was then lost is that lost final save (`final_save_failed`, `uncertain`), as for any job. An app no persistent runner
serves fails `no_offering`. The session is `open` once its stop address is kept apart from every record
(`SessionAddresses`: the SecretStore, under the session's name). The built-in store keeps nothing without
`LPB_SECRET_KEY`: the address is then held in memory, and only the stop after a restart is lost (refusing
the open there would come after its payment). A job with mode `session` sent to
`jobs.run` is refused: a session is opened with `sessions.open`.

**Keepalive.** livepeer/node releases a session 30 s after the last request through its session proxy
ends; an open WebSocket or SSE request holds it, and WebRTC media, Trickle traffic and payments do not.
While nothing is open through the proxy, the engine sends `GET {app_url}{path}` every 10 s, under the
session's app and with no redirect followed. The path is the open request's `keepalive_path` (a normal
absolute path, no query), else the one the runner declares in its registration metadata (live-runner-
standard), else there is none: never a guess. The session returns it as `keepalive_path`; `null` means only
an open request or socket holds the session at the node, so a caller whose traffic bypasses the proxy
should hold one. The node moves its deadline only for a probe it forwarded, so a probe that failed to send or
that a 5xx answered is tried again after 2 s: two misses that each take the 5 s request timeout still leave
a third inside the 30 s. Any other answer waits the interval. Only the node's own 404 ends the session:
`{"error":"session not found"}`, or `{"error":"proxy not found"}` for a released generated proxy
(`/run/{id}`, `/proxy/{id}`). A keepalive is the engine's traffic, not
the caller's: it never resets the idle limit.

**Ending.** A session ends at the first of: its owner's `sessions.close`; its caller's idle limit; the
setup deadline; `max_duration_s` after it opened; a renewal or keepalive 404 the engine did not ask for
(`interrupted`: the 404 carries no reason, and an orchestrator that restarted answers it too); a renewal
refused for good (any other 4xx but 408 and 429: `funding_stopped`, D70 point 8); and the engine's stop
(`engine_stopped`, after at most `LPB_SESSION_DRAIN_TIMEOUT_S`). The idle limit, `idle_timeout_s`
(default 30 s, livepeer/node's own; at most `LPB_SESSION_MAX_IDLE_S`), counts the caller's traffic through
the proxy only. It does not run while a request or socket is open through the proxy, nor while the
keepalive holds the session: a peer-to-peer call sends the engine nothing, so `max_duration_s` is then
what ends a session its caller left, and is the cost ceiling to set for it. A session its caller has not
used within 10 s of the open ends `idle` (the setup deadline), keepalive or not. One held by its keepalive
alone, with no caller traffic for 15 minutes, is logged once (`sessions.held_by_keepalive`): a runner that
does not stop a session nobody uses keeps it paid for. Every ending stops funding and tells the
orchestrator to stop the session: the SDK's payment loop does not stop by itself while the signer skips
cycles, and a stop answered 404 is one the orchestrator had already released. The engine then records
`state` `closed` with its `ending` and `closed_at`, forgets its stop address and ends its job `succeeded`:
the session was open and paid for. A session whose end could not be written stays live, and a later
`sessions.close` writes it. One that never opened is `failed` /
`open_failed`, and its job says why. A close of a session this engine is still opening waits for the
open to settle, then ends what it opened. The stop address's reference is on the `opening` row before
the row says `open`. Funding lives in the engine process: a restart stops every session it finds live from
its kept address (best effort) and ends it `interrupted`, or `failed` / `open_failed` if it never reached
`open`, and resolves its job as
any job left running (`uncertain` when anything may have paid). `get` and `list_sessions` read them back
(another actor's is `not_found`; an admin of the engine lists every actor's; the list pages as the jobs
list does). Its cost is the job's.

**Over REST** ([rest.md](rest.md)). `POST /v1/sessions` is 201 with the session, `Location` and
`Livepeer-Job-Id`, or 200 with `Idempotent-Replayed: true` for a repeat. `Location` is below the path the
open was sent to, so a mount's or a proxy's prefix is kept, as an async submit's is. `GET /v1/sessions` and
`GET /v1/sessions/{session_id}` read them (`jobs.read`); `POST /v1/sessions/{session_id}/close` closes one
(`jobs.run`) and answers it as it ended.

**The proxy.** `{proxy_path}/{path}` takes GET, POST, PUT, PATCH and DELETE (`jobs.run`, the session's own
actor; `sessions.forward` in-process), authenticated on every request, so a key revoked mid-session is
refused at once. The app receives `{app_url}{path}`, with the path as the caller wrote it and normal as a
job's path must be (it is what the route matched after `/app/`, so an escape written before it, such as
`/%61pp/`, changes nothing; that slash itself written as `%2F` is an encoded separator, and the request is
refused with 400 as one inside the app's path is), the query as written (it is the app's: the route reads no query name of its own and
refuses none), the body (bounded by `LPB_HTTP_MAX_REQUEST_BYTES`, as every `/v1/` body), and the caller's
headers less its credentials (`Authorization`, `Cookie`, API keys, and every header an authenticator of
the engine names as its own, [access.md](access.md#protocols)), the connection's framing, `Forwarded`,
`X-Forwarded-*` and `Livepeer-*`. In-process, the caller builds the `ProxiedRequest`, and the app receives
the headers it holds. The target is sent as written, as a runner call's is
(#113, C3): nothing in it is decoded or resolved on the way, and a `#` in the query is part of the query.
The proxy keeps no cookie of its own, sends each request once (never again on a dropped connection), and
adds no `Content-Type` to a body that had none. The caller receives the app's own status, its headers less
framing, `Set-Cookie`, `Set-Cookie2`, `Server` and any that may name an address or realm (`Location`,
`Content-Location`, `Link`, `Refresh`, `Via`, `Forwarded`, `Alt-Svc`, `WWW-Authenticate`,
`Proxy-Authenticate`; P2), each field as the app sent it and in its order, so two `Vary` or two
`Content-Security-Policy` fields both arrive, and its body as it arrives, an event stream included; nothing
is decompressed and no redirect is followed. Every answer of the app carries `X-Content-Type-Options: nosniff`, in place of
any the app sent, so a browser takes the app's content type as given and never sniffs another (review of
#106). An answer the app breaks off ends without its closing chunk, so the caller
sees a cut transfer and not a short complete body, as with a job stream. The engine answers for itself
only before the app does: 404 for a session that is not the caller's own (an admin's credential included:
[access.md](access.md)), not open, or ended before the app answered, 400 for a path that is
not normal or a target that cannot be sent as written, 502 `session_app_unavailable` for an app it cannot
connect to, or that drops the connection before it answers (the session stays open). Traffic restarts the idle timer, and no idle ending comes
while an answer streams: the timer counts from the end of the last one. When the session ends, an answer
still streaming ends there.

**The proxy serves the app on the engine's origin.** The app's content keeps its own content type, so a
browser can use the app through the proxy, and its HTML and scripts run on the engine's origin. No
built-in authenticator reads a cookie, so a script there holds no credential the caller did not hand it.
An embedder whose authenticator accepts cookies ([extending the engine](../design-docs/extending-the-engine.md))
must serve the session proxy from an origin of its own, one the cookie is not sent to: otherwise a
session's app could call every other route of the engine as the signed-in user, and read the answers.
The result of a job is a download instead (`Content-Disposition: attachment`, [REST](rest.md)).

**The WebSocket relay** (D70 point 2). The same `{proxy_path}/{path}` takes a WebSocket upgrade
(`sessions.connect` in-process; `jobs.run`, the session's own actor). The upgrade is authenticated as
any request; one the engine refuses (no credential, another actor's or a closed session, an app that
refuses or does not answer the socket) is answered with its problem and status, as HTTP would answer it.
The app is asked at `ws(s)://` for its `app_url` plus the path and query, sent as written as an HTTP
request's target is, with the headers the proxy passes and the subprotocols the caller offered; the
caller's socket takes the one the app chose. The handshake follows no redirect: a 3xx to it is 502
`session_app_unavailable`, and the engine connects nowhere else. The upgrade asks `jobs.run` alone, as the
HTTP proxy does. How the socket carries its start and end is the session's `relay`, the caller's wire
protocol (D70 point 2 as amended):

- `verbatim`, the default, adds no frame, so a runner's protocol reaches its caller unchanged (an OpenAI
  Realtime client expects `session.created` first). The start is in the upgrade's answer, as
  `Livepeer-Job-Id` and `Livepeer-Session-Id` (one value: a session's id is its job's); a browser, which
  cannot read them, has both from `POST /v1/sessions`'s answer.
- `frames` sends the engine's first frame, `{"type": "start", "job_id", "session_id"}`, before any of the
  app's, and its last, `{"type": "end", "job_id", "reason"}`, before the close.

Every other frame is the app's, and every frame the caller sends reaches the app, text as text and binary
as binary, unchanged: the relay adds, drops, merges and reorders nothing. Neither side's frames queue in
the engine: each is sent before the next is read. When the app's side closes, the caller's socket closes
with the code for how the session ended and its name as the reason: `closed` 1000, `engine_stopped`
1001, `interrupted` 1012, `idle` 4001, `max_duration` 4002, `released` 4003, `funding_stopped` 4004; or,
when the app closed the socket itself, with the app's own code and `app_closed`: 1000 for a close with no
status, and 1011 for a code a close frame cannot carry (1004, 1006, 1015, 1016 to 2999, 5000 and above). The ending is also on the session's record, which answers after an abnormal close too.
A caller that leaves closes the app's socket. Each frame restarts the idle timer, and no
idle ending comes while a socket is open. Serving it needs a WebSocket library in the server, which the
`[server]` extra installs (`websockets`).

**What a reader sees of a session job (defect P2; D70 point 6).** A session is named by the manifest its
reserve was paid with, so a raw `manifest_id` is a handle on a session that runs. An actor, the job's own
included, reads a session job's `attempts[].sessions[].manifest_id` as a keyed hash
(`hmac-sha256:` and 32 hex digits): the same for the same manifest, so attempts line up, and of no use to
reach the session. The credentials that read every actor's records (an admin of the engine or of the
tenant, and an auditor) read it raw, to reconcile costs. It holds for every answer that carries the job:
`jobs.get`, `jobs.list_jobs`, a cancel or a result refused with the job, and the problem bodies that
carry a `job`: `job_failed`, `operation_exists`, `operation_in_progress`, `job_not_finished`,
`job_not_queued` and `result_expired`. `operation_conflict`'s body carries none, only the
`Livepeer-Job-Id` header. The store keeps it raw, for cost sync. The key is derived from
`LPB_SECRET_KEY`; without one it is random per process, so a hash changes at a restart. The attempt's
`runner_url` is the runner's discovery address, never a session address. Jobs of other modes are shown as
stored. On a failed session job with a runner attempt, an actor receives the failure kind, status and
payment evidence. The engine supplies the failure message and omits the runner's diagnostic body because
either field can quote a session handle. An embedded caller receives the same redacted job and, when the
reserve supplied a runner error as its cause, only its structured evidence with hashed manifest IDs.

**A job never reaches a persistent runner** (ISS-27, defect P1). A persistent runner's `url` is its
orchestrator's reserve route, so immediate, streamed and queued jobs leave every runner whose `mode` is
`persistent` out before their first attempt, and every runner at a URL that any record marks
`persistent`, whatever the other records for that URL say. A `SelectionPolicy`'s answer is held to the same
rule: a runner it returns that is persistent, or at such a URL, is never tried. An app that only
persistent runners serve fails a job `no_offering`, unpaid and with nothing sent, and a queued job for it
waits as one whose app no runner serves does ([running](#running)). This is for now: a job for a
persistent app is to take the session path (D70 point 3), and is not served as a job until it does. A
runner with no `mode`, or one the engine does not know, takes jobs. `GET /v1/offerings` and
`GET /v1/runners` still list persistent runners.

## Deployment, performance and recovery assumptions

These are the explicit decisions for ISS-02.

- **No HA, except the opt-in split of 30 December 2026.** One engine process per database. Neither
  SQLite nor PostgreSQL implies multi-instance scheduling. The async worker runs in that one process: a
  job's claim is a compare-and-set and every later write checks the claim's number, so a worker that lost
  a job writes nothing more for it, but there is no lease, so a second engine on the same database is not
  detected, and its start ends or requeues the jobs the first one is running (tech debt T44). This prior
  no-HA decision is **amended**: an HA-style multi-process topology — one work-owning process per database
  (`LPB_OWNS_WORK=true`, the default, which keeps the behaviour above unchanged) plus any number of
  stateless serving replicas over the same PostgreSQL database — is now an accepted design path. A replica
  serves HTTP, immediate, streamed and async-submitted jobs through the same statement-level-safe
  conditional writes the owner uses; the owner keeps job claims, cost sync, retention purge, session
  watchers and restart recovery; a replica's session routes answer 501. No election, no schema change;
  the design is [2026-12-30-serving-replicas.md](../design-docs/2026-12-30-serving-replicas.md). Mike's
  formal sign-off as the upstream stakeholder is still requested, but no-HA is no longer treated as a hard
  blocker for this topology.
- **No exactly-once.** At most one job per `operation_ref` reaches a runner (a job that never did may
  be dispatched again, see [idempotency](#idempotency)). Paid-but-unknown is `uncertain`;
  the engine never retries it automatically.
- **No SLA, refunds or financial recourse.** Failures and charges are reported and classified (see
  [payments.md](payments.md#cost-classification)). The enterprise decides what to bill.
- **Performance:** admission limits bound concurrent dispatch. Discovery runs in the
  background (every 15 s by default), and usage is read when a job's cost needs it ([payments.md](payments.md#when-usage-is-read)). There are no latency guarantees in M2.
- **Streaming is per job, not continuous media.** `jobs.streaming.stream` delivers one runner response as it
  arrives (above). Persistent sessions are their own mode ([persistent sessions](#persistent-sessions), ISS-27).

## Opaque request bodies and stream headers

`JobRequest` accepts `raw_body: bytes` instead of `payload`, with an explicit `content_type`.
The raw body is limited to 8 MiB. Empty bytes are an explicit empty body, distinct from the
legacy omitted JSON payload. The engine's runner call (`adapters/runner_call.py`, D53) sends
these bytes unchanged, with that content type, on the unpaid request and on the paid retry
after the 402. For example:

```python
request = JobRequest(
    app="inference/runner",
    path="/v1/chat/completions",
    model="served-model",
    raw_body=b' {"model":"served-model","messages":[]} ',
    content_type="application/json",
)
```

In the stock REST JSON request envelope, `raw_body` uses URL-safe base64, as generated in
OpenAPI. Embedded Python callers use bytes directly. Request bodies are not added to job
records; an async job keeps its request, raw body included, apart from the record until it ends. The operation fingerprint includes a raw-body digest/length, content type and
normalized headers; legacy JSON fingerprints are unchanged. A changed body under the same
operation reference remains an operation conflict. No database migration is needed.

`headers` is an immutable tuple of name/value pairs for injected transports. Names are
normalized and sorted; duplicate names, control characters, credentials, Livepeer control
headers and HTTP framing headers are rejected. Limits are 32 fields and 16 KiB of names and
values. Use `content_type` rather than a Content-Type header. The runner call sends these
headers only to the runner, on every request of the call; an `accept` header replaces the
default `*/*`. Signer credentials and the payment headers stay the transport's.

`RunnerStream.headers` and `JobStreamApi.headers` expose response header pairs to embedded
callers, preserving repeated fields as the runner sent them. Custom stream implementations must provide
this property (an empty tuple when no headers exist). The shipped fakes support it. The SDK
transport reads each name and value as its bytes in Latin-1, as it reads the `Content-Type` (#113, C27):
no value holds a lone surrogate, so every pair can be logged, written as JSON and sent on as the bytes
the runner sent. A value the runner wrote in UTF-8 reads as those bytes (`é` as `Ã©`). Nothing is replaced or left
out here, a control character included. These
headers are untrusted; applications must filter cookies, credentials, hop-by-hop fields and
content framing before forwarding them to another client. The stock REST stream keeps its
existing header policy. Buffered SDK results do not expose a new header guarantee.

`return_http_errors=True` is opt-in and requires `jobs.streaming.stream` (or the REST stream
option). Failover is unchanged (D56): an answer that fails over for a default call (503, 404,
409, under D52 and the `LPB_MAX_PAID_ATTEMPTS` cap) still fails over while another runner can
be tried. The answer the engine stops at, and any other non-402 answer, is returned as
status, headers and original bytes. A completed response with status >= 300 records an HTTP
attempt (`refused` for 503) and a failed job; a paid 502 or 504 leaves the job `uncertain`, as
for a default call, since the app may still be running. The job's failure is recorded as a
raised runner error would be: a 404 or 409 is `refused`, and `payment_sent` is true when any
attempt was paid, including one the job failed over from. It never becomes a successful
inference. A timeout, cancellation or interrupted body retains existing uncertain/abandoned
semantics. Error bodies are not added to durable failure records. Payment challenges and
signer failures remain control flow, not client responses. In this mode the runner call turns
off transparent decompression and asks for `Accept-Encoding: identity`; callers must interpret
any content encoding returned anyway. Redirects are never followed, and no paid request is
ever sent twice: aiohttp's resend of an idempotent request on a dropped connection is off for
every runner request (D56).

The engine sends the runner request itself (D53), so no SDK change is needed: the SDK is installed
from PyPI at `livepeer-gateway>=1.1.0,<1.2`. An engine that pays (`LPB_SIGNER_URL` set) does not start on an
SDK that keeps the signer's state elsewhere (`LivePaymentSession._state`): it would pay for jobs and never
learn their cost. An earlier draft pinned NE-Build-Track SDK commit `cd6ed5e`
([SDK PR #6](https://github.com/NE-Build-Track/livepeer-python-gateway/pull/6)); that PR is
replaced by this one. No streaming uploads or provider-specific request processing is added.
