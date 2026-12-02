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
- **Progress:** slice 1 of 5 (defect P1) is built.

## Goal

An actor opens a session on a persistent runner and uses it through the engine. The engine reserves the
runner with one paid reservation, keeps it funded through the SDK's payment loop, proxies HTTP, SSE and
WebSocket traffic to it, and ends it, while the job, its payment references and its cost stay owned and
readable like any other job. No caller ever holds the session's runner addresses.

## Acceptance

From ISS-27, as amended on 13 November 2026.

- [ ] Invoke supported discovered persistent endpoints with the agreed inputs and results contract, and
  keep owned job, result and payment references.
- [ ] Demonstrate a representative endpoint (`realtime-transcription`, or the agreed CPU-only WebSocket
  runner, D70 point 4), and distinguish it from queued completion (ISS-26) and continuous streaming
  (stretch scope).

## Progress

- [x] **13 November 2026.** Q1 to Q8 are locked (D70).
- [x] **2 December 2026, slice 1: defect P1.** A job is never sent to a persistent runner, whose
  address is its orchestrator's reserve route. Immediate, streamed and queued jobs leave persistent
  runners out before their first attempt (`services/discovery.py` `job_runners`, used by
  `services/job_runners.py`); an app only persistent runners serve fails `no_offering`, unpaid, with a
  message to open a session, and a queued job for it waits. The catalog and the runner list still show
  persistent runners. The FakeEngine records its attempt on a runner that takes jobs. Shown by
  `tests/unit/test_persistent_runners.py` and `test_async_waiting.py`.
- [x] **2 December 2026, delta (a) on our session core: every ending stops the payment loop**
  (`tasks/ja/iss27-payment-loop`, pending Mike). While a session's credit covers the next interval the
  signer answers 482 and the SDK skips the cycle without asking the orchestrator, so the loop never learns
  by itself that a session ended. `LiveSession.end()` starts one finishing per session, whatever ended
  it, and `SessionService._finish` stops the reservation on every ending, `released` too.
  `SdkReservation.stop()` now runs one stop task that every caller awaits: a second ending waits for the
  first one's stop, and a caller cancelled while it waits (the drain, the finishing deadline) no longer
  cancels it, which before left the session unstopped and unstoppable. A 404 to the stop is a session
  already released. Shown by `tests/unit/test_reservation_stop.py`, whose signer answers 482.
- [x] **2 December 2026, delta (c) on our session core: the idle limit counts caller activity**
  (`tasks/ja/iss27-idle`, pending Mike). `LiveSession` already counts only the caller: a request or
  socket held open through the proxy (`connection()`) and a relayed request (`touch()`); the engine's
  keepalive never calls either. `IDLE_TIMEOUT_S` (`contracts/sessions.py`) is now 30, livepeer/node's own
  idle timeout, in place of 300, and `LiveSession.in_flight()` is what the keepalive asks. Shown by
  `tests/unit/test_sessions.py`. No heartbeat route on the session API is built: a caller whose media
  bypasses the engine (a browser's WebRTC call) has no caller activity to send, and is ended `idle` after
  30 s; whether to add one is pending John and Mike.
- [x] **2 December 2026, our session core passes the repository's gates** (`tasks/ja/iss27-core`, ours;
  slices 2 to 5 of this plan, built before Mike's stack and kept as the base on John's instruction). The
  proxy routes forward the runner's whole query (`ForwardedQueryRoute`, `http/query_names.py`), the one
  exception to #158, pending Mike: a runner's own query names would otherwise be a 422. The proxied path
  is read from the route only, so a caller's `?path=` no longer chooses the runner's path on `/app`. A
  relayed socket whose session is ending is told the ending, not `socket_closed`, when the runner's socket
  closes first. The session's control address is kept through a `SessionAddresses` port
  (`runtime/session_addresses.py`), with Mike's names; the reservation protocols are classified as Mike's
  are. Shown by `tests/unit/test_session_routes.py`, the route, listener, role and query sweeps, and the
  structure tests.
- [x] **2 December 2026, delta (b) on our session core: the engine keeps a socketless session alive**
  (pending Mike). `adapters/session_keepalive.py`: `keepalive_path(metadata, endpoint)` reads the runner's
  declared path, `endpoints.{name}.keepalive` in a runner contract envelope or a top-level `keepalive` in
  other registration metadata, and never guesses; `keep_alive(app_url, path, in_flight=...)` sends
  `GET {app_url}{path}` every 20 s while nothing is open through the proxy, without following a redirect,
  and returns `released` on livepeer/node's own `404 {"error":"session not found"}`. The `Reservation`
  port gains `kept_alive(in_flight)`: `SdkReservation` reads the path from the reserved runner's metadata
  and keeps `app_url` to itself (P2), and never returns when none is declared. `LiveSession._watch` awaits
  it beside funding and the limits, with `LiveSession.in_flight`. Shown by
  `tests/unit/test_session_keepalive.py` and `test_sessions.py`.
- [x] **2 December 2026, delta (d) on our session core: a relay without frames, behind a setting**
  (pending Mike; it reopens D70 Q2). `LPB_SESSION_RELAY` is `frames` by default, today's relay exactly, or
  `verbatim`: no frame is added, the start is in the upgrade's response headers (`Livepeer-Job-Id`,
  `Livepeer-Session-Id`) and the end is in the close code and reason. `http/session_relay.py` decides both
  for `http/sessions.py`; each ending has its own close code, in both modes. Shown by
  `tests/unit/test_session_relay.py` and `test_session_routes.py`.
- [ ] Slice 2: `adapters/reservation.py`, the engine-owned reserve over the paid call, reading the SDK
  loop's result.
- [ ] Slice 3: `SessionService`, the store, limits, endings, recovery, the embedded `SessionManager` and
  the FakeEngine's parity.
- [ ] Slice 4: the REST routes, the HTTP and SSE proxy, P2 redaction, the documents.
- [ ] Slice 5: the WebSocket relay, `websockets` in `[server]`, and the live evidence.

## Decision log

- **13 November 2026, D70.** Q1 to Q8: the session core, the HTTP, SSE and WebSocket proxy,
  `realtime-transcription` and the embedded `SessionManager`; engine `start` and `end` frames on a
  relayed socket; `jobs.run` opens a session; the job's mode is `session` and a repeated open returns the
  existing session; non-admin reads show a keyed hash for `manifest_id`; the matching fallback is built
  only if a live run shows several Batteries sessions for one manifest; funding failures are what the
  SDK loop reports. Source: Mike.
- **18 November 2026.** Sessions are the work half's, and `application_id` is `tenant_id`. Source: the
  guide's amendment (D82 to D86).
- **2 December 2026, where the guide is silent (P1).** A queued job whose app only persistent runners
  serve waits, as one whose app no runner serves does, rather than failing at the first claim: discovery
  can list a runner that takes jobs later, and the queue's time limit bounds the wait. A runner whose
  `mode` is missing or one the engine does not know still takes jobs (D63 forwards it unchanged); only
  `persistent` is left out. Source: this pull request, for Mike's review.
- **2 December 2026, the payment loop (John's transport decision).** The engine never relies on the
  SDK's loop stopping itself: it stops only on a renewal's 4xx, and while credit covers the next interval
  the signer answers 482 and the cycle is skipped without asking the orchestrator. Every ending stops the
  reservation, which cancels the loop and then posts the stop, tolerating its 404. John's decision named
  the SDK's `stop_runner_session`; the engine's own `stop_reserved` sends the same request without
  following a redirect, which meets it. Source: John, pending Mike.
- **2 December 2026, the idle limit (John's proposal).** `idle_timeout_s` counts the caller's activity
  only: an open socket or request through the proxy, or a relayed request. The engine's own keepalives do
  not count, so they never hold a session nobody uses. The default is 30 seconds, livepeer/node's own idle
  timeout, in place of the guide's 300, set in one constant (`IDLE_TIMEOUT_S`). It changes the published
  `SessionRequest` default. Source: John, pending Mike.
- **2 December 2026, the session proxy's query.** The proxy forwards the runner's query unchanged and
  refuses no name, the one exception to the rule that a route refuses a query name it does not declare
  (#158). Only the two proxy paths may be such a route, and the structure test and the sweep hold every
  other route to the rule. Source: this change, pending Mike.
- **2 December 2026, the keepalive (John's transport decision).** livepeer/node releases a session 30 s
  after the last request through its proxy ends; WebRTC media, Trickle channels and payments do not count.
  While no WebSocket or SSE request is open, the engine sends `GET {app_url}{keepalive}` every 20 s, only
  when the runner declares the path (optional in the live runner standard, draft
  NE-Build-Track/live-runner-standard#15). The runner's answer does not matter; the node's own 404 ends the
  session `released`, the ending a renewal's 404 already has, so `SessionEnding` is unchanged. A keepalive
  is not caller activity. Source: John, pending Mike.
- **2 December 2026, the relay without frames (John's transport decision).** A runner's own WebSocket
  protocol reaches its caller unchanged when `LPB_SESSION_RELAY=verbatim`; D70 (2)'s frames stay the
  default until Mike accepts or declines. Source: John, pending Mike.
