# livepeer/node signer (as relied on by the engine)

Baseline livepeer/node `9edd18d` (v1.0.14; was `7fafb26` / v1.0.13, `cafa3ce` / v1.0.11, `889d0fa` / v1.0.10, `eee09c4`, `f45d83f`, 10 commits after v1.0.6, `406b248` / v1.0.2 before that, and `f970be6` and `1432123` earlier). Since `f970be6` the signer takes the orchestrator's identity from `TicketParams.Recipient` and ignores `OrchestratorInfo.Address`; payment state and the `orch_address` in events are the recipient. Source: `signer/service.go`, `signer/events.go`, `docs/http-api.md`,
`docs/signer.md`.

- **Authorization webhook:** before signing, the signer POSTs `{headers, state}` to the configured
  webhook (Batteries). The request carries the client's headers, including the nested `Authorization:
  Bearer lpg_…`. The decision is a JSON `status` (200 approves), with an optional `auth_id` and
  `maxPrice`. A webhook that is unavailable, or whose own HTTP status is not 200, → 502. A
  refusal is not that: it is an HTTP 200 whose body carries a `status` of 400 to 599, and the signer answers
  with that status.
- **Accounting events: one per signing request, and no payment without an event.** Every signing
  request emits exactly one `create_signed_ticket` event (`service.go:541` at `9edd18d`). It is **persisted to a
  SQLite outbox before the payment is returned**. If it cannot be persisted, the signer withholds the
  payment (503 when the outbox is full or unavailable, 413 when the event is too large). Delivery to
  Kafka is at least once, with stable event IDs.
- **Identity call metadata (v1.0.14, node #146):** `POST /sign-orchestrator-info` answers an optional
  `metadata` field beside `address` and `signature`, carrying the signer's payer expected-value limits
  (`wire.EncodePayerMetadata`, form-encoded `tev`/`bev` in wei). The v1.0.14 handshake expects the client
  to send that value back as `Livepeer-Payer-Metadata` on the runner request; an orchestrator that
  receives it sizes tickets to those ceilings (`orchestrator/payment.go`), and one that receives no
  header treats the limits as absent and quotes with its own (`sizing.forPayer` with zero-value limits).
  The pinned SDK (`livepeer-gateway` 1.1.0) keeps only `address` and `signature`, and the engine's own
  runner call (`adapters/runner_call.py`) sets `Livepeer-Payer-Address` and no metadata header, so the
  paid path sends no metadata header exactly as before v1.0.14: an orchestrator quotes with its own EV
  caps, which the stack signer's defaults (`MaxTicketEV` 3e12, `MaxBatchEV` 2e13 wei) still cover, so a
  default quote signs. SDK `main` (`cd0fdd9`, #104) already forwards the header but is not in the
  `>=1.1.0,<1.2` release. Recording the field here so a future reader knows it is the signer's EV policy,
  not payment material, and that forwarding it is a follow-up (a later SDK pin or the engine's runner
  call), not something this pin bump changes.
- **ManifestID:** an empty `ManifestID` defaults to `OrchestratorInfo.Auth.SessionID`; any other value must
  equal it, or the signer answers 400 `manifest ID does not match payment params` (`service.go:432` at `9edd18d`).
  The caller supplies both, and the signer doesn't verify them against the orchestrator (D20, T13).
- **Chain observer (node #38 to #43):** the signer keeps the chain state a payment needs
  in memory: the block, the round and its block hash, the ticket validity period, and each known
  payer's deposit and reserve. A background task refreshes it every 5 seconds and treats it as expired
  after 30 seconds without a refresh; both are fixed in `eth/payment_observer.go`, and no flag or config
  option changes them. From v1.0.10 (node #97), an observer that started on a chain reporting L1 block
  numbers (Arbitrum) allows 60 seconds without L1 progress, because Arbitrum's L1 height can stay flat
  across many L2 blocks; the view and head ages keep the 30-second limit. From v1.0.11 (node #120), on
  Arbitrum One an idle refresh whose head moved is two RPCs: one header read and one hash-pinned
  Multicall. That Multicall checks the candidate and its retained ancestor. A cached payer adds one
  log-range query, so the refresh is three RPCs (`eth/senderwatcher.go`, `payerChanges`). A provider
  that omits a log from that range can leave cached collateral high, so it must return complete logs
  for the chain it serves. From v1.0.8 (node #92), the
  observer names the reason a view is rejected (`chain_view_stale`, `chain_l1_progress_stale`,
  `recipient_inactive`, and so on), but only the orchestrator's readiness check logs it (`payment
  readiness rejected`, `orchestrator/metrics.go`). The signer's `/readyz` still answers `ready` or 503
  `signer payment dependencies unavailable`, and its refresh log (`chain observation state changed`)
  records `healthy`, `degraded` or `unavailable`, with no reason; `chain_view_healthy` and
  `chain_view_age_seconds` on its metrics port show the view. At this pin an operator's RPC plan must
  allow for that refresh every 5 seconds: two RPCs, or three with a cached payer. Before node #120,
  measured on the dev stack on 17 and 18 November, a refresh with no jobs running was about 28 RPC
  requests (about 480,000 a day), most of them one `eth_getBlockByNumber` per Arbitrum block; the
  first payment to an orchestrator added 2 foreground requests
  (`livepeer_rpc_work_total{work="foreground",kind="transport"}` on the metrics port). When the signer has no usable observation (the RPC provider is
  down or lags by 30 seconds, or L1 progress stalls for 60 seconds on Arbitrum), signing fails
  400 `payer funds unavailable`, as it did before when a direct read failed, and `/readyz` on the
  metrics port answers 503.
- **Readiness under payment load (#170):** a green `/readyz` does not rule out payment failures. The
  signer reads the chain for at most eight payer and orchestrator pairs at once that have no valid cached
  answer. A further pair waits at most one second for a place, and fails 400 `payer funds unavailable`
  when it gets none in that time (`NewSignerPaymentObserver` in `eth/payment_observer.go`, from v1.0.13,
  node [#141](https://github.com/livepeer/node/pull/141); before it the limit was four and a fifth pair
  failed at once). A read may take up to 15 seconds, so nine new pairs at the same moment are enough for
  a failure when the chain answers slowly. The probe asks only about the signer's own pair, and a valid
  cached answer is returned before the limit is checked, so saturation turns `/readyz` 503 only when that
  pair itself needs a read and gets no place within that second. A 503 can also mean no usable
  observation (the bullet above), so it is not by itself evidence that the limit was hit. The probe keeps
  its pair cached when it runs more often than every 10 minutes (`payerIdle`); how a refresh invalidates
  or prunes cached answers is in `senderInfo`, `payerChanges` and `prunePayers` at the pin. Watch for 400
  `payer funds unavailable` from `/generate-live-payment` in the signer's log. The engine stores that
  attempt's session `unpaid` ([payments.md](../contracts/payments.md)) and today counts it as an unpaid
  `payment_refused`, so it tries the next runner in selection order
  ([engine.md](../contracts/engine.md#behavior-the-contract-fixes)), including later runners of that
  orchestrator. Those are the same pair that just missed. A different orchestrator is a new pair, and
  during a burst it is usually uncached too. Each attempt counts against `max_attempts` (#263).
- **At a clearinghouse (#166):** the signer is published, and each enterprise's engine calls it itself,
  with an allocation's own key as the bearer. The clearinghouse's engine is not in that path, so the
  authorization webhook is the only check at signing and stays configured (D85 point 1, as amended on 19
  November 2026). What was read at the pin for it: `POST /sign-orchestrator-info` reads no body and asks
  nobody: it signs the signer's own address (`service.go`, `signInfo`). `POST /generate-live-payment`
  reads at most 1 MiB and answers 400 for more. From v1.0.11 (node #129) it also answers 400, `payment fee
  is below accounting precision`, when a positive fee rounds to zero in wei or in its USD conversion: before
  the webhook is asked, a ticket is signed or an event is sent, so the engine's `unpaid` is right. The authorization webhook gets every header of the
  request (`auth.go`: `{headers, state}`), and `docs/signer.md` asks a proxy in front of the signer to
  overwrite `Signer-` headers. A webhook decision of 400 to 599 is the signer's status, which is how an
  empty allocation is its 402 and a paused one its 403.
- **Readiness, as the engine can ask it (#167):** the wallet report asks the signer with
  `POST /sign-orchestrator-info` on its main port, the call the SDK begins every payment with. At the
  pin it takes no credential (`signer/service.go`, `signInfo`): it answers the wallet's address and a
  signature over it, so an answer says the signer is reachable and holds the key. The signer's own
  `/readyz` (payer funds, the price policy and the event producer) is on its metrics listener,
  `127.0.0.1:8938` by default (`signer/app.go`), which the engine is given no address for (T34).
- **Reachability, asked with a GET (#168):** `lpb payments check` sends no request that is not a GET,
  so it cannot make the identity call. At the pin the signer's main port registers three routes
  (`signer/service.go`, `newService`): `POST /sign-orchestrator-info`, `POST /generate-live-payment`
  and `GET /discover-orchestrators`. Go's `ServeMux` answers a path registered for another method
  with 405 and an `Allow` header, so `GET /sign-orchestrator-info` is 405 at a signer and 404 at
  most other servers. The check asks that: a 405 says an HTTP server is at the address and has the
  signer's identity route, and no more. `GET /discover-orchestrators` is not used: when the signer
  has read no orchestrator yet it refreshes its discovery first, which calls orchestrators. This is
  read from the signer's code at the pin and has not been run against a live signer.
- **Discovery:** the engine does not use the signer for discovery, and the signer contacts no
  orchestrator (D63; T12 is resolved). It only signs.
- **Event fields:** `auth_id`, `manifest_id`, `session_id` (state ID), `sequence_number`,
  `num_tickets`, `computed_fee` (wei), `computed_fee_usd`, `billable_secs`, `pixels`,
  `payer_address`, `orch_address`.
- **No void or rejection event exists.** `create_signed_ticket` is the only event type. Tickets an
  orchestrator rejects after signing stay charged (D21).
- **Persistent sessions:** the orchestrator handles `POST /apps/{runner_id}/session` (reserve) and
  `…/session/{id}/app/{path}` (an HTTP/SSE/WebSocket proxy). A session keeps its reservation price,
  and ends on stop, expiry, failed health or exhausted credit. The SDK's `reserve_session` funds it
  with time-based payments.
