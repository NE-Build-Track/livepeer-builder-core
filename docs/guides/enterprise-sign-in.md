# Let people sign in with your identity provider

This guide is for the people who build an application on the engine, and for whoever runs its identity provider. At its
end, a person who signs in to your organization can use the engine under their own name and budget, with no engine key.

**The engine has no sign-in page and issues no tokens.** Your identity provider signs people in. The engine checks what
the provider issued.

## Choose how the engine learns who is calling

| | Your application embeds the engine | Callers send your provider's token | Callers send something of your own |
| --- | --- | --- | --- |
| Fits when | Your backend is one Python process that signs users in | The engine runs as a service, and your provider issues OAuth 2.0 access tokens | The engine runs as a service behind a gateway with its own headers or certificates |
| Who checks the person | Your application | The engine, against your provider's public keys | A small Python class you write |
| What you build | A few lines that name the user | Settings only | The class, and a start script for the engine |
| Read | [The next section](#when-your-application-embeds-the-engine) | [Accept your provider's tokens](#accept-your-providers-tokens) | [Use a credential of your own](#use-a-credential-of-your-own) |

**One arrangement does not exist yet:** a backend with a single service key that names a different user in each request.
A key of kind `service` can be made, but nothing reads the user's name from the request. If your backend calls the
service for many users, send each user's own token, or keep an [engine key for each user](administration.md#give-a-user-a-key).

## When your application embeds the engine

Your application has already signed the user in, so it tells the engine who they are:

```python
actor = ActorContext(
    actor_id=session.user_id,      # from your own session, never from a request field
    tenant_id=ACME_TENANT_ID,      # the id the tenant got when it was created
    permissions=frozenset({"discover", "jobs.run", "jobs.read", "costs.read"}),
)
```

**The engine believes this object.** Whoever can choose `actor_id` spends that user's budget. The rest is in
[Embedded mode](embedded-mode.md#2-you-build-the-actor); nothing below applies to you.

## Accept your provider's tokens

### 1. Check what your provider issues

The engine accepts OAuth 2.0 **access tokens** that are signed JWTs. Look at one from your provider:

| Part of the token | What the engine needs |
| --- | --- |
| `iss` | Your provider's address, exactly as you will write it in the settings |
| `aud` | A name for this engine that you choose, for example `https://engine.example.com`. Your provider must put it in the token |
| `sub` | An id that never changes and is never given to another person |
| `scope` | The permissions: `discover`, `jobs.run`, `jobs.read`, `costs.read` |
| `exp`, `iat` | At most one hour apart. Five to fifteen minutes is better |
| `client_id`, `jti` | Present |
| The header's `typ` | `at+jwt` |
| The header's `alg` | `RS256` or `ES256` |

**Many providers send `typ: JWT` until you change a setting.** The engine refuses it, because an ID token looks the
same. Turn on the RFC 9068 token format at your provider if it has one. If it has none,
`LPB_JWT_TOKEN_TYPES=at+jwt,jwt` accepts plain JWTs. That is weaker: the audience is then all that tells an access token
from an ID token, so it must be a name that no sign-in client uses.

Tokens that are not JWTs, and tokens bound to a client's certificate or key, are refused.

### 2. Decide which tenant a person belongs to

Every token belongs to one tenant, whose budget pays. Set exactly one of these:

| Your engine serves | Set |
| --- | --- |
| One organization | `LPB_JWT_TENANT_ID`: the tenant's id |
| Several | `LPB_JWT_TENANT_CLAIM`: the name of the claim that holds each person's tenant id |

The tenant's id comes from [creating the tenant](administration.md#create-one), so do that first. If a claim holds it,
**only the provider's administrators may be able to set that claim.** A person who can edit it can spend another
organization's budget.

### 3. Set the engine up

Add these to `engine.env` and restart the engine:

```text
LPB_AUTH=jwt,api_keys
LPB_JWT_ISSUER=https://id.example.com/realms/acme
LPB_JWT_AUDIENCE=https://engine.example.com
LPB_JWT_TENANT_ID=<the tenant's id>
```

`jwt,api_keys` accepts tokens and engine keys side by side. **Keep `api_keys` until an administrator can sign in with a
token**, or nobody can administer the engine. If your provider's scopes have a prefix, such as `engine:jobs.run`, set
`LPB_JWT_SCOPE_PREFIX=engine:`. Every other setting is in [RELIABILITY.md](../RELIABILITY.md#configuration).

The engine finds the provider's public keys by itself, from the issuer's address, so it must be able to reach it. It
reads them again as they change.

### 4. Check a token

Get an access token from your provider, and ask the engine who it is:

```sh
ENGINE=http://127.0.0.1:8080
read -rsp 'Access token: ' TOKEN
curl -s $ENGINE/v1/me -H "Authorization: Bearer $TOKEN" | jq
```

The answer has the person's `actor_id`, the `sub` of their token; their tenant; and the permissions the engine found in
the scopes. If `permissions` is empty, the scopes are missing or have a prefix.

A refusal says why:

| 401 and | Do this |
| --- | --- |
| `the token's audience is not this engine` | Make `LPB_JWT_AUDIENCE` equal to the token's `aud` |
| `the token type 'JWT' is not an access token (at+jwt)` | See [step 1](#1-check-what-your-provider-issues) |
| `the token has no client_id claim`, or `jti` | Turn on the RFC 9068 format at the provider |
| `the token's lifetime of 86400s is longer than 3600s` | Shorten it at the provider |
| `the token has expired` | Get a new one. If it is new, check the clocks |
| `the token's signature does not verify` | The token was changed, or signed by another key |
| `a credential is required`, though you sent a token | The token's `iss` is not `LPB_JWT_ISSUER`. Compare them letter by letter, a `/` at the end included |

**503, `identity_unavailable`,** means the engine could not read the provider's keys. Its log has the address and the
reason, in the event `auth.jwks_unavailable`.

### 5. Give the person a budget

Signing in is not permission to spend. Until someone gives the person a budget, their jobs answer 402,
`not_provisioned`.

After their first request, they are in the tenant's list of users, with their name and `"allotted": false`:

```sh
curl -s $ENGINE/v1/clearinghouse/actors -H "Authorization: Bearer <the tenant admin's key>" \
  | jq '.[] | select(.allotted | not) | {actor_id, name}'
```

The tenant's administrator then [gives that `actor_id` a budget](administration.md#give-a-user-a-budget-and-add-to-it).
Your application can do the same when a person joins. The budget belongs to the `sub`, so it survives a change of name.

## Let administrators sign in

By default no token is an administrator's, whatever its scopes say. To change that, name a claim:

```text
LPB_JWT_ROLE_CLAIM=engine_role
```

| The claim says | The person is |
| --- | --- |
| Nothing: the token does not have it | An ordinary user |
| `auditor` | A reader of their own tenant |
| `tenant_admin` | The administrator of their own tenant |
| `clearinghouse_admin` | The administrator of **every** tenant, and of the money |
| Anything else, a list included | Refused, 401 |

- **Use a claim of its own,** with one word in it. Providers often send a person's roles as a list; add a separate claim
  that is set from one role.
- **Only the provider's administrators may be able to set it.** Whoever sets it can spend every budget.
- **An engine that runs only a clearinghouse accepts no tokens.** Its administrators use engine keys.

When a token with the role works, you can set `LPB_AUTH=jwt`. That turns engine keys off altogether, and
`lpb bootstrap-admin` with them.

## Take access away

A token cannot be cancelled. It works until it expires, which is why its life should be short.

| To stop | Do this | It works |
| --- | --- | --- |
| A person who has left | Disable them at the provider | When their last token expires |
| Their spending, now | [Pause their budget](administration.md#pause-a-user-or-end-their-budget) | At their next payment |
| Every token, now | Take `jwt` out of `LPB_AUTH`, and restart | At once |

## Let AI clients sign in over MCP

An MCP client, such as Claude Code, can send the person to your provider and come back with a token. Add:

```text
LPB_MCP=true
LPB_MCP_RESOURCE=https://engine.example.com/mcp
```

- `LPB_MCP_RESOURCE` is the public address of the MCP endpoint. Clients read it, and your provider's address, from the
  engine.
- **It is a second audience.** The provider issues tokens for that address to the MCP client, and for
  `LPB_JWT_AUDIENCE` to everything else. Each is refused at the other's door. The engine does not start if both settings
  have the same value.
- Register each MCP client at your provider, as a public client that uses PKCE. The engine cannot register it.

[The MCP contract](../contracts/mcp.md#authentication) has the details.

## Try it with Keycloak

The repository has a Keycloak that is already set up, for the
[self-hosted payment stack](payments-setup.md#self-hosted-payments) on your own machine.
[Its README](../../deploy/dev-stack/keycloak/README.md) starts it, gets a token, and connects Claude Code. It runs
without TLS and is not a production set-up. To copy into your own Keycloak:

| Setting in its realm file | What it does |
| --- | --- |
| `access.token.header.type.rfc9068` on each client | Sends `typ: at+jwt` |
| An audience mapper on each client | Puts the engine's name, or the MCP address, in `aud` |
| Client scopes named `jobs.run`, `jobs.read`, `costs.read` and `discover` | Become the permissions |

For administrators, add a *hardcoded claim* mapper named after your role claim to a client scope that only the
administrators' role may have.

## Use a credential of your own

If your gateway sends its own signed header, or you read client certificates, write a class with an `authenticate`
method. It returns the `ActorContext` of the caller, returns `None` when the request has no credential of its kind, or
raises `NotAuthenticated` when the credential is bad. The engine asks it before it looks at engine keys.

[Extend the engine](../design-docs/extending-the-engine.md#service-mode) has a complete, tested example: a gateway that
signs the user's name, and the script that starts the engine with it.

**Never trust a header that is not signed.** Anyone who can reach the engine can send one.

## How this guide was checked

On 22 December 2026, on Linux, with Keycloak 26.8.1 and a build of the code this page came with:

- **Run:** a client's token on `/v1/me`; the list of people with no budget, and a job before and after one was given;
  each role in the role claim, and an unknown one; a changed token, one from another issuer, and one whose
  issuer cannot be reached; a REST token at the MCP endpoint; and an engine with
  no tenant setting, which does not start.
- **Not run:** any other identity provider, and a person's sign-in in a browser. Claude Code's sign-in through Keycloak
  was tested earlier, on another release ([evidence](../references/evidence/2026-12-09-iss-30-mcp-claude-code.md)).
