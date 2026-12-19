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
- **Progress:** **done.** All six slices are merged into `releases/m4`: the error model
  ([#221](https://github.com/NE-Build-Track/livepeer-builder-core/pull/221)), the contract and its checks ([#222](https://github.com/NE-Build-Track/livepeer-builder-core/pull/222)) and paging and `GET /v1/me` ([#223](https://github.com/NE-Build-Track/livepeer-builder-core/pull/223)) on 3 December
  2026; the compatibility check ([#232](https://github.com/NE-Build-Track/livepeer-builder-core/pull/232)), the REST side of the facade contract ([#235](https://github.com/NE-Build-Track/livepeer-builder-core/pull/235)) and the
  session routes ([#227](https://github.com/NE-Build-Track/livepeer-builder-core/pull/227), with ISS-27) on 8 December 2026. The async routes came with ISS-26
  ([#184](https://github.com/NE-Build-Track/livepeer-builder-core/pull/184)). The events feed stays held for ISS-46 (D60), which Q1 of D72 does not wait for.

## Goal

Every REST operation is covered by one written contract and shares the engine's behavior: one error
model with a stable code, the same ownership and access rules, paging that neither skips nor repeats,
and the routes of every execution mode. Contract checks prove it, and the M3 journey keeps working.

## Acceptance

From ISS-29.

- [x] Extend and verify the initial REST contract for all required modes, durable status and results,
  shared errors and ownership rules. `docs/contracts/rest.md` lists every operation with its facade
  call, permission, listener, success answer and problem codes, for immediate, streamed, async and
  persistent jobs; every error answer is an RFC 9457 problem with a stable `code`; lists page with an
  opaque cursor. Shown by `tests/structure/test_rest_coverage.py` (the contract equals both published
  specs and every facade member), `tests/unit/test_access_sweep.py` (401, 403 and another actor's 404
  on every operation), `tests/unit/test_error_description.py`, `tests/unit/test_paging.py`,
  `tests/unit/test_async_http.py`, `tests/unit/test_session_routes.py` and
  `tests/unit/test_session_socket.py`.
- [x] Contract checks show that every REST operation uses shared behavior and that the initial journey
  stays compatible. Closes the remaining I1 scope after ISS-20. The facade contract runs on the real
  engine over REST beside the engine and the FakeEngine (`tests/unit/test_fake_engine_contract.py`,
  `tests/unit/test_rest_side.py`); `tests/unit/test_rest_journey.py` pins the seven outcomes of the M3
  journey; and `scripts/check_api_compat.py` fails CI on a break since the newest release that
  `rest.md` does not list with its decision (`tests/unit/test_api_compat.py`).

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
- [x] **2 December 2026, slice 2: the contract and its checks.** `docs/contracts/rest.md` lists every
  operation (56 across the `both` role and a clearinghouse's two listeners) with its facade call,
  permission, listener, success answer and codes, the facade members with no route, the versioning rule
  and the breaking changes of M4. `tests/structure/test_rest_coverage.py` keeps it equal to both
  published specs and to every facade member. `tests/unit/test_access_sweep.py` sweeps every operation:
  401 with the challenge, 403 `access_denied` for a credential with no permission, 404 for another
  actor's job. `tests/unit/test_rest_journey.py` pins the seven outcomes of the M3 journey. The sweep
  found the two reserved routes answering 501 before the permission; they check it first now, as
  decision 2 of the guide says. The stale routes table in `interfaces-and-http-servers.md` points to
  `rest.md`.
- [x] **2 December 2026, slice 3: paging and `GET /v1/me`.** `GET /v1/jobs`, `GET /v1/costs/projections`
  and an admin's actors lists answer arrays, newest first by `(created_at, id)` (actors by tenant and
  actor); a full page has a `Link: rel="next"` header with an opaque `cursor`, so nothing is skipped or
  repeated, and `before` stays a date filter. A cursor the engine did not write, wrote for another list,
  or that names an item not in the caller's list is 400 `invalid_cursor`. `GET /v1/me` answers the
  caller's `Me` on either half, and `whoami` is on both facades. Shown by `tests/unit/test_paging.py`.
- [x] **2 December 2026, slice 4: the REST side of the facade contract.** The facade contract
  (`tests/unit/test_fake_engine_contract.py`) has a third side: the real engine over REST
  (`tests/unit/rest_client.py`), as the case's actor (a test authenticator), with each problem mapped back
  to the error the facade raises. Every case of the journey, the failures, the repeats, the costs and the
  usage reports passes on all three sides. The cases REST has no form of stay on the two facade sides
  (`facade_side`): the synchronous members and the lifecycle, and a stream's chunk boundaries and in-process
  controls (`complete`, the settle window), which httpx's ASGI transport cannot show and no TCP stream
  promises, and a stream still running: that transport reads the body to its end before the answer starts
  (Cursor, #235). `tests/unit/test_rest_side.py` pins the code table: every code is mapped or named as off the
  actor facade, and each mapped error is described with its code again (REST's own 422 apart).
- [x] **2 December 2026, slice 5: `check_api_compat.py` in CI.** The script compares the generated spec
  with the one at the newest `v*` tag (`git show`) and fails on a removed operation, a removed field of a
  success answer, or a new required request field or parameter, unless `rest.md` lists the break word for
  word under "Upgrading: the breaks the compatibility check allows" with its decision. The 23 breaks since `v0.3.0rc1`
  (D82, D83 and D84's renames, all already on `releases/m4`) are listed. CI runs it after `gen-docs
  --check`. Shown by `tests/unit/test_api_compat.py` (small fixture specs, and the repository's own).
- [x] **2 December 2026, slice 6: the mode routes.** Async jobs (ISS-26: `test_async_http.py`) and
  sessions (ISS-27: `test_session_routes.py`, `test_session_socket.py`) are served and pinned; the
  events feed stays held for ISS-46 (D60).
- [x] **8 December 2026, merged.** Slices 1 to 3 merged into `releases/m4` on 3 December 2026
  ([#221](https://github.com/NE-Build-Track/livepeer-builder-core/pull/221), [#222](https://github.com/NE-Build-Track/livepeer-builder-core/pull/222), [#223](https://github.com/NE-Build-Track/livepeer-builder-core/pull/223)), and slices 4 to 6 on 8 December 2026 ([#235](https://github.com/NE-Build-Track/livepeer-builder-core/pull/235), [#232](https://github.com/NE-Build-Track/livepeer-builder-core/pull/232), and the
  session routes in [#227](https://github.com/NE-Build-Track/livepeer-builder-core/pull/227)).
- [x] **9 December 2026, T25 ([#264](https://github.com/NE-Build-Track/livepeer-builder-core/pull/264)).** `GET /v1/costs/summary` refuses a `start` or `end` with no offset (422
  `validation_failed`), as `before` on `GET /v1/jobs` does (D59); the paging work was where the tracker
  placed it. The published schema is unchanged, so `check_api_compat.py` does not report it; `rest.md`
  lists it under its breaking changes. The facade still reads a time with no offset as UTC, and the REST
  side of the facade contract sends that offset. Every REST consumer already sends one. Shown by
  `tests/unit/test_route_ids.py`.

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
- **2 December 2026, slice 2.** The reserved placeholders (`ReservedEventFeed`, `ReservedSessions`) take
  the engine's final policy from `assemble` and check `events.read` and `jobs.run` before their 501. An
  API-key actor holds no `events.read` by default (`DEFAULT_ACTOR_PERMISSIONS`); whether it should, as a
  JWT actor does, is ISS-46's (D75 point 2), so `GET /v1/events` answers such an actor 403 until then.
  The journey pin follows today's routes, the M3 journey's renamed ones listed in `rest.md`. Source:
  this pull request, for Mike's review.
- **2 December 2026, the open points of Q3 (slice 3), for Mike's review.** The cursor is base64url of
  `{"k": <list>, "v": [<ids>]}`, unsigned: it holds only ids the caller was given, and the store looks the
  named job up in the list's own scope, so it can reach nothing else. Its code is `invalid_cursor`. A
  cursor is `CursorText` (3235 characters: base64url of two stored ids of 200 control characters, which
  JSON writes as `\u00XX`), since an actors cursor names two ids and is never stored, and
  `tests/structure/test_route_params.py` accepts the longest cursor `actor_cursor` emits and rejects one
  character past it. A supplied store is passed
  `after` only for a next page, so one without it lists first pages as before. T38 can now read
  `GET /v1/me` at the clearinghouse in place of `LPB_CLEARINGHOUSE_TENANT_ID`: a change of its own.
- **3 December 2026, the review of slice 1.** A command that may already have been applied answers
  `provider_outcome_unknown` (`payment` / `check`, no `Retry-After`): a grant created but not read back,
  a Batteries write that timed out, and a ledger run that outlasts its budget. A provider that was never
  reached stays `provider_unavailable` (`payment` / `retry`, `Retry-After: 5`). A JWKS outage is
  `identity_unavailable` (`access` / `retry`), not a payment failure. `cursor_mismatch` is `validation` /
  `fix_request` and `runner_list_unread` is `capacity` / `retry`. The published schema declares a specific
  4xx or 5xx with no body as a problem, keeps `GET /readyz` 503 as `EngineHealth`, and lets a streamed
  `POST /v1/jobs` return the runner's body beside the problem. The failure table's `Retry-After` follows
  `recovery`.
- **3 December 2026, the review of slice 2.** `not_found` in the errors introduction is an engine-owned
  id. Onboard names `invalid_request` and `provider_error`. Payment-key rotation names `invalid_request`
  and `provider_rejected`. Discovery's permission is a clearinghouse admin, a tenant admin, or an
  auditor. Key issue and rotate are `operation_conflict` only in `engine.md`. A write that may already
  have left is `provider_outcome_unknown` on those rows.
- **3 December 2026, the next review of slice 2.** Reconciliation names `provider_error` and
  `provider_rejected`, and an unreachable spent read stays 200 with `provider_spent` null. Allocation
  status and revoke name `provider_rejected`. Allot and rotation name `provider_error` for an id the
  records cannot keep. Listing tenants and the wallet name `provider_rejected` and `provider_error`.
  Reconciliation also names `not_found`: no allocation pays for the actor, or the named one never did.
- **9 December 2026, closing.** The guide's definition of done names "the console re-pinned to the
  spec". That is the console repository's change, made with its own release, so it is `[-]` here and
  does not hold ISS-29 open. The acceptance is shown by tests and CI checks, not by a live run, as
  ISS-26's was. Source: this closure, for Mike's review.
