# Contracts

What each public interface promises. **Implemented** means code and tests exist. **Defined** means
the contract is fixed but the implementation is scheduled later; calling it answers 501.

| Contract | Ticket | Status |
| --- | --- | --- |
| [engine.md](engine.md): discovery, jobs, attempts, results, usage, failures, idempotency | ISS-02, ISS-26, ISS-27 | Immediate, streamed and async jobs, and persistent sessions, implemented and served (streaming is optional: `jobs.streaming`) |
| [rest.md](rest.md): every REST operation, its facade call, permission and answers; versioning | ISS-29 | Implemented; kept equal to the served routes by a structure test |
| [access.md](access.md): actor context, authenticators, policy, credentials | ISS-03 | API key, JWT bearer (D45) and policy implemented; trusted backend designed, not built and not in M5 (D91, [#362](https://github.com/NE-Build-Track/livepeer-builder-core/issues/362)) |
| [payments.md](payments.md): allocations, allotment, units, cost classification | ISS-04, ISS-31, ISS-49 | Implemented: self-hosted payments, the payment clearinghouse (ISS-31, D82 to D87) and costs by payment id (ISS-49, D88) |
| [events.md](events.md): versioned event feed | ISS-02, ISS-46 | Implemented (D75) |
| [persistence.md](persistence.md): store, migrations, retention, backup | ISS-06 | Implemented |
| [mcp.md](mcp.md): MCP tools over Streamable HTTP, beside the work routes, with REST's auth and problems | ISS-30 | Implemented, off by default (`LPB_MCP=true`, the `[mcp]` extra); served where the work routes are, never by an engine in its `clearinghouse` role. With `jwt` and `LPB_MCP_RESOURCE`, it serves RFC 9728 metadata and takes only tokens whose audience is the endpoint's (D73 point 2) |
| [discovery.md](discovery.md): livepeer/node's `/discovery` contract | ISS-09, #45, D63 | `HttpDiscoverySource` reads `LPB_DISCOVERY_URL`. This repository ships no discovery process; a clearinghouse's engine serves the document it read (#166) |

The REST surface is generated into [../generated/openapi.json](../generated/openapi.json): every route
of an engine in its `both` role, each tagged with its half. The routes of an engine in its
`clearinghouse` role, whose allotment and rotation answer the allocation with its key, are generated
into [../generated/openapi-clearinghouse.json](../generated/openapi-clearinghouse.json) (#169): its
public and its private listener's routes in one document, each tagged with its listener.

## Upgrades start at v0.4.3

A deployment starts on an empty database, at migration `0100`, with v0.4.3 or later. There is no upgrade from
an earlier release, and these contracts describe none ([persistence.md](persistence.md#migrations), D90). What
changed from release to release before it is in the documents of v0.4.2: its
[upgrade notes](https://github.com/NE-Build-Track/livepeer-builder-core/blob/v0.4.2/docs/contracts/index.md) and its
[breaking changes](https://github.com/NE-Build-Track/livepeer-builder-core/blob/v0.4.2/docs/contracts/rest.md#breaking-changes).

From v0.4.3 on, a release that changes what these documents promise says here what to do about it.
