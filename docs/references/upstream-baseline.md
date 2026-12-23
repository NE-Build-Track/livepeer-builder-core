# Upstream baseline

**Decided 12 October 2026 (D1, D2).** Each repository's `main` at that date is the baseline. M2 work
goes on a `releases/m2` branch in each. The SDK, node and Batteries forks matched their
`livepeer/*` upstream `main` exactly on 12 October.

| Component | Repository | Baseline commit | Used by |
| --- | --- | --- | --- |
| Python gateway SDK | [livepeer/livepeer-python-gateway](https://github.com/livepeer/livepeer-python-gateway) | PyPI `livepeer-gateway` `1.1.0` (11 December; first release with the payment-session callback and TLS enforcement). Before that: pinned to `7dc2a07` on `main` (6 November: [#90](https://github.com/livepeer/livepeer-python-gateway/pull/90) on top of `2017a80`, 26 October: [#76](https://github.com/livepeer/livepeer-python-gateway/pull/76), [#80](https://github.com/livepeer/livepeer-python-gateway/pull/80), [#81](https://github.com/livepeer/livepeer-python-gateway/pull/81), [#83](https://github.com/livepeer/livepeer-python-gateway/pull/83); was `2017a80`, `76a1a1c`, and `3238731` on the NE fork before that); baseline `44df06157fcdb864e37d971e8caba86b2a7dc92e` (12 October) | `adapters/sdk.py` |
| Signer and orchestrator | [livepeer/node](https://github.com/livepeer/node) | `9edd18d2bb54f79f9f1eb3fd7701e02150653094`, the v1.0.14 release (22 December; was `7fafb26` / v1.0.13 from 14 December, `cafa3ce` / v1.0.11 from 9 December, `889d0fa` / v1.0.10, `eee09c4`, `f45d83f`, 10 commits after v1.0.6, `406b248` / v1.0.2 before that, and `f970be6` and `1432123` earlier). Both stacks build the signer and `livepeer-discovery` from this commit; the dev stack's discovery also polls livepeer-onchain-discovery (its own row below). Orchestrators are external. `eee09c4` to `889d0fa` leaves `signer/`, `discovery/` and `go.mod` unchanged. The signer's chain observer allows 60 seconds for Arbitrum L1 progress (node #97), and the orchestrator's readiness check logs why a view is rejected (#92; the signer's `/readyz` and refresh log give no reason). The orchestrator expires a persistent session `SessionIdleTimeout` (default 30 s) after it is admitted or after the last proxy request it forwarded finishes, whichever is later (#94, from v1.0.9). Admission is the reserve for a free session, and for one with an agreed price its activation (`activateSession`), not the pending reserve before it, which is on no clock. A session that never forwards a request expires 30 s after admission, and an open WebSocket or SSE request keeps it. v1.0.11 changes `discovery/`: a response may be 3 MiB (was 1 MiB, #121), an entry may name its orchestrator's Ethereum address (`orchestrator`, #123), a runner its OpenAPI document (`openapi_url`, #128), a discovery URL with a query is polled as written (#124), and an address's empty fragment is trimmed (#122). The engine's reader reads `openapi_url` and not `orchestrator`; node's new cases are in `tests/unit/test_discovery_reader.py`. The signer refuses with 400, before it authorizes or signs, a positive fee that rounds to zero in wei or in USD (#129); the engine makes a 400 `unpaid`, which holds, since nothing was charged. Its `GET /discover-orchestrators` takes `?orchestrator=` (#125), which the stacks do not call. Orchestrators size tickets per job (#114) and authenticate the ticket terms they issued (#129); they are external. v1.0.12 and v1.0.13 leave `discovery/`, `destination/` and `docs/discovery.schema.json` unchanged, and change the signer and what it uses (`signer/`, `eth/`, `pm/`): the signer matches discovery app and GPU names without regard to case (#140), its funding reads wait for RPC capacity (#141), and it sizes tickets against likely wins (#142); a keystore password file loses one trailing newline (#134; the stacks' files have none); a runner may carry 1,024 apps (#132). The signer's routes are unchanged. v1.0.14 (#155) changes `discovery/` and the signer: `livepeer-discovery` gains the signer's `?gpu=` filter (#151) and `discovery/shared/inventory.go` gains `HasQueryKey`; the schema's GPU `name` description is reworded (#151); the signer's identity call gains an optional `metadata` field carrying its payer EV limits (#146), which the v1.0.14 handshake expects the client to send back as `Livepeer-Payer-Metadata` but the pinned SDK ignores and the engine's runner call does not set (see [node-signer.md](node-signer.md)); and successful payments and app calls that end in HTTP server errors are logged (#153, #154). The engine's discovery reader and signer client are unchanged. None of the `discovery/` changes alters the unfiltered `GET /discovery` document: `discoveryRunner.MarshalJSON` returns the raw upstream JSON (`r.data`), the `GPU` field exists only to filter, and `HasQueryKey` serves the `?gpu=` path, so a captured document still reads the same at this pin. The discovery reader is tested against `livepeer-discovery`'s own output: `tests/unit/node_discovery_cafa3ce.json` from v1.0.11 (ai1, 21 runners, 9 December; xodeapp did not answer) and `node_discovery_eee09c4.json` from `eee09c4` (ai1 and xodeapp, 18 November), kept for xodeapp's runners. Both remain this pin's document for the reason above. When a pin changes the *served* document (a runner field added, removed or reshaped), capture it again from that commit's `livepeer-discovery` (`GET /discovery`, or `--dump`) | dev stack; `HttpDiscoverySource`; [node-signer.md](node-signer.md) |
| Clearinghouse Batteries | [livepeer/clearinghouse-batteries](https://github.com/livepeer/clearinghouse-batteries) | `c2a5aaabb9d4b13ca8b26fd3eccd9b397d218d56`, the v0.0.4 release (16 December; was `3ce0471` from 9 December, v0.0.3 (`03bc9fb`) from 12 November, [#94](https://github.com/NE-Build-Track/livepeer-builder-core/issues/94), and `ca09e47`). Built from upstream since 28 October: the NE-Build-Track fork has no commits of its own on any branch. See [the Batteries pin](#the-batteries-pin) | `adapters/batteries.py`; [batteries-api.md](batteries-api.md) |
| On-chain discovery | [NE-Build-Track/livepeer-onchain-discovery](https://github.com/NE-Build-Track/livepeer-onchain-discovery) | `75a71b51cace81d614cca15c9d2b199b4065245c` (14 December), the merge of [livepeer-onchain-discovery#8](https://github.com/NE-Build-Track/livepeer-onchain-discovery/pull/8) on `main` (was `df002b5`, its branch head, with the same tree): livepeer/node v1.0.13's collector over the chain's AI Service Registry, served in node's discovery format. The dev stack runs it as `onchain-discovery`, on `discovery`'s loopback, and node's `livepeer-discovery` polls it beside two discovery services: `ai.eliteencoder.net:8936` and `controlcenter-api.livepeer.live`, whose orchestrators' own `/discovery` does not answer. On 14 December node's discovery over the three sources served 30 addresses and 4,509 runners of 283 apps, no address twice: 2.25 MB, about 72% of node's 3 MiB limit (since v1.0.11, [livepeer/node#113](https://github.com/livepeer/node/issues/113)). Controlcenter alone is 2.23 MB of that (26 addresses, 4,480 runners, each now with an `openapi_url`); the chain added `ai.nullworks.xyz`, which no other source lists (50 registered, 2 answering). It was 1.52 MB on 9 December. The engine's reader has no size limit of its own; the 3 MiB limit binds a node consumer of this document, such as a signer. This pin stays at `75a71b5` even though the stacks' node is v1.0.14: the service's `main` (tagged [v0.1.0](https://github.com/NE-Build-Track/livepeer-onchain-discovery/releases/tag/v0.1.0)) pins livepeer/node through a `replace` to the unmerged [livepeer/node#156](https://github.com/livepeer/node/pull/156) branch, and the stacks build only released commits, so `main` is not a candidate until #156 merges and that `replace` drops | dev stack `onchain-discovery`; `HttpDiscoverySource` |
| Prototype (reference only) | [eliteprox/livepeer-core](https://github.com/eliteprox/livepeer-core) | `bbe1253d9bb84d33914cdb19864aba1e32eb8202` | Starting point for this repository (D4) |

## The SDK pin

`pyproject.toml` pins `livepeer-gateway>=1.1.0,<1.2`, the first PyPI release of
[livepeer/livepeer-python-gateway](https://github.com/livepeer/livepeer-python-gateway) that
carries what the engine needs. That release includes:

- "Enforce TLS" ([#76](https://github.com/livepeer/livepeer-python-gateway/pull/76), `fc47903`);
- streamable runner request bodies ([#80](https://github.com/livepeer/livepeer-python-gateway/pull/80),
  `77ba2ce`): `payload` may be bytes, a file, an async byte iterator or a `StreamPayload`, with
  `content_type`. The engine does not use these yet;
- the payment session callback ([#81](https://github.com/livepeer/livepeer-python-gateway/pull/81);
  supersedes [#77](https://github.com/livepeer/livepeer-python-gateway/pull/77), whose head `e6d243b`
  was an earlier pin);
- the runner-side session stop ([#83](https://github.com/livepeer/livepeer-python-gateway/pull/83),
  `6106141`): `LiveRunnerRegistration.stop_session()` and `LiveRunnerSessionEvent.session_token`.
  They belong to the runner, and the engine does not use them. What they mean for the caller is in
  [sdk-gateway.md](sdk-gateway.md#runner-session-stop-83);
- Ruff typing modernisation ([#84](https://github.com/livepeer/livepeer-python-gateway/pull/84)) and
  the SDK's own lockfile ([#85](https://github.com/livepeer/livepeer-python-gateway/pull/85)), with no
  change to the calls the engine makes;
- the challenge probe before a streamed upload ([#90](https://github.com/livepeer/livepeer-python-gateway/pull/90),
  `e52ad26`): for a priced single-shot runner and a streamed payload, `call_runner` sends an empty
  request to get the 402 before it reads the source, and `Expect: 100-continue` is gone
  (`_http_continue.py` is removed). It changes `call_runner` and `http._open_request`, which the
  engine's copy follows, and nothing was carried over: the engine sends a buffered `bytes` body, never
  a stream, and imports only `errors` and `remote_signer` from the SDK;
- a `multidict` bump, distributions built in the SDK's CI and a README note
  ([#86](https://github.com/livepeer/livepeer-python-gateway/pull/86),
  [#89](https://github.com/livepeer/livepeer-python-gateway/pull/89),
  [#92](https://github.com/livepeer/livepeer-python-gateway/pull/92)), with no change to the calls
  the engine makes;
- an optional `validate_url` on `call_runner` and `stop_runner_session`
  ([#97](https://github.com/livepeer/livepeer-python-gateway/pull/97), `a92c4c8`), which refuses
  redirects (`refuse_redirects` in `http._open_request`), and an O2R reader refresh after
  re-registration ([#96](https://github.com/livepeer/livepeer-python-gateway/pull/96), `2e45932`).
  The engine pins runner origins itself and its runner call and session stop never follow a
  redirect; it does not use the O2R reader. Nothing was carried over.

The 6 November pin was `7dc2a07` (#90). The 26 October pin was `2017a80` (#83, #84, #85). The 22 October pin was `76a1a1c` (#81). `call_runner`, `discover_runners`, `open_stream` and
`run_payments` are identical in `76a1a1c` and `2017a80`. The 21 October pin `3238731` was the head of NE-Build-Track `dev/bytestreaming`
([NE livepeer-python-gateway#5](https://github.com/NE-Build-Track/livepeer-python-gateway/pull/5)).
#80 and #81 are on upstream `main`, so that fork pin is dropped.

**What the engine uses (D53).** The engine no longer calls `call_runner`. Its own runner call
(`adapters/runner_call.py`) is adapted from `call_runner` at `2017a80` (MIT): it sends the runner
request, answers the 402, and signs through the SDK's signer client (`get_signer_info`,
`LivePaymentSession.get_payment()` and, for metered prices, `run_payments()`). That lets it record each
session's `manifest_id` before the signer is asked, which no SDK callback allows.
`LivePaymentSession.manifest_id` is the manifest from the 402 challenge. The SDK does not decode
signer state. `tests/unit/test_sdk_contract.py` holds the copy to the pinned SDK: it fails when
`call_runner` or a helper the copy follows changes.

- PyPI `livepeer-gateway` 1.1.0 (11 December) is the first release that includes #81 and the TLS
  enforcement (#76), so the engine installs it from PyPI instead of a git SHA (T1 closed).
- Exit condition: met. The pin is a version requirement watched by `scripts/check_upstream.py`.

## The Batteries pin

The dev and clearinghouse stacks build Batteries from `c2a5aaab`, the
[v0.0.4](https://github.com/livepeer/clearinghouse-batteries/releases/tag/v0.0.4) release (16 December;
was `3ce0471` from 9 December). The range from `3ce0471` changes one `internal/` file:
`internal/store/ingest.go` binds a nil usage payload as an empty JSON object rather than SQL NULL
(clearinghouse-batteries#62, quarantining empty Kafka payloads), with its test. The rest is
dependencies (boa 1.0.6, WebSocket and telemetry, the go-dependencies group), the Dockerfiles' Go
patch level, and CI. `internal/app/management.go` is unchanged since `ca09e47`, so the routes the
engine calls are unchanged. v0.0.3 moved from `ca09e47` for
[clearinghouse-batteries#44](https://github.com/livepeer/clearinghouse-batteries/pull/44) (`5f765aa`),
which replaces Batteries' own bind parser with boa's `HTTPBind`, as livepeer/node `f45d83f`
already uses. `UnsafeHTTPBind` and `--unsafe-http-bind` are gone, and a leftover `UnsafeHTTPBind`
key is ignored. A non-loopback or wildcard listener now needs `unsafe@` on that address, or Batteries
exits at start; `:port` still means loopback. The dev stack's management API is
`unsafe@0.0.0.0:8081`, and its webhook stays on `:8080`, where the signer calls it.
`tests/structure/test_dev_stack.py` checks both.

The management routes the engine calls are unchanged: `internal/app/management.go` is identical at
both commits, and `internal/store/manage.go` only adds metric bookkeeping. Other changes in the
range affect payments. The two refusals were read against the engine's failure mapping on 16 December
2026, at node `7fafb26` and Batteries `3ce0471`, and rechecked on 23 December at node `9edd18d2`
(v1.0.14) and Batteries `c2a5aaab` (v0.0.4): the range changes no refusal
([payments.md](../contracts/payments.md#who-answers-what); tech debt T28, closed):

- **Kafka lag gate** ([#40](https://github.com/livepeer/clearinghouse-batteries/pull/40), `d47d1ff`).
  The webhook refuses every authorization with `503` while accounting lag reaches `MaxKafkaLag`
  (default `60s`) or cannot be measured, including at startup. The job ends `uncertain`, because the
  signer gives every `503` the same text and one of them can follow a charge
  ([payments.md](../contracts/payments.md#a-503-from-the-signer)).
- **Fee checked against the balance** ([#30](https://github.com/livepeer/clearinghouse-batteries/pull/30),
  `b4462c4`). A ticket fee larger than the allocation's balance is a `402`
  (`insufficient allocation balance`), which the engine reports as `allowance_exhausted`.
- `KafkaAdvertisedAddr`, an opt-in `EnableMetrics` listener, and migrations `003` and `004`, which
  `serve` applies on start.

## Watching for updates

The pins above are a version requirement and git SHAs: the SDK is `livepeer-gateway>=1.1.0,<1.2` in
`pyproject.toml`, and the dev stack builds [livepeer/node](https://github.com/livepeer/node) and
[livepeer/clearinghouse-batteries](https://github.com/livepeer/clearinghouse-batteries) from
`deploy/dev-stack/compose.yaml` `build.context` URLs. That is **livepeer/node**, not
[go-livepeer](https://github.com/livepeer/go-livepeer) (D2). Dependabot does not follow those git
SHAs. Two workflows share `scripts/check_upstream.py`:

1. Read each pin from those files (the same source the tests use). When
   `deploy/clearinghouse/compose.yaml` is in the tree, it builds the same node and Batteries
   SHAs; a structure test fails when it drifts from the dev stack, including the `node:` and
   `batteries:` image tags.
2. Compare each git SHA pin with the upstream default-branch HEAD and, when one exists, the latest
   GitHub release. A release that is *behind* the pin is not an update. The issue text says how
   many commits that release is behind, and the comparison fingerprint omits it, so a newer tag
   that is still not ahead of the pin does not reopen a dismissed tracker. The SDK version pin has
   no commit baseline: only a latest release tag *newer* than the pinned version is an update.
   A branch that still pins the SDK by git SHA, as `main` and `releases/final` do, is read too and
   compared by commit. The daily run reads every branch with `main`'s copy of the script, so a change
   to the script counts there once it is on `main`.
3. `.github/workflows/upstream-notify.yml` runs on the daily cron, or a default-branch
   `workflow_dispatch` with **Open or update tracking issues**. It reads `main` and every
   `releases/*` branch and opens or refreshes **one** issue labelled `upstream-update` per
   branch and dependency that has moved. The body names the branch, the current pin, the new
   SHA or tag, and a compare URL. A later run updates that issue instead of opening another.
   It closes the issue when the pin catches up and reopens a closed tracker when its
   comparison changes. A branch with no pin files is skipped. A failure reading one
   branch is named and does not stop the others: the run still updates the branches it
   could read, then exits non-zero. An open tracker for a branch that no longer exists
   is closed.

GitHub registers `schedule` and `workflow_dispatch` from the default branch (`main`) only, so
the workflow file has to be present on `main` for the cron to run. That run checks out `main`
and reads the other branches through the GitHub API; it does not check out a single pin ref.
`issues: write` and the optional `UPSTREAM_GITHUB_TOKEN` secret are on that workflow only.
Branch contents are read with `GITHUB_TOKEN`.

Pull requests and pushes to `main` and `releases/*` run `.github/workflows/upstream.yml` against
the branch itself. That job has `contents: read`, passes only `GITHUB_TOKEN`, writes a table to
the job summary, and does not open issues. All three upstream repositories are public, so `GITHUB_TOKEN` is enough to read them.
If one of them is made private, add a repository secret named `UPSTREAM_GITHUB_TOKEN` (a PAT that
can read that upstream). The notifier uses that secret for upstream reads and `GITHUB_TOKEN` for
tracking issues.

Run it locally with `python scripts/check_upstream.py` to compare the checkout. Add `--branches`
to read `main` and every `releases/*` branch. Add `--notify` only when `GITHUB_TOKEN` and
`GITHUB_REPOSITORY` are set. A local run with a personal token manages trackers owned by that
account. Use the default-branch workflow dispatch to update the scheduled bot's trackers.

## Licenses

| Repository | License | Use |
| --- | --- | --- |
| livepeer-python-gateway | MIT | Dependency |
| node | MIT | Run as a service (signer, orchestrator) |
| clearinghouse-batteries | None published | Run as a service; no code copied |
| console, PymtHouse | None published | Out of scope; no code copied |
