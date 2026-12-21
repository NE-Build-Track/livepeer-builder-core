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
  #266). All three merged by 14 December 2026; the candidate is `v0.3.0rc3`.
- **Branches:** one pull request per slice into `releases/m4`, named `tasks/m4/iss-32-<slice>`.
- **Progress:** done. The candidate `v0.3.0rc3` (`c180610`) ran embedded in ChatLPT and inference-gateway
  ([consumer-pins.md](../../references/consumer-pins.md); inference-gateway#24 merged on 15 December 2026),
  and as an engine server that paid one job through a clearinghouse on 15 December 2026
  ([evidence](../../references/evidence/2026-12-15-iss-32-clearinghouse-proof.md)). Mike closed the ticket on
  16 December 2026 with its evidence. Both embedded consumers moved to `v0.4.0` on 19 December 2026
  (chatlpt-sample-enterprise-app#35, inference-gateway#41). The console is out of scope.
- **Follow-up:** [#286](https://github.com/NE-Build-Track/livepeer-builder-core/issues/286), an order whose
  job never paid stays pending. Since the fixture reads the events feed (20 December 2026), such a line is
  no longer read again on every call. What it should show, a final zero or "not charged", is still for Mike
  to decide.

## Goal

An enterprise uses one tagged engine candidate in both of its modes, an embedded engine and an engine
server, and replaces what it needs through public interfaces only. Each example installs the candidate's
wheel, signs users in with an enterprise authenticator and gives no user an engine key, adds an endpoint
of its own, and a mock-commerce fixture runs orders, invoices and change handling against the engine
without patching it or writing its tables. One example pays through a payment clearinghouse.

## Acceptance

From ISS-32, as amended on 18 November 2026.

- [x] Use one versioned core candidate in an embedded engine and an engine server. Replace standalone
  authentication with an enterprise adapter while preserving ownership checks and avoiding an extra
  user-facing engine key. At least one of them pays through a payment clearinghouse. (`v0.3.0rc3`, embedded
  in ChatLPT and inference-gateway, slice 5; the examples' enterprise authenticators, slice 3; the engine
  server that paid in the [clearinghouse proof](../../references/evidence/2026-12-15-iss-32-clearinghouse-proof.md),
  slice 6.)
- [x] Demonstrate an additional endpoint and a minimal mock-commerce/reporting integration through public
  interfaces, including repeat and event handling, without core patches or direct table or ledger writes.
  Standalone use remains independent of the fixture. (The endpoint and the repeats in #268 and slice 4. The
  events: since 20 December 2026 the fixture reads the events feed (decision log). In
  `examples/commerce/tests/test_feed.py`: `test_the_feed_drives_an_invoice_line_from_pending_to_final`,
  `test_the_cursor_survives_a_new_process`, `test_a_correction_updates_a_final_line_once`,
  `test_a_replayed_event_changes_nothing`, `test_a_410_leads_to_a_resync_and_then_continues` and
  `test_an_epoch_change_leads_to_a_resync`. The repeats in `test_commerce.py`:
  `test_an_order_runs_one_job_and_a_retry_does_not_pay_again` and
  `test_a_repeat_of_a_settled_order_leaves_its_final_line`.)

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
- [x] **Slice 5: the candidate.** After #259, #265 and #266 merge: tag the candidate on `releases/m4`; the
  `examples` job is green on the tag; ChatLPT and inference-gateway pin it, and the console builds its
  engine image from it; a pin table (consumer, tag, commit, mode, last verified) in `docs/references/`.
  **14 December 2026:** `v0.3.0rc3` is `c180610`, the `releases/m4` tip after the three merged. The `ci`
  run at that commit passed every job, `examples install the wheel` among them, and the tag's `release`
  run passed. The pin table is [consumer-pins.md](../../references/consumer-pins.md): ChatLPT's `main`
  pins `c180610`; inference-gateway's `main` and the console pin `719378f` (`v0.3.0rc1`), and
  inference-gateway#24, open, pins `livepeer-builder==0.3.0rc3` from PyPI, the release of `c180610`. Both
  embedded consumers pass their own checks on that release: inference-gateway's 809 tests in #24, and
  ChatLPT's 630 tests, `mypy` and `chatlpt smoke` in a throwaway copy of its `main` (`d036ff4`) with the
  pin swapped. The console is out of scope (decision log).
  **15 December 2026:** inference-gateway#24 merged, so both embedded consumers are on the candidate. On
  19 December 2026 both moved to `v0.4.0` (chatlpt-sample-enterprise-app#35, inference-gateway#41).
- [x] **Slice 6: the paid clearinghouse proof on the candidate.** The engine server of `deploy/enterprise`,
  on the tag, pays one job through `deploy/clearinghouse`, recorded under `docs/references/evidence/` as
  the 19 November proofs were. The expected spend is stated before it runs.
  **15 December 2026 (UTC), run** ([the evidence](../../references/evidence/2026-12-15-iss-32-clearinghouse-proof.md)): both engines built from
  the tag answered `0.3.0rc3`; the enterprise's engine server paid one `text-to-image` job through the
  clearinghouse. The runner refused the first request and drew the one resubmit, so the spend was
  $0.040127 of the $0.05 allotment; reconciliation is `balanced`.
  **The procedure (14 December 2026).** The proof runbook of
  [deploy/README.md](../../../deploy/README.md#proof-runbook), steps 0 to 4, with one tenant:
  - **At the tag.** A clone of the repository at `v0.3.0rc3`, so `deploy/` and the engine image are the
    candidate's. A git worktree does not do: its `.git` is a file that names a folder outside the build
    context, and hatch-vcs reads the version from `.git`. `lpb --version` in each engine says `0.3.0rc3`.
  - **Inputs.** The wallet's key folder, key file, password file and address as the 19 November run named
    them; the RPC address; a `config/discovery.toml` that lists the orchestrator whose discovery serves
    `text-to-image`. `GRANT=0.10`, `ALLOT=0.05`.
  - **Step 0** removes the five exited containers of the default project names and their three volumes
    (`lpb-clearinghouse_engine-data`, `lpb-clearinghouse_paid-state`, `lpb-enterprise_engine-data`).
    The volumes were created on 19 November 2026 and their containers last ran 4 to 6 days before this
    plan; their contents were not inspected. The runbook says a database of an earlier design cannot be
    used again. No other stack may sign with the wallet meanwhile: the dev stack signs with the same
    one.
  - **Steps 1 to 3,** with tenant one only: the clearinghouse, its checks and the wallet report; onboarding
    on the private listener; the enterprise's engine, its checks, alice's key, the allotment, and the
    `stored` checks on both sides. No second enterprise, no top-up and no allotment by tenant two.
  - **Step 4, the paid job.** `text-to-image` (FLUX.2 klein 4B, profile `openai.images.v1`, a fixed $0.02 a
    request) at `/v1/images/generations` with `{"model": <the runner's model.name>, "prompt": …, "n": 1,
    "size": "512x512"}` and `max_attempts` 1, so a job pays at most once. If the runner refuses it, one
    resubmit by hand, no more. Before it, a free gate: `GET /v1/offerings?app=text-to-image` lists it,
    not stale, at $0.02. Then cost sync, the job's cost, alice's allowance, tenant one's usage and the
    tenant list.
  - **Not run:** the live job (step 5), the empty allocation (step 6), tenant two's job (step 7) and proof
    (c) (step 8). The proofs of 26 November cover them on `4a5ceba`.
  - **Spend.** $0.02 if the first request draws. $0.04 is likely: this runner refused a paid request on
    19 November, and in both sessions of 9 December it refused the first and drew the next; a refused
    request is charged. The allotment of $0.05 is the hard cap: the signer signs nothing past it. Onboarding and
    allotment are ledger entries and move nothing on chain.
  - **Recorded** as [2026-12-15-iss-32-clearinghouse-proof.md](../../references/evidence/2026-12-15-iss-32-clearinghouse-proof.md), in the shape of the
    19 November proofs: a component table, the checks before the job, the job, the checks after it, and
    what the run found. No address, credential or tenant id.
- [x] **20 December 2026, close-out.** The guide's test plan is marked: every item is `[x]`, or `[-]` with
  its reason. Mike accepted the proof and the sign-offs on 15 December 2026 and closed #46 on 16 December
  with an evidence comment. This plan is in `completed/`, with the follow-ups in Status.
- [x] **20 December 2026, the fixture reads the events feed,** as each tenant's one reader. Mike's decisions
  (decision log). `EngineChanges` reads `engine.events.after`, and the jobs-list poll is gone. The 33 commerce
  tests drive a real engine (`make_engine`): a usage row and a cost sync write each cost event, and retention
  with `engine.purge()`, or a new epoch, expires a cursor. `test_feed.py` holds the feed's 16,
  `test_ledger.py` the ledger's 7, and `test_commerce.py` the orders and invoices.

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
- **14 December 2026, the candidate is `v0.3.0rc3`.** `v0.3.0rc2` (`a326d0d`, 9 December) was tagged
  before #259 and #266 merged, so the candidate is `v0.3.0rc3` (`c180610`). `ci.yml` has no tag trigger:
  "the `examples` job is green on the tag" is read as the `ci` run of the `releases/m4` push at the tag's
  commit, plus the tag's `release` run, which builds the wheel as `0.3.0rc3`. Source: proposed on the
  slice 5 branch; needs John's sign-off.
- **14 December 2026, slice 6 is one tenant and one job.** The acceptance asks for one example that pays
  through a clearinghouse; the two tenants, the live job and proof (c) were shown on 26 November on
  `4a5ceba`. Rerunning them on the candidate would spend for what is already shown. Source: proposed on
  the slice 5 branch; needs John's sign-off.
- **14 December 2026, the console is out of scope for now.** Slice 5 named the console's engine image
  among the consumers that move to the candidate. builder-core-console is out of scope for this plan and
  its work for now: it stays on `719378f`, and its row in the pin table is a record, not a task. Source:
  John.
- **19 December 2026, the fixture still polls (review of #106; open, for Mike).** Copilot asked that the
  commerce fixture read the events feed, since ISS-46 ships in the same release, or that the acceptance be
  amended before ISS-32 closes: D76 point 4 allowed polling only if the feed slipped (9 December, above).
  It is not done. #335 left it for Mike or John: about 300 to 400 lines, with decisions on who reads the
  feed with a cursor per tenant, whether `cost.corrected` may change a final invoice, and the resync after
  a 410. Mike has not decided.
- **20 December 2026, the fixture reads the events feed (review of #106).** This closes the entry of 19
  December. Mike chose the feed over reading each order's job by id, as ChatLPT and inference-gateway do.
  `EngineChanges` reads `engine.events.after`, and the jobs-list poll is gone. The fixture reads a cost
  (`costs.for_job`) only in a resync. Source: Mike.
- **20 December 2026, one reader for each tenant.** The fixture reads a tenant's feed as one reader, with a
  credential whose feed holds every actor's events: a tenant admin's or an auditor's
  (`Shop.apply_changes(reader)` refuses any other). That reader is the only writer of a line's cost;
  `place_order` only opens the pending line, with the order, in one transaction. The first build read one feed
  for each actor, and four rounds of the review of #342 each found another way two readers sharing a line could
  undo each other: a scope inherited between readers, a restore one of them never learned of, a resync that
  wrote over a newer correction, an older event after a resync. With one writer for each line none of them can
  happen, and one reader for each tenant is how an integration consumes the feed. Source: proposed by Claude
  after those rounds; Mike chose it (option 1). The reader for each actor had been Claude's own choice, not
  Mike's.
- **20 December 2026, how the reader keeps its place and its lines.** (1) The cursor is the tenant's,
  stored with its `epoch` in the fixture's own SQLite, in one transaction with the lines of its page, so a new
  process goes on where the last one stopped. The fixture never writes engine tables. (2) A page, or a resync,
  is saved only while the reader is still at the cursor and epoch it was read from, checked under SQLite's write
  lock: a late answer to a second call at once is read again, and never takes the cursor back. (3) A cost
  event's payload writes the invoice line. A line keeps the place in the feed of the cost it took: the event's
  `sequence`, in its `epoch`. It takes a cost only from later in the feed: a later position, or another log,
  since a restored log counts its positions again. So a repeated or an older event changes nothing. (4) A
  `cost.corrected` replaces a final line's network cost and class, and the line says `corrected`. The retail
  price never changes. (5) A 410, or an epoch that changed, runs the resync of
  [events.md](../../contracts/events.md#resync). Every order's cost is read, final lines too, since a
  correction may be among the events the reader missed, and taken at `resume_after`: a read is at least as new
  as every event up to there. A cost that is not final changes only a line the ledger holds. The events of jobs
  the list no longer has are taken at their own place. The reader goes on from `resume_after` with the new
  epoch. A pending line holds no place, so a final cost a resync read replaces one an order's retry opened
  meanwhile. (6) A cost names its order by `operation_ref`, so a cost written before the order was recorded (a
  crash between the job and the record) still reaches its line. A job that never paid has no cost event, and
  its line stays pending without being read again (#286, in Status). Shown by
  `examples/commerce/tests/test_feed.py` and `test_ledger.py`. Source: Claude, reviewed by the review bot on
  #342; needs Mike's review.
