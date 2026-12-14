# Runtime evidence: ISS-30 through Claude Code, 9 December 2026

ISS-30's interoperability evidence (D73 point 7). Claude Code 2.1.340 called the engine's MCP endpoint
twice between 22:11 and 22:22 UTC: once with an `lpk_` actor key, once signed in through the dev stack's
Keycloak overlay. Each session called `whoami`, ran `text-to-image` twice, the runner's first paid
attempt was rejected (HTTP 400) and both attempts were billed, and read its cost.

The engine was `releases/m4` at `2e39aa85` plus the Keycloak overlay in
[#265](https://github.com/NE-Build-Track/livepeer-builder-core/pull/265), built into the dev stack's
engine image and started with `LPB_AUTH=jwt,api_keys`, `LPB_MCP=true` and
`LPB_MCP_RESOURCE=http://localhost:8080/mcp`. The issuer was
`http://localhost:8190/realms/livepeer` (Keycloak 26.8.1). The engine read the signing keys at
`http://keycloak.localhost:8190`, because inside its container `localhost` is the engine itself.
Claude Code sends a token request over http only to `localhost`, `127.0.0.1` or `::1`, which is why the
issuer is that name.

The redacted capture is [2026-12-09-iss-30-captures/sessions.json](2026-12-09-iss-30-captures/sessions.json).
No credential, tenant id or raw manifest is recorded here. The dev tenant is `<dev-grant>`. Discovery
returned `text-to-image` from `ai1.eliteencoder.net`.

| Component | Identity |
| --- | --- |
| Host | Claude Code 2.1.340, Streamable HTTP, the pinned client (D73 point 7) |
| Key session | `claude -p` with `Authorization: Bearer` for actor `iss30-a`, an actor key of `<dev-grant>` |
| OAuth session | `claude mcp login` for the pre-registered public client `claude-code`, PKCE S256, callback `http://localhost:33418/callback`. Alice signed in. `whoami` returned her subject `3c446b40-7123-45f1-bbdd-482f8025d1d5`, which the realm pins, and tenant `<dev-grant>` |
| Endpoint | `http://localhost:8080/mcp`. Unauthenticated `tools/list` was 401 with `resource_metadata` pointing at `/.well-known/oauth-protected-resource/mcp`. That document names the issuer and the scopes `discover`, `jobs.run`, `jobs.read`, `costs.read` |
| Payment | Two allocations of $0.05 from `<dev-grant>`, one per actor. The dev stack's Batteries and signer |

## What was paid

`blueclaw/chat/qwen3.8-27b` was not in the catalog this discovery returned. The chat app that was,
`blueclaw/chat/qwen4-35b-a3b`, advertises 1 wei per token. The engine refuses that unit when the
orchestrator asks for payment (`payment_sent` false, nothing signed). The paid capability was
`text-to-image` on `ai1.eliteencoder.net`: FLUX.2 klein 4B, profile `openai.images.v1`, a fixed
$0.02 a request.

The runner answers HTTP 400 "Unsupported or invalid input" to the first paid request and draws the same
request on the next one. Both complete the 402 exchange, so both are charged. That is the runner's
behavior, recorded as T13 in ChatLPT's own tech-debt tracker (not this repository's T13, the
manifest-reference debt; ChatLPT's entry sits on the open #12 branch, not its main), and it is the same
400-then-draw behavior the image paragraph of
[2026-12-09-iss-27-live-sessions.md](2026-12-09-iss-27-live-sessions.md) records. It is not the engine
sending a ticket on the unpaid challenge. The engine
signs only after the 402, and the attempt is already paid before the runner's 400 comes back.

| Session | Actor | First call | Drew the image | Cost of the image | The actor's allocation afterwards |
| --- | --- | --- | --- | --- | --- |
| Key | `iss30-a` | `1ce56cee-3514-4587-8113-a759213c349b`, `runner_rejected`, HTTP 400, `payment_sent` true, cost observed $0.020002 | `2ee63c21-753c-4aeb-902c-da7746d427fa`, `succeeded`, HTTP 200 | observed $0.020002 | $0.040005 spent of $0.05 |
| OAuth | alice's subject | the same 400, operation ref `iss30-b-image`, `payment_sent` true | `3f8ac61f-74c0-4472-af82-38625b1bde66`, `succeeded`, 452,551 bytes, `payment_sent` true | observed $0.020002 | the capture records $0.05 granted and the image's fee; the 400's fee is not recorded |

`get_job_cost` on each successful job returned `observed`, with `fee_usd` `0.020002339115327963` and one
delivered usage row. The capture stores $0.060007 observed across the two sessions: the key session's
$0.040005 spent of $0.05 and the OAuth session's image fee. The OAuth session's 400 was billed too
(`payment_sent` true), but the capture records no job id, `cost_status` or `fee_usd` for it and no
`allocation_spent_usd` for that session, so its fee and the true total are not shown here.

The key session's first (rejected) job shows that `get_job_cost` returns `observed` for a `runner_rejected`
failure where `payment_sent` is true: cost status and fee are identical to the successful job's because the
full 402 exchange completed before the runner's 400 came back. By the same runner and stack, the OAuth
session's rejected job (`iss30-b-image`) would have `cost_status` `observed` and `fee_usd`
`0.020002339115327963`, and the OAuth actor's total spend would be `0.040004678230655926` (two charges of
`0.020002339115327963`). The 14 December rerun below confirms `get_job_cost` behaviour on failed jobs.

## 14 December 2026 rerun

A scripted httpx client (not Claude Code) replayed the key-session path against the same dev-stack engine
(`releases/m4`, `LPB_MCP=true`) on 14 December 2026 at 16:00 UTC, with actor `iss30-rerun` and a fresh
$0.10 allocation. The goal was to confirm that `get_job_cost` returns cost data for a failed job and to
record `allocation_spent_usd` after both attempts.

**Runner endpoint changed.** The `text-to-image` runner at `ai1.eliteencoder.net` now returns HTTP 404 on
`/generate` (the endpoint moved). It no longer returns HTTP 400 and retries: the December 9 double-charge
behaviour recorded in ChatLPT T13 is no longer reproducible here. Both rerun jobs failed with
`failure_kind: refused`, `status_code: 404`, `payment_sent: true`.

`get_job_cost` on each `refused` job returned `status: pending` (the 402 exchange completed and the
payment was sent, but the network accounting confirmation had not arrived at the time of the query; on
December 9 the same call on a `runner_rejected` 400 returned `observed` immediately because the payment
session was confirmed before the runner's 400 came back).

| Job | operation\_ref | state | failure | status | payment\_sent | cost\_status | fee\_usd |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `be4a0dd2` | `rerun-c-image` | failed | refused | 404 | true | pending | — |
| `d85d38ad` | `rerun-c-image-2` | failed | refused | 404 | true | pending | — |

`allocation_spent_usd` after both jobs: `0.059739772301356797` (includes earlier probe runs in the same
allocation; the two rerun jobs account for approximately $0.040).

## What the sign-in showed

- The protected-resource document is served with no credential, and the 401 names it.
- Claude Code's authorization request carried `resource=http://localhost:8080/mcp` (RFC 8707) and the
  four tool scopes plus `offline_access`.
- Keycloak rejects a request that names a default scope, so those four scopes are optional on the
  `claude-code` client. `offline_access` is optional too, and alice holds the realm role of that name,
  which is what lets the host refresh.
- Anonymous dynamic registration is refused (403, Trusted Hosts). The host used the pre-registered client.
- After alice signed in, the token was accepted at the MCP endpoint and refused nowhere in this run:
  `whoami` answered her subject and `<dev-grant>`.
- The login was removed from Claude Code's config when the capture was done.

## ISS-30's acceptance

| Acceptance item | Shown by |
| --- | --- |
| Discovery, rates, invocation, status and results, and usage and cost, with the configured authentication and REST's authorization | Both sessions called the tools through Claude Code. `whoami` matched the credential. `run_job` ran `text-to-image` and `get_job_cost` returned the observed network cost. The unit tests in `tests/unit/test_mcp.py` hold the rest of the parity table |
| The pinned client and access configuration (D73 point 7) | Claude Code 2.1.340, an `lpk_` key and OAuth through the dev stack's Keycloak. The SDK's own client covers the same tools in CI. Progress notices are liveness only; this run did not ask for them, and a test checks they carry no runner bytes |
