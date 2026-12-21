# Python gateway SDK (as relied on by the engine)

Baseline `44df061`. Installed from PyPI at `livepeer-gateway>=1.1.0,<1.2` (11 December), the first
release of [livepeer/livepeer-python-gateway](https://github.com/livepeer/livepeer-python-gateway)
with "Enforce TLS" ([#76](https://github.com/livepeer/livepeer-python-gateway/pull/76)), streamable
runner bodies ([#80](https://github.com/livepeer/livepeer-python-gateway/pull/80)), the payment
session callback ([#81](https://github.com/livepeer/livepeer-python-gateway/pull/81), which
superseded [#77](https://github.com/livepeer/livepeer-python-gateway/pull/77) and livepeer #71) and
the runner-side session stop ([#83](https://github.com/livepeer/livepeer-python-gateway/pull/83),
[below](#runner-session-stop-83)), plus the challenge probe before a streamed upload
([#90](https://github.com/livepeer/livepeer-python-gateway/pull/90)), which the engine does not use.
Before 1.1.0 the engine pinned `main` at `7dc2a07` (6 November; tech debt T1, closed), and before
that at `2017a80` (26 October). The 22 October pin was `76a1a1c`; every call the engine makes is the same in
both. The 21 October pin was NE-Build-Track `dev/bytestreaming` `3238731`. See
[upstream-baseline.md](upstream-baseline.md).

The engine's paid runner call is its own (`adapters/runner_call.py`, D53), adapted from
`live_runner.call_runner` at `2017a80` (MIT). It sends the runner request over aiohttp, answers the 402
itself and signs through the SDK's signer client. `tests/unit/test_sdk_contract.py` fails when the
pinned SDK's `call_runner` path changes, so a pin bump reviews the copy.

| SDK surface | Engine use |
| --- | --- |
| `discovery.discover_runners(discovery_url=…)` | **Not called.** It parses JSON numbers as float, so a livepeer-node `price_usd` loses digits ([#88](https://github.com/livepeer/livepeer-python-gateway/issues/88)). `HttpDiscoverySource` GETs `LPB_DISCOVERY_URL` itself and parses with `Decimal`. No signer and no credential (#45) |
| `remote_signer.get_signer_info(signer_url, headers)` | The payer address for the runner request (`Livepeer-Payer-Address`). The SDK caches it per signer and bearer |
| `remote_signer.LivePaymentSession(signer_url, signer_headers=…, type, challenge, app, max_price)` | One per 402 challenge. `type` comes from the runner's price unit (`fixed`, or `live` for `seconds`) and `max_price` is the advertised wei price padded by 1.2%, as `call_runner` does. Unlike `call_runner`, the engine signs no `hour` or non-`wei` rate: the node signer refuses that ceiling, so the engine refuses the 402 first (D62) |
| `LivePaymentSession.manifest_id` / `get_payment()` | The challenge id, known before `get_payment` returns. The transport calls `remember(payment)`, which stores it as an `unknown` session before the signer is asked (D54); if that write fails, nothing is signed. `on_signed(payment)` runs once `get_payment` returns, before the paid request (D41, D42, D53), and makes the session `paid` and the attempt paid. A lost or malformed reply, a 5xx or a cancel leaves it `unknown`, with no payment session id: its charge, if there is one, cannot be told, so once the job has ended the attempt's cost is `uncertain` and nobody is billed (D88; `lpb costs settle` can give it its id). A 480 refresh, `SkipPaymentCycle` and a 400, 401, 402, 403 or 481 make it `unpaid`: never matched, never billed, and a debit on it is unattributed on the allocation. A 480 that uses up the retry budget is `payment_refused` (unpaid, not `payment_unknown`) and the job fails over |
| `LivePaymentSession.run_payments()` | Metered funding while the work runs: from the paid request until the buffered call returns or the stream closes. Renewals are not new sessions. Each calls `get_payment`, where the engine counts it (`CountedPaymentSession`, D88); it does so only without `validate_url`, which the engine does not pass. `tests/unit/test_sdk_contract.py` holds both |
| `LivePaymentSession._state` | **Private.** The signer's answer, read in one function (`adapters/signer_state.py`) for one field, `AuthID`: Batteries' id of the payment session (D88). An engine that pays does not start with an SDK whose session has no `_state`, and the range has an upper limit for the same reason. The state is never stored or logged |
| `LivePaymentSession.manifest_id` | The manifest ID from the 402 challenge. The SDK does not read the signer's state; the engine does (`_state`, above) |
| `LivepeerHTTPError.status_code` | Signer refusals: 400/481 → `payment_refused` (failover, paid or not: D26, D52), others → `payment`. An exhausted `SignerRefreshRequired` (480) is `payment_refused` too. The runner's own refusals are mapped by the engine, which knows they came from the runner URL |
| `call_runner(...)` | **Not called** since D53; the copy follows it at `2017a80`. A missing `payload` is still sent as `{}` (T15) |
| `selection.reserve_session(...)` → `LiveRunnerSession(app_url, control_url)` | Persistent sessions (M4), proxied by the engine |

## How the SDK reaches a signer (#166)

The SDK calls a signer at two paths and nowhere else the engine reaches: `get_signer_info` posts `{}` to
`{origin}/sign-orchestrator-info`, and `LivePaymentSession._payment_request` posts the payment request to
`{origin}/generate-live-payment` (`remote_signer.py`). `origin` is `http._http_origin(signer_url)`: the
scheme and the host, with any path, query or fragment dropped. Both calls carry the signer headers the
engine gives (`Authorization: Bearer <key>`), have 5 seconds in all, open a session of their own and are
not retried. An error status keeps its body on `LivepeerHTTPError.body`; 480 and 482 are errors of
their own.

So a signer is named by its origin: a path in `LPB_SIGNER_URL` is dropped, and a signer cannot be
published under a path of another host. An enterprise's engine that uses a payment clearinghouse points
the SDK at the clearinghouse's signer in the same way, with each actor's payment key as the bearer
([payments.md](../contracts/payments.md#payment-keys)). The SDK remembers a signer's identity for the
life of the process, by address and headers, so the identity call is made once for each payment key.

## Runner session stop (#83)

[#83](https://github.com/livepeer/livepeer-python-gateway/pull/83) adds
`LiveRunnerRegistration.stop_session()` and `LiveRunnerSessionEvent.session_token`. Both are on the
runner side. The engine does not call them, and the token never reaches the caller: the orchestrator
sends it to the runner on the `reserved` event and as the `Livepeer-Session-Token` header of the
request it proxies.

The session the runner may now stop is the one the engine paid for. go-livepeer
(`server/ai_http.go`, `reservePaidLiveRunnerSession`) reserves the runner session under the payment's
`ManifestID`, so the orchestrator's session ID is the `manifest_id` the engine records. The
reservation happens on the paid retry, after the signer's payment was validated, so every refusal on that
path arrives with `payment_sent=True`. Only a 502 can come after the app started:

| Status from the runner URL | Cause |
| --- | --- |
| 404 `runner not found` | The runner is not ready, or it deregistered |
| 404 `runner session not found` | The runner stopped the session before the request was proxied (#83) |
| 409 `session already exists` | The manifest is already a live session on that runner |
| 503 `no capacity available for runner` | Capacity was taken between discovery and reservation |
| 400 | The orchestrator rejected the payment or the price |
| 502 | The proxy lost the runner, before or during its answer |

The engine fails the 404, 409 and 503 over to a runner on another orchestrator. A 400 ends the job
`failed`, because it would be charged on every orchestrator, and a 502 ends it `uncertain`, because the
work may have run ([engine.md](../contracts/engine.md#behavior-the-contract-fixes), D52). A charge the
job failed over from stays on the attempt as `failed_after_payment`.

The orchestrator mints a fresh manifest for each 402 challenge (`core.RandomManifestID()`): 4 random
bytes from `math/rand`, written as 8 hex characters. It rejects a duplicate only while the first
session is live (409). See T13.

Signer headers are per call, so the engine sends each actor's own key. **Deferred beyond M2:**
#70 (runner pool size and ordering) and multipart request bodies (D24).
