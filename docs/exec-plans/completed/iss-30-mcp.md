# ISS-30: the same authorized journey through MCP

## Status

- **Owners:** Mike decides and reviews; John owns the engine design.
- **Ticket:** ISS-30
  ([Network-Engineering-SPE#44](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/44)), amended
  on 13 November 2026 (the runner contract v1 criterion moved to ISS-48) and on 18 November 2026 (the work
  half serves it, with the ISS-31 names).
- **Guide:** [iss-30-mcp.md](../../design-docs/m4-guides/iss-30-mcp.md), with its test plan marked as
  slices land.
- **Decisions:** D73 in [m4-decisions.md](../../design-docs/m4-decisions.md), and the guide's amendment of
  18 November 2026.
- **Branches:** one pull request per slice, stacked with ISS-27, ISS-28 and ISS-29 in dependency order,
  each based on the one before it. Slice 1 (`tasks/m4/iss-30-error-description`) comes second in the
  stack, after ISS-27's P1, so that ISS-28 and ISS-29 change the error mapping in one place. The MCP
  server itself (slices 2 and 3) comes after ISS-29. The spike of 4 and 18 November
  (`tasks/mz/iss-30-mcp-spike`) is the source of each slice.
- **Progress:** **done.** Slices 1 to 4 are merged into `releases/m4`. The interoperability evidence is
  [the 9 December page](../../references/evidence/2026-12-09-iss-30-mcp-claude-code.md): Claude Code with
  an `lpk_` key and through the dev stack's Keycloak, each running `text-to-image` and reading its cost.
  The Keycloak overlay is [#265](https://github.com/NE-Build-Track/livepeer-builder-core/pull/265).

## Goal

An MCP client runs the builder journey (discovery, rates, a job, its status and result, its usage and
cost) through tools that call the same engine facade with the same actor as REST. Authentication is the
configured authenticator chain, authorization is the services' own, and an error is answered with the
same status and code on both adapters.

## Acceptance

From ISS-30, as amended on 13 and 18 November 2026.

- [x] Provide discovery, rates, invocation, status and results, and usage and cost tools, using the
  configured authentication adapter and the same core authorization and semantics as REST.
- [x] Verify interoperability with the pinned client and access configuration (D73 point 7: the SDK's
  client in CI, Claude Code for the evidence). No universal OAuth or API-key path is imposed on
  enterprises, and MCP progress is not inference streaming.

## Progress

- [x] **13 November 2026.** Q1 to Q7 are locked (D73).
- [x] **2 December 2026, slice 1: the shared error description.** `errors.describe(exc)` returns the
  status, code, body and headers for every engine error a caller is answered, and `None` for one that
  never leaves the services. REST's handlers answer from it, with no change in what a caller sees.
  Shown by `tests/unit/test_error_description.py`: every answer is pinned as `releases/m4` gave it,
  checked over REST and against `describe`, and every engine error type is answered or named internal.
- [x] **2 December 2026, slice 2: the MCP server.** `mcp_server/` (the gate, the tool table, the results)
  and `http/mcp.py` come from the spike, onto this stack: errors take REST's problem and code from
  `problems.describe`, so a failed job is `job_failed` over MCP as over REST; a tool answer that holds a
  job has a schema with its `category` and `recovery`. `lpb serve` mounts it with `LPB_MCP=true` on each
  listener that serves the work routes, never on an engine in its `clearinghouse` role. The `[mcp]`
  extra pins `mcp==2.3.0` and `mcp-types==2.3.0` (the dev group too); the layer rules, the confined
  imports and the import weight name them. Shown by `tests/unit/test_mcp.py`, `test_mcp_mounting.py` and
  `test_mcp_serving.py`.
- [x] **2 December 2026, slice 3: the protected resource.** `LPB_JWT_AUDIENCE` is a list (D73 point 2).
  `LPB_MCP_RESOURCE` names the endpoint's URL: with `jwt`, the engine serves RFC 9728 metadata at
  `/.well-known/oauth-protected-resource{LPB_MCP_PATH}` (`mcp_server/metadata.py`), MCP's 401 adds
  `resource_metadata`, and the JWT authenticator takes a token for that resource on the MCP path alone and
  REST's audiences elsewhere (Q2's proposal). Shown by `tests/unit/test_mcp_resource.py`.
- [x] **9 December 2026, the interoperability evidence.** Claude Code 2.1.340, an `lpk_` key session and
  an OAuth session through the dev stack's Keycloak. `blueclaw/chat/qwen3.8-27b` was not advertised, and
  the chat app that was bills per token, which the engine refuses before it signs. Each session ran
  `text-to-image` (fixed $0.02) and `get_job_cost` returned `observed`. The runner's first paid request
  is HTTP 400 and is charged, then the same request is drawn
  ([the page](../../references/evidence/2026-12-09-iss-30-mcp-claude-code.md)).
- [x] **2 December 2026, slice 4: the tools D73 adds.** `whoami` and `cancel_job` (D73 point 1, from
  ISS-29 and ISS-26); `list_offerings` answers short rows, filtered by a part of the app's name or a mode,
  with the count of matches, and `describe_offering(app)` gives one app's offerings in full, as REST lists
  them. Shown by `tests/unit/test_mcp.py`.

## Decision log

- **22 December 2026, session tools.** John amended D73: `open_session`, `call_session`, `get_session`,
  `list_sessions` and `close_session`, in `mcp_server/session_tools.py`, over the session service REST uses.
  The open can carry the app's first request, since a session not used within 10 seconds of its open ends,
  and `max_duration_s` defaults to 600. Not run live yet. Source:
  [the guide](../../design-docs/m4-guides/iss-30-mcp.md#amended-on-22-december-2026).

- **9 December 2026, the issuer on the dev stack.** Claude Code sends a token request over http only to
  `localhost`, `127.0.0.1` or `::1`, so the overlay's issuer is `http://localhost:8190/realms/livepeer`
  and `LPB_JWT_JWKS_URL` points at the `keycloak.localhost` alias. The tool scopes are optional, because
  Keycloak rejects an authorization request that names a default scope, and alice and bob hold
  `offline_access` so the host can refresh. The paid evidence used `text-to-image`, because the
  representative chat app was not in the catalog. Source: the evidence run, for Mike's review.

- **8 December 2026, slice 3, which audience.** The JWT adapter chooses the MCP resource or REST's
  audiences by the endpoint the engine routed the request to, which the MCP gate names on the
  `AuthRequest` (`endpoint="mcp"`), not by comparing the path with `LPB_MCP_PATH`: `/mcp%0A` is routed to
  the endpoint, and an app mounted under a prefix gives the whole path, and either took REST's audiences
  there. `JwtSettings.mcp` (path, resource) becomes `mcp_resource`, refused when it is also a REST
  audience, as `EngineSettings` refuses it. The resource's path stays `LPB_MCP_PATH`: the RFC 9728
  document is served at the app's root. Source: review of #237, for Mike's review.

- **2 December 2026, slice 3 (Q2).** The proposal is built: the MCP endpoint takes only a token for
  `LPB_MCP_RESOURCE`, and REST only one for `LPB_JWT_AUDIENCE`, so neither can be replayed at the other;
  the resource is not one of REST's audiences. The authenticator tells them apart by the request's path.
  `LPB_MCP_RESOURCE`'s path must be `LPB_MCP_PATH`, so the metadata's URL is the one the engine serves.
  The metadata asks no credential. Source: this pull request, for Mike's review. **Changed 8 December
  2026** (review of #237): by the endpoint the request was routed to, not its path (above).

- **8 December 2026, slice 2, the embedder's mount.** `mount_mcp` takes the engine's settings with no
  default, so an embedder's mount serves its `LPB_MCP_*` and not `/mcp` with no allowed origin, and it
  refuses an app that already serves its path, so `extend` cannot mount a second session manager beside
  `LPB_MCP=true`'s. An embedder passes `functools.partial(mount_mcp, settings=settings)` as `extend`.
  `WorkApi` does not grow a `settings` property for it. Source: review of #236, for Mike's review.

- **2 December 2026, slice 2.** The spike's error codes of its own (`not_provisioned`, `cancelled`) give
  way to REST's code table (D72, ISS-29): such a job is `job_failed`, with its `kind` and `reason`. A tool
  answer's job is a `JobOutput`, whose schema is pydantic's serialization one: the SDK checks a tool's
  structured content against a schema read in validation mode, which leaves out computed fields.
  `invalid_arguments` stays MCP's own code for arguments the job contract refuses, as REST's is
  `validation_failed`. Source: this pull request, for Mike's review.

- **13 November 2026, D73.** Q1 to Q7: the guide's tools plus `whoami` and `cancel_job`, a compact and
  filterable `list_offerings`; `LPB_JWT_AUDIENCE` becomes a list; a result over the cap carries no bytes
  and points to `mode="async"`; HTTP only; `GET /mcp` answers 405; immediate `run_job` keeps the 300
  second default and sends liveness progress; the SDK's client in CI and Claude Code for the evidence.
  Source: Mike.
- **18 November 2026.** The MCP adapter belongs to the work half; `whoami` returns the tenant; admin
  comes from a token claim. Source: the guide's amendment (D82 to D86).
- **2 December 2026, the stack's order.** The shared error description lands before ISS-28 and ISS-29,
  which add `category`, `recovery` and the RFC 9457 body to the same mapping, and the MCP server after
  ISS-29, so it is written against the final error shape. Source: Mike.
- **2 December 2026, the codes this slice names.** `Problem.code` follows the ISS-29 table that Q2 left
  standing. REST's body stays as `releases/m4` sent it, so a caller sees no change. A failed job is
  `job_failed`; `kind` and `reason` stay on the job in the body, and are not the code (a kind such as
  `no_capacity` is already `NoCapacity`'s code). A provider status of 400, 404, 409 or 422 is
  `provider_rejected`; any other provider status is the engine's own 502, `provider_error`.
  `ProviderOutcomeUnknown` is `provider_outcome_unknown` at 503: in-process callers still catch it as
  `ProviderUnavailable`, and the code is how an adapter tells it from one where nothing was applied.
  Source: review of #217, against the ISS-29 code table.
