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
- **Progress:** the engine's half is built (15 December 2026) and waits for Mike's review. M4 ends 18
  December 2026.

## Goal

An enterprise's people sign in to the reference app with the enterprise's own identity provider, and
nobody is issued an engine key. The engine takes the role of each person from one claim of the token, so
an ordinary user can never become an admin through a scope. One identity provider is shown as an example:
it is no policy, and no promise to support every provider.

## Acceptance

From ISS-33.

- [ ] The reference app connects to the alternative enterprise-auth example through the supported access
  contract, without changing shared core source and without requiring its default enrollment flow.
- [ ] Catalog and rate access, and isolation, are verified under that configuration. One reference login
  stays an example.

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
  [upgrade note](../../contracts/index.md#upgrading-to-admin-by-a-role-claim-iss-33), T19 closed. The JWT
  row of `docs/contracts/index.md` that the guide called stale (A7) was already corrected.
- [ ] **Step 3: ChatLPT (in its repository).** Sign-in through the identity provider; a second tenant,
  with a person in it; the access probe, run by hand, with its evidence committed there (D77 points 2 and
  3); and the example write-up: which settings replace the flow, and what any other provider must issue.
- [ ] **Step 4: a token from a real provider.** No test here uses one: they sign their own tokens. The first
  run of a Keycloak that issues the role claim is step 3's, and its result is linked here.
- [ ] **Close-out.** Mike's review; the evidence linked from here and from #47; #51 closed; this plan moved
  to `completed/`.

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
