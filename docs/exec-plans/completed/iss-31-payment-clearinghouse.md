# ISS-31: the payment clearinghouse

## Status

- **Owners:** Mike decides and reviews. The engine work is built ticket by ticket, one pull request
  each.
- **Ticket:** ISS-31
  ([Network-Engineering-SPE#45](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/45)), amended
  on 18 November 2026. Its work is eight builder-core issues, #162 to #169 (P1 to P8).
- **Guide:** [iss-31-payment-configurations.md](../../design-docs/m4-guides/iss-31-payment-configurations.md).
- **Decisions:** D82 to D87 in [m4-decisions.md](../../design-docs/m4-decisions.md).
- **Branches:** a stack. P1 targets `releases/m4`, and each later ticket targets the branch before it.
  Merges are merge commits, so the stack needs no rebase.
- **Progress:** **done.** ISS-31 closed on 29 November 2026. Every pull request of ISS-31 is merged into
  `releases/m4`: P1 to P8, and the amendment of D87 point 3 of 19 November (a tenant's routes from the
  credential,
  [#185](https://github.com/NE-Build-Track/livepeer-builder-core/pull/185)). The paid proofs were run on
  that code on 26 November 2026, from the runbook in
  [deploy/README.md](../../../deploy/README.md#proof-runbook), with a second enterprise engine and a
  grant's top-up: [the evidence](../../references/evidence/2026-11-26-payment-clearinghouse-proofs.md).
  Two earlier runs stand beside it. The one of
  [23 November](../../references/evidence/2026-11-23-payment-clearinghouse-proofs.md) shows a fixed-price
  job that succeeded and a job of nine payment cycles. The one of
  [19 November](../../references/evidence/2026-11-19-payment-clearinghouse-proofs.md) ran on the signer
  proxy that was withdrawn that day, and its record says which of its proofs still stand.

## Goal

builder-core lets an enterprise app buy network work in two ways. It runs Batteries, the signer and the
wallet itself (self-hosted payments), or it uses a payment clearinghouse that another party runs. A
clearinghouse is an engine in front of Batteries, with a signer beside it that enterprise engines reach
directly. It does payments only and serves many tenants. The enterprise app keeps its own engine, which
runs its jobs, sends them straight to orchestrators and signs their payments at the clearinghouse's
signer.

## Acceptance

From ISS-31 as amended on 18 November 2026. The first item follows Mike's amendment of 19 November: the
enterprise's engine signs at the signer itself.

- [x] A payment clearinghouse serves at least two tenants, one for each enterprise app. Each enterprise
  app runs its jobs in its own engine, as an embedded engine or an engine server. That engine reaches
  the clearinghouse for allotment, allowance and usage, and signs at the clearinghouse's signer. Shown
  on 26 November 2026 with two engine servers, one for each tenant:
  [the evidence](../../references/evidence/2026-11-26-payment-clearinghouse-proofs.md#two-engines-two-tenants).
- [x] One tenant's admin cannot read or change another tenant. The attempt is refused.
  [The evidence](../../references/evidence/2026-11-26-payment-clearinghouse-proofs.md#one-tenant-cannot-reach-another).
- [x] Self-hosted payments still work, as one deployment with one tenant.
  [The evidence](../../references/evidence/2026-11-26-payment-clearinghouse-proofs.md#proof-c-an-engine-in-its-both-role-pays-by-itself).
- [x] The clearinghouse admin onboards a tenant and tops up its grant by hand, on a private listener.
  [The evidence](../../references/evidence/2026-11-26-payment-clearinghouse-proofs.md#before-any-job).
- [x] The arrangement and its limits are documented, and nothing implies an ongoing public service:
  [deploy/README.md](../../../deploy/README.md#limits).

Funded evidence for both configurations is ISS-36, not this plan.

## Progress

- [x] **18 November 2026.** The design is locked (D82 to D86), and the guides and decision log are merged
  ([#173](https://github.com/NE-Build-Track/livepeer-builder-core/pull/173)).
- [x] **18 November 2026.** The open points are settled (D87).
- [x] **P1 (#162).** `per_actor` is the only allocation mode. Merged into `releases/m4` on 20 November
  2026: [#174](https://github.com/NE-Build-Track/livepeer-builder-core/pull/174).
- [x] **P2 (#163).** Rename routes, classes and settings to the domain language. Merged into
  `releases/m4` on 20 November 2026:
  [#177](https://github.com/NE-Build-Track/livepeer-builder-core/pull/177).
- [x] **P3 (#164).** Separate the work routes from the clearinghouse routes. Merged into `releases/m4`
  on 20 November 2026: [#178](https://github.com/NE-Build-Track/livepeer-builder-core/pull/178).
- [x] **P4 (#165).** Tenants at the clearinghouse. Merged into `releases/m4` on 20 November 2026:
  [#179](https://github.com/NE-Build-Track/livepeer-builder-core/pull/179).
- [x] **P5 (#166).** What an enterprise's engine needs from the clearinghouse: each actor's payment key,
  handed over once, the tenant's usage and the runner list. Merged into `releases/m4` on 23 November
  2026: [#180](https://github.com/NE-Build-Track/livepeer-builder-core/pull/180), with
  [#186](https://github.com/NE-Build-Track/livepeer-builder-core/pull/186).
- [x] **P6 (#167).** A public and a private listener. Merged into `releases/m4` on 24 November 2026:
  [#181](https://github.com/NE-Build-Track/livepeer-builder-core/pull/181).
- [x] **P7 (#168).** Remote adapters for the payment ports that reach the clearinghouse, the payment keys
  an enterprise's engine is handed, and `lpb payments check`. Merged into `releases/m4` on 24 November
  2026: [#182](https://github.com/NE-Build-Track/livepeer-builder-core/pull/182).
- [x] **P8 (#169).** The engine's role setting, and the two Compose projects that prove it. Merged into
  `releases/m4` on 24 November 2026:
  [#183](https://github.com/NE-Build-Track/livepeer-builder-core/pull/183).
- [x] **A tenant's routes from the credential (#165, #166; D87 point 3 as amended on 19 November 2026).**
  Merged into `releases/m4` on 24 November 2026:
  [#185](https://github.com/NE-Build-Track/livepeer-builder-core/pull/185).
- [x] **26 November 2026.** The paid proofs run on `releases/m4` with all of the above merged:
  [the evidence](../../references/evidence/2026-11-26-payment-clearinghouse-proofs.md). Merged into
  `releases/m4` on 29 November 2026: [#198](https://github.com/NE-Build-Track/livepeer-builder-core/pull/198).

Each pull request ticks its own line here in the same change.

## Decision log

- **18 November 2026, D82.** The second payment configuration is a payment clearinghouse. It replaces
  D74, which is not built. `per_actor` is the only allocation mode. Source: Mike.
- **18 November 2026, D83.** A tenant and its grant share one id. The API says tenant, with the grant
  nested under it. Names follow the domain language. Source: Mike.
- **18 November 2026, D84.** The engine splits at its five payment ports into a work half and a
  clearinghouse half, and stays one program with a role setting. The clearinghouse has a public and a
  private listener. Source: Mike.
- **18 November 2026, D85.** Batteries and the signer are reachable only by the clearinghouse's engine.
  The clearinghouse accepts keys only in the first version. Source: Mike. Point 1 was amended on 19
  November (below).
- **18 November 2026, D86.** The console runs twice at a clearinghouse, top-up is manual, and the work is
  inside M4. Source: Mike.
- **18 November 2026, D87.** The open points are settled: a payment key for each actor, the
  clearinghouse's runner list by default, the eight route paths, the Compose projects in `deploy/`,
  `lpb payments check` kept, the realm's role mapping, and how a clearinghouse failure is classified.
  Source: Mike. Points 1 and 3 were amended on 19 and 23 November (below).
- **18 November 2026.** The sample enterprise apps and the console break when they next move their pin.
  That is accepted, and they are fixed after this work lands (#116). Source: Mike.
- **18 November 2026, P4.** A record written before a tenant's id was its grant's id is not re-keyed:
  #165 rewrites no row. An existing allocation stays on the grant its record names, and nothing new is
  allotted to a tenant whose id is not a grant's id. Whether to re-key existing deployments is open.
  Source: Mike (not to rewrite rows in #165); the rest follows from it.
- **19 November 2026, D87 point 3 amended.** The payments path is the signer's two paths at the root of a
  clearinghouse's public listener, `POST /sign-orchestrator-info` and `POST /generate-live-payment`, each
  called with a payment key. The gateway SDK drops any path in a signer address, so
  `POST /v1/clearinghouse/payments` could not be reached by it unmodified. Source: Mike. Replaced the
  same day (next entry).
- **19 November 2026, D85 point 1 and D87 points 1 and 3 amended.** After review of #180, the
  clearinghouse has no signer proxy and issues no second key. Allotment and rotation at the clearinghouse
  hand the allocation's own Batteries key to the enterprise's engine once, the clearinghouse keeps no
  allocation key, and the enterprise's engine signs at the published signer itself. The signer is
  reachable by enterprise engines and keeps its Batteries authorization webhook configured, which is now
  the only check at signing. There is no payments route. This replaces the same day's earlier amendment
  of D87 point 3. Source: Mike.
- **19 November 2026, P6.** Two listeners are a deployment's choice until the role setting (#169): with
  `LPB_HTTP_PRIVATE_PORT` unset one listener serves everything, so self-hosted payments is unchanged.
  The private listener takes a clearinghouse admin credential only, as the guide's routes say ("for a
  `clearinghouse_admin` only"): a tenant's admin is refused there. The wallet report converts nothing
  and computes no margin. "Unspent" is each grant's total less what its allocations spent, summed for
  each currency over every grant; the deposit and reserve are Batteries' own on-chain listener's, which
  a deployment must turn on; "ready" is the signer's identity call. Source: D82, D84 and the guide; where
  they are silent the stricter or the plainer reading was built, for Mike's review.
- **19 November 2026, P7, first part.** Everything of #168 that does not depend on the payments route
  is built, and signing is left as one seam. Where the guide is silent: the port names an allocation
  and the routes an actor, so an allocation manager may be asked for one actor (`AllocationsByActor`),
  with no member of the port changed; the engine's idempotency key is the route's `operation_ref`; a
  payment key whose answer was lost is put right by a rotation; the tenant's id is a third setting,
  `LPB_CLEARINGHOUSE_TENANT_ID`, until `GET /v1/me` exists; the allowance is read through
  `GET /v1/allowance`, since the allocation route answers no amounts (T36); and `lpb payments check`
  asks the signer `GET /sign-orchestrator-info`, whose 405 says the route is there. Source: D84, D87 and
  the guide's "The remote adapters: each port and its route"; the rest for Mike's review.
- **19 November 2026, P7, second part.** Mike decided the two points the first part left. (1) D87
  point 3 is amended: a clearinghouse serves the signer's two paths at its root, so an enterprise's
  engine signs with the unmodified SDK's transport pointed at the clearinghouse, with the actor's payment
  key, and `LPB_CLEARINGHOUSE_URL` is a scheme, a host and a port. (2) The allocation route answers the
  allocation's amounts, and the remote adapters read the allowance there (T36, closed). Built where
  those are silent: a trailing slash on the address is taken off; the route's `allowance` is `null`
  when the provider cannot be read, and the record is still answered; only the clearinghouse's own 503
  with `signer_not_reached` is read as "nothing was sent", and a self-hosted engine reads no code (T39,
  closed); an engine that uses a clearinghouse serves neither the signer's two paths nor a wallet
  report; an allocation an actor no longer holds still cannot be read through a clearinghouse (T40).
  Source: Mike (the two decisions, as dated notes on #168); the rest for his review.
- **19 November 2026, P8.** The role is the one switch: `LPB_ROLE=work` selects the remote adapters,
  and the three clearinghouse settings say which clearinghouse. So those settings without
  `LPB_ROLE=work` are refused at startup, where #168 let them select the adapters by themselves; nothing
  released used them. Built where the guide is silent: `GET /v1/offerings` and `/v1/keys` are work
  routes, so a clearinghouse serves neither; `/livez` and `/readyz` are served in every role, and
  `/readyz` names the role; an engine in its `clearinghouse` role also needs a signer, Batteries and the
  grants credential, judged on the parts it runs with, and refuses to run a job for an embedding caller
  too; an engine in its `work` role may still have a private listener; one committed schema documents
  the three roles, each route tagged with its half. The two Compose projects publish the public
  listener without the guide's proxy (T43), and the enterprise project allots through the embedded
  API, because an engine server in its `work` role serves no route that allots (T41). Source: D84, D87
  and the guide's table of roles; the rest for Mike's review.
- **19 November 2026, a tenant's routes from the credential.** Mike accepted the reviewer's comment on
  #175 and amended D87 point 3: on the public listener a tenant's routes name no tenant and take it from
  a tenant admin's or an auditor's credential; the clearinghouse admin names the tenant, at the paths
  under `/v1/clearinghouse/tenants/{tenant_id}`, on the private listener; one listener serves both. One
  rule holds on every listener, so the policy's check of a tenant in a path has nothing left to refuse
  at the routes; it still guards the embedded API and a body under `/v1/keys`. Both forms call the same
  service, and no service rule changed. The remote adapters and `lpb payments check` call the paths that
  name no tenant, with the tenant admin key, and `LPB_CLEARINGHOUSE_TENANT_ID` stays (T38). Built where
  the decision is silent: an actor or a service credential is refused on both forms, as the policy
  refused it before; an auditor still reads the tenant's keys; the runner list is a group of its own,
  served on every listener as before; the adapters refuse a command about another tenant than
  `LPB_CLEARINGHOUSE_TENANT_ID` before anything is sent, with the `ProviderError` 403 the
  clearinghouse's own refusal was; `lpb payments check` names `LPB_CLEARINGHOUSE_TOKEN` for a 403, and
  `LPB_CLEARINGHOUSE_TENANT_ID` when the key's grant is another tenant's; two of the new paths had been
  retired, `/v1/clearinghouse/keys` (an engine's own keys until #164) and `GET /v1/clearinghouse/actors`
  (the actor list with the tenant in its query until #165), and now serve a tenant's own; the
  published schema tags a tenant's own routes `public listener`. Source: Mike (the decision, as dated
  notes on #165 and #166); the rest for his review.
- **23 November 2026, D87 point 1.** A resumed allotment or rotation hands the key over whenever
  Batteries returns it again: Batteries replays the original success, the secret included, for a
  matching idempotency key, and never expires it. A repeat of a finished command answers without the key
  (`replayed`), and a lost key is then replaced by a rotation. Source: Mike, after review of #186.
- **23 November 2026, P5.** An allotment or a payment key rotation left unfinished is resumed only by
  the kind of command that began it, the one that stores the key or the one that hands it over. A resume
  by the other kind is refused before any provider call (409 `operation_conflict`), and the record stays
  resumable by the first. Source: Mike, after review of #180.
- **23 November 2026, P5.** The unreleased migration that created `lpb_payment_keys` is deleted, not
  dropped by a later migration. A database that ran this stack before is recreated. Source: Mike.
- **23 November 2026, P5.** [#186](https://github.com/NE-Build-Track/livepeer-builder-core/pull/186),
  John's code change for the amendment of 19 November, is merged into P5's branch. The hand-written
  documents and the comments in code follow it in one sweep.
- **23 November 2026, P6.** Neither listener carries a signer path: a clearinghouse serves none (#167,
  as Mike amended it on 19 November 2026). Every listener's app keeps each allocation's key with the
  engine (`deliver_allocation_keys=False`), on one listener or two: there is no role setting yet, and
  the engine behind a listener runs jobs. Handing keys to the caller is the `clearinghouse` role's
  (#169). Source: the amended ticket; the `False` on both listeners is for Mike's review.
- **23 November 2026, P6.** Cancelling `serve()` with two listeners is a forced exit, as a listener
  that ended by itself is: both hang up on their open connections, and the task ends with its
  cancellation. A first SIGINT or SIGTERM still ends them in order. Source: Mike, after review of #181.
- **23 November 2026, P6.** The wallet report's unspent grants are exact. A grant counts as its
  unallocated balance and what each of its allocations still holds, an overdrawn allocation as nothing.
  `TenantGrant` gains the required field `allocated_unspent` for it. This replaces "each grant's total
  less what its allocations spent" in the entry of 19 November, which read too low when an allocation
  was overdrawn and the grant had a balance left to allot. Source: Mike, after review of #181.
- **23 November 2026, P7, carried forward.** The direct-signer design is merged into P7's branch, and
  what the two entries of 19 November built on the withdrawn design is taken out: signing through the
  clearinghouse, the reading of `signer_not_reached`, the `lpp_` key and its resolver. An enterprise's
  engine now signs at `LPB_SIGNER_URL`, the clearinghouse's published signer, which is set beside the
  clearinghouse settings and no longer refused there; the remote `AllocationManager` returns the key an
  allotment or a rotation hands over, and the engine's ordinary commands store it in its own secret
  store; `CredentialResolver` is the engine's own. Built where the amended decisions are silent, for
  Mike's review: an answer without a key is a refusal at the engine and saves no actor; a lost rotation
  is replaced by a rotation under a new reference, and a lost allotment, of which the engine has no
  record, by a revoke at the clearinghouse and a new allotment; an allotment's reference at the
  clearinghouse folds in the admin's `operation_ref`, so that second allotment is a new command there;
  `revoke_key` reads the allocation and replaces the key only when the allocation still holds it; a
  rotation the engine resumes after it stored the key finishes from its own copy; the clearinghouse's
  address stays a scheme, a host and a port; and `lpb payments check` probes the signer at
  `LPB_SIGNER_URL`, beside the clearinghouse. Source: Mike's amendments of 19 and 23 November 2026 (D85
  point 1, D87 points 1 and 3) and #168 as amended.
- **23 November 2026, P7.** When two rotations of one actor overlap at a clearinghouse, the
  clearinghouse's order decides which key the engine keeps. Source: Mike, after review of #182. Built:
  the optional protocol `OneKeyPerAllocation` on the allocation manager; an overtaken rotation asks
  which key the allocation takes and keeps its own while it is that one; no rotation is made to end a
  key, and the remote `revoke_key` refuses the key an allocation holds; a resume reads its key back from
  the engine's store. The stale window of an engine that uses a clearinghouse is six timeouts of a
  call, for the three calls of an overtaken rotation, and the default timeout is 20 seconds so that the
  defaults meet it. This replaces what the entry above says of `revoke_key`.
- **23 November 2026, P8, carried forward.** The direct-signer design is merged into P8's branch, and
  the role follows it. Only an engine in its `clearinghouse` role hands allocation keys over, on both
  of its listeners; an engine in its `both` role keeps them, on one listener or two; one function
  decides (`delivers_allocation_keys`). Built where the amended decisions are silent, for Mike's
  review: a clearinghouse needs no `LPB_SECRET_KEY`, since it stores no allocation's key; it is given
  no transport that could pay, only the signer's identity call for its wallet report; no role is
  refused at startup for a missing `LPB_SIGNER_URL`, and `lpb payments check` fails for it and says
  what follows in each role; the wallet report and a clearinghouse's own check read the signer where
  the clearinghouse's engine reaches it, never at its published address; the `clearinghouse` role's
  schema is published as a second generated file, which closes T48; and the clearinghouse project
  publishes the signer through a TCP relay of its one port, because the signer shares Batteries'
  network namespace and nothing of Batteries is published. The paid proofs of 19 November through a
  clearinghouse ran on the withdrawn signer proxy and are to be run again from the rewritten runbook;
  the proof of the `both` role stands. Source: #169 as amended on 19 November 2026, D84 point 2, D85
  point 1 and D87 point 1.
- **23 November 2026, P8, the paid proofs.** Proofs (a) and (b) were run again from the runbook, on the
  direct-signer path, from new volumes: an allotment from the enterprise's engine left the key in its
  store and none at the clearinghouse; a fixed-price image job, a refused fixed-price job and three jobs
  priced by the second were signed at the published signer and accounted to tenant one alone; an actor
  with an empty allocation was refused by the signer with nothing signed. $0.021248 was charged. The run found that the
  runbook's helper for the private listener recreated the clearinghouse's engine once the enterprise
  project had rebuilt the shared image; the helper now runs with `--no-deps`. The proof of the `both`
  role was not run again.
  [The evidence](../../references/evidence/2026-11-23-payment-clearinghouse-proofs.md).
- **23 November 2026, a tenant's routes from the credential, carried forward.** The direct-signer
  design and the roles are merged into this change's branch, and the two forms of a tenant's routes
  follow them. An allotment and a rotation hand the allocation's key over in both forms on an engine in
  its `clearinghouse` role: to the tenant's admin at the path that names no tenant, and to the
  clearinghouse admin at the path that names the tenant, since that engine stores no key and an answer
  without it would leave the key with nobody. In the `both` role both forms store the key and answer
  none. The listener table says which groups allot (`allots`), and each of them is handed
  `deliver_allocation_keys`. The `clearinghouse` role's published schema is its two listeners' put
  together, because neither serves every route of the role now. The signer's two paths are no group of
  the table. D87 point 3 is one text for both of Mike's amendments of 19 November. Source: Mike's
  amendments (D85 point 1, D87 points 1 and 3); what the decisions are silent on is for his review.
- **23 November 2026, a tenant's routes from the credential: whose key the engine holds.** The four
  review threads of #185 are one finding. With no tenant in a path the clearinghouse no longer compares
  the tenant an engine means with the key it sends, and the engine compared only the id a caller passes
  with `LPB_CLEARINGHOUSE_TENANT_ID`. A key of another tenant was answered for that tenant: the engine
  allotted from its grant, stored the keys of its allocations, answered a revoke of its own actor as
  done without revoking anything, and synced its usage as its own costs. Built: every request of the remote
  adapters goes through `TenantWire`. It reads the key's grant before the first request of a process,
  and another tenant than the setting's is a refusal (403) of whatever was asked, with nothing sent; it
  reads the tenant every answer states, and another tenant after a command is a `ProviderError` with
  the answer's 2xx, as #182 chose for a command applied to another allocation, with nothing saved and a
  handed key dropped. The discovery reader asked the same question before it read the clearinghouse's
  runner list, until 24 November (below). The read is made at the first request and not at start, so an engine still starts with
  its clearinghouse unreachable. `lpb payments check` fails the grant probe and the usage probe for
  such a key. Source: the review of #185; the choices are for Mike's review.
- **24 November 2026, a tenant's routes from the credential: the runner list and a command under way.**
  Two points of John's review of `7bde160`, both accepted by Mike. (1) The discovery reader no longer
  asks whose key it carries: the runner list is the same for every tenant, so a wrong key withheld
  nothing but the catalog, and each first refresh spent a grant read inside its deadline. The reader
  sends the key and reads no grant. (2) A command confirmed the key before each of its calls, so one
  that was under way when another request was answered for another tenant went on as soon as a third
  request had read the grant again: a top-up sent its payment. A command now goes by a count of such
  answers taken when it was made ready, compares it before each call, and stops for good when it has
  moved: a refusal (403, the reference freed) before it sent a write, an unknown outcome
  (`ProviderOutcomeUnknown`, the reference kept) after one. It reads no grant inside its record's
  budget. Source: the review of #185.
- **23 November 2026, a tenant's routes from the credential: the tenant read and the ledger's budget.**
  The second review of #185 found that the read of the key's grant, made inside the first command of a
  process, was a fourth clearinghouse call in a budget sized for three: a first top-up wrote at its
  third call, and an overtaken first rotation was cut short at the read that decides which key the
  engine keeps. Built: the payments service asks the allocation manager to be ready before it begins a
  command's record (the optional protocol `ReadyBeforeCommands`, which the remote manager has and
  Batteries' client does not), so the read is made before the ledger's clock starts and before the
  reference is claimed. A wrong tenant or an unreachable clearinghouse there leaves no record. The
  six-timeouts rule, its three-call argument and the 20-second default stand as Mike confirmed them;
  `config.py` is not touched. Built where the finding is silent: the repeat of a finished command is
  made ready too, so in a process that has not yet read the grant it costs one read and fails while the
  clearinghouse is unreachable; a manager called through the port alone still reads the grant itself.
  Source: the review of #185; the choices are for Mike's review.
- **23 November 2026, a tenant's routes from the credential, the runbook.** The paid proofs of 23
  November were run on P8's branch, where a tenant's admin called the paths that name its tenant on the
  public listener, and the evidence records those paths. Here every command of the runbook uses the
  form its listener serves: a tenant's own routes on the public listener, and the paths that name a
  tenant on the private one, with `--no-deps` on the private listener's curl as before. The rewritten
  commands follow the routes the unit tests pin and have not been run against a stack. Whether the
  proofs are run once more on these paths is for Mike.
- **26 November 2026, the paid proofs on `releases/m4`.** Mike asked for the runbook to be run once more
  with everything merged, without the image job. It ran at `4a5ceba`, from new volumes, for $0.001110:
  a clearinghouse with two tenants and an enterprise engine for each, where each engine allotted its
  own actor, signed its own job at the published signer and was accounted to its own tenant alone; a
  tenant's routes in both forms, where no read and no write of one tenant's admin reached the other;
  a grant topped up by hand on the private listener; an empty allocation refused by the signer; and an
  engine in its `both` role that paid for a job by itself and reconciled as balanced. Not shown on this
  commit: a job of more than one payment cycle and a fixed-price job that succeeds, because no chat
  runner was listed and the image was left out. The run of 23 November is the record of both. The
  runbook gains the grant's top-up and the second enterprise engine.
  [The evidence](../../references/evidence/2026-11-26-payment-clearinghouse-proofs.md).
