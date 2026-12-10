# References

| Reference | Contents |
| --- | --- |
| [glossary.md](glossary.md) | Terms used across the code and docs |
| [upstream-baseline.md](upstream-baseline.md) | Pinned repositories and commits, the SDK pin, the upstream-update watch, licenses |
| [batteries-api.md](batteries-api.md) | Batteries routes, permissions, idempotency and accounting, as the engine uses them |
| [node-signer.md](node-signer.md) | Signer webhook, durable events, sessions |
| [sdk-gateway.md](sdk-gateway.md) | SDK calls the adapters depend on |
| [evidence/2026-10-07-arbitrum-run.md](evidence/2026-10-07-arbitrum-run.md) | Real-node attribution evidence (7 October, previous baseline) |
| [evidence/2026-10-12-dev-stack-paid-run.md](evidence/2026-10-12-dev-stack-paid-run.md) | Paid dev-stack run on the new baseline: provisioning, attribution, reconciliation, the SDK #71 gap |
| [evidence/2026-10-14-dev-stack-public-orchestrators.md](evidence/2026-10-14-dev-stack-public-orchestrators.md) | Paid jobs on public orchestrators with node `f970be6`: attribution without shims, balanced reconciliation |
| [evidence/2026-10-19-dev-stack-session-log.md](evidence/2026-10-19-dev-stack-session-log.md) | Session-log attribution live on the NE-Build-Track pins (node v1.0.2): entries `matched`, balanced reconciliation |
| [evidence/2026-10-20-streaming-fixes-live.md](evidence/2026-10-20-streaming-fixes-live.md) | The D34–D39 fixes live: a stream funded in 16 rounds and matched mid-stream, a client disconnect through uvicorn, `complete()` recorded as delivered |
| [evidence/2026-10-30-iss-23-live-probe.md](evidence/2026-10-30-iss-23-live-probe.md) | The ISS-23 live probe on the console's stack (engine `ade673f`): 25 checks of access, revocation, admin denial and a fund repeated under one reference; the 30 October review changes seen live |
| [evidence/2026-10-30-m3-live-suite.md](evidence/2026-10-30-m3-live-suite.md) | The M3 live suite on the console's stack (engine `9676260`): payment failures by reason, access and secrets, a discovery outage, streams with an engine restart, Batteries down, sync replay; 41 checks |
| [evidence/2026-11-19-payment-clearinghouse-proofs.md](evidence/2026-11-19-payment-clearinghouse-proofs.md) | The paid proofs of 19 November 2026 (#169), and which of them still stand. The jobs paid through a clearinghouse ran on the signer proxy that was withdrawn that day, and were run again on 23 November; the job an engine in its `both` role paid by itself stands, with what the run found |
| [evidence/2026-11-23-payment-clearinghouse-proofs.md](evidence/2026-11-23-payment-clearinghouse-proofs.md) | The paid proofs of 23 November 2026 (#169) on the direct signer: an enterprise's engine stores the key it is handed and signs at the clearinghouse's published signer; a fixed-price image job that succeeded and was billed, a fixed-price media read that was paid and then refused, jobs priced by the second, two tenants kept apart, and an empty allocation refused by the signer |
| [evidence/2026-11-26-payment-clearinghouse-proofs.md](evidence/2026-11-26-payment-clearinghouse-proofs.md) | The paid proofs of 26 November 2026 on `releases/m4` (`4a5ceba`), with every ISS-31 change merged: a clearinghouse with two tenants and an enterprise engine for each, a tenant's routes in both forms with no read or write reaching the other tenant, a grant topped up by hand, an empty allocation refused, and an engine in its `both` role that pays by itself. Each of ISS-31's acceptance items with what shows it |
| [evidence/2026-10-19-streaming-live.md](evidence/2026-10-19-streaming-live.md) | First streamed jobs on the network: a stream read to the end and one abandoned, both attributed; `Runner.metadata` observed |
