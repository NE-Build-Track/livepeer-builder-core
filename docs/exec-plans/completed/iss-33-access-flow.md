# ISS-33: company sign-in in the reference app, and admin by a role claim

## Status

- **Owners:** Mike decides, builds and reviews.
- **Ticket:** ISS-33
  ([Network-Engineering-SPE#47](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/47)).
- **Guide:** [iss-33-access-flow-replacement.md](../../design-docs/m4-guides/iss-33-access-flow-replacement.md).
  Its "Questions locked" and its amendments of 18 November and 15 December 2026 win over the proposal
  above them.
- **Decisions:** D77 (points 2 to 4), D83 and D87 (point 6) in
  [m4-decisions.md](../../design-docs/m4-decisions.md), and this plan's decision log.
- **Two halves, two repositories.** The engine's half is here, on `tasks/mz/iss-33-role-claim`. ChatLPT's
  half is in `NE-Build-Track/chatlpt-sample-enterprise-app` and is built separately.
- **Progress:** done. Both halves merged on 16 December 2026, the engine's in
  [#296](https://github.com/NE-Build-Track/livepeer-builder-core/pull/296) and ChatLPT's in
  [chatlpt-sample-enterprise-app#28](https://github.com/NE-Build-Track/chatlpt-sample-enterprise-app/pull/28),
  and Mike closed the ticket the same day with its evidence. ChatLPT's access check passed 31 of 31 against
  a local Keycloak on 16 December, and again on 20 December 2026 with `v0.4.0` (step 3).
- **Follow-up:** step 4 is open. No real provider has issued the role claim yet: ChatLPT's realm maps none
  and ChatLPT leaves `LPB_JWT_ROLE_CLAIM` unset, because its admins stay its own (ChatLPT's D43). The dev
  stack's Keycloak overlay leaves it unset too. Only tests that sign their own tokens show the claim.

## Goal

An enterprise's people sign in to the reference app with the enterprise's own identity provider, and
nobody is issued an engine key. The engine takes the role of each person from one claim of the token, so
an ordinary user can never become an admin through a scope. One identity provider is shown as an example:
it is no policy, and no promise to support every provider.

## Acceptance

From ISS-33.

- [x] The reference app connects to the alternative enterprise-auth example through the supported access
  contract, without changing shared core source and without requiring its default enrollment flow:
  ChatLPT's company sign-in (step 3), with `LPB_AUTH=jwt` alone and its own enrollment off.
- [x] Catalog and rate access, and isolation, are verified under that configuration. One reference login
  stays an example. Under it a person sees the chat app and its price, and only their own conversations,
  and a person of another tenant gets nothing: 29 of 29 checks, then 31 of 31 twice (the evidence in step
  3). ChatLPT's guide calls it an example, not a policy.

From D77 point 4, the engine's half.

- [x] An admin by token comes from a dedicated claim, and the admin scope settings and the denylist are
  gone (T19): `tests/unit/test_jwt.py`, `tests/unit/test_jwt_service.py`.
- [x] A tenant admin by token is confined to its own tenant: `tests/unit/test_jwt_role_sweep.py`.

## Progress

- [x] **12 and 13 November 2026.** Q1 to Q4 are locked (D77).
- [x] **18 November 2026.** The guide is amended for the payment clearinghouse: the second application is a
  second tenant, and the role claim takes the kinds of D83.
- [x] **15 December 2026, step 1: the role claim.** `LPB_JWT_ROLE_CLAIM` names the claim. Its value is
  `clearinghouse_admin`, `tenant_admin` or `auditor`; without it a token is an actor's.
  `LPB_JWT_ADMIN_SCOPE`, `LPB_JWT_ADMIN_READ_SCOPE` and the denylist are removed. `DefaultPolicy` needed no
  change: it asks the kind. The sweep reads the route table and asks every route that names a tenant or a
  job with another tenant's token.
- [x] **15 December 2026, step 2: the documents.** [access.md](../../contracts/access.md#the-role-claim),
  the two client shapes of #51 ([access.md](../../contracts/access.md#the-two-clients-of-mode-a)),
  [RELIABILITY.md](../../RELIABILITY.md#configuration), the
  [upgrade note](https://github.com/NE-Build-Track/livepeer-builder-core/blob/v0.4.2/docs/contracts/index.md#upgrading-to-admin-by-a-role-claim-iss-33), T19 closed. The JWT
  row of `docs/contracts/index.md` that the guide called stale (A7) was already corrected.
- [x] **Step 3: ChatLPT (in its repository).** Sign-in through the identity provider; a second tenant,
  with a person in it; the access probe, run by hand, with its evidence committed there (D77 points 2 and
  3); and the example write-up: which settings replace the flow, and what any other provider must issue.
  **16 December 2026:**
  [chatlpt-sample-enterprise-app#28](https://github.com/NE-Build-Track/chatlpt-sample-enterprise-app/pull/28)
  merged. People sign in at a local Keycloak, and `dave`, of a second tenant (`rival`), gets no account. The
  write-up is ChatLPT's
  [enterprise-sign-in.md](https://github.com/NE-Build-Track/chatlpt-sample-enterprise-app/blob/main/docs/guides/enterprise-sign-in.md),
  with a section on what any other issuer must issue. `scripts/verify_access.py`, run by hand, wrote the
  evidence, and every check passed:
  - 29 of 29 on 16 December 2026:
    [evidence](https://github.com/NE-Build-Track/chatlpt-sample-enterprise-app/blob/main/docs/references/evidence/2026-12-16-company-sign-in.md).
  - 31 of 31 the same day, rebased on ISS-34:
    [evidence](https://github.com/NE-Build-Track/chatlpt-sample-enterprise-app/blob/main/docs/references/evidence/2026-12-16-company-sign-in-on-iss-34.md).
  - 31 of 31 on 20 December 2026, on ChatLPT's `main` with `v0.4.0`:
    [evidence](https://github.com/NE-Build-Track/chatlpt-sample-enterprise-app/blob/main/docs/references/evidence/2026-12-20-company-sign-in.md).
- [ ] **Step 4: a token from a real provider.** No test here uses one: they sign their own tokens. The first
  run of a Keycloak that issues the role claim is step 3's, and its result is linked here.
  **20 December 2026: not done.** Step 3's runs used a real Keycloak, but its tokens carry no role claim:
  ChatLPT's realm maps none and ChatLPT leaves `LPB_JWT_ROLE_CLAIM` unset (ChatLPT's D43), and in every run
  alice is no admin by signing in. The dev stack's Keycloak overlay leaves the claim unset too
  ([its README](../../../deploy/dev-stack/keycloak/README.md#notes)). A run in which a real provider issues
  the claim is still to do.
- [x] **20 December 2026, close-out.** Mike merged both halves and closed #47 on 16 December 2026, with an
  evidence comment that links ChatLPT's evidence; ChatLPT's half is its D43, which Mike accepted that day.
  [#51](https://github.com/NE-Build-Track/livepeer-builder-core/issues/51) closed on 17 December 2026. This
  plan is in `completed/`, with step 4 open (Status).

## Decision log

- **15 December 2026, the reference app is ChatLPT.** The guide names the builder console, which is being
  archived. ChatLPT (`NE-Build-Track/chatlpt-sample-enterprise-app`) takes its place, and no console work is
  done. Source: Mike.
- **15 December 2026, a role the engine does not know refuses the token (401).** Proposed while building,
  for Mike's review. Only a token with no such claim is an ordinary actor's. An unknown word, `actor`, an
  empty text, `null` and a list are refused. Read as an actor's, a token with a mistyped role would
  register an operator as an actor, and nothing would say why its admin commands are refused.
- **15 December 2026, a list is refused even with one role in it.** Proposed while building, for Mike's
  review. D77 gives the claim one value, and a list raises which of two roles wins. The cost: a provider
  that can only send lists (Entra's `roles`) needs a claim of its own for this one.
- **15 December 2026, a removed variable stops the engine.** Proposed while building, for Mike's review.
  The variables renamed in #163 are ignored, and there a required setting stops an engine whose tokens
  would change meaning. The role claim is optional, so nothing else would stop an engine that still names
  an admin scope, and its operators would become ordinary actors. With `jwt` in `LPB_AUTH`,
  `EngineSettings.from_env` refuses either variable by name. Without `jwt` both are ignored, as they were.
- **16 December 2026, the role claim is a claim of its own** (John, #296 review). With
  `LPB_JWT_ROLE_CLAIM=scope`, a token whose one scope was `clearinghouse_admin` was an admin of every tenant. The
  engine now refuses `scope`, `scp` and every claim it reads for something else, the display name among them, since
  a person can often choose theirs.
