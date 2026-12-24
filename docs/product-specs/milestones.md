# Milestones and tickets

**Source:** Cloud-SPE/Network-Engineering-SPE, `docs/design-docs/build-track-december-2026-issue-proposal-draft.md`
(accepted delivery mapping), and the GitHub project Cloud-SPE/projects/13. A milestone passes when its
issues and gate evidence are accepted. Nothing closes without Mike's review.

## Gates

| Milestone | Gate | Target |
| --- | --- | --- |
| M1: Define and approve the architecture | September planning evidence; architecture and executive summary approved | Done (30 Sep) |
| M2: Foundation and integration contracts | Source baseline, shared/access/payment contracts, importable core, SQLite evidence, and development build checks are reviewable | Done (19 Oct; target 16 Oct). Carried-forward items: [m2-traceability](m2-traceability.md#carried-forward-to-m3) |
| M3: Complete builder journey | One minimum-app journey demonstrates all seven outcomes, with funded execution and correlated network-cost evidence | Done (9 Nov; target 20 Nov). [Tickets](#m3-tickets-and-where-each-is-met); carried-forward items: [below](#carried-forward-to-m4) |
| M4: Reuse and reliability | Remaining execution modes, REST/MCP and embedded/service coverage, enterprise auth replacement, both payment configurations, failure/recovery evidence | Done (20 Dec). [Tickets](#m4-and-m5-tickets) |
| M5: Independent installation and release | Final artifacts, documentation, clean-environment reproduction, acceptance evidence | Done (24 Dec; target 31 Dec). Its final release is `v0.5.0` ([D92](../design-docs/m5-decisions.md)). [Tickets](#m4-and-m5-tickets) |

## M2 acceptance criteria (verbatim) and where each is met

| Ticket | Acceptance | Met by |
| --- | --- | --- |
| ISS-01 Baseline | Record selected Console, Python SDK, Batteries, and go-livepeer revisions and recheck required behavior; distinguish source evidence from runtime proof. Record reusable material, permissions, compatibility gaps, and dispositions; review offered private source if available; the engine stays independently buildable without it | [completed/iss-01-baseline.md](../exec-plans/completed/iss-01-baseline.md); [upstream-baseline.md](../references/upstream-baseline.md) (Console out of scope; node replaced go-livepeer, D2–D3) |
| ISS-02 Engine contracts | Document access context, capabilities/rates, jobs/attempts, results, measured usage, cost states, and extension boundaries with examples to implement and test them. Cover immediate, asynchronous and persistent-endpoint execution; identify upstream contracts; explicitly dispose of deployment, performance and recovery assumptions. New APIs, HA, financial recourse and extra streaming are not assumed | [contracts/engine.md](../contracts/engine.md), [events.md](../contracts/events.md), [ARCHITECTURE.md](../../ARCHITECTURE.md#providers) |
| ISS-03 Access | Define how trusted standalone and enterprise adapters produce validated actor identity, ownership scope and permitted operations across imported and service modes. Document browser and administrator trust boundaries and credential-lifecycle responsibilities. Enterprises choose enrollment and authentication without core patches or an additional user-facing engine key; unchecked request fields cannot establish identity | [contracts/access.md](../contracts/access.md) |
| ISS-04 Payments | Record credential/allocation mapping, permitted management operations, reporting access, units, stable references, and repeat-command semantics. For each required interface, record implementation evidence or an agreed gap disposition from the affected maintainer; link proposed upstream changes; contract agreement isn't implemented compatibility | [contracts/payments.md](../contracts/payments.md), [references/](../references/index.md), [tech debt T1, T13](../exec-plans/tech-debt-tracker.md) |
| ISS-05 Core packages | The shared core imports and starts independently of the reference application, proprietary identity, PymtHouse, and private Inc source. Document supported interfaces for persistence, execution/payment adapters, and enterprise extension. Provide an import/start smoke check using a versioned development build | `lpb smoke`; [ARCHITECTURE.md](../../ARCHITECTURE.md); CI `build-install` job |
| ISS-06 Records | Persist access mappings, jobs/attempts, result references, measured usage and cost projections behind the storage interface. Exercise restart, schema migration and restore with representative records; document configurable retention. Preserve the provider ledger as the network-accounting authority | `store/`; `tests/store/`; [contracts/persistence.md](../contracts/persistence.md) |
| ISS-07 Builds and CI | Produce versioned development packages and automate test, lint/type and install/start checks for the components available. Provide the build/test framework later components extend; final artifacts are ISS-38 | `.github/workflows/ci.yml` |

The detailed status per ticket is in [m2-traceability.md](m2-traceability.md).

## M3 tickets and where each is met

M3 closed on 9 November 2026: the tracker ([#20](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/20)) and all 18 tickets are closed on the
[project board](https://github.com/orgs/Cloud-SPE/projects/13). "Console" is the reference app,
`NE-Build-Track/builder-core-console`. The checks behind the access, repeat and accounting rows are in
[m3-traceability.md](m3-traceability.md).

| Ticket | Closed | Met by |
| --- | --- | --- |
| ISS-08 Standalone credentials and ownership controls ([#21](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/21)) | 27 Oct | Inspect and rotate keys, 403 before 404, the key audit log: [#48](https://github.com/NE-Build-Track/livepeer-builder-core/pull/48) (D44); [plan](../exec-plans/completed/iss-08-standalone-credentials.md); [access.md](../contracts/access.md) |
| ISS-09 Dynamic capability discovery ([#22](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/22)) | 28 Oct | The discovery service, [#46](https://github.com/NE-Build-Track/livepeer-builder-core/pull/46) (D43). Replaced on 10 November by D63 ([#95](https://github.com/NE-Build-Track/livepeer-builder-core/pull/95), [#96](https://github.com/NE-Build-Track/livepeer-builder-core/pull/96)): the engine reads livepeer/node's `/discovery` contract; [discovery.md](../contracts/discovery.md) |
| ISS-10 Network rates and pricing assumptions ([#23](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/23)) | 2 Nov | Rates as advertised, with source and age, never signed for without a ceiling: [#77](https://github.com/NE-Build-Track/livepeer-builder-core/pull/77) (D62); [plan](../exec-plans/completed/iss-10-rates.md); [payments.md](../contracts/payments.md#pricing-assumptions) |
| ISS-11 Scoped allocation provisioning and management ([#24](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/24)) | 30 Oct | The operation ledger and required references on admin commands: [#76](https://github.com/NE-Build-Track/livepeer-builder-core/pull/76) (D57); [plan](../exec-plans/completed/iss-11-14-idempotency.md); [payments.md](../contracts/payments.md#repeat-safe-commands) |
| ISS-12 SDK payment authorization and remote signing ([#25](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/25)) | 2 Nov | The engine-owned paid call ([#61](https://github.com/NE-Build-Track/livepeer-builder-core/pull/61), [#64](https://github.com/NE-Build-Track/livepeer-builder-core/pull/64); D52 to D54) and distinct payment failures ([#78](https://github.com/NE-Build-Track/livepeer-builder-core/pull/78), D58); [plan](../exec-plans/completed/iss-12-payment-failures.md) |
| ISS-13 First funded payment configuration ([#26](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/26)) | 2 Nov | `deploy/dev-stack`; console `docs/references/m3-environment.md` |
| ISS-14 Durable submission and immediate execution ([#27](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/27)) | 30 Oct | The final repeat rules for jobs, [#76](https://github.com/NE-Build-Track/livepeer-builder-core/pull/76) (D57), and streamed jobs, [#28](https://github.com/NE-Build-Track/livepeer-builder-core/pull/28); [engine.md](../contracts/engine.md#idempotency) |
| ISS-15 Owned job history and basic results ([#28](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/28)) | 2 Nov | Paged history and the M3 access model for inputs and results: [#81](https://github.com/NE-Build-Track/livepeer-builder-core/pull/81) (D59); [plan](../exec-plans/completed/iss-15-history-results.md); [rest-builder.md](../guides/rest-builder.md) |
| ISS-16 Capture usage; correlate jobs with payment evidence ([#29](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/29)) | 24 Oct | Payment evidence stored when the signer signs, before the paid request: [#44](https://github.com/NE-Build-Track/livepeer-builder-core/pull/44); [payments.md](../contracts/payments.md#attribution) |
| ISS-17 Replayable network-cost projections ([#30](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/30)) | 24 Oct | `CostService` projections; a paid job never reads as `none`: [#43](https://github.com/NE-Build-Track/livepeer-builder-core/pull/43) |
| ISS-18 Scoped usage, cost reports and integration events ([#31](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/31)) | 2 Nov | Cost per app and class on the summary: [#82](https://github.com/NE-Build-Track/livepeer-builder-core/pull/82) (D60); [plan](../exec-plans/completed/iss-18-cost-reports.md). The events feed was held and is ISS-46 in M4 |
| ISS-19 Representative jobs and acceptance matrix ([#32](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/32)) | 27 Oct | Console `docs/product-specs/m3-journey.md` |
| ISS-20 REST for the first journey ([#33](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/33)) | 2 Nov | `http/app.py` and [the generated OpenAPI document](../generated/openapi.json); console `docs/references/m3-rest-operations.md` |
| ISS-21 Reference app: access and live catalog ([#34](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/34)) | 27 Oct | The console |
| ISS-22 Reference app: first execution and reporting journey ([#35](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/35)) | 27 Oct | The console |
| ISS-23 Verification of access, repeated commands and accounting ([#36](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/36)) | 2 Nov | The traceability spec, its doc guard and the live probe: [#83](https://github.com/NE-Build-Track/livepeer-builder-core/pull/83) (D61); [m3-traceability.md](m3-traceability.md); [plan](../exec-plans/completed/iss-23-verification.md) |
| ISS-24 First runnable installation and journey guide ([#37](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/37)) | 2 Nov | Console `docs/guides/m3-journey.md` |
| ISS-25 Funded seven-outcome journey ([#38](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/38)) | 9 Nov | The final run of 9 November and its evidence, console `docs/references/evidence/2026-11-09-iss-25-funded-journey.md` |

The release is the merge of `releases/m3` into `releases/final`
([#32](https://github.com/NE-Build-Track/livepeer-builder-core/pull/32), 11 November 2026), tagged `v0.2.0` and
`m3-complete-builder-journey`. M4 work lands on `releases/m4`, which starts at that tag.

## Carried forward to M4

| Item | Source | Where it goes |
| --- | --- | --- |
| The versioned events feed, held through M3 | D60; [events.md](../contracts/events.md) | Built: ISS-46 ([#51](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/51)); a push delivery design is proposed in [#86](https://github.com/NE-Build-Track/livepeer-builder-core/issues/86) |
| Josh's code review of the engine | D6; the [streaming](../exec-plans/completed/streaming-jobs.md) and [ISS-10](../exec-plans/completed/iss-10-rates.md) plans | Not assigned to a ticket |
| The enterprise apps send operation references and branch on a payment failure's `reason` | D57, D58; the [ISS-11/14](../exec-plans/completed/iss-11-14-idempotency.md) and [ISS-12](../exec-plans/completed/iss-12-payment-failures.md) plans | Each app's repository |
| The console, ChatLPT and the inference gateway follow the discovery change: `lpb discovery` is removed, and `Runner` has no `runner_id`, `rate` or `rate_error` | D63, [#96](https://github.com/NE-Build-Track/livepeer-builder-core/pull/96) | Each app's repository |
| Paid requests wait on sequential chain calls in the signer and the orchestrator. The engine records each step's time ([#90](https://github.com/NE-Build-Track/livepeer-builder-core/pull/90)) | [#89](https://github.com/NE-Build-Track/livepeer-builder-core/issues/89) | #89 |
| Metered payment renewals and refreshes follow redirects (accepted risk, 10 November) | T27 | Revisit on an SDK release that refuses them |
| Every other open shortcut and known gap | [tech-debt-tracker.md](../exec-plans/tech-debt-tracker.md) | Per row |

## M4 and M5 tickets

M4 closed on 20 December 2026. Its 13 delivery tickets were closed between 26 November and 19 December, and
`releases/m4` was merged into `main` on 21 December
([#106](https://github.com/NE-Build-Track/livepeer-builder-core/pull/106)). ISS-47 and ISS-48, the runner
contract and its use in the engine, are not part of M4 (Mike, 19 December), and they come after M5 (Mike, 23 December).

M5 closed on 24 December 2026. `releases/m5` was merged into `main` on 23 December
([#353](https://github.com/NE-Build-Track/livepeer-builder-core/pull/353)), and `v0.5.0` was published the same day.

| Ticket | Milestone | State |
| --- | --- | --- |
| ISS-26 Async jobs and durable recovery handles | M4 | **Built**, merged on 25 November 2026 and closed: `jobs.submit`, a worker, stored results, the cancel of a queued job ([engine.md](../contracts/engine.md#async-jobs)) |
| ISS-27 Persistent application endpoints | M4 | **Built**, merged on 8 December 2026, with live evidence on 9 December on `releases/m4`, through ChatLPT and the REST routes: paid sessions on a persistent runner, the HTTP, SSE and WebSocket proxy (SSE events by unit test only), the keepalive, and their recovery ([engine.md](../contracts/engine.md#persistent-sessions), [the evidence](../references/evidence/2026-12-09-iss-27-live-sessions.md)) |
| ISS-28 Failure classification and recovery across modes | M4 | **Built**, merged on 8 December 2026: every job's computed `category` and `recovery` in every mode (nullable: a queued job is `resume` with no category; a running or succeeded job, and a failed or uncertain job with no recorded `failure`, has neither), the connect-phase split, released streams and sessions, and costs pending too long ([engine.md](../contracts/engine.md#failures)) |
| ISS-29 REST across all execution modes | M4 | **Built**, merged on 8 December 2026: RFC 9457 problems with a stable code, the REST contract and its coverage test, the REST side of the facade contract, paging and `GET /v1/me`, the async and session routes, and the compatibility check in CI; the cost summary's window needs an offset since 9 December (T25). The events feed is ISS-46's ([rest.md](../contracts/rest.md)) |
| ISS-30 The same journey through MCP | M4 | **Built.** The MCP endpoint, its tools and the protected-resource metadata are on `releases/m4`. Claude Code ran an `lpk_` session and an OAuth session through the dev stack's Keycloak on 9 December 2026, each drawing `text-to-image` and reading its cost ([evidence](../references/evidence/2026-12-09-iss-30-mcp-claude-code.md)). The Keycloak overlay ([#265](https://github.com/NE-Build-Track/livepeer-builder-core/pull/265)) is merged into `releases/m4` |
| ISS-31 Both payment configurations | M4 | **Built**, merged on 24 November 2026 and closed, with paid proofs on 26 November: self-hosted payments, and a payment clearinghouse in place of Mode B (D82) ([payments.md](../contracts/payments.md#who-answers-what), [the evidence](../references/evidence/2026-11-26-payment-clearinghouse-proofs.md)) |
| ISS-32 Embedding, service consumption, enterprise extensions | M4 | **Closed** on 16 December 2026: protocols and both integration modes ([the plan](../exec-plans/completed/iss-32-embedding-and-extensions.md)) |
| ISS-33 Replace the reference app's access flow | M4 | **Closed** on 16 December 2026. `Authenticator` / `AccessPolicy` protocols; JWT bearer implemented (D45, #49), with admin by a role claim (D77). The reference app is ChatLPT ([plan](../exec-plans/completed/iss-33-access-flow.md)) |
| ISS-34 Reference-app coverage | M4 | **Closed** by 19 December 2026. Store and cost tests are the foundation here; the coverage is the reference app's ([guide](../design-docs/m4-guides/iss-34-reference-app-coverage.md)) |
| ISS-35 Isolation, recovery and accounting replay | M4 | **Closed** by 19 December 2026. Built: `lpb costs verify`, books that balance after a purge, and the checks in [m4-traceability.md](m4-traceability.md). The four observed runs passed on the release, `v0.4.0` ([19 December](../references/evidence/2026-12-19-iss-35-recovery.md)) |
| ISS-36 Funded acceptance matrix | M4 | **Done** (19 December 2026): all seven rows passed on `v0.4.0`, a dry run and then the final run, $0.121868 against the $3 cap ([the evidence](../references/evidence/2026-12-19-m4-matrix.md), [the exec plan](../exec-plans/completed/iss-36-funded-matrix.md)). Row D runs on `media/ffmpeg-live` (Mike, 19 December) |
| ISS-46 The versioned events feed | M4 | **Closed** on 16 December 2026 ([events.md](../contracts/events.md), [the plan](../exec-plans/completed/iss-46-events-feed.md)) |
| ISS-49 Match every charge to its job by the payment's own id | M4 | **Closed** by 19 December 2026: merged into `releases/m4` (#315 to #318) and released in `v0.4.0`. A charge belongs to the attempt that holds its payment session's id; `lpb costs open` and `lpb costs settle` (D88, [payments.md](../contracts/payments.md#correlation), [the plan](../exec-plans/completed/iss-49-cost-by-payment-id.md)) |
| ISS-37 Installation, extension and operating documentation | M5 | **Closed** on 24 December 2026: the [guides](../guides/index.md) are in `v0.5.0` (D93; [evidence](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/57)) |
| ISS-38 Release artifacts and release procedures | M5 | **Closed** on 24 December 2026: one first migration in `v0.4.3` (D90), and `v0.5.0` on PyPI and Docker Hub ([evidence](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/58)) |
| ISS-39 Independent installation and final acceptance | M5 | **Closed** on 24 December 2026: `v0.5.0` installed from the guides on a clean Ubuntu 26.04, with one paid job for each payment setup ([evidence](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/59)) |

## Upstream interfaces (H1–H6)

| Ref | Interface | Status (19 October) |
| --- | --- | --- |
| H1 | Python gateway SDK | Pinned (26 October) to livepeer/livepeer-python-gateway `main` `2017a80` (was `76a1a1c`): "Enforce TLS" ([#76](https://github.com/livepeer/livepeer-python-gateway/pull/76)), streamable runner bodies ([#80](https://github.com/livepeer/livepeer-python-gateway/pull/80)) and `on_payment_session` ([#81](https://github.com/livepeer/livepeer-python-gateway/pull/81), reporting `manifest_id` with no signer-state decoding). The runner-side session stop ([#83](https://github.com/livepeer/livepeer-python-gateway/pull/83)) is unused. The NE `dev/bytestreaming` pin is dropped. A PyPI release came on 11 December: the engine takes `livepeer-gateway>=1.1.0,<1.2` from PyPI (T1, closed). #70 and multipart deferred |
| H2 | Batteries management, authorization and accounting | Delivered upstream (#5, #6, #7) at `ca09e47`. Mode B scoping deferred to M4, where the payment clearinghouse replaced Mode B (D82) |
| H3 | Remote signer and orchestrator/Live Runner | livepeer/node `9edd18d` (v1.0.14; was `7fafb26` / v1.0.13, `cafa3ce` / v1.0.11, `889d0fa` / v1.0.10, `eee09c4`, `f45d83f`, and `406b248` / v1.0.2 before that) in the dev stack. It includes `f970be6`, which accepts a ticket recipient that differs from the node address (T10, resolved upstream). Orchestrators are to serve CA-signed certificates (D27, T12) |
| H4 | Funded acceptance environment | The dev stack plus the `cloud-spe-gateway` payer is funded; paid jobs on public orchestrators reconciled on 14 October ([evidence](../references/evidence/2026-10-14-dev-stack-public-orchestrators.md)) |
| H5 | Source access and permitted reuse | Done (ISS-01): simple-infra reviewed; nothing private reused |
| H6 | Scope and final acceptance | Mike's review per ticket; M5 was accepted on 24 December 2026 |
