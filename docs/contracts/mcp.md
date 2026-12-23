# MCP contract

The MCP server of ISS-30 (slices 1 to 4), built from the spike of 4 November 2026 under decision D73 in
[m4-decisions.md](../design-docs/m4-decisions.md) and the [ISS-30 guide](../design-docs/m4-guides/iss-30-mcp.md).
What they ask for and this does not have yet is listed under [Not yet](#not-yet).

**Ticket:** ISS-30 ([Network-Engineering-SPE#44](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/44))
· **Code:** `mcp_server/`, `http/mcp.py`, `problems.describe`, `serves_the_work_half` in `http/listeners.py`

The engine's actor journey as MCP tools: a second transport beside REST, in the same process, over the
work half of the facade (`WorkApi`) and the same authenticator chain. Every tool makes one facade call with
the `ActorContext` the chain produced (`open_session` makes a second when it is given `first_call`), so the
services' `AccessPolicy` decides exactly as it does for REST.
The two catalog tools, `list_offerings` and `describe_offering`, read the public catalog with no actor, as
`GET /v1/offerings` does: they need only a credential the gate takes.
The actor's tenant is the one its credential names, as for REST: no tool takes a tenant.

## Turning it on

```sh
pip install 'livepeer-builder[mcp]'      # the [server] extra plus the MCP Python SDK (mcp==2.3.0)
LPB_MCP=true lpb serve                   # MCP at http://<host>:<port>/mcp beside /v1/
```

It is off by default. `lpb serve` exits 2 with an install hint when `LPB_MCP=true` and the extra is
missing. An embedder calls `mount_mcp(app, engine, settings)` (`livepeer_builder.http.mcp`) on its own
app, or passes `extend=functools.partial(mount_mcp, settings=settings)` to `serve` or `build_app` with
`LPB_MCP` off (with it on, they mount MCP themselves, and a second mount of the same path is refused), or
mounts `create_mcp_endpoint(engine, settings)` itself and runs its `run()` inside the host app's lifespan,
leaving it before the engine stops; with OAuth that host also serves the metadata document
([Authentication](#authentication)), which `mount_mcp` serves and the endpoint cannot. `tools=` on
`mount_mcp`, `create_mcp_endpoint` and `create_mcp_server` adds the host's own tools on that same server,
after the engine's. A name the server already has is refused when the server is built, and so is an async
callback, which would add nothing. Behind the gate of
`mount_mcp` and `create_mcp_endpoint`, a host tool reads the actor with `actor_of` on the request scope:
the person who signed in to the client, the same credential the engine's tools see, and a request with no
credential is 401 before any tool runs. `create_mcp_server` has no gate, so a tool on it, the engine's or
the host's, has no signed-in actor. The host prices what it sells.
The engine does not. `lpb serve` passes no `tools`, so a stock server offers the engine's tools only. The
settings are the engine's: they say where MCP is served and to which origins.

| Setting | Default | Meaning |
| --- | --- | --- |
| `LPB_MCP` | `false` | Serve MCP |
| `LPB_MCP_PATH` | `/mcp` | Where |
| `LPB_MCP_ALLOWED_ORIGINS` | empty | Comma-separated; a request whose `Origin` is not listed is 403. No `Origin` (a CLI or backend) passes |
| `LPB_MCP_MAX_RESULT_BYTES` | 1 MiB | Larger results come back without bytes: `size_bytes`, a note, and the job, whose `result` is the `ResultRef` |

## Where it is served

MCP belongs to the work half of the engine (D73 as amended on 18 November 2026). With `LPB_MCP=true` it is
mounted on each listener's app that serves the work routes, and takes the credentials that listener takes
(`http/listeners.py`, #167). It is served where `POST /v1/jobs` is, to whom it is.

| `LPB_ROLE` | One listener | Public listener | Private listener |
| --- | --- | --- | --- |
| `both` (the default), `work` | Served, to every kind of credential | Served; a clearinghouse admin credential is 403 | Served, to a clearinghouse admin credential only; any other is 403 |
| `clearinghouse` | (never has one) | Not served: 404 | Not served: 404 |

An engine in its `clearinghouse` role serves no MCP endpoint, whatever `LPB_MCP` says: it runs no job. The
setting is not refused there; the path is 404, as its job routes are. Where the private listener is served
was not decided by D73: the endpoint follows the work routes, which are on both listeners.

## Transport

Streamable HTTP, **stateless**: no `Mcp-Session-Id`, one `POST` per JSON-RPC message, answered as SSE so
progress can arrive while a job runs. `GET` is 405 (no server-initiated stream). The request body cap is
`LPB_HTTP_MAX_REQUEST_BYTES`, as for `/v1/`.

## Not a REST route

The endpoint is one mounted Starlette route. It is not an `APIRoute`, it is not in the generated OpenAPI
schema, and it is no part of the REST contract. Every route the engine registers for REST refuses a query
name it does not declare (#158, `http/query_names.py`). That rule is not applied to the MCP endpoint, as it
is not applied to FastAPI's own schema and docs pages: the endpoint reads no query, so a query string sent
to it changes no answer and is not refused. `tests/unit/test_mcp_mounting.py` holds both statements for
every role and listener that serves it, and that the REST routes of an app with MCP are the ones the query
name sweep asks.

## Authentication

Before any JSON-RPC is read, the gate checks `Origin`, then runs the engine's authenticator chain on the
HTTP request exactly as a REST route does, then asks the listener whether it takes the credential. No
credential, or one the chain rejects: **401** with the chain's `WWW-Authenticate` challenge and the
problem REST answers (code `not_authenticated`). A credential the listener does not take: **403**, code
`access_denied`, in the words a REST route answers. Any authenticator works: an
`lpk_` key in `Authorization: Bearer`, a JWT (`LPB_AUTH=jwt`), or an enterprise's own header reader. The
engine is not an authorization server (D13), and the SDK's built-in OAuth is not used.

**As an OAuth protected resource** (D73 point 2, Q2). With `jwt` and `LPB_MCP_RESOURCE` (the endpoint's
URL, whose path is `LPB_MCP_PATH`), the engine serves RFC 9728 metadata, with no credential, at
`/.well-known/oauth-protected-resource{LPB_MCP_PATH}`: `resource` (that URL), `authorization_servers`
(`LPB_JWT_ISSUER`), `scopes_supported` (`LPB_JWT_SCOPE_PREFIX` and `discover`, `jobs.run`, `jobs.read`,
`costs.read`) and `bearer_methods_supported` (`header`). The endpoint's 401 adds
`resource_metadata="…"` to the chain's `Bearer` challenge, so a client that only speaks OAuth finds the
issuer and asks it for a token for the resource (RFC 8707). The endpoint then takes only a JWT whose `aud`
holds `LPB_MCP_RESOURCE`, and REST only one whose `aud` holds one of `LPB_JWT_AUDIENCE`: a token issued
for one is refused at the other. Which one a request is for is where the engine routed it (the
`AuthRequest`'s `endpoint`), never a reading of its path. The document is served at the app's own
`/.well-known/oauth-protected-resource{LPB_MCP_PATH}`, where RFC 9728 puts it only for an engine at its
origin's root, which is why the resource's path must be `LPB_MCP_PATH`; an engine mounted under a prefix
still splits the audiences, but serves no document a client finds. `mount_mcp` serves the document beside
the endpoint; a direct mount of `create_mcp_endpoint` does not, as the document sits at the origin's root,
outside the endpoint. A host that mounts the endpoint itself serves `protected_resource(settings)`
(`livepeer_builder.mcp_server.metadata`, `None` when there is none to serve) as JSON, with no credential, at
`metadata_path(settings)` on the resource's origin: otherwise its 401 names a document nobody serves, and a
client that only speaks OAuth cannot find the issuer (review of #106). The issuer named is one the engine
verifies: with `LPB_MCP_RESOURCE` and `jwt`, the check of the issuer's tokens is the engine's own. A
deployment may wrap that check through `decorate`, which keeps it inside the wrapper; one that supplies
`authenticators=(...)` replaces it, the engine cannot tell what the supplied ones verify, and it does not
start (review of #106). Such a deployment leaves `LPB_MCP_RESOURCE` unset. `LPB_MCP_RESOURCE` is published in
the document and in every 401, so the engine refuses to start unless it is the endpoint's own absolute
URL: https (http only with
`LPB_JWT_ALLOW_HTTP`), a host, the path `LPB_MCP_PATH`, no user or password, no query or fragment (RFC
8707), and nothing a header cannot carry (plain ASCII; no quote, backslash, space or control
character). It also refuses to start with `LPB_MCP_RESOURCE` in `LPB_JWT_AUDIENCE`,
which would let REST take a token issued for the endpoint alone; a token whose `aud` names both is taken
on both, as its issuer granted. Other credentials (`lpk_` keys, an enterprise's own) are unchanged.

## Tools

| Tool | Facade call | Answer (`structuredContent`) |
| --- | --- | --- |
| `list_offerings(search?, mode?, limit, offset)` | `discovery.offerings` | `{offerings: [{app, currency, unit, modes, rate_status, ready_count, runner_count, stale}], total}`: the catalog in short rows (D73 point 1), one per app and (currency, unit) as in `GET /v1/offerings`, filtered by a part of the app's name and a runner's discovery mode (`single-shot` or `persistent`, not `run_job`'s), both in any case. At most `limit` rows (50 by default) from `offset`; `total` counts every match |
| `describe_offering(app)` | `discovery.offerings(app=…)` | `{offerings: [Offering]}`, as `GET /v1/offerings?app=` |
| `whoami()` | `whoami` | `Me`, as `GET /v1/me` |
| `cancel_job(job_id)` | `jobs.cancel` | `Job`, as `POST /v1/jobs/{job_id}/cancel`: a queued async job ends `failed` / `cancelled`; one a worker took or that ended is `job_not_queued` |
| `get_rates(app)` | `discovery.runners` | `{runners: [Runner]}`, as `GET /v1/runners` |
| `run_job(app, path, method, payload, raw_body_base64, content_type, operation_ref, mode, timeout_s, max_attempts)` | `jobs.run` | `{job, status_code, content_type, size_bytes, data, note}` plus the result as content. An immediate job only: `mode: "async"` is 400 |
| `get_job(job_id)` | `jobs.get` | `Job` |
| `list_jobs(limit, cursor, before)` | `jobs.list_jobs` | `{jobs: [Job], next_cursor}`: `next_cursor` continues after the page's last job, as REST's `Link` |
| `get_job_result(job_id)` | `jobs.result` | as `run_job`: the stored result of an async job that succeeded, for the actor that ran it. 409 while it has not ended, 410 once it is gone and for an immediate job |
| `get_job_cost(job_id)` | `costs.for_job` | `JobCost` |
| `get_cost_summary(start?, end?)` | `costs.summary` (the engine's clock fills an open window: the last 30 days) | `CostSummary` |
| `get_allowance()` | `payments.allowance` | `Allowance` |
| `open_session(app, first_call?, keepalive_path?, max_duration_s, operation_ref?)` | `sessions.open`, then `sessions.forward` for `first_call` | `{session, replayed, first_answer, first_error, note}`: the `Session` of `POST /v1/sessions`, and the app's answer to `first_call` as `call_session` gives it |
| `call_session(session_id, method, path, query, payload, raw_body_base64, content_type, timeout_s)` | `sessions.forward` | `{session_id, status_code, content_type, size_bytes, data, note}` plus the answer as content. `status_code` is the app's own |
| `get_session(session_id)` | `sessions.get` | `Session` |
| `list_sessions(limit, cursor)` | `sessions.list_sessions` | `{sessions: [Session], next_cursor}`, newest first |
| `close_session(session_id)` | `sessions.close` | `Session`, as it ended |

Two tools pay, from the caller's allocation: `run_job` runs one paid job on the network, and `open_session`
reserves a persistent runner, which is paid for until the session ends. `call_session` and `close_session`
use and end that session, and `cancel_job` cancels an async job while it is still queued, so nothing is
dispatched or paid. Every other tool reads. No tool queues an async job; that is done over REST
([engine.md](engine.md#async-jobs)), and the job is then read and cancelled here.

Each answer is also a JSON text block for clients that read only text. `run_job` adds the runner's bytes by
content type: JSON and `text/*` as text, `image/*` as image, `audio/*` as audio, anything else as an
embedded blob (`livepeer-job://<id>/result`). JSON that cannot be written back as JSON (half a surrogate
pair, or nested too deep) is left out of `data`, and a note says so: the text block has it as it came. Over
`LPB_MCP_MAX_RESULT_BYTES` the bytes are left out and a note says where they are: an immediate job's are
gone, and a stored result is read over REST. There is no admin tool, no streaming tool and no tool for a
session's WebSocket.

### Sessions

An app whose `modes` list only `persistent` is no job: `run_job` answers it `no_offering`, unpaid, and names
`open_session`. The session tools are D73 as amended on 22 December 2026. They call the service behind
REST's session routes, so the permissions (`jobs.run` to open, use and close, `jobs.read` to read), the
ownership rules, the limits (`LPB_MAX_SESSIONS`, `LPB_MAX_SESSIONS_PER_ACTOR`) and the endings are the ones
in [engine.md](engine.md#persistent-sessions). A session's id is also its job's: `get_job` and
`get_job_cost` take it.

An app that takes work and is then polled is used like this:

```text
open_session   {"app": "storyboard/fal-flux-schnell", "keepalive_path": "/status",
                "first_call": {"method": "POST", "path": "/generate",
                               "payload": {"model_id": "fal-ai/flux/schnell", "prompt": "a cat"}}}
call_session   {"session_id": "...", "method": "GET", "path": "/status"}      until it is completed
call_session   {"session_id": "...", "method": "GET", "path": "/result"}
close_session  {"session_id": "..."}
```

**What keeps it open between two calls.** Nothing in the MCP adapter does; the engine's rules hold.

- A session not used within 10 seconds of its open ends `idle`. `first_call` is sent as soon as the session
  is open, so that this does not depend on how fast the client makes its next call.
- With no keepalive, livepeer/node releases the session about 30 seconds after its last request, and the
  engine's own idle limit is 30 seconds too. With `keepalive_path` (or a path the runner declares) the
  engine asks that path every 10 seconds, so the session stays open while the client thinks.
- An app may have a lease of its own beside the network's. The engine does not renew it: the keepalive is a
  `GET`. The Fal app, for one, renews its lease with `POST /heartbeat`, which the client sends with
  `call_session`.

- WebRTC media goes straight between the client and the runner, so the engine and the node see no traffic,
  where an open WebSocket through the proxy would hold the session. A stream needs a keepalive, the
  caller's or the runner's, or it ends about 30 seconds after the last request. With one it runs until
  `max_duration_s`, which cuts it off in mid-stream: 600 seconds unless the caller asks for more.

**What ends one that was left.** Without a keepalive, the idle limit. With one, `max_duration_s`. The
keepalive is the caller's `keepalive_path` or, when the caller gives none, the one the runner declares, so
a session opened without a `keepalive_path` may also last until `max_duration_s`. Over MCP that is 600
seconds by default and at most 3600 (REST's default is 3600, and its limit `LPB_SESSION_MAX_DURATION_S`),
or `LPB_SESSION_MAX_DURATION_S` when that is lower. A higher value is refused as `invalid_arguments`, before
anything is reserved or paid; the tool's listed schema shows the limit.

A session whose id was told to nobody is closed at once: its `open_session` was cancelled or broke, or the
client had gone before the answer was sent, `first_call` or not. A client that leaves while the runner is
being reserved does not cut the reserve short, since only the network's answer says where to stop the
runner: the session is closed as soon as it opens, and `first_call` is not sent. It stays open when another
call has its id: a repeat of the `operation_ref` that was answered meanwhile, or a `call_session` that used
it. A `call_session` refused for want of a permission does not count. An answer counts as sent when the HTTP
server took it and had not reported the client gone; what the network loses after that the engine cannot
see. An id read over REST or with `list_sessions` alone does not count. `list_sessions` finds a session
whose id was lost.

**The first request.** It is checked before anything is reserved or paid. Once the session is open the tool
answers with it whatever became of `first_call`: `first_answer` is the app's answer, or `first_error` is the
problem `call_session` would have answered. The session is then still open and paid for, unless it ended
during `first_call`: its `state` is then `closed`, and `ending` says why. A repeated `operation_ref` answers
the session it opened, with `replayed: true`, and does not send `first_call` again; `first_call` is not part
of what the repeat is compared by. The call that opened the session may have sent its own, so the client
finds out whether the app has it before it sends it again. The `note` says so, and what the session's state
allows: one that has ended is not opened again, and a new `operation_ref` opens another, which is paid for.

**An answer.** `call_session` reads the app's answer to its end, within `timeout_s` (60 by default). One
that is not finished by then, an endless event stream included, is `session_app_unavailable`: the app may
have acted on the request, and the session stays open. Its `recovery` is then `check` and not `retry`,
except for a `GET`: look at the app's state before you send it again. The same holds for an app that takes
the request and drops the connection, for an answer it breaks off, and for `first_error`. An app that was
never reached is `retry`. When the session ends while the app answers, the answer is what had arrived, and
the `note` says so; when it ends before the app answers, `call_session` is `not_found`. The app is asked for an answer that is not compressed (`Accept-Encoding:
identity`); one that comes compressed is an embedded blob, with its encoding in the `note`. An answer over
`LPB_MCP_MAX_RESULT_BYTES` comes back without bytes and with `size_bytes: null`, as it is not read further.
The engine keeps no session answer, so the note names the REST request that reads it whole, `GET
/v1/sessions/{session_id}/app/{path}`, to send before the session is closed, and with a
credential the REST API accepts, which an MCP sign-in may not be. For another method the note says that it
sends the request to the app a second time.

**Progress is not inference streaming.** When the client sends a `progressToken`, `run_job`, `open_session`
and `call_session` send `running, Ns` every 5 seconds; no runner bytes ever ride a progress notice. A
streamed runner is run buffered. If the client cancels a `run_job`, the job still runs to its own end and is
recorded, as with a dropped REST request; read it with `get_job`. A cancelled `call_session` stops waiting
for the app, and its session stays open.

**When the engine stops**, the endpoint ends first: the tool calls still running are cancelled, and so are
the jobs they were waiting for, each of which writes its end before the engine closes its store. A paid job
cut off that way is `uncertain`, as a REST request still running at a forced exit of `serve()` is. Every
open session ends `engine_stopped`, as it does for REST.

## Errors

An engine error is a tool result with `isError: true` and a JSON text body: the RFC 9457 problem REST
answers (`type`, `title`, `detail`, `code` and the problem's own members, such as the failed job), plus
`status`, REST's HTTP status. Both come from `problems.describe`, which REST's handlers use too, so the two
adapters cannot drift: the codes are REST's ([rest.md](rest.md), [engine.md](engine.md#problems)).

| Case | `status` | `code` |
| --- | --- | --- |
| A job that failed: no allocation (`not_provisioned`), a signer refusal, a runner error; and `get_job_result` of a job cancelled while queued | as REST, by its `kind` and `reason` | `job_failed`, with the job, its `kind`, `reason`, `category` and `recovery` |
| Missing permission | 403 | `access_denied` |
| Another actor's job or session, or none; `call_session` on a session that is not open | 404 | `not_found` |
| Repeated `operation_ref` | 409 | `operation_exists` / `operation_in_progress` / `operation_conflict` |
| `mode: "async"`, and any request `jobs.run` refuses | 400 | `invalid_request` |
| `open_session` past a limit on open sessions | 503 | `no_capacity` |
| A session's app that could not be reached, broke off its answer or did not finish it within `timeout_s`; the session stays open. `recovery` is `check` when the app may have acted on the request | 502 | `session_app_unavailable` |
| Result of a job that has not ended | 409 | `job_not_finished` (with the job) |
| `cancel_job` of a job a worker took, or that ended other than cancelled (a cancelled one is answered again, as a `Job`) | 409 | `job_not_queued` (with the job) |
| Result the engine does not hold: expired, or an immediate job's | 410 | `result_expired` (with the job) |
| Arguments the job contract refuses | 422 | `invalid_arguments` (field names, never values): MCP's own, as REST's is `validation_failed`. The same answer for an argument of the wrong type, out of bounds or left out, in every tool on the server, a host's own too: the SDK's own refusal would quote what was sent. An optional text or date argument of the engine's tools is left out or JSON null for no value; the text `null` is text, as over REST |

## Not yet

What the guide and D73 ask for and this code does not do yet: queueing an async job from `run_job`; the
SHA-256 named beside the note of a result over the cap (it is in the job's `result`; the size is there, as
`size_bytes`). The interoperability evidence with the pinned host (Claude Code, D73 point 7) was recorded on 9
December 2026 ([evidence](../references/evidence/2026-12-09-iss-30-mcp-claude-code.md)). Without `LPB_MCP_RESOURCE` the engine serves no metadata, and an OAuth-only MCP client cannot find
the identity provider by itself: give it a token or a key as a header.

## Connecting a client

Claude Code, with an engine API key (an engine on its default port, on loopback):

```sh
claude mcp add --transport http livepeer http://127.0.0.1:8080/mcp \
  --header "Authorization: Bearer lpk_..."
```

The MCP Inspector (`npx @modelcontextprotocol/inspector`): transport "Streamable HTTP", the URL above, and
the same header under Authentication. A browser-based client sends an `Origin`: list it in
`LPB_MCP_ALLOWED_ORIGINS` (the Inspector's is `http://localhost:6274`).

The Python SDK:

```python
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

async with (
    httpx2.AsyncClient(headers={"Authorization": "Bearer lpk_..."}) as http,
    Client(streamable_http_client("http://127.0.0.1:8080/mcp", http_client=http)) as client,
):
    offerings = await client.call_tool("list_offerings", {})
```
