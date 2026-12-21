# ISS-32: Prove package embedding, service consumption, and enterprise extensions

> **Questions locked on 12 and 13 November 2026.** Mike answered every open question; see [Questions
> locked](#questions-locked). Where an answer differs from the proposal below, the answer wins, and that
> section says which part it replaces. The answers are decision D76 in
> [m4-decisions.md](../m4-decisions.md).
>
> **Amended on 18 November 2026** by the payment clearinghouse (D82 to D86). See [Amended on 18
> November 2026](#amended-on-18-november-2026).

**Status:** proposal for discussion, 29 October 2026. Nothing here is decided until it is locked; locked
rules become decisions (numbered then).\
**Tracker:** ISS-32 ([Network-Engineering-SPE#46](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/46)).\
**Owner:** John (engine). **Reviewers:** Mike, John.\
**Verified against:** builder-core `releases/m3` at `d3df806`; ChatLPT `b6f8eb1`, inference-gateway `6e86de3`,
builder console `938db3e`. The enterprise desk, read then at `ccbdbd9`, was retired on 12 November 2026.

## Done when

- **One versioned core candidate** is used by an embedded example and a service example. Standalone
  authentication is replaced by an **enterprise adapter**, ownership checks still hold, and no user needs
  an extra engine key.
- **An additional endpoint and tool** and a **minimal mock-commerce/reporting integration** work through
  public interfaces, including repeat and event handling, with **no core patch and no direct table or
  ledger write**. Standalone use does not need the fixture.
- **Depends on** ISS-07 (CI builds, done), ISS-29 (REST coverage) and ISS-30 (MCP: the "tool").

## What "proved" means (proposed)

1. **An installable candidate.** A `v*` tag on the M4 release branch (for example `v0.3.0rc1`); CI builds
   its wheel and the examples install **that wheel** into a clean environment, never the source tree.
2. **Examples run in CI from the wheel**, import only the public API (the same check the CLI and the
   stock server pass), and their documented code is the tested code (`check_docs.py` regions).
3. **Consumers pin the candidate**: ChatLPT and inference-gateway (embedded) and the console's engine
   image (service) name the same tag, recorded in one table in `docs/references/`.

## Current state (verified)

**The DI refactor is done** (all seven steps and both consumers, in the progress log of
[dependency-injection-refactor.md](../../exec-plans/completed/dependency-injection-refactor.md); its
Status block still says "planned … no code has changed", which is stale):

| Piece | Where |
| --- | --- |
| Supply, decorate, assemble; keys and grant desk as optional parts | `runtime/assembly.py` (`EngineSupply`, `EngineParts`, `assemble`) |
| Service composition root with `supply`, `decorate`, `extend` | `http/server.py` (`build_app`, `serve`, `Extend`); `actor_dependency` for extra routes |
| Role facades and a shipped fake | `api.py` (`ActorApi`, `AdminApi`, `EngineApi`); `testing/fake_engine.py`, `testing/engine.py` (`make_engine`) |
| Light import, public API | `tests/structure/test_import_weight.py` (no DB, HTTP, crypto, SDK or server module on `import livepeer_builder`); `tests/structure/test_public_api.py` |
| Extension examples, tested | `tests/unit/test_extension_examples.py` (SSO header authenticator, team read policy, audited vault, cheapest-ready selection, allow-listed discovery); `tests/unit/test_service_mode_example.py` (the same, served, plus `GET /v1/corp/whoami`) |
| Built-in enterprise adapter | `JwtBearerAuthenticator` by configuration (`LPB_AUTH=jwt`, D45, `adapters/jwt.py`) |

**Gaps against the criteria:**

| # | Gap | Evidence |
| --- | --- | --- |
| E1 | **Examples are repository tests, not consumers of a built package.** They run against the source tree; CI installs the wheel only for `lpb smoke` and `lpb revision` (`ci.yml`, job `build-install`) | `tests/unit/test_extension_examples.py` |
| E2 | **Examples use non-public names.** `DefaultPolicy` from `livepeer_builder.services.policy` (line 33, used as `TeamReadPolicy`'s fallback, line 83). `StaticDiscoverySource` was the second; D63 removed it, and the discovery example now wraps `parts.discovery_source` through `decorate`. `livepeer_builder.services.policy` is not in `PUBLIC_MODULES` (`test_public_api.py`), and the examples are not in its `APPLICATIONS`. `extending-the-engine.md` tells implementers to delegate to `DefaultPolicy` | `test_public_api.py`, root `__all__` |
| E3 | **No single versioned candidate.** Only `v0.1.0` (19 October) is tagged; `d3df806` is `v0.1.0-147`. Consumers pin four different commits: ChatLPT `2134e29` (`pyproject.toml`), inference-gateway `0d0b532`, the console's images `d3df806`, the enterprise desk's recorded pin `93c8910` (`src/lib/pins.ts`, M2) | `git describe`; consumer files |
| E4 | **The trusted-backend authenticator is not built.** A `service` credential with `actors.assert` can be issued (`services/keys.py:157`), but nothing honors `Livepeer-Actor` (not found in `src/`). Defined in [access.md](../../contracts/access.md#service-mode), tech debt T7 | `grep` |
| E5 | **No mock-commerce or reporting fixture.** Not found in `src/`, `tests/` or `docs/` | `grep -i commerce` |
| E6 | **Event handling has no feed.** `GET /v1/events` answers 501; the feed is ISS-46 ([iss-46-events-feed.md](iss-46-events-feed.md)) | `runtime/assembly.py:261` |
| E7 | **No "tool" extension point.** MCP (ISS-30) has no code; `extend` covers REST routes only. The [ISS-30 guide](iss-30-mcp.md) mounts `create_mcp_app(engine)` beside `http/` but defines no hook for an enterprise's own tool | `http/server.py` |
| E8 | **A host app cannot mount part of the REST service.** Every route is a closure in `create_app`; error handlers are private (`_install_error_handlers`) | #25, John's 28 October comment |
| E9 | **Retired with the enterprise desk on 12 November 2026.** *Was:* the enterprise desk hands users engine keys. It signs users in with `lpk_` actor keys and can issue them at signup (`enterprise-ui/README.md`), the "extra user-facing engine key" the criterion rules out | consumer README |

**#25 (core/server split), after #41:** the import-weight, layer and public-API tests already deliver
what the `core/` move was for, so John proposes dropping the move and the `http`→`server` rename. Still
open: router factories per route group with a public `install_error_handlers`; `ServerSettings`
(`http_host`, `http_port`, `log_json`) out of `EngineSettings`; the docs generators out of the wheel
(`scripts/gen_docs.py`); docs.

## Decision proposed

### Bounded contexts and extension points

The engine is one context (execution, payment attribution, network cost) published as an **Open Host
Service** (the facade, REST and later MCP) with the contracts as its **Published Language**. Enterprise
applications are downstream contexts that own retail: users, orders, prices, invoices. Each translates
at its edge, as inference-gateway's accounting does: an **Anticorruption Layer** in the consumer, not in
the engine. Identity is a **generic subdomain**: the enterprise buys it (an IdP) and the engine conforms
through the `Authenticator` port. The fixture's job is to prove that boundary: the commerce context
reaches the engine only through the open host service and keeps its own store.

Extension points stay the ports in `protocols/` plus three composition hooks (`supply`, `decorate`,
`extend`); services stay non-replaceable (`extending-the-engine.md`). ISS-32 adds no new port except
the trusted-backend authenticator (a default implementation of an existing port) and, with ISS-30, an
MCP `extend` hook.

### 1. Examples as packages that install the wheel

Move the two example modules out of `tests/unit/` into `examples/`, outside `src/` (never shipped):

| Example | Mode | Shows |
| --- | --- | --- |
| `examples/embedded/` | imported | `BuilderEngine.create(settings, decorate=…)`, its own `ActorContext` per user, typed against `ActorApi`, tested with `FakeEngine` and `make_engine` |
| `examples/service/` | REST | `serve(settings, supply=…, decorate=…, extend=…)`: SSO authenticator with `api_keys=None`, team policy, vault, allow-listed discovery, one extra route; later one extra MCP tool (ISS-30) |
| `examples/commerce/` | REST or imported | the mock-commerce/reporting fixture (part 3) |

Each has its own `pyproject.toml` depending on `livepeer-builder[server]`; a new CI job `examples`
installs `dist/*.whl` and each example into a clean venv and runs its tests. `check_docs.py` example
regions point at `examples/…`. `test_public_api.py` adds the example sources to `APPLICATIONS`, which
fixes E2 by exporting what an implementer needs: `DefaultPolicy` (root `__all__`, as the base a custom
policy delegates to).

### 2. Enterprise authentication without a user-facing engine key

- **Service, by configuration:** `LPB_AUTH=jwt` (D45) turns keys off; ISS-33 demonstrates it with the
  console and Keycloak.
- **Service, by code:** `examples/service` supplies its authenticator and `api_keys=None`, so the
  stock key routes and `bootstrap-admin` are absent; admin comes from the SSO's group, delegated to
  `DefaultPolicy`.
- **Backend to engine (not built in M4; Q2, locked):** build `ServiceCredentialAuthenticator` (`adapters/auth.py`) as
  [access.md](../../contracts/access.md#service-mode) defines it: a `service` key with `actors.assert`,
  bound to one `application_id`, names the actor in `Livepeer-Actor`; the header is ignored for any other
  credential; the asserted actor gets the service key's other permissions, never admin. This is the
  path for any backend that calls the engine for many users.
- **Ownership holds under each:** the ISS-29 access sweep runs once per authenticator.

### 3. The mock-commerce and reporting fixture (`examples/commerce`)

A small FastAPI app with its **own** SQLite (`orders`, `invoice_lines`), reaching the engine only
through the facade or REST:

- **Order → job.** `POST /orders` runs a job with `operation_ref = "order:" + order_id`. A retried order
  (lost response, crash) gets `OperationExists` (409, `code` from ISS-29) and reads the job instead of
  paying twice: the **repeat handling**.
- **Reporting.** An invoice line carries the retail price (the fixture's own table) beside the network
  cost from `GET /v1/jobs/{id}/cost`, with its class; a `pending` cost stays pending, never zero.
- **Event handling.** Consumes `GET /v1/events` (embedded: `ActorApi.events`), applies pages,
  drops repeats, and saves the cursor with the `epoch`. A 410 means resync: rebuild from
  `GET /v1/jobs` and each job's `GET /v1/jobs/{id}/cost`, then continue from the 410's `resume_after`
  ([iss-46-events-feed.md](iss-46-events-feed.md#reading)). It accepts `job.finished` or
  `cost.corrected` for a job it never saw created. Until 20 December 2026 the same `EngineChanges` port
  polled every page of `GET /v1/jobs` (ISS-29) in the feed's place, D76's fallback. It reads the feed now
  ([exec plan](../../exec-plans/completed/iss-32-embedding-and-extensions.md), decision log) as each
  tenant's one reader, a tenant admin's or an auditor's credential, and drops a repeated or older cost event
  by its place in the feed (`sequence`, in its `epoch`). A resync pages the jobs list with the engine cursor, not
  `before=`: `before=` is strict on `created_at`, so jobs sharing a timestamp across a page edge would be
  skipped.
- **Additional endpoint.** `GET /v1/corp/invoice/{order}` added with `extend` on the engine's service,
  authenticated by `actor_dependency`; the MCP tool equivalent arrives with ISS-30.
- **Never writes engine tables:** the fixture opens no engine database URL and imports nothing from
  `livepeer_builder.store` (a test in the example checks both).

### 4. One candidate, pinned

Tag `v0.3.0rc1` when ISS-29 and ISS-30 land; the `examples` job runs against it; ChatLPT and
inference-gateway pin the tag; the console builds its engine image from it. A table in `docs/references/` (consumer, pin, mode, last verified) is the evidence.
The candidate became `v0.3.0rc3` (`c180610`, 14 December 2026), and the table is
[consumer-pins.md](../../references/consumer-pins.md).

### 5. Remaining refactors (from #25 and the DI review)

In this order, each its own PR: (a) router factories per group with a public `install_error_handlers`
(E8), plus a test that mounts only `discovery` and `jobs` into a bare `FastAPI()` and maps a failure to
503 with `Retry-After`; (b) `ServerSettings` out of `EngineSettings`; (c) docs generators to
`scripts/gen_docs.py`; (d) correct the DI plan's Status block. Drop the `core/` move and the rename, and
record why. `CredentialResolver` and `AllowanceReader` stay non-suppliable (interfaces doc, question 5).

## Code areas

| File | Change |
| --- | --- |
| `examples/{embedded,service,commerce}/` (new) | the three examples with their tests and `pyproject.toml` |
| `tests/unit/test_extension_examples.py`, `test_service_mode_example.py` | move to `examples/`; keep thin re-run shims only if needed |
| `tests/structure/test_public_api.py` | example sources join `APPLICATIONS` |
| `src/livepeer_builder/__init__.py`, `testing/__init__.py` | export `DefaultPolicy` |
| `adapters/auth.py`, `runtime/assembly.py`, `config.py` | `ServiceCredentialAuthenticator`, wired when keys are on |
| `http/app.py` → `http/routes/*.py`, `http/errors.py` | router factories, public `install_error_handlers` (#25) |
| `.github/workflows/ci.yml`, `scripts/check_docs.py` | `examples` job on the wheel; region paths |
| `docs/design-docs/extending-the-engine.md`, `docs/contracts/access.md`, `docs/guides/embedded-mode.md`, `docs/references/` | examples' new home, trusted backend built, the pin table |

## Test plan (test-driven)

**Levels.** Example tests run in a clean venv against the installed wheel (the predictive layer for
"embedding works"); structural tests for public imports and packaging; unit tests for the trusted-backend
authenticator; HTTP tests for the router factories. **Seams:** `FakeEngine` or `make_engine` inside the
embedded and commerce examples, `ScriptedTransport` for outcomes, an injected HMAC secret for SSO.

**Starter test:** add the example modules to `APPLICATIONS` in `test_public_api.py`; it fails today
naming `livepeer_builder.services.policy` and `livepeer_builder.adapters.static` (E2).

```text
Public surface
[x] the examples import only the public API (red today, E2)
[x] the wheel contains no examples/ and lpb smoke passes without them
[x] each example's tests pass in a clean venv with only the wheel installed
Enterprise authentication
[x] keys off + SSO authenticator: no /v1/keys route, no lpk_ accepted
[-] not built (Q2): Livepeer-Actor on a service key acts as that actor in the key's application
[-] not built (Q2): Livepeer-Actor on an actor, admin or JWT credential is ignored
[-] not built (Q2): a service key cannot assert into another application, nor become admin
[x] the ISS-29 access sweep passes under SSO and JWT
Commerce fixture
[x] an order runs one job whose operation_ref names the order
[x] the same order retried reads the existing job; the transport is called once
[x] an invoice line shows retail price and observed network cost side by side
[x] a pending cost stays pending on the invoice, never 0
[x] changes applied twice change nothing (a settled invoice is not read again); that survives a restart
[x] events from /v1/events, with no polling adapter: examples/commerce/tests/test_feed.py, since
    20 December 2026 (exec plan, decision log). The fixture polled jobs.list_jobs until then (D76's fallback)
[x] the fixture opens no engine database and imports nothing from livepeer_builder.store
[x] the extra endpoint answers 401 without a credential and 200 with one
[-] the extra MCP tool goes through the same authenticator. The extension is the REST endpoint; the tool hook is built (#269, T55 closed) and tests/unit/test_mcp.py runs a host tool behind the same gate
Refactors (#25)
[-] a bare FastAPI with only the discovery and jobs routers plus install_error_handlers runs a job. Not built: not needed by ISS-32's acceptance, and closes #25 on its own (D76 point 5)
[-] a failure through that host app is 503 with Retry-After and Livepeer-Job-Id. Not built, as above
[-] openapi.json regenerates with no diff after the router split. Not built, as above
Candidate (slices 5 and 6)
[x] the examples job is green at the candidate's commit (v0.3.0rc3, c180610: ci run 49385842980; the tag's release run built 0.3.0rc3)
[x] ChatLPT and inference-gateway pin the candidate. ChatLPT's main pins c180610; inference-gateway#24, merged on
    15 December 2026, pins livepeer-builder==0.3.0rc3; both pass their checks on that release
    (docs/references/consumer-pins.md). Both moved to v0.4.0 on 19 December 2026
[-] the console builds its engine from the candidate. Out of scope for now (exec plan decision log, 14 December 2026); it stays on 719378f
[x] an engine server in its work role, on the candidate, pays one job through a clearinghouse (docs/references/evidence/2026-12-15-iss-32-clearinghouse-proof.md)
```

**Definition of done.** Every item `[x]`, `[=]` or `[-]` with a reason; the `AGENTS.md` checks green
(`uv run pytest`, coverage gates, `ruff`, `mypy` strict, `check_docs.py`, `lpb gen-docs --check`), the
new `examples` job green on the tagged candidate, and every consumer's pin recorded.

## Upstream dependencies

| Upstream | Needed? | Why / workaround |
| --- | --- | --- |
| livepeer/node | No | Authentication, examples and the fixture are engine- and app-side |
| livepeer-python-gateway | No for ISS-32 | The core depends on it by git reference (`pyproject.toml`, `2017a80`); a wheel with that dependency installs (CI's `build-install` does it today) but PyPI refuses it (ISS-38, M5). If M5 needs PyPI, vendor the remaining imports (`discovery.discover_runners`, `errors`, `remote_signer`; `adapters/sdk.py:14`, `adapters/runner_call.py:41-54`) as D53 and #61 did, fingerprinted in `tests/unit/test_sdk_contract.py` |
| clearinghouse-batteries | No | The fixture never touches Batteries; the engine does |

## Consumer impact

| Consumer | Mode | Change |
| --- | --- | --- |
| ChatLPT | embedded, its own `ActorContext` per user (`src/chatlpt/adapters/engine.py:60`) | Re-pin to the tag. Already on `create` and `decorate` (DI plan) |
| inference-gateway | embedded, one engine actor for all its users (`backends/livepeer.py:63-67`), retail in its own ledger | Re-pin to the tag; it is the real-world counterpart of the commerce fixture |
| Builder console | service, stock image by configuration | Engine image from the tag; ISS-33 uses the JWT mode |

## Alternatives considered

- **Keep the examples in `tests/unit/`.** Cheaper, but they never see the built package, so a missing
  export or a packaging gap stays invisible.
- **Publish to PyPI for the candidate.** Blocked by the git dependency and not authorized before ISS-38.
- **Make `ServiceCredentialAuthenticator` an example, not a default.** It guards the `Livepeer-Actor`
  rule that makes the header safe; a copy-pasted version is where that rule gets lost.

## Questions locked

Locked by Mike on 13 November 2026. Three answers replace the recommendation.

- **Q1, the examples:** they move to `examples/` and run in CI against the installed wheel.
- **Q2, the trusted-backend authenticator:** not built in ISS-32. It stays defined in `access.md`, and T7
  stays open and moves to M5. **This replaces the recommendation.** Its reason was the enterprise desk
  (E9), which was retired on 12 November. The criterion is met by `LPB_AUTH=jwt` and the SSO example, with
  the ownership sweep run under each. Slice 3 shrinks to that sweep.
- **Q3, the candidate:** a release-candidate tag `v0.3.0rcN` on `releases/m4`, assuming M4 releases as
  `v0.3.0`. The guide's `v0.2.0rc1` was taken by the M3 release. A table in `docs/references/` records
  each consumer, the tag, its commit and when it was last verified.
- **Q4, the commerce fixture's events:** it consumes `GET /v1/events` from the start, with no polling
  adapter, and its event slice follows ISS-46's feed slice. **This replaces the recommendation** (poll
  first, switch later). If ISS-46 slips, the fallback is the polling adapter.
- **Q5, the router factories (#25):** they land first, as one tidy-only pull request after the hardening
  tickets and before ISS-26, with a check that the generated OpenAPI document is unchanged. **This
  replaces their place in slice 4.** `http/app.py` is 486 lines against a 500-line cap, and three tickets
  add routes to it. #25 closes when the remaining parts land (server settings, docs generators).
- **Q6, `DefaultPolicy`:** exported from the package root. The docs keep wrapping `parts.policy` as the
  first choice, because a `DefaultPolicy()` built by hand would lack configuration the default policy
  gains later.

**Other decisions that touch this guide.**

- **Three consumers, not four.** The enterprise desk is retired. The consumers are the builder console,
  ChatLPT and the inference gateway (#116).
- **The fixture's repeat handling** follows ISS-29: problems are RFC 9457, and the fixture branches on
  `code`.
- **The fixture runs embedded or forwards a JWT**, since there is no trusted-backend credential.
- **The MCP tool extension** (E7) waits for ISS-30, as before.
- **The builder console's browser test** (ISS-34) is another consumer of the public `testing` package.

## Amended on 18 November 2026

The payment clearinghouse (D82 to D86, the [ISS-31 guide](iss-31-payment-configurations.md)) adds one
requirement and renames the examples.

- **The examples.** The embedded example is an embedded engine and the service example is an engine
  server. Those are the two ways an enterprise app uses the engine.
- **One example pays through a payment clearinghouse.** Its engine runs in the `work` role with the remote
  adapters (#168, #169). The amended ISS-32 acceptance asks for this.
- **The trusted-backend authenticator** (E4, T7) is still not built in M4. A clearinghouse does not need
  it: an enterprise's engine calls it with its tenant admin key, and pays at the signer with each actor's
  own payment key, so nobody acts for someone else there. An engine server still needs a credential for each user when the enterprise app's backend calls
  it for them.
- **Names.** `application_id` becomes `tenant_id` in `ActorContext`, which every embedded caller builds
  (#163).
- **The key routes** that the keys-off check names as `/v1/admin/keys` are under `/v1/keys` (D87).

## Delivery slices

1. Public exports and the public-API check over the examples (E2).
2. `examples/` with the wheel-installed CI job (E1).
3. `ServiceCredentialAuthenticator` and the access sweep under each authenticator (E4).
4. #25 router factories and `install_error_handlers` (E8); `ServerSettings`; docs generators.
5. The commerce fixture (E5, E6), then its MCP tool after ISS-30 (E7).
6. Tag the candidate, re-pin the consumers, record the table (E3, E9).
