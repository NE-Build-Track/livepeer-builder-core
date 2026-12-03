# ISS-29: REST coverage across the required execution modes

## Status

- **Owners:** Mike decides and reviews; John owns the engine design.
- **Ticket:** ISS-29
  ([Network-Engineering-SPE#43](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/43)).
- **Guide:** [iss-29-rest-coverage.md](../../design-docs/m4-guides/iss-29-rest-coverage.md), with its test
  plan marked as slices land.
- **Decisions:** D72 in [m4-decisions.md](../../design-docs/m4-decisions.md), amended by D83, and the
  guide's amendment of 18 November 2026.
- **Branches:** one pull request per slice, stacked with ISS-27, ISS-28 and ISS-30 in dependency order,
  each based on the one before it. Slice 1, the error model (`tasks/m4/iss-29-problem-details`), follows
  ISS-28's connect-phase split; the contract and coverage test, then paging and `GET /v1/me`, follow it;
  the mode routes come with ISS-27's sessions.
- **Progress:** slice 1 of 6 (the error model) is built.

## Goal

Every REST operation is covered by one written contract and shares the engine's behavior: one error
model with a stable code, the same ownership and access rules, paging that neither skips nor repeats,
and the routes of every execution mode. Contract checks prove it, and the M3 journey keeps working.

## Acceptance

From ISS-29.

- [ ] Extend and verify the initial REST contract for all required modes, durable status and results,
  shared errors and ownership rules.
- [ ] Contract checks show that every REST operation uses shared behavior and that the initial journey
  stays compatible. Closes the remaining I1 scope after ISS-20.

## Progress

- [x] **13 November 2026.** Q1 to Q5 are locked (D72); Q5 replaced by D83 on 18 November.
- [x] **2 December 2026, slice 1: the error model.** Every error answer is an RFC 9457 problem sent as
  `application/problem+json`, with `type`, `title`, `status`, `detail` and a stable `code`
  (`problems.py`, which every adapter answers from). A failed job's problem says its `kind`, `reason`,
  `category` and `recovery` and has `Retry-After` exactly when its recovery is `retry`; an error with no
  job record that says what to do next has `category` and `recovery` too. A 422 lists FastAPI's field
  errors under `errors`; an engine error that never leaves the services is 500 `internal` with none of
  its words; a passed-through provider refusal is `provider_rejected`. The schema declares `ProblemBody`
  on every operation. Shown by `tests/unit/test_error_description.py`.
- [ ] Slice 2: `rest.md`, the coverage test, the access sweep and the journey pin; the stale docs.
- [ ] Slice 3: cursor paging and `GET /v1/me` (`whoami`).
- [ ] Slice 4: the REST side of the facade contract.
- [ ] Slice 5: `check_api_compat.py` in CI.
- [ ] Slice 6: the mode routes, with ISS-27's sessions.

## Decision log

- **13 November 2026, D72.** Q1: ISS-29 does not wait for the events feed. Q2: RFC 9457 problems with a
  stable `code` as an extension member. Q3: an opaque cursor and a `Link` header. Q4: `whoami` is a
  facade member behind `GET /v1/me`. Q5: replaced by D83 (the nested top-up route). Source: Mike.
- **2 December 2026, the open points of Q2 (slice 1), for Mike's review.**
  - `type` is `urn:livepeer-builder:problem:<code>`: an identifier, not an address, so nothing has to be
    served and no host is named. The alternatives were `about:blank` with the code alone, which RFC 9457
    allows but makes `type` say nothing, and a link to these docs, which ties the identifier to where the
    repository lives.
  - The 422's list is `errors`, and its `detail` is a sentence.
  - `title` is fixed per code.
  - `Retry-After` follows `recovery`, as the ISS-28 guide's REST row asks: a failed job asks its caller to
    come back exactly when it is `retry`. A `no_offering` job gains 5 seconds; a job that may have run
    (`unreachable` with the request sent) and a `refused` job that paid or may have run lose theirs.
  - An engine error that reaches a route without a code of its own is 500 `internal`, and is logged with
    its text: the caller reads none of it, since it may name an address.
  - The mapping moved from `errors.py` to its own module, `problems.py`, which `http/` and the MCP
    adapter import. `errors.py` holds the exceptions only.
  - An engine in its `work` role reads a clearinghouse's `detail` or `error`, so the upgrade order is the
    enterprises' engines first.
- **3 December 2026, the review of slice 1.** A command that may already have been applied answers
  `provider_outcome_unknown` (`payment` / `check`, no `Retry-After`): a grant created but not read back,
  a Batteries write that timed out, and a ledger run that outlasts its budget. A provider that was never
  reached stays `provider_unavailable` (`payment` / `retry`, `Retry-After: 5`). A JWKS outage is
  `identity_unavailable` (`access` / `retry`), not a payment failure. `cursor_mismatch` is `validation` /
  `fix_request` and `runner_list_unread` is `capacity` / `retry`. The published schema declares a specific
  4xx or 5xx with no body as a problem, keeps `GET /readyz` 503 as `EngineHealth`, and lets a streamed
  `POST /v1/jobs` return the runner's body beside the problem. The failure table's `Retry-After` follows
  `recovery`.
