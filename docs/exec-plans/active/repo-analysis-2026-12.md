# Fixes from the full repository analysis of 8 December 2026

## Status

- **Owners:** John builds and answered Q1 and Q2 on 8 December 2026. The reviewer is not decided yet
  (probably Mike).
- **Ticket:** none yet. The findings come from a read-only analysis of the full repository at
  `releases/m4` (`012a5e64`): five readers, each on one area (the HTTP and auth boundary, money, the
  store, job execution, and code that could go). A second reviewer re-checked A1 to A20 and reproduced
  A1, A2, A8 and A13. A21 rests on the first reading alone. The findings table below records the
  reviewed version of each finding.
- **Scope:** one engine process per database, as the contract states ("No HA",
  [engine.md](../../contracts/engine.md)). A finding that needs two engines on one database is out of
  scope (T44).
- **Pull requests:** five, grouped by area. Each has one commit per finding, with its test, and the
  slices below are those commit lists. Merge them in this order, so each later PR can tick its own lines
  in Progress:

  | PR | Branch | Slices | Based on |
  | --- | --- | --- | --- |
  | 0. The plan | `tasks/m4/repo-analysis-plan` | this plan, T55, T56 | `releases/m4` |
  | 1. Runner calls | `tasks/m4/runner-call-fixes` | S1, S2, S3, and A13 from S7 | `releases/m4` |
  | 2. Store and cost sync | `tasks/m4/cost-sync-fixes` | S4, S5, S10 | `releases/m4` |
  | 3. HTTP boundary | `tasks/m4/http-boundary-fixes` | S6 | `releases/m4` |
  | 4. Provider records and clean-up | `tasks/m4/provider-cleanup` | S7 without A13, and S8 | `releases/m4` |

  In PR 1 the S2 split is its own commit, with no behavior change and no test edited except imports.
- **Progress:** built and not yet reviewed: S1 (A2) in draft #253; S4, S5 and S10 in draft #256; S6 in
  draft #254; S7 except A13, and S8, in draft #255 (see [Progress](#progress)). Q1 and Q2 are answered:
  A1 counts as 0 and the contract says so (S10), and A7 is accepted as debt (T56), so S9 is dropped.
  What remains is S2, S3 and A13, all on #253; S3 follows S2.

## Goal

Close every finding of the analysis with a fix that has a test, or with an entry in the tech-debt tracker
that a person decided on. No slice changes how money moves without a person's decision. A slice that would
push a module past the 500-line cap (`tests/structure/test_taste.py`) first splits that module by job.

## Acceptance

- [ ] Every finding A1 to A21 is fixed and tested, or recorded in the tech-debt tracker with a decision
  and its source.
- [ ] Every fix slice lands with the test that failed before it, run red and then green.
- [ ] Every slice passes the full gate set below, including the coverage gates and `diff-cover`.
- [ ] Each schema change has its migration, `lpb gen-docs` output and an upgrade note.
- [ ] Every changed HTTP status or contract rule is written in `docs/contracts/`. Where
  `check_api_compat.py` reports a break, the break is listed as allowed.
- [x] Q1 and Q2 are answered, and the answers are in the decision log.

## Findings and dispositions

Severity is the reviewed one. "Fix" means a slice changes code. "Test" means the behavior is already
right and only a regression test is added. "Decision" means a person decides before any code changes.

| # | Finding | Where | Severity | Disposition | Slice |
| --- | --- | --- | --- | --- | --- |
| A1 | An applied usage row with no ETH fee (`"[error]"`) adds up as `fee_eth = 0` and the job ends `observed`. The parser stores it with no fee on purpose ([payments.md](../../contracts/payments.md), `unreadable_fee`), and the contract says `fee_eth` is always present, so the behavior for this case is unwritten, not a parser bug | `services/cost_classes.py` `fees_of` | contract question | Q1 answered: 0, written in the contract; T55 | S10 |
| A2 | JSON nested past the decoder's depth (about 10,000 levels, 20 KB) raises `RecursionError` out of the paid reply's parse (after payment), the 402 challenge's parse (before signing) and MCP's `_parsed` | `adapters/sdk.py`, `adapters/runner_call.py`, `mcp_server/results.py` | must | Fix | S1 |
| A3 | The retention purge deletes every expired job and the usage rows in one transaction. On SQLite that holds the write lock longer than `busy_timeout` (5 s), so a job's final save can fail | `store/retention.py` | should | Fix | S4 |
| A4 | `_match_key` filters on `allocation_id` and `manifest_id`, but the only index is on `allocation_id`. Every unmatched or ambiguous key is looked up again on each sync, inside `match_sessions`'s write transaction | `store/schema.py`, `store/matching.py` | should | Fix | S4 |
| A5 | `Dispatcher.open` never calls `_in_time`, so a stream fails over to the next runner after its deadline, with a 1 ms first-byte budget plus `open_grace_s` | `services/dispatch.py` | should | Fix | S3 (after S2) |
| A6 | The SDK transport's `ClientTimeout(total=timeout_s)` restarts on every HTTP request, and the signer calls are outside it, so a paid call can run past `timeout_s`. An async job then ends `runner_error` from the backstop | `adapters/runner_call.py` `respond`, `adapters/sdk.py` `_call`, `adapters/reservation.py` | should | Fix | S3 |
| A7 | The ledger key for a top-up is `(tenant, caller, operation_ref)`, but the Batteries idempotency key has no caller. A second admin with the same reference is told the top-up succeeded and no money moves. `top_up_grant` behaves the same | `services/payments.py` `top_up`, `top_up_grant` | should, money | Q2 answered: accepted, not fixed; T56 | none |
| A8 | `RequestSizeLimit` checks `scope["path"]`, so it never matches under a `Mount` prefix | `http/limits.py` | should | Fix | S6 |
| A9 | A secret the store cannot decrypt, or no `LPB_SECRET_KEY`, is a 400 `invalid_request` on every job, not a logged 500 | `adapters/secrets.py` | should | Fix | S6 |
| A10 | Every ended job whose projection is `pending` is projected again on every sync. Evidence-version bumps already cover a new row and a match change | `store/matching.py` `jobs_needing_projection` | should | Fix (pin first) | S5 |
| A11 | Four helpers pick three different defaults for an empty grant currency, so a USD grant can be reported as ETH | `adapters/batteries_records.py` | nice | Fix | S7 |
| A12 | `read_allowance` lists every actor of the tenant to find one allocation | `adapters/clearinghouse.py` | nice | Fix | S7 |
| A13 | `discovery_inventory._origin` skips the IDNA step that `runner_address.origin` applies, so a Unicode orchestrator address and its punycode runner URL count as two origins | `adapters/discovery_inventory.py` | nice | Fix | S7 |
| A14 | `identity()` checks a JWT id's length but not NUL, which `StoredText` refuses and PostgreSQL cannot store | `adapters/jwt_claims.py` | nice | Fix | S6 |
| A15 | No socket test pins the public listener's refusal of a clearinghouse admin key | `http/sessions.py` | nice | Test | S6 |
| A16 | The purge leaves `lpb_sessions` rows to `ON DELETE CASCADE`, which on SQLite depends on the `foreign_keys` pragma | `store/retention.py` | nice | Fix | S4 |
| A17 | The base64url-SHA-256 key recipe is written twice, with different inputs | `adapters/clearinghouse.py` `_digest`, `services/grants.py` | nice, lean | Fix | S7 |
| A18 | `matching._chunks` copies `rows.chunks`. `own_grant_tenant` repeats `names_a_grant`; its credential checks stay | `store/matching.py`, `http/clearinghouse.py` | nice, lean | Fix | S4, S6 |
| A19 | `_app`, `_job` and `_cursor` are one validation written three times | `mcp_server/tools.py` | nice, lean | Fix | S8 |
| A20 | The dev dependency group repeats six packages from the extras, including the `mcp==2.3.0` and `mcp-types==2.3.0` pins | `pyproject.toml` | nice, lean | Fix, if `uv lock` accepts the self-extra | S8 |
| A21 | `allot_for_delivery` and `rotate_for_delivery` share their secret set-up and clean-up; `forward` and `connect` share their busy-session bookkeeping | `services/payments.py`, `services/sessions.py` | nice, lean | Fix | S8 |

## Slices

Each slice names the test to write first, the change, and what to check before changing code. Each slice
updates the Progress section below in the same pull request.

### S1: nested JSON replies (A2). Built

- **Tests:** a 40 KB nested body (20,000 levels) added as a case in
`test_a_delivered_reply_keeps_its_bytes_whatever_its_shape`,
`test_an_invalid_payment_challenge_is_refused_before_signing` and
`test_a_json_answer_that_does_not_parse_has_no_data`. All three failed with `RecursionError` before the
fix.
- **Change:** `sdk.py` parses the paid reply with `utils.json_body`, and `reply_body.json_object` is
deleted. `UnicodeDecodeError` is a `ValueError`, so replies that are not text are still `data=None`.
`_challenge` and `_parsed` also catch `RecursionError`. `mcp_server` may not import `utils`
(`tests/structure/test_layers.py`), so `_parsed` keeps its own parse.

### S2: split `services/dispatch.py` by job (refactor, no behavior change)

`dispatch.py` is at exactly 500 lines, so A5's one added line fails the cap.

- **Approach:** split by job, never by line count. Opening and reserving a stream (`open`, `reserve`,
`_discard_opened`) is one job. Writing a job's end (`finish`, `fail`, `close`,
`close_after_error`, `_returned_inline`, `_result_ref`) is another. Choose the seam after reading how
each one uses the shared attempt steps (`_candidates`, `_start_attempt`, `_in_time`,
`_attempt_failed`).
- **Rule:** if neither seam is clean, stop and bring the trade-off back for a decision. Do not add a
helper whose only purpose is to make the file shorter.
- **Test:** the whole suite is green before and after, with no test edited except imports.

### S3: deadlines (A5, A6). Depends on S2

- **A5 test:** a stream with `timeout_s=1` whose first runner fails `not_connected` after the deadline.
The second runner is never called, and the job ends `timeout`. A scratch version of this test recorded
`[('https://r1', 0.997), ('https://r2', 0.001)]`.
- **A5 second test:** a stream whose attempt-row write is what crosses the deadline. `transport.open` is
never called, the attempt ends `refused`, and the job ends `failed` / `timeout`.
- **A5 change:** measure the deadline twice in `open()`'s loop, as `dispatch` does (engine.md rule 6):
`_in_time(job, request, attempts, deadline, None)` before `_start_attempt`, and again with
`written=True` after the row is stored, which ends that row `refused` (`_never_called`) when the write
crossed the deadline. The runner is then never opened. One call before `_start_attempt` is not enough:
it stops a later failover, but once the write crosses the deadline `max(budget, 0.001)` and
`open_grace_s` still open the runner. `claim` stays `None`: a stream is not claimed.
- **A6 tests:**
  - An immediate job whose signer asks for a refresh returns by `timeout_s`.
  - An async job in the same case ends `timeout`, not `runner_error`.
  - Use the loopback net's `on_challenge` hook to delay each step.
- **A6 change:**
  - Bound the whole paid call in `SdkRunnerTransport._call` with `asyncio.timeout(request.timeout_s)`.
  - Move the `except TimeoutError` naming in `open()` (identifying, unknown, connected) into one helper
  that both paths use.
  - Apply the same bound to `reservation.py`.
- **Check first:** engine.md rule 6, and the async backstop text in engine.md that names a transport
which does not keep to `timeout_s`.

### S4: SQLite write lock and the purge (A3, A4, A16, A18 first part)

- **A3 check first:** read D79 and `RELIABILITY.md` for any promise that a purge is all or nothing. None
was found by grep; confirm it by reading.
- **A3 tests:**
  - A purge of 1,200 expired jobs commits per chunk: a write from another connection between chunks
  succeeds.
  - A purge interrupted after its first chunk leaves no job without its child rows.
- **A3 change:** one transaction per 500-job chunk. The expired-results delete and the usage delete each
get their own short transactions, and the usage delete is chunked too.
- **A4 test:** on SQLite, `EXPLAIN QUERY PLAN` for `_match_key`'s query names the new index. On
PostgreSQL (`LPB_TEST_POSTGRES_URL`), assert only that the index exists: PostgreSQL's planner scans a
small table sequentially whatever indexes it has. Assert the plan and the schema, not a timing.
- **A4 change:**
  - Add `Index("lpb_usage_rows_key", allocation_id, manifest_id)` to `schema.py`.
  - Add migration 0023, then run `lpb gen-docs`.
  - Add an upgrade note in `contracts/index.md`. The note says the index is built over the existing
  `lpb_usage_rows`, and that writes to the table wait while the index is built.
- **A16:** add `delete(t.sessions)` to the chunk loop, with a store test that purges a session job and
finds no session row.
- **A18, first part:** `matching.py` imports `rows.chunks`, and `_chunks` is deleted.
- **Not re-measured:** the analysis's 10.6 s purge and 90 s sync, and its 1% unmatched rate, which was an
assumption. The tests above stand in for those figures. They are not repeated as benchmarks.

### S5: cost sync re-projection (A10)

- **Test first:** pin that a pending job is projected again when a new applied row or a match change
arrives. That path goes through the evidence version. Run it before removing anything.
- **Change:** drop `cost_projections.status == "pending"` from `jobs_needing_projection`.
- **Second test:** a sync with no new evidence re-projects no pending job.
- **Check first:**
  - `git log -S` on the clause (#11, `6a267e2d`), and every writer of `evidence_version`.
  - That nothing outside the evidence version changes a pending job's class. Two candidates: the clock
  (the pending-too-long alert counts on its own and changes no class), and usage rows that retention
  removes (D79).

### S6: the HTTP boundary (A8, A9, A14, A15, A18 second part)

- **A8:**
  - **Test:** a mounted app (`Mount("/engine", ...)`) answers 413 for an oversized `/v1/` body.
  - **Change:** match the prefix against the path with `root_path` taken off. Starlette 1.10's
  `get_route_path` does that, but it lives in the private `starlette._utils`. Either apply the same
  rule in `limits.py`, as `http/paging.py` handles `root_path` by hand, or import it and let the new
  test pin its behavior.
- **A9:**
  - **Test:** a wrong `LPB_SECRET_KEY` makes `POST /v1/jobs` a 500 `internal` that is logged.
  - **Change:** decrypt failure and a missing key raise a plain `EngineError`. `NotFound` stays, because
  `services/payment_keys.py` catches it.
  - **Check first:** whether `docs/contracts/` or `check_api_compat.py` name the 400. Write the new
  status in the contract.
- **A14:**
  - **Test:** a token whose `sub` or tenant claim holds a NUL is a 401. The refusal comes before any
  write, so the test needs no PostgreSQL. The PostgreSQL 500 the analysis inferred stays unreproduced.
  - **Change:** validate with `TypeAdapter(StoredText)` in `identity()`.
  - **Check first:** [access.md](../../contracts/access.md)'s rule for ids, which already says no NUL.
- **A15:** test only. An upgrade to the session socket with a clearinghouse admin key on a
public-listener app is refused with 403.
- **A18, second part:** `own_grant_tenant` uses `names_a_grant`, and `_GRANT_ID` is deleted. The
credential checks stay.

### S7: provider records and shared rules (A11, A12, A13, A17). A13 ships in PR 1

- **A11:**
  - **Test:** a grant with an empty or missing currency is a `ProviderError` in every helper.
  - **Change:** one helper reads the currency, and all four places use it.
- **A12:**
  - **Test:** an allowance read loads one actor row. Count the store calls on a fake.
  - **Change:** do not widen `ActorRepo`, because enterprises implement it. Either add an optional
  protocol with a fallback to the current scan, following the `OneKeyPerAllocation` pattern, or pass
  the actor id that `payments.allowance` already holds. Choose whichever leaves `AllowanceReader`
  unchanged.
- **A13:**
  - **Test:** a Unicode orchestrator address with its punycode runner URL keeps `orchestrator_url`.
  - **Change:** delete `_origin` and import `runner_address.origin`.
- **A17:** move the base64url-SHA-256 recipe to `utils.py`, which both layers may import. Existing key
tests (`tests/unit/test_hashed_forms.py`) must pass unchanged, which proves no key changed.

### S8: lean (A19, A20, A21)

- **A19:** one `_checked(field, value)` in `tools.py`. The MCP tests pass unchanged.
- **A20:**
  - **Change:** replace the six repeated packages with `"livepeer-builder[server,postgres,mcp]"` in the
  dev group.
  - **Check:** `uv lock` and a clean `uv sync`, without `--all-extras`, must both succeed. If either
  fails, keep the list and record why in the decision log.
- **A21:**
  - **Payments pair:** one private helper for the set-up and clean-up of the delivery secret. The
  secret's clean-up must stay in a `finally`.
  - **Sessions pair:** one async context manager for marking a session busy.
  - **Test:** the existing tests pass unchanged.

### S9: funding (A7). Dropped

Q2 accepted A7 as debt (T56), so nothing changes in code, and `services/payments.py` needs no split.

### S10: an applied row with no ETH fee (A1). Contract and test only

Q1 keeps today's behavior, so no code changes. The usage parser and `fees_of` stay as they are.

- **Test:** an applied row with `computed_fee_eth: "[error]"` and `computed_fee_usd: "0.25"` gives
`fee_eth = 0`, `fee_usd = 0.25`, and the job ends `observed`. This pins the decided behavior.
- **Contract:** payments.md says it twice, and both sentences take the rule: the Units paragraph ("`fee_eth`
(always present, because signer events require it)") and the attribution table's `fee_eth` row ("Always
present: signer events carry it"). The rule: an applied row that states no ETH fee (`null`, `""`,
`"[error]"`) counts as 0 ETH. The USD side is unchanged: an unpriced row leaves `fee_usd` `null`.
- **Tracker:** T55 is closed by this slice.

## Questions answered

- **Q1 (A1, T55): what does an applied row with no ETH fee cost?** It counts as 0 ETH, and the contract
says so (S10). The other option was to keep the job `pending` until a priced row arrives.
- **Q2 (A7, T56): two callers, one** `operation_ref`**, one allocation.** Accepted and not fixed: it is a
small edge case. T56 records it. The other options were to put the caller into the fund key, or to
refuse the second caller with a 409.

## Gates for every slice

```sh
uv run pytest -n auto
uv run pytest --cov --cov-report=json --cov-report=xml && uv run python scripts/check_coverage.py
uv run diff-cover coverage.xml --compare-branch=origin/releases/m4 --fail-under=90
LPB_TEST_POSTGRES_URL=postgresql+asyncpg://... uv run pytest tests/store -n auto   # S4, S5
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run python scripts/check_docs.py
uv run lpb gen-docs                          # S4 (migration 0023)
uv run python scripts/check_api_compat.py    # S6 (status changes)
uv run lpb smoke
```

## Progress

- [x] **8 December 2026.** Full repository analysis of `releases/m4` (`012a5e64`) by five read-only
  readers, then a second reviewer who re-checked A1 to A20. Not re-run: the 10.6 s and 90 s timings, the
  PostgreSQL 500 in A14, and `uv lock` for A20.
- [x] **8 December 2026, S1 built (A2), not reviewed.** The first commit of PR 1
  (`tasks/m4/runner-call-fixes`, draft #253). The full suite passes (6434 passed, 249 skipped), and ruff, mypy and
  `check_docs` are clean.
- [ ] S2: split `dispatch.py` by job.
- [ ] S3: deadlines (A5, A6).
- [x] **9 December 2026, S4 built (A3, A4, A16, A18), not reviewed.** Draft #256
  (`tasks/m4/cost-sync-fixes`), with migration 0023.
- [x] **9 December 2026, S5 built (A10), not reviewed.** Draft #256.
- [x] **9 December 2026, S6 built (A8, A9, A14, A15, A18), not reviewed.** Draft #254
  (`tasks/m4/http-boundary-fixes`).
- [x] **9 December 2026, S7 built except A13, not reviewed.** A11, A12 and A17 are in draft #255
  (`tasks/m4/provider-cleanup`). A13 is still to do, in PR 1 (#253).
- [x] **9 December 2026, S8 built (A19, A20, A21), not reviewed.** Draft #255.
- [x] **8 December 2026.** Q1 and Q2 answered by John (see the decision log).
- [x] **9 December 2026, S10 built (A1), not reviewed.** Draft #256: the contract text and a test, with no
  code change.

## Decision log

- **8 December 2026: scope is one engine per database.** A second engine on one database is T44.
Source: [engine.md](../../contracts/engine.md) ("No HA").
- **8 December 2026: A1 is a contract question, not a parser bug.** The parser stores `"[error]"` with
no fee on purpose, and the contract says `fee_eth` is always present. A code change would have gone in
`fees_of`; Q1 kept today's behavior, so the parser and `fees_of` stay as they are and only the contract
changes (S10). Source: the second review of the analysis.
- **8 December 2026: A17 is lean only.** The two recipes hash different inputs, so changing one cannot
make the keys disagree. Source: the second review.
- **8 December 2026: split before adding.** `services/dispatch.py` is at the 500-line cap, so S3 starts
from a split by job (S2). `services/payments.py` is at the cap too, but with S9 dropped no slice adds to
it. Source:
`tests/structure/test_taste.py`, and the rule that a needed refactor is named before the feature.
- **8 December 2026: Q1, a missing ETH fee counts as 0.** An applied row that states no ETH fee adds 0
ETH, as it does today, and payments.md says so. No code changes. Source: John.
- **8 December 2026: Q2, A7 is accepted and not fixed.** Two callers who top up one allocation under the
same `operation_ref` get one top-up. It is a small edge case and is left as it is. T56 records it, and
S9 is dropped. Source: John.
- **8 December 2026: A12 does not widen** `ActorRepo`**.** Enterprises implement it. Source:
[extending-the-engine.md](../../design-docs/extending-the-engine.md).
