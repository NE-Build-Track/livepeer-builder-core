# Runtime evidence: ISS-27 persistent sessions on a live network, 9 December 2026

ISS-27's slice 5b ([the plan](../../exec-plans/completed/iss-27-persistent-endpoints.md)): paid persistent
sessions opened, used and closed through the engine against a real orchestrator, with the Batteries check
of D70 point 7 (Q7). The sessions ran between 16:31 and 16:52 UTC on 9 December 2026: seven embedded in
ChatLPT, then two [over the REST routes](#over-rest-on-releasesm4), both on `releases/m4` at `012a5e6`.

The client was ChatLPT, the sample enterprise app, which calls the engine it embeds to hold spoken
conversations. It ran from its branch `tasks/plan-09-network-voice` at
[`992774b`](https://github.com/NE-Build-Track/chatlpt-sample-enterprise-app/commit/992774b39ba3935c841eb1678094b76054bc5995)
(chatlpt-sample-enterprise-app#12). The captures are in
[2026-12-09-iss-27-captures/](2026-12-09-iss-27-captures/), in the files named `chatlpt-*.json`:

| Capture | What it holds |
| --- | --- |
| `chatlpt-engine-alone.json` | The engine called directly, with ChatLPT's construction and ChatLPT stopped |
| `chatlpt-conversation.json` | A call through ChatLPT's routes and socket, the hang-up, the calls that followed it and a dropped socket |
| `chatlpt-server-stopped.json`, `chatlpt-server-killed.json` | A call when ChatLPT's server is stopped, and when it is killed and started again |
| `chatlpt-engine-record.json` | The engine's own record of all seven sessions, read afterwards: the owner's reads, another actor's, repeated opens, payment references, the Batteries rows and Q7, then the refused opens and the image jobs |
| `chatlpt-slot-release.json` | When a hung-up session's slot showed free at the orchestrator and at `livepeer-discovery`, for a call hung up at 16:24 the same day, before the run |
| `chatlpt-busy-after-hangup.json` | ChatLPT's log of the calls after a hang-up at 16:21 the same day, before the run: those refused `busy`, the engine's discovery reads, and the call that went live |
| `chatlpt-allocation-rows.json` | Every Batteries row of the demo allocation, against its spent amount |
| `rest-renewal.json`, `rest-socket-closed.json` | [The two sessions over REST](#over-rest-on-releasesm4); the second with the engine's log lines at its end |
| `rest-ledger.json` | The REST sessions' payment references and Batteries rows after the cost sync, Q7, and the open refused while the runner was full |
| `rest-sse.json`, `rest-keepalive-pair.json`, `rest-keepalive-limit.json` | [SSE and the keepalive over REST](#sse-and-the-keepalive-over-rest) |

Four sessions run earlier the same day, between 00:38 and 01:04 UTC, are kept as
[secondary evidence](#secondary-four-sessions-through-the-rest-routes-on-pymthouses-fork). They ran on
PymtHouse's fork of the engine rather than on `releases/m4` itself. The REST run on `releases/m4` repeats
what they showed: the REST routes, the `frames` relay, the owner's reads and a session its runner ended.

| Component | Identity |
| --- | --- |
| Engine | `releases/m4` at `012a5e6`, unmodified, the branch's head on 9 December. ChatLPT pins the full commit, and its locked install resolves `livepeer-builder 0.3.0rc2.dev917+g012a5e64`, whose `direct_url.json` names `012a5e6` |
| How ChatLPT builds it | `BuilderEngine.create` from `LPB_*` settings, with one part replaced: the discovery source, wrapped in a filter to approved orchestrators and apps. The transport, the store, the reservation adapter and the payment loop are the engine's own |
| How ChatLPT calls it | Only `sessions.open`, `sessions.forward`, `sessions.connect` and `sessions.close` (ChatLPT's `adapters/engine_voice.py`, with a test that fails on any other use of the engine). The relay is `verbatim` and the keepalive path `/healthz`. `idle_timeout_s` is 30 and `max_duration_s` 180: ChatLPT's 150-second call cap plus 30 seconds of grace. That path is unchanged since ChatLPT's `fdb490c` |
| SDK | livepeer-gateway `7dc2a07`, the engine's pin |
| Signer and discovery | The dev stack's node remote signer and `livepeer-discovery`, at livepeer/node `eee09c4` (v1.0.7). `signer/` and `discovery/` are unchanged from v1.0.7 to v1.0.10, the pin on `012a5e6` when this run was made. Discovery refreshes every 5 seconds, and so does the engine (`LPB_DISCOVERY_INTERVAL_S`, ChatLPT's `992774b`) |
| Runner | ComfyStream's voice agent on a GPU, served as the app `live/voice-agent`: `persistent`, capacity 1, 181,493 wei per second. It transcribes speech (large-v3-turbo), answers with Qwen4-35B-A3B and speaks the answer (Qwen3-TTS, voice `serena`) |
| Payment | The dev stack's Batteries. Each ChatLPT user is an actor of ChatLPT's tenant, paid from their own allocation, which is allotted from ChatLPT's grant (D82, D83). The demo user had $0.25 |
| Client | ChatLPT's server, driven by a Python client acting as a browser (the session cookie and ChatLPT's `Origin`). The speech is WAV files the same runner spoke on 8 December, with its earlier voice, sent as 100 ms frames in real time |

No address, credential, tenant id or raw manifest is recorded here or in the captures. The orchestrator is
`<orchestrator>`, ChatLPT's tenant `<chatlpt-grant>`, the demo user `<demo-user>`, and each raw manifest
`<manifest-N>`. The keyed hash the owner reads (`hmac-sha256:`) is kept.

## ISS-27's acceptance, and what shows each item

| Acceptance item | Shown by |
| --- | --- |
| Invoke supported discovered persistent endpoints with the agreed inputs and results contract, and keep owned job, result and payment references | [The sessions](#the-sessions). Each was opened on the discovered app with `sessions.open`. Its runner was set up through the HTTP proxy (`POST /session`) and used over the WebSocket relay (`GET /realtime`). Each was read back as a job of mode `session` under the user's actor, with its payment reference matched and paid. Another actor reads neither the session nor its job (`NotFound`). [Over REST](#over-rest-on-releasesm4) the same through `POST /v1/sessions`, the HTTP proxy and the relay with the engine's `start` and `end` frames, where the owner reads the session and its job (200) and another actor neither, nor its proxy, nor its close (404) |
| Demonstrate a representative endpoint, and distinguish it from queued completion and continuous streaming | A realtime voice runner. Speech was transcribed, answered and spoken back, turn after turn, in one session held and paid for until its owner closed it. The job's mode is `session`, beside `async` (ISS-26) and a streamed job. It is accepted as the representative endpoint in place of `realtime-transcription` (D70 point 4, amended by John on 9 December 2026) |
| Slice 5b's Batteries check (Q7) | [Q7](#q7-one-batteries-payment-session-for-each-manifest): each manifest had one Batteries payment session, so the fallback of D70 point 7 stays unbuilt |

## The sessions

| | 1. Engine alone | 2. A conversation | 3. A dropped socket | 4. Server stopped | 5. Server killed | 6. Server killed again | 7. The next call |
| --- | --- | --- | --- | --- | --- | --- | --- |
| How | the four calls, from a script | through ChatLPT | through ChatLPT, socket aborted with no close frame | SIGTERM to ChatLPT | SIGKILL to ChatLPT, then a restart | the same | the user's first call after 6 |
| ChatLPT call | | `4c7f859f` | `a9460f2d` | `cd3e8d20` | `2db39110` | `cb94c7f6` | `3852da6b` |
| Session and job | `1749ab73` | `b4c5d894` | `5aba5b2e` | `65565a97` | `483feabe` | `675fbec9` | `4a2f1cf2` |
| Open to end (UTC) | 16:31:33.4 to 16:32:27.2 | 16:33:24.7 to 16:35:13.7 | 16:35:20.0 to 16:35:23.4 | 16:35:37.5 to 16:35:46.0 | 16:35:48.6 to 16:35:58.6 | 16:36:27.7 to 16:36:37.8 | 16:36:38.3 to 16:36:41.7 |
| ChatLPT's ending | | `hangup` | `disconnected` | `engine_stopped` | `abandoned`, at the restart | `abandoned`, at the restart | `hangup` |
| The engine's ending | `closed` | `closed` | `closed` | `closed` | `interrupted`, recovered at the restart | `interrupted`, recovered at the restart | `closed` |
| Job | `session`, `succeeded` | `session`, `succeeded` | `session`, `succeeded` | `session`, `succeeded` | `session`, `uncertain`; its attempt `in_flight`, payment sent | the same | `session`, `succeeded` |

The engine's record (`chatlpt-engine-record.json`) was read with ChatLPT stopped, after one cost-sync
cycle. All seven sessions agree on the rest:

- Each is kept under ChatLPT's tenant and the user's actor, with the caps, keepalive path and relay it was
  opened with.
- Each job had one attempt, with payment sent, and one payment reference, `matched` and `paid`.
- Another actor's read of the session and of its job is `NotFound`.
- The open repeated with the same `operation_ref` and request returns the same session, ended, and reserves
  nothing. The same `operation_ref` with another request raises `OperationConflict` (D70 point 5).

**Engine alone.** The session opened in 0.36 seconds, and the runner's secret was minted and its socket
connected 0.10 seconds later, with the subprotocol `realtime`. The runner spoke a text turn, "What is the
capital of France?", and that audio, sent back as the microphone, was heard as the same words and
answered "Paris is the capital of France." 1.38 seconds after the speech ended. The session was held
silent for 45 seconds, read as `open`, and closed in 0.16 seconds.

**A conversation through ChatLPT.** A repeated start returned the same call, and an upgrade from another
origin was refused 403 before anything was opened. The call went live 0.48 seconds after the socket
connected. The runner answered three spoken turns over the relay:

- "What is the capital of France?" was answered 3.27 seconds after the speech ended, voice detection
  included.
- "Please draw a picture of a red fox sitting in the snow" became a function call. ChatLPT ran it as image
  jobs, put the picture on the socket 27.6 seconds after the speech, and the runner spoke a caption. The
  image runner refused the first job with 400 and drew the second; ChatLPT asks once more after that
  refusal (its `cb47bde`). Both are ordinary jobs outside the session.
- A long story, interrupted 1.5 seconds into its answer, was truncated to what had been heard ("There
  was a lighthouse"), 0.10 seconds after the truncate.

The call was then held silent, hung up 108.5 seconds after it went live, and ended 0.20 seconds later
with close code 1000. The runner's events and ChatLPT's crossed the relay unchanged, text as text.

**Capacity.** The runner takes one session. ChatLPT started a call every 2 seconds after the hang-up. The
starts at 0.2, 2.3 and 4.3 seconds were refused `busy`, and the one at 6.8 seconds went live (session 3).
Each refused open is a job failed `no_capacity`, with no attempt and nothing paid. For a call hung up at
16:24, the orchestrator showed the slot free within a second of the close, and `livepeer-discovery`, then
refreshing every 30 seconds, 18 seconds later (`chatlpt-slot-release.json`). The engine learns of it only
from discovery's advertised capacity, so the wait is set by the two discovery refreshes (see [what the run found](#what-the-run-found)).

**The endings the engine records itself:**

- **A dropped socket.** Session 3's socket was aborted 3 seconds after it went live. ChatLPT closed the
  session, and the engine recorded `closed`.
- **A clean stop.** On SIGTERM, ChatLPT closed the session as it shut down. The browser's socket was
  closed with 1012, the server exited 0.3 seconds after the signal, and the engine recorded `closed`.
- **A crash.** After SIGKILL, the engine's start found the session still open and recovered it as
  `interrupted`. Its job is `uncertain` because the attempt had paid (`engine.md`, "Opening"), and its cost
  is classed `uncertain`, with nothing billable. ChatLPT recorded the call `abandoned` at the same start.
  After the second kill, the same user's next call went live 0.5 seconds after the restart (session 7).
  After the first, a call 0.3 seconds after the restart was refused `busy`, unpaid: discovery had not yet
  seen the killed session's slot freed.

## Over REST on releases/m4

Two sessions through the engine's own REST routes, from a script, between 16:49 and 16:52 UTC.

| Component | Identity |
| --- | --- |
| Engine | `lpb serve` from the same locked install, `releases/m4` at `012a5e6` unmodified, with its own SQLite database and engine id. Its first admin key came from `lpb bootstrap-admin`; it issued two actor keys under ChatLPT's tenant and allotted the first $0.05 from ChatLPT's grant (`POST /v1/clearinghouse/tenants/{tenant}/actors/{actor}/allocation`). The second actor has no allocation and only reads |
| Stack, runner | ChatLPT's, as above: the same signer, `livepeer-discovery` at 5 seconds, Batteries, and `live/voice-agent` |
| Client | `httpx` and `websockets` with each actor's bearer key. The relay is `frames`. One spoken turn per session, the same WAV as above |

| | 1. Renewal, closed over REST | 2. The client leaves its socket |
| --- | --- | --- |
| Session and job | `b7e37d1e` | `1a038ecb` |
| `POST /v1/sessions` | 201 in 0.28 s, `Location` the session, `Livepeer-Job-Id` the job | 201 in 0.24 s, the same |
| The same `operation_ref` and request | 200, `Idempotent-Replayed: true`, the same id | the same |
| The same `operation_ref`, another request | 409 `operation_conflict` | the same |
| HTTP proxy | `GET {proxy_path}/status` 200, then `POST {proxy_path}/session` 200, the runner's secret minted | `POST {proxy_path}/session` 200 |
| WebSocket upgrade, `GET {proxy_path}/realtime` | 101, subprotocol `realtime`, 0.11 s after the mint | 101, 0.11 s after the mint |
| Frames | `start`, the runner's events, `end` with reason `closed` | `start`, the runner's events; the client closed first |
| The spoken turn | heard as "What is the capital of France?", answered "Paris is the capital of France." | heard and answered |
| What happened next | a second open, while this one held the runner, was 503 `job_failed`: its job is `no_capacity`, with no attempt and nothing paid. Held quiet 55 seconds, read `open`; another actor's close was 404; the owner's close was 200, `closed`, in 0.19 s; the socket closed 1000 `closed` | the client closed its socket after the turn and left the session open (`idle_timeout_s` 85, keepalive path `/healthz`) |
| Ending | `closed` | `interrupted`, 2.0 seconds after the client left and 10.3 seconds after the open: the time of the keepalive's first probe, which ends a session `interrupted` when the node answers 404 `session not found`. The engine's stop that followed was answered 404 too (`sessions.stop_released` at 16:51:31.240, before `sessions.ended`; `engine_log`) |
| Owner: session, job | 200, 200 | 200, 200 |
| Another actor: session, job, proxy | 404, 404, 404; its `GET /v1/sessions` does not list it | 404, 404 |
| Job | `session`, `succeeded`, one attempt, payment sent | the same |
| Payment reference, the owner's read | the manifest as its keyed hash (`hmac-sha256:`), `matched`, `paid` | `unmatched` when read as the session ended; the cost sync observed it at 16:51:42, 11 seconds after the end, and the later read is `matched`, `paid` (`rest-ledger.json`) |
| Cost, `GET /v1/jobs/{id}/cost` | `observed`, 2 rows, $3.884779485E-9 | the same |

The runner ending a session matches the secondary run 4 [below](#a-session-its-runner-ended): ComfyStream
stops the paid reservation when its caller hangs up, and the engine ends the session `interrupted`
(D70 point 8). Here too the capture holds the resulting state, not the keepalive's own answer: the session
ended one keepalive interval after its open, with the node no longer holding it.

## SSE and the keepalive over REST

Four more sessions through the same `lpb serve`, between 17:35 and 17:40 UTC, on ai1's `media/ffmpeg-live`
(persistent, capacity 1, priced per second), which serves `GET /sse` and `GET /health`. The script watched
the orchestrator's own `/discovery` for the app's `capacity_used` beside the engine's session.

| | SSE | No keepalive path | Keepalive `/health` | Keepalive, one request, then quiet |
| --- | --- | --- | --- | --- |
| Session | `a45bc159` | `32864a11` | `e33d37d6` | `f5255a1e` |
| Opened with | no keepalive path, `idle_timeout_s` 30 | `idle_timeout_s` 120 | `idle_timeout_s` 120 | `idle_timeout_s` 30, `max_duration_s` 90 |
| Caller's traffic | `GET {proxy_path}/sse`: 200 `text/event-stream` in 0.18 s, held open 45 s | one `GET /health`, then nothing for 45 s | the same | one `GET /health`, then nothing |
| At the orchestrator | the slot used throughout | seen released 30.7 s into the quiet (`capacity_used` 0) | the slot used throughout | the slot used throughout |
| The engine, meanwhile | `open` at 40 s, past both idle limits | still `open` at 45 s | `open` | `open` |
| Then | the owner's close: `closed` at 45.8 s | `GET /health` 404, passed on from the node; the owner's close: `closed`, its stop answered 404 (`sessions.stop_released`) | `GET /health` 200; the owner's close: `closed` at 48.6 s | `max_duration` at 90.2 s; the 30 s idle limit did not run |
| Batteries | 2 rows | 2 rows | 2 rows | 2 rows |

- **SSE through the proxy holds a session.** The stream's headers came back at once and the response stayed
  open for 45 seconds, past the engine's 30-second idle limit and the node's 30-second rule, with no
  keepalive. The runner sent no event in that time (its SSE carries audio-swarm events only), so events
  arriving chunk by chunk are still shown only by `tests/unit/test_session_proxy_adapter.py`.
- **The keepalive is needed only when nothing is open through the proxy.** With nothing open and no
  keepalive, the node released the session about 30 seconds after the last request, as its rule says.
  With the keepalive, the same quiet left it held. This is the case of WebRTC media and Trickle channels,
  which reach the runner without passing through the session's proxy.
- **The engine does not see that release.** With no keepalive, nothing told the engine: the session read
  `open`, the caller's next request was answered by the node's 404, and the owner's close recorded
  `closed`. The keepalive's 404 ends a session; a forwarded request's 404 does not. That is for a later
  issue.
- **A session the keepalive holds ends only at `max_duration_s`.** As D70 point 9 has it, the idle limit
  does not run while the keepalive holds a session. After one `GET /health` and no caller traffic since,
  the session ran its full 90 seconds, and the 30-second idle limit did not run. At the default of 3,600
  seconds it would run an hour. Whether that bound is right is a question for D70, not a defect in
  ISS-27.

## Q7: one Batteries payment session for each manifest

Each session's payment reference names one manifest and one Batteries payment session. Every session had
two rows on that payment session, both `applied`, and their sum is the engine's figure (`costs.for_job`:
`observed`, $3.841390209E-9). The capture's `q7` entry checks this for each of the seven sessions. No
manifest was split across Batteries payment sessions, so the matching fallback of D70 point 7 is not
built. The two REST sessions agree, with two `applied` rows each, summing to $3.884779485E-9
(`rest-ledger.json`), and so do the secondary runs ([below](#the-secondary-runs-ledger)). The four SSE and
keepalive sessions [over REST](#sse-and-the-keepalive-over-rest) recorded two rows each but not which
payment session each row is on, so they are not evidence for Q7.

## What the run found

- **Each session was billed about 14 seconds, whatever its length.** The seven sessions' ledgers are in
  `chatlpt-engine-record.json`. The demo allocation's spend, $0.119451364095126786, is exactly the sum of
  its 47 Batteries rows (`chatlpt-allocation-rows.json`): six fixed-price image rows and 41 session rows,
  from ChatLPT's runs earlier that day (01:40 to 02:35 UTC) and this one. Nothing else was charged to it.
  - Sessions of 53.7, 108.9 and 3.4 seconds each have two Batteries rows, at the open and 3 seconds later,
    and cost the same: $2.743850149E-9 (about 10 seconds at the runner's price) and $1.09754006E-9 (about
    4 seconds).
  - The cause is the node signer's live payment (`signer/payment.go` and `pm/remotepayment.go`):
    - the first payment is a 10-second prepayment;
    - each later payment charges the seconds since the last payment that minted tickets;
    - a cycle whose carried ticket value still covers that charge mints nothing, records no usage (482
      `no tickets needed`) and leaves the clock where it was.
  - The carried value covered the rest of each session, so the seconds after the second payment were
    never charged to the allocation.
  - The engine reports what Batteries recorded, as it should. Whether an allocation should pay for a
    session's whole length is a payments question for the signer and Batteries, not ISS-27's. It is to
    be raised upstream.
- **A transient signer refusal ends a paid session.** It did not happen in this run. In ChatLPT's run of
  the evening before, on the same engine pin
  ([its record](https://github.com/NE-Build-Track/chatlpt-sample-enterprise-app/blob/fdb490cfb4812b2ce315f0f763aa555849efef24/docs/references/evidence/2026-12-08-voice-calls.md)):
  - One call ended `funding_stopped` after 78 seconds. The signer had logged "signer payer chain
    observation failed" and refused the renewal with 400 `payer funds unavailable`.
  - [node-signer.md](../node-signer.md) records that answer for a signer with no usable chain
    observation: an RPC provider that is down or lags, stalled L1 progress, or four first reads already
    running. Each of those can pass.
  - The SDK's payment loop (`run_payments`, `remote_signer.py` at `7dc2a07`) stops on any 4xx but 408 and
    429, and the engine ends the session `funding_stopped`, as D70 point 8 says.
  - A signer that answered 503, or an SDK that retried this answer, would keep the session. That is an
    upstream change, to be raised upstream as `AGENTS.md` asks.
- **A closed session's slot is offered again only when discovery says so.** The engine skips a runner
  whose advertised capacity is full, before any payment (`services/job_runners.py`). It does not count a
  slot it has just closed as free. With builder-core's default refresh (15 seconds) behind
  `livepeer-discovery`'s 30 seconds, as ChatLPT's stack had them before `992774b`, a user's next call could
  be refused `busy` for up to 45 seconds after a hang-up: for the call hung up at 16:24, the orchestrator
  showed the slot free in the same second and `livepeer-discovery` 18 seconds later
  (`chatlpt-slot-release.json`). After a hang-up at 16:21, eleven calls between 8 and 14 seconds after it
  were refused `busy`, and the next, 35 seconds after it, went live, 0.3 seconds after an engine discovery
  read (`chatlpt-busy-after-hangup.json`). No call was tried in between, so the slot was offered somewhere
  between 14 and 35 seconds. With both at 5 seconds (`992774b`), a call went live 6.8 seconds after a
  hang-up (`chatlpt-conversation.json`). An engine that
  counted its own closes until the next observation would remove the wait; that is a design question for
  a later issue, not a defect in ISS-27.
- **The engine and the application end a session for different reasons.** ChatLPT ends a call for reasons
  the engine cannot see (a hang-up, a dropped browser, its own quota) and closes the session, so the
  engine records `closed`. The application keeps its own reason. This matches the contract: only a
  session's owner closes it, and the engine records that it was closed.
- **The keepalive holding a session alone (D70 point 9) was seen over REST**, on a runner that keeps a
  session after its caller goes quiet ([above](#sse-and-the-keepalive-over-rest)). A socket was open
  through every ChatLPT call.

## Secondary: four sessions through the REST routes on PymtHouse's fork

| Component | Identity |
| --- | --- |
| Engine, runs 1 and 2 | PymtHouse's fork at `510435a1f`, on `releases/m4` at `b14e713` (#243), which holds every ISS-27 pull request (#224 to #227, #229) and not #230 or later |
| Engine, runs 3 and 4 | PymtHouse's fork at `7e16ba1`, on `releases/m4` at `012a5e6` |
| Orchestrator | livepeer/node v1.0.10 (`889d0fa`) |
| Runner | the same app, `live/voice-agent`, at 193,594 wei per second (194,083 in runs 1 and 2, from the fees) |
| Payment | the clearinghouse's published signer and Batteries, through the work engine's allocation for a demo actor |
| Client | a script calling the engine's REST routes, with synthetic speech (PCM16 mono at 24 kHz, the same input in every run), not a browser |

The fork adds token-priced payments, OpenAI routes and served tenants (D88 and D89, proposed) to
`releases/m4`. At both commits a session's path differs from `releases/m4` in two places, neither of which
changes what it does. `adapters/reservation.py` imports `stop_funding` from the fork's `token_funding.py`,
the same function as upstream's. The paid call's funding starts through `begin_funding`, which runs
upstream's `start_funding` (the SDK's `run_payments()`) for a payment of type `live`; the fork's own metered
loop runs only for a rate in `tokens`, and this app's is in `seconds`. The fork numbers the session
migrations 0022 and 0023, after its own; their content is upstream's 0020 and 0021.

| | 1. Short | 2. Renewal | 3. Renewal on `7e16ba1` | 4. Socket closed on `7e16ba1` |
| --- | --- | --- | --- | --- |
| Session and job | `3262830c` | `473c7e6e` | `4001af16` | `a368d9ed` |
| Opened (UTC) | 00:38:38.535 | 00:39:04.002 | 00:59:25.683 | 01:03:29.278 |
| Open to end | 10.18 s | 65.68 s | 65.86 s | 20.47 s |
| `POST /v1/sessions` repeated with the same `operation_ref` | the same id | the same id | the same id | the same id |
| WebSocket upgrade | 101 | 101 | 101 | 101 |
| Frames | `start`, the runner's 6 events, `end` | the same | the same | `start`, the runner's 6 events; the client closed before `end` |
| Ending | `closed` | `closed` | `closed` | `interrupted` |
| Job | `session`, `succeeded` | `session`, `succeeded` | `session`, `succeeded` | `session`, `succeeded` |
| Payment reference | 1, `matched`, `paid` | 1, `matched`, `paid` | 1, `matched`, `paid` | 1, `matched`, `paid` |
| Cost, as the engine read it | `observed`, 1 row, $2.769405133E-9 | `observed`, 2 rows, $3.877167186E-9 | `observed`, 2 rows, $3.881824416E-9 | `observed`, 2 rows, $3.881824416E-9 |

The runner's six events were `session.created`, `input_audio_buffer.speech_started`,
`input_audio_buffer.speech_stopped`, `input_audio_buffer.committed`, `conversation.item.created` and
`conversation.item.input_audio_transcription.completed`. The engine's `start` and `end` frames around them
are the `frames` relay (D70 point 2, as amended on 3 December). Runs 2 and 3 kept the socket open through a
55-second quiet interval, read the session as `open`, then closed it over REST and read the `end` frame on
the same socket.

### Ownership through REST

Read back with the demo actor's credential (the owner) and another actor's, for the session and its job
(`readbacks.json`). The owner's read of the job shows the manifest as its keyed hash (`hmac-sha256:`, D70
point 6).

| Session | Owner: session, job | Other actor: session, job |
| --- | --- | --- |
| `473c7e6e` (run 2) | 200, 200 | 404, 404 |
| `4001af16` (run 3) | 200, 200 | 404, 404 |
| `a368d9ed` (run 4) | 200, 200 | 404, 404 |

### The secondary runs' ledger

| Run | Batteries rows, all `applied` | Payment sessions | Sum against the engine's figure |
| --- | --- | --- | --- |
| 1 | 2 (`short-run-ledger.json`) | 1 | $3.877167186E-9; the engine had read one row, $2.769405133E-9, at close, before the sync stored the second |
| 2 | 2 | 1 | equal |
| 3 | 2 (`m4-renewal-run-ledger.json`) | 1 | equal, $3.881824416E-9 |
| 4 | 2 | 1 | equal |

The ledger reads of runs 2 and 4 were made the same way; their files are not in this record. A 10-second
and a 66-second session cost the same here too: the billing finding [above](#what-the-run-found).

### A session its runner ended

In run 4 the client closed its WebSocket at 01:03:37.526 and left the session open, with `idle_timeout_s`
85 and the keepalive path `/healthz`. The engine ended the session `interrupted` at 01:03:49.751, 12.2
seconds later. ComfyStream's disconnect handler stops the paid reservation at the orchestrator on hang-up
(`stop_session_on_hangup`), and the engine's next keepalive, at most 10 seconds later, would get the node's
404 `session not found`, which ends a session `interrupted` (D70 point 8). The capture holds the resulting
state, not the keepalive's own answer. The client's `AssertionError` is its own check for an `end` frame it
no longer read.

## Limits

- The REST runs are scripts, not a client application: two sessions on `live/voice-agent` with one spoken
  turn each, and four on `media/ffmpeg-live` for SSE and the keepalive (17:35 to 17:40 UTC).
- HTTP through the proxy was used for a few requests per session. SSE through the proxy was held open live,
  but the runner sent no event, so events arriving chunk by chunk are shown only by
  `tests/unit/test_session_proxy_adapter.py`.
- The runner is a GPU voice agent served as `live/voice-agent`, not an app named `realtime-transcription`
  or the CPU-only fallback (D70 point 4).
- The run used the dev stack's signer at v1.0.7. v1.0.10 was the pin on `012a5e6`, and `signer/` is
  unchanged between them. The run used a local ChatLPT, not a deployment.
- ChatLPT's `cb47bde` and `992774b`, after `fdb490c`, change its image request and its discovery
  intervals, not its sessions.
