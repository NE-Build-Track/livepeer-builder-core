# Design docs

| Document | Status | Verified against code |
| --- | --- | --- |
| [core-beliefs.md](core-beliefs.md) | Accepted | Partly enforced by `tests/structure/` |
| [m3-decisions.md](m3-decisions.md) | Decisions after the M2 close-out: streaming, abandoned streams, runner metadata, the stream lifecycle fixes, paid failover, repeat-safe commands, payment failures, rates and discovery (D29–D63) | yes |
| [m4-decisions.md](m4-decisions.md) | Decisions for M4: the order of work, the hardening rules, the locked answers for each M4 guide, the payment clearinghouse, costs by payment id, and no downgrades with one script for a new database (D64–D89) |
| [m5-decisions.md](m5-decisions.md) | Decisions for M5: one first migration, and no record of an earlier release (D90), no trusted backend (D91), the final release `v0.5.0` (D92), and guides by reader (D93) | yes |
| [m3-guides/](m3-guides/index.md) | One implementation guide per remaining M3 engine change (architecture, code areas, test plan, open questions) | Built or superseded; M3 closed 9 November 2026. Kept as the proposals the decisions came from (verified against `releases/m3` `d3df806`) |
| [m4-guides/](m4-guides/index.md) | One implementation guide per M4 tracker (ISS-26 to ISS-36, and ISS-46) | Proposals, verified against `releases/m3` `d3df806` (ISS-46 against `1514212`) |
| [m5-guides/](m5-guides/index.md) | One implementation guide per M5 tracker (ISS-37 to ISS-39) | Proposals, verified against `releases/m3` `d3df806` |
| [2026-12-16-cost-by-payment-id.md](2026-12-16-cost-by-payment-id.md) | Proposal: record each payment's id at Batteries when it is signed, look costs up by it, and ask for them when a job ends | Approved 17 December 2026 (D88), built, paid runs made ([plan](../exec-plans/completed/iss-49-cost-by-payment-id.md)), and released in `v0.4.0`. Read at livepeer/node `7fafb26`, Batteries `3ce0471`, and `releases/m4` at `ec6df607` |
| [2026-12-30-serving-replicas.md](2026-12-30-serving-replicas.md) | Proposal: split the engine into one DB-owning process and stateless serving replicas over the shared store (`LPB_OWNS_WORK`), with the seams verified in code | Proposed 30 December 2026, not reviewed ([plan](../exec-plans/active/serving-replicas.md)). Read at `main` at `4b1737ff` |
| [2026-10-29-media-work-plan.md](2026-10-29-media-work-plan.md) | Map of the media and session requests (#73, #68, Mux, media runners) onto the M3/M4 guides; what still needs a ticket | Yes, against `d3df806`, node `406b248`, Batteries `ca09e47` |
| [m2-decisions.md](m2-decisions.md) | Accepted 12 October 2026 | Yes. Each decision names where it lives |
| [m2-review-2026-10-12.md](m2-review-2026-10-12.md) | Record of the 12 October review: findings, prototype defects and their guards | Yes |
| [extending-the-engine.md](extending-the-engine.md) | How enterprises replace the defaults through the interfaces: class diagrams, wiring, rules, runnable examples | Yes. Examples run in `examples/embedded`, `examples/service` and `examples/commerce` |
| [architecture-diagrams.md](architecture-diagrams.md) | Context, components, integration modes, deployment topologies, key sequences, state machines (Mermaid) | Yes, read against the code on 22 December 2026. The ER diagrams are generated |
| [interfaces-and-http-servers.md](interfaces-and-http-servers.md) | Class and sequence diagrams of the interfaces (the facade, the ports, composition, discovery reading) and of the REST service, with questions for review | Against the discovery-service branch (`dfdd647`); discovery reading, the error table and the route table re-checked at `releases/m3`, 10 November |
| [builder-layer-proposal.md](builder-layer-proposal.md) | The 1 October proposal: each idea and its disposition here | Yes |
| [di-review-2026-10-23.md](di-review-2026-10-23.md) | Dependency-injection review of the package and reference server: container verdict, findings, fixes | Yes, at `6c5c689`; two read-only probes |
| [di-consumers-and-plan-2026-10-23.md](di-consumers-and-plan-2026-10-23.md) | The DI findings checked against ChatLPT, the builder console and the Build Track plan; proposed change order | Yes, at the consumers' pin `ad6bba9` |

These documents feed the design (they are not in this repository):

- the Build Track baseline and architecture companion (Cloud-SPE/Network-Engineering-SPE,
  `docs/design-docs/self-sovereign-open-builder-stack-draft.md`, `open-builder-architecture-and-sequences.md`);
- the 1 October builder-layer proposal (`docs/references/analysis/2026-10-01-Builder-Layer-Abstraction-and-Two-Application-Review.md`);
- John's integration drafts on `eliteprox/Network-Engineering-SPE` branch `jm/builder-integration-plans`
  (`300c127`). They were harvested into `docs/contracts/`.
