# ISS-27: persistent application endpoints (sessions)

## Status

- **Owners:** Mike decides and reviews; John owns the engine design.
- **Ticket:** ISS-27
  ([Network-Engineering-SPE#41](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/41)), amended
  on 13 November 2026 (the runner contract v1 criterion moved to ISS-48).
- **Guide:** [iss-27-persistent-endpoints.md](../../design-docs/m4-guides/iss-27-persistent-endpoints.md),
  with its test plan marked as slices land.
- **Decisions:** D70 in [m4-decisions.md](../../design-docs/m4-decisions.md), and the guide's amendment of
  18 November 2026 (sessions are the work half's; `tenant_id`).
- **Branches:** one pull request per slice of the guide, stacked with ISS-28, ISS-29 and ISS-30 in
  dependency order, each based on the one before it: P1 (`tasks/m4/iss-27-p1-persistent-runners`, on
  `releases/m4`), then the reservation adapter, the session service, the routes and the WebSocket relay.
- **Progress:** **done.** Every slice is merged into `releases/m4`: P1
  ([#216](https://github.com/NE-Build-Track/livepeer-builder-core/pull/216)), the reservation adapter
  ([#224](https://github.com/NE-Build-Track/livepeer-builder-core/pull/224)), the session service
  ([#225](https://github.com/NE-Build-Track/livepeer-builder-core/pull/225)), P2 redaction
  ([#226](https://github.com/NE-Build-Track/livepeer-builder-core/pull/226)), the routes and the proxy
  ([#227](https://github.com/NE-Build-Track/livepeer-builder-core/pull/227)) and the WebSocket relay
  ([#229](https://github.com/NE-Build-Track/livepeer-builder-core/pull/229)). The live evidence (5b) ran on 9 December 2026:
  [the evidence](../../references/evidence/2026-12-09-iss-27-live-sessions.md).

## Goal

An actor opens a session on a persistent runner and uses it through the engine. The engine reserves the
runner with one paid reservation, keeps it funded through the SDK's payment loop, proxies HTTP, SSE and
WebSocket traffic to it, and ends it, while the job, its payment references and its cost stay owned and
readable like any other job. No caller ever holds the session's runner addresses.

## Acceptance

From ISS-27, as amended on 13 November 2026.

- [x] Invoke supported discovered persistent endpoints with the agreed inputs and results contract, and
  keep owned job, result and payment references. ChatLPT, embedding `releases/m4` at `012a5e6`
  unmodified, held paid voice calls through `sessions.open`, `forward`, `connect` and `close`. Each
  session was read back as a job of mode `session` under the user's actor, with its payment reference
  matched and paid; another actor reads neither. Two sessions through the REST routes of `lpb serve`, on
  the same commit, add the `frames` relay and the owner's reads (200 for the owner, 404 for another
  actor), as four earlier sessions on PymtHouse's fork did ([the evidence](../../references/evidence/2026-12-09-iss-27-live-sessions.md)). Shown in tests by `tests/unit/test_sessions.py`, `tests/unit/test_session_routes.py`,
  `tests/unit/test_session_socket.py` and `tests/unit/test_session_proxy_adapter.py`.
- [x] Demonstrate a representative endpoint (`realtime-transcription`, or the agreed CPU-only WebSocket
  runner, D70 point 4), and distinguish it from queued completion (ISS-26) and continuous streaming
  (stretch scope). ComfyStream's GPU voice agent, served as `live/voice-agent` (accepted as the runner of D70
  point 4 on 9 December 2026): speech transcribed, answered and spoken back, turn after turn, in one
  session of mode `session`, held and paid until its owner closes it.

## Progress

- [x] **13 November 2026.** Q1 to Q8 are locked (D70).
- [x] **2 December 2026, slice 1: defect P1.** A job is never sent to a persistent runner, whose
  address is its orchestrator's reserve route. Immediate, streamed and queued jobs leave persistent
  runners out before their first attempt (`services/discovery.py` `job_runners`, used by
  `services/job_runners.py`); an app only persistent runners serve fails `no_offering`, unpaid, with a
  message to open a session, and a queued job for it waits. The catalog and the runner list still show
  persistent runners. The FakeEngine records its attempt on a runner that takes jobs. Shown by
  `tests/unit/test_persistent_runners.py` and `test_async_waiting.py`.
- [x] **2 December 2026, P1 review fixes.** A URL that any record marks `persistent` takes no job,
  whatever another record for it says (`job_runners` in `services/discovery.py`): discovery keeps every
  record. What a `SelectionPolicy` returns is held to the same rule before any attempt, so a runner it
  kept cannot put a reserve route back on the job path; one left with nothing fails `no_offering`. The
  FakeEngine fails a job only persistent runners serve as the engine does, unpaid with no attempt. The
  `no_offering` message and contract row say a persistent app's job is not served yet. Shown by
  `tests/unit/test_persistent_runners.py`.
- [x] **2 December 2026, slice 2: the reservation adapter.** `adapters/reservation.py` reserves a
  persistent runner through the engine's own paid call (`PaidRequest`, so D54's intent before signing,
  D52's refusals and no redirects hold): a paid `POST` to the runner's reserve route, read as the SDK's
  `reserve_session` reads it, with `app_url` and `control_url` on the runner's or its orchestrator's
  origin. The payment loop keeps the reservation funded, and its result is read (Q8): a renewal 404 is
  `released`, any other 4xx but 408 and 429 `funding_stopped`. `stop` ends the funding and posts to
  `{control_url}/stop` once, as `stop_runner_session` does, and never raises. An answer without the
  three addresses, or with one on another origin, is a paid `http` failure, and what it reserved is
  stopped. The two SDK functions are fingerprinted at `7dc2a07` (`tests/unit/test_sdk_contract.py`). The
  protocols are `ReservationTransport` and `Reservation`, signing inside a runner call as a stream's
  `open` is (D84's ports unchanged). Shown by `tests/unit/test_reservation.py`, against the loopback
  harness.
- [x] **2 December 2026, slice 3: the session service.** `services/sessions.py` opens a session as a job
  with mode `session` (its id is the session's), through the dispatcher's paid call (`Dispatcher.reserve`:
  the job's attempts, D54's evidence before signing, D52's failover and D55's cap) on the app's persistent
  runners alone (`discovery.session_runners`). It refuses a request past `LPB_SESSION_MAX_DURATION_S` or
  `LPB_SESSION_MAX_IDLE_S` (400) and a session past `LPB_MAX_SESSIONS` or `LPB_MAX_SESSIONS_PER_ACTOR`
  (503) before anything is written; a repeated `operation_ref` answers the session it names (D70 point
  5). The stop address is kept through the `SessionAddresses` port (the SecretStore, by the session's
  name), never on a record. A session ends at the first of its owner's close, `idle_timeout_s` with no
  traffic, `max_duration_s` (both on the event loop's clock), the orchestrator's release, a renewal
  refused for good (Q8) and the engine's stop (`LPB_SESSION_DRAIN_TIMEOUT_S`); its job then ends
  `succeeded`. A restart ends each session it finds open `interrupted`, after a stop from its kept
  address, once the job recovery resolved its job. The store is `lpb_sessions` (migration 0020; its
  `relay` column arrives in 0021). A job
  request with mode `session` is refused. `engine.sessions` stays reserved until slice 4 (see the
  decision log). Shown by `tests/unit/test_sessions.py`, with `testing.ScriptedReservations`.
- [x] **2 December 2026, slice 4a: P2 redaction.** An actor reads a session job's `manifest_id` as a
  keyed hash (`services/redaction.py`, HMAC-SHA256 keyed from `LPB_SECRET_KEY`, random per process
  without it); the admins and an auditor read it raw. It covers every answer that carries the job: the job
  reads, and the job a refusal or a problem body carries, through one decorator on the job and session
  services' public methods. The store keeps it raw. D9's wording is amended. Shown by
  `tests/unit/test_session_redaction.py`.
- [x] **7 December 2026, slice 4a review.** Covered actor-visible failure text, prefixed manifest IDs and
  cleanup of malformed reserve responses in the redaction and reservation suites.
- [x] **2 December 2026, slice 4b: sessions served.** `engine.sessions` is the service when the engine
  can hold sessions; `ActorApi` has `sessions`, and `SessionManager` gains `get`, `list_sessions` (paged)
  and `forward`. The routes are `http/sessions.py`: open (201, or 200 replayed), list, read, close, and
  the proxy `{proxy_path}/{path}` for GET, POST, PUT, PATCH and DELETE, which reads its path as written,
  passes its query on (`passes_its_query`), and streams the app's answer back through
  `Reservation.forward` (`adapters/reservation.py`, its own client, no redirect, no decompression). The
  header rules are `contracts/sessions.py` (`to_app`, `from_app`). No idle ending while an answer
  streams. An app the engine cannot reach is 502 `session_app_unavailable`. The FakeEngine's sessions
  (`testing.FakeSessions`) answer as the engine's, checked by one walk run on both. Shown by
  `tests/unit/test_session_routes.py`, `test_session_proxy_adapter.py` (a real app on loopback),
  `test_fake_engine_sessions.py` and `test_sessions.py`.
- [x] **2 December 2026, slice 5a: the WebSocket relay.** `{proxy_path}/{path}` takes a WebSocket
  (`sessions.connect`): the upgrade is authenticated and owned, a refusal is answered with its problem,
  and the app is asked at `ws(s)://` with the caller's subprotocols (`Reservation.connect`,
  `adapters/reservation.py`). The engine's `start` frame comes first and its `end` frame last (Q2), with
  the session's ending or `app_closed` as the reason, then the app's close code; frames between pass
  unchanged, text as text, binary as binary, each sent before the next is read. No idle ending while a
  socket is open. `websockets` joins the `[server]` extra. The session protocols moved to
  `protocols/sessions.py` (the package module is at its size limit). Shown by
  `tests/unit/test_session_socket.py` (uvicorn on loopback), `test_session_proxy_adapter.py` (a real
  app's socket) and `test_fake_engine_sessions.py`.
- [x] **9 December 2026, slice 5b: the live evidence.** ChatLPT, the sample enterprise app, embedding
  `releases/m4` at `012a5e6` unmodified, held seven paid sessions on ComfyStream's GPU voice agent through
  the engine's sessions, with redacted captures: the engine alone, a conversation with a spoken image
  request and an interruption, a dropped socket, a clean stop, two crashes the engine recovered as
  `interrupted`, and the next call after one. Two more sessions went through `lpb serve`'s REST routes on
  the same commit, with the `frames` relay: one held through renewals and closed over REST, and one its
  runner ended `interrupted` after the client left. Refused opens while the runner was full were
  `no_capacity` and unpaid. Four earlier sessions through the REST routes, on PymtHouse's fork, are kept
  as secondary evidence. Q7: each manifest had one Batteries payment session, whose rows sum to the engine's figure,
  so the fallback of D70 point 7 is not built. Found, to be raised upstream: each session was billed
  about 14 seconds whatever its length, and (in ChatLPT's run of the evening before) a transient signer
  refusal (400 `payer funds unavailable`) ends a paid session `funding_stopped`. Found for a later issue:
  a closed session's slot is offered again only when discovery refreshes, and the engine does not see the
  node release a session that has no keepalive. Over REST, SSE through the proxy held a session, and the
  keepalive held one with nothing open, which then ended only at `max_duration_s`. Recorded in
  [the evidence](../../references/evidence/2026-12-09-iss-27-live-sessions.md).
- [x] **Merged, 2 to 8 December 2026.** [#216](https://github.com/NE-Build-Track/livepeer-builder-core/pull/216) on 2 December,
  [#224](https://github.com/NE-Build-Track/livepeer-builder-core/pull/224) and [#225](https://github.com/NE-Build-Track/livepeer-builder-core/pull/225) on 7 December,
  [#226](https://github.com/NE-Build-Track/livepeer-builder-core/pull/226), [#227](https://github.com/NE-Build-Track/livepeer-builder-core/pull/227) and
  [#229](https://github.com/NE-Build-Track/livepeer-builder-core/pull/229) on 8 December.

## Decision log

- **7 December 2026, slice 4a.** Runner diagnostics and underlying exceptions can carry a session handle.
  An actor gets the structured failure and a fresh runner cause built from payment and status evidence.
  Every transport manifest is hashed, including IDs that already begin with the display prefix.

- **2 December 2026, slice 4b.** The proxy reads a request body whole, under the `/v1/` body limit, and
  streams only the answer: the limit already covers the path, and a streamed upload can come with the
  relay if a runner needs it. Using a session is `jobs.run`, as opening and closing it are (D70 point 3
  names no permission for traffic). A session that is not open is `not_found` on its proxy, as another
  actor's is. The app's own 3xx is passed on without its `Location`, which may name the runner. `sessions`
  moved from `WorkApi` to `ActorApi`, so an embedded application has the `SessionManager` the guide
  names. Source: this pull request, for Mike's review.

- **2 December 2026, slice 4a (Q6).** "Non-admin" is read as "not a credential that reads every actor's
  records": an auditor reads the manifest raw, as the admins do. An auditor does every admin read, the
  usage rows included, which carry the manifest raw, so a hash on its job reads would hide nothing and
  break its reconciliation. The key source for installs without `LPB_SECRET_KEY` is a random key per
  process: nothing else in such an install is secret, and a hash that changes at a restart still hides the
  manifest. The hash is 128 bits of HMAC-SHA256, prefixed `hmac-sha256:`. Source: this pull request, for
  Mike's review.

- **2 December 2026, slice 3.** `engine.sessions` (and so `POST /v1/sessions`) stays the reserved
  placeholder until the routes and the proxy land: a session opened before them would be paid for and
  could be neither used nor closed over HTTP. The engine reaches its own service (`session_service`) to
  recover and drain. A session's stop address is kept through a new port, `SessionAddresses`, and not
  the SecretStore itself, which holds payment keys and stays behind D84's payment ports. A session that
  ended after it was open leaves its job `succeeded` whatever ended it: the session was open and paid
  for, and `ending` says why it ended. The session limits answer `NoCapacity` (503), as the job admission
  limits do. Source: this pull request, for Mike's review.

- **13 November 2026, D70.** Q1 to Q8: the session core, the HTTP, SSE and WebSocket proxy,
  `realtime-transcription` and the embedded `SessionManager`; engine `start` and `end` frames on a
  relayed socket; `jobs.run` opens a session; the job's mode is `session` and a repeated open returns the
  existing session; non-admin reads show a keyed hash for `manifest_id`; the matching fallback is built
  only if a live run shows several Batteries sessions for one manifest; funding failures are what the
  SDK loop reports. Source: Mike.
- **18 November 2026.** Sessions are the work half's, and `application_id` is `tenant_id`. Source: the
  guide's amendment (D82 to D86).
- **2 December 2026, slice 2.** The reserve sends an empty JSON object, as the runner call does for a job
  with no payload; a session's own parameters go to its app once it is open. The reserve answer is read
  whole up to 64 KiB. `stop` sends no credential, as the node checks none (P2 is why the address stays
  in the engine). A paid answer the engine cannot use stops what it reserved when its stop address is on
  an origin the engine calls, and never calls an address on another origin. Source: this pull request,
  for Mike's review.
- **2 December 2026, where the guide is silent (P1).** A queued job whose app only persistent runners
  serve waits, as one whose app no runner serves does, rather than failing at the first claim: discovery
  can list a runner that takes jobs later, and the queue's time limit bounds the wait. A runner whose
  `mode` is missing or one the engine does not know still takes jobs (D63 forwards it unchanged); only
  `persistent` is left out. Source: this pull request, for Mike's review.
- **2 December 2026, persistent apps as jobs (John, on #216).** A job for an app that persistent runners
  serve is to take the session path (D70 point 3); single-shot apps keep today's path. Until it does,
  `no_offering` is a stopgap and says "not served yet". The rule that keeps a persistent runner off the job
  path (a URL marked `persistent` on any record, and a policy's answer checked again) stays, and becomes
  the routing rule. A policy may still return a runner discovery did not list, as the contract allows;
  only a persistent one is refused. Source: John's review of #216, pending Mike.
- **8 December 2026, the relay's migration is its own revision (Cursor, #227).** `lpb_sessions.relay`
  was first added by editing migration `0020`, which `releases/m4` had already shipped: a database
  stamped `0020` never runs that file again, so it never gained the column the store reads and writes.
  `0020` is back to the shipped version, and revision `0021` adds the column with a server default of
  `verbatim`, so every row stored before it reads `verbatim`. Shown by
  `tests/store/test_sessions_migration.py`. Source: Cursor's review of #227.
- **8 December 2026, 0021 joins the stack before ISS-28's 0022 (stack update).** ISS-28's failure reason
  revision, first numbered `0021` on its own branch, became `0022` when it stacked on this one: two
  revisions cannot share a number. The chain is 0020, 0021 (`relay`), 0022 (`released`); ISS-28's head
  pins and its downgrade target (0021) follow it.
- **9 December 2026, Q7's fallback is not built (the live evidence).** D70 point 7 kept a matching fallback
  in reserve, for a manifest that Batteries splits across payment sessions. No run whose mapping was read
  split one: each of those manifests had one payment session (the seven ChatLPT sessions, the two REST
  voice sessions, and secondary runs 1 and 3, whose ledgers are in the record), and the engine's figure
  equals Batteries' rows once the sync has read them. The four SSE and keepalive sessions recorded only
  their row counts, so they show no mapping. The fallback stays unbuilt until a run shows a split.
  Source: [the
  evidence](../../references/evidence/2026-12-09-iss-27-live-sessions.md#q7-one-batteries-payment-session-for-each-manifest).
- **9 December 2026, D70 point 4: the representative endpoint is `live/voice-agent`.** D70 named
  `realtime-transcription`, with a CPU-only WebSocket runner as the fallback. ComfyStream's GPU voice
  agent, served as `live/voice-agent`, is accepted in its place: its paid sessions through ChatLPT and the
  REST routes are the live evidence. Source: John, on #257.
