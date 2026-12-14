# ISS-32: package embedding, service consumption and enterprise extensions

## Status

- **Owners:** Mike decides and reviews; John owns the engine design.
- **Ticket:** ISS-32
  ([Network-Engineering-SPE#46](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/46)), amended
  on 18 November 2026 (the examples are an embedded engine and an engine server, and one pays through a
  payment clearinghouse).
- **Guide:** [iss-32-embedding-and-extensions.md](../../design-docs/m4-guides/iss-32-embedding-and-extensions.md),
  with its test plan marked as slices land.
- **Decisions:** D76 in [m4-decisions.md](../../design-docs/m4-decisions.md), the guide's amendment of
  18 November 2026, and this plan's decision log.
- **Depends on:** ISS-07 (done), ISS-29 and ISS-30 (built; their plans and evidence are in #259, #265 and
  #266). The candidate tag waits for those to merge; slices 1 to 4 do not.
- **Branches:** one pull request per slice into `releases/m4`, named `tasks/m4/iss-32-<slice>`.
- **Progress:** slices 1 to 4 are built (9 December 2026). The candidate tag waits on #259, #265 and
  #266, which are still open. M4 ends 18 December 2026.

## Goal

An enterprise uses one tagged engine candidate in both of its modes, an embedded engine and an engine
server, and replaces what it needs through public interfaces only. Each example installs the candidate's
wheel, signs users in with an enterprise authenticator and gives no user an engine key, adds an endpoint
of its own, and a mock-commerce fixture runs orders, invoices and change handling against the engine
without patching it or writing its tables. One example pays through a payment clearinghouse.

## Acceptance

From ISS-32, as amended on 18 November 2026.

- [ ] Use one versioned core candidate in an embedded engine and an engine server. Replace standalone
  authentication with an enterprise adapter while preserving ownership checks and avoiding an extra
  user-facing engine key. At least one of them pays through a payment clearinghouse.
- [ ] Demonstrate an additional endpoint and a minimal mock-commerce/reporting integration through public
  interfaces, including repeat and event handling, without core patches or direct table or ledger writes.
  Standalone use remains independent of the fixture.

## Progress

- [x] **13 November 2026.** Q1 to Q6 are locked (D76).
- [x] **18 November 2026.** The guide is amended for the payment clearinghouse.
- [x] **9 December 2026.** This plan. What existed already: the composition hooks (`supply`, `decorate`,
  `extend`), `LPB_AUTH=jwt` (D45), the route-table access sweep (`tests/unit/test_access_sweep.py`), the
  work and MCP mounts (`http/work.py`, `http/mcp.py`) and the clearinghouse projects
  (`deploy/clearinghouse`, `deploy/enterprise`). `v0.3.0rc1` (`719378f`, 17 November) predates ISS-26 to
  ISS-31.
- [x] **9 December 2026, slice 1: the public surface (E2).** `DefaultPolicy` and `ResourceRef` are
  exported from the package root (D76 point 6). The example sources join `APPLICATIONS` in
  `tests/structure/test_public_api.py`. The examples build an engine with `make_engine` and do not import
  `livepeer_builder.store`.
- [x] **9 December 2026, slice 2: `examples/` on the wheel (E1).** `examples/embedded` and
  `examples/service`, each with its own `pyproject.toml`. The CI job `examples` installs the wheel with
  the `[server]` extra into a clean venv and runs the example tests. The wheel holds no `examples/`.
  `check_docs.py` regions point at `examples/`. Verified locally: 12 example tests passed against the
  wheel, and `lpb smoke` passed.
- [x] **9 December 2026, slice 3: enterprise authentication, ownership held (E4 reduced by D76).** The
  service example runs with `api_keys=None`: no `/v1/keys` path in the schema and an `lpk_` bearer is
  401. `tests/unit/test_access_sweep.py` runs under its own authenticator, the SSO example's, and
  `JwtBearerAuthenticator`.
- [x] **9 December 2026, slice 4: the commerce fixture (E5, E6).** `examples/commerce` keeps its own
  SQLite (`orders`, `invoice_lines`, both keyed by tenant, actor and order). An order runs one job with
  `operation_ref="order:<id>"`; a retry reads that job and the transport is called once. An invoice line
  holds the retail price beside the billable network cost, which stays absent rather than zero while it
  is pending or unpriced in USD; its class follows the delivered attempt. `EngineChanges` reads every
  page of `jobs.list_jobs` through the engine cursor (`job_cursor`, exported from the root). A poll
  reads the cost again for each order whose line is not final, so a pending line settles later and a
  failed refresh is retried. A settled line is never read again, also in a new process on the same file. `GET /v1/corp/invoice/{order}` is mounted with `extend` and
  `actor_dependency` (401 without a credential, 200 with one). A test checks the package imports nothing
  from `livepeer_builder.store` and names no engine database URL.
- [ ] **Slice 5: the candidate.** After #259, #265 and #266 merge: tag `v0.3.0rc2` on `releases/m4`; the
  `examples` job is green on the tag; ChatLPT and inference-gateway pin it, and the console builds its
  engine image from it; a pin table (consumer, tag, commit, mode, last verified) in `docs/references/`.
- [ ] **Slice 6: the paid clearinghouse proof on the candidate.** The engine server of `deploy/enterprise`,
  on the tag, pays one job through `deploy/clearinghouse`, recorded under `docs/references/evidence/` as
  the 19 November proofs were. The expected spend is stated before it runs.
- [ ] **Close-out.** The guide's test plan marked; this plan moved to `completed/` after Mike's review; an
  evidence comment on #46.

## Decision log

- **9 December 2026, the fixture's changes (D76 point 4's fallback).** ISS-46's feed has no code and M4
  ends 18 December, so the fixture polls `GET /v1/jobs` and each job's cost behind its own `EngineChanges`
  port, as D76 allows if ISS-46 slips. Switching to `GET /v1/events` is one adapter when the feed lands.
  Source: John.
- **14 December 2026, `job_cursor` exported from the root (review of #268).** The fixture must read every
  page of `jobs.list_jobs`. `before=` filters `created_at < before` (`store/jobs.py`), so it skips jobs
  sharing a timestamp across a page edge, and `list_jobs` takes a cursor an embedded caller had no public
  way to write. The root now exports `job_cursor`, a third export beside D76 point 6's two. The cleaner
  fix, a page that carries its own next cursor as `UsagePage.next_cursor` does, changes the `list_jobs`
  facade signature and is left for the facade's next revision. Source: proposed in the #268 fix; needs
  John's sign-off.
- **9 December 2026, "endpoint/tool".** The additional extension is a REST endpoint through `extend`.
  An enterprise's own MCP tool needs a hook that `mount_mcp` does not offer; that is T55, not part of
  ISS-32's closure. Source: John, for Mike's review.
- **14 December 2026, the MCP tool hook.** #269 builds it: `tools=` on `mount_mcp` adds the host's
  tools behind the same gate, and T55 is closed. ISS-32's extension stays the REST endpoint, and the
  examples ship no tool. Source: John.
- **9 December 2026, what stays out.** The trusted-backend authenticator stays in M5 (D76 point 2, T7).
  The rest of #25 (`ServerSettings`, the docs generators, a public `install_error_handlers`) is not
  needed by ISS-32's acceptance and closes #25 on its own (D76 point 5). Source: John, for Mike's review.
- **9 December 2026, slices 1 to 4.** `ResourceRef` is exported with `DefaultPolicy`, because the team
  policy's signature uses it and `livepeer_builder.contracts` is not a public module. The test helper
  `settings()` moved to `tests/conftest.py`; the unit tests that served an engine imported it from the
  old example module. The paid clearinghouse proof is one image job, expected about $0.02, the cost of
  the ISS-30 `text-to-image` run. It waits for the `v0.3.0rc2` tag. Source: John.
