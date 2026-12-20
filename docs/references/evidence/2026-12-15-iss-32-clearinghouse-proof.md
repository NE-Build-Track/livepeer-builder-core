# Runtime evidence: ISS-32's paid clearinghouse proof on the candidate `v0.3.0rc3`, 15 December 2026

ISS-32's slice 6 ([exec plan](../../exec-plans/completed/iss-32-embedding-and-extensions.md)): an engine
server in its `work` role, built from the candidate tag, pays one job through a payment clearinghouse
built from the same tag. It is ISS-32's amended acceptance, "at least one of them pays through a payment
clearinghouse", on the candidate. The payer is the stock engine server of `deploy/enterprise`, not
`examples/service`.

The run followed steps 0 to 4 of the proof runbook in
[deploy/README.md](../../../deploy/README.md#proof-runbook) with one tenant, as the exec plan sets out, on
one host, from new volumes, from 01:22 to 01:25 UTC on 15 December 2026 (14 December in US Eastern time).
Steps 5 to 8 (a live job, an empty allocation, a second tenant's job, an engine in its `both` role) were
not run: the proofs of [26 November](2026-11-26-payment-clearinghouse-proofs.md) show them on `4a5ceba`.

| Component | Identity |
| --- | --- |
| Engine | `v0.3.0rc3` at `c180610`, from a clone at the tag with a clean tree. Both engines answered `lpb --version` and `/readyz` with `0.3.0rc3` |
| Clearinghouse | `deploy/clearinghouse` at the tag: the engine in its `clearinghouse` role with two listeners, Batteries `3ce0471` with its on-chain listener on, node signer and discovery `7fafb26`, and the relay that publishes the signer. Discovery listed one discovery source, which lists the `text-to-image` runner |
| Enterprise | `deploy/enterprise` at the tag: the engine in its `work` role, as tenant one. No Batteries and no signer |
| Network | real orchestrators on Arbitrum One, and one funded wallet. The dev stack signs with the same wallet; its signer was stopped before the clearinghouse started and started again after the run |
| Spend | $0.040127 charged to one allocation: two image requests at $0.020063 each, the first refused by the runner |

Dollar amounts on this page are rounded to six decimal places, each on its own. One request cost
$0.020063430140779057, shown as $0.020063, so two cost $0.040126860281558114, shown as $0.040127.

No address, credential or tenant id is recorded here. Every access credential stayed in a git-ignored
file, the wallet's files were mounted read-only and never copied, and no allocation's key was printed or
kept by a command.

Step 0 removed five exited containers, three volumes and three networks under the projects' default names.
The volumes were created on 19 November 2026; their contents were not inspected. Nothing named
`lpb-pincheck` was touched.

## Before the job

| Check | Result | Seen |
| --- | --- | --- |
| The clearinghouse project's services and published ports | pass | Batteries healthy; the signer, the relay, discovery and the engine up; two ports on the host's loopback, the engine's public listener and the signer, and no other |
| `lpb payments check` on the clearinghouse | pass | role `clearinghouse`; three probes ok: the signer (405), Batteries (200), the grants credential (200); exit 0 |
| A job route and a signer path on the clearinghouse's engine | pass | `POST /v1/jobs` is 404, and `POST /sign-orchestrator-info` is 404 |
| The published signer | pass | `GET /sign-orchestrator-info` at the published address answered 405, and its own readiness port, published nowhere, answered 200 |
| The wallet report, on the private listener | pass | one escrow account on chain 42161 with a deposit and a reserve; `signer.ready` true |
| One tenant onboarded on the private listener, $0.10 | pass | `total` 0.1, `unallocated` 0.1, `spent` 0 |
| The clearinghouse admin's key on the public listener's tenant list | pass | 404 |
| `lpb payments check` on the enterprise's engine | pass | role `work`; four probes ok: the grant (200), the usage (200), the signer at the published address (405), the runner list (200); its tenant is set; exit 0 |
| A clearinghouse route on the enterprise's engine | pass | 404 |
| The enterprise's engine reads offerings from the clearinghouse's runner list | pass | 22 offerings; `text-to-image` at a fixed $0.02, not stale |
| The enterprise allots its actor through `allot.py`, $0.05 | pass | `active`, the key kept by `secret_store`; tenant one's `unallocated` fell to 0.05 |
| **Where the key is** | pass | the enterprise's store holds 1 secret and its record says `secret_store`; the clearinghouse's store holds 0 and its record says `work_engine`. The read of the allocation at the clearinghouse carries no key |
| The runner's model, from `GET /v1/runners` | pass | `black-forest-labs/FLUX.2-klein-4B`, mode `single-shot` |

## The paid job

Each request was a fixed job by tenant one's actor on the enterprise's engine: `text-to-image` at
`/v1/images/generations`, with `max_attempts` 1 so a job pays at most once. The body, with the runner's
model as above, was:

```json
{"model": "black-forest-labs/FLUX.2-klein-4B", "prompt": "…", "n": 1, "size": "512x512"}
```

The enterprise's engine signed each payment at the published signer with the key it stored at allotment.
The clearinghouse's engine serves no signer path, so nothing else could have signed them.

| Request | Ran | Result | Payment | Cost after sync |
| --- | --- | --- | --- | --- |
| First | 1.7 s | `failed`, `runner_rejected`: the runner answered 400 | sent; 1 payment row | $0.020063, `observed`, not billable |
| The one resubmit | 36.3 s | `succeeded`: a 512 x 512 PNG | sent; 1 payment row | $0.020063, `observed`, billable |

## After the job

| Check | Result | Seen |
| --- | --- | --- |
| `POST /v1/costs/sync` on the enterprise's engine | pass | one page, 2 rows seen, 1 job updated, none set aside |
| The actor's allowance on the enterprise's engine | pass | `spent` $0.040127 of $0.05; $0.009873 available |
| Tenant one's usage at the clearinghouse | pass | 2 rows, `applied`, `pipeline` `fixed`, $0.020063 each |
| The tenant list, on the private listener | pass | tenant one `spent` $0.040127, `unallocated` 0.05 of 0.1 |
| Reconciliation for the actor | pass | `balanced`: delivered $0.020063, failed after payment $0.020063, nothing uncertain, pending or unattributed |
| Tenant one's grant read on the public listener | pass | names tenant one |
| Tenant one's key at five paths that name a tenant, on the public listener | pass | 404 on each: the grant, the actors, the usage, one allocation, the access keys |
| Tenant one's key on the private listener | pass | 403 |
| The clearinghouse admin's key on the public listener | pass | 403 |
| The wallet report after the job | pass | the deposit and the reserve as before; one grant with $0.059873 unspent; `signer.ready` true |

## What the run found

- **The image runner refused the first paid request and drew the next**, as in both sessions of
  9 December ([ISS-30's evidence](2026-12-09-iss-30-mcp-claude-code.md)). On
  [19 November](2026-11-19-payment-clearinghouse-proofs.md) it refused a paid request, and no image was
  drawn that day. The refusal was
  charged and is not billable; the engine records it as failed after payment, and reconciliation counts
  it in that class. The exec plan stated this as the likely spend before the run.
- **The candidate reports itself.** An image built from a clone at the tag answers `0.3.0rc3`. The run
  used a clone rather than a git worktree because a worktree's `.git` is a file naming a folder outside
  the build context, and hatch-vcs reads the version from `.git`. A build from a worktree was not tried.
- **The deposit did not move.** Payments are probabilistic tickets, so two requests rarely redeem one.

Both projects were stopped afterwards with `docker compose down`, which keeps their volumes, and no
signer of these projects was left running.
