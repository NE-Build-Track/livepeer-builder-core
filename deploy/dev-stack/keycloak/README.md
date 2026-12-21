# An identity provider for the dev stack

An optional overlay on [the dev stack](../README.md) for the MCP endpoint's OAuth journey (ISS-30,
[access.md](../../../docs/contracts/access.md)). It adds Keycloak 26.8.1 with one local realm, and
restarts the engine with `LPB_AUTH=jwt,api_keys` and `LPB_MCP=true`. The engine then takes Keycloak's
access tokens beside its own `lpk_` keys, and serves MCP at `http://localhost:8080/mcp` with an
[RFC 9728](https://www.rfc-editor.org/rfc/rfc9728) document that names Keycloak. It is not part of CI.

The realm is `livepeer`, derived from the console's (builder-core-console `deploy/keycloak`). The issuer
is `http://localhost:8190/realms/livepeer`. Claude Code refuses to send a token request to any http
endpoint except `localhost`, `127.0.0.1` and `::1`, so the issuer is that name, published on the host at
`127.0.0.1:8190`. Inside the engine's container `localhost` is the engine itself, so `LPB_JWT_JWKS_URL`
points at `keycloak.localhost`, a network alias of the Keycloak container. Port 8190 is clear of the
console's Keycloak (8180) and the clearinghouse project's public listener (8180).

| Client | Kind | Audience | Use |
| --- | --- | --- | --- |
| `claude-code` | public, authorization code with PKCE (S256), callback `http://localhost:33418/callback` | `http://localhost:8080/mcp` only | an MCP host such as Claude Code, pre-registered (no dynamic registration) |
| `rest-builder` | confidential, client credentials | `https://engine.builder.local` only (REST's) | shows that a REST token is refused at the MCP endpoint |

Both clients' tokens carry `discover`, `jobs.run`, `jobs.read` and `costs.read`, which only the
`builder` role may hold. The MCP host's client offers those as optional scopes, because Keycloak
rejects an authorization request that names a default scope, and Claude Code asks for them by name.
It also offers `offline_access`, which Claude Code asks for so it can refresh the token. A user
holds that scope only with the realm role of the same name, which alice and bob have. The users are
`alice` and `bob` (role `builder`, password `DEMO_PASSWORD`). Their engine actor is the token's `sub`:
alice is `3c446b40-7123-45f1-bbdd-482f8025d1d5`, bob is `14a5c7ce-7de4-44a0-a1fd-b5855d63116f`. Every
token's tenant is `LPB_JWT_TENANT_ID`.

## Start

The tenant's id exists only after onboarding, so start the dev stack as its README says first, and
onboard a tenant with the clearinghouse admin key (`ADMIN`, `TENANT`). Then:

```sh
cd deploy/dev-stack
echo "LPB_JWT_TENANT_ID=$TENANT" >> engine.env   # the engine's own file; without it the engine does not start
cp keycloak/.env.example keycloak/.env && chmod 600 keycloak/.env   # set each empty value
docker compose -f compose.yaml -f keycloak/compose.yaml up -d keycloak engine
curl -s http://localhost:8080/.well-known/oauth-protected-resource/mcp   # names the issuer
```

Allot each user's actor, as an actor with a key is allotted:

```sh
curl -s -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -d '{"amount":{"amount":"0.05","currency":"USD"},"operation_ref":"dev-allot-alice-oauth"}' \
  http://127.0.0.1:8080/v1/clearinghouse/tenants/$TENANT/actors/3c446b40-7123-45f1-bbdd-482f8025d1d5/allocation
```

Stop the overlay with the same two `-f` files. Started without them, the engine is back on `lpk_`
keys only and has no MCP endpoint.

## Connect Claude Code

With an actor key (`ALICE=lpk_...`, from `POST /v1/keys` as the dev stack's README shows):

```sh
claude mcp add --transport http lpb-key http://localhost:8080/mcp --header "Authorization: Bearer $ALICE"
```

With OAuth through Keycloak:

```sh
claude mcp add --transport http lpb-oauth http://localhost:8080/mcp --client-id claude-code --callback-port 33418
```

Then run `/mcp` in Claude Code and authenticate `lpb-oauth`: the browser opens Keycloak's sign-in, and
after alice signs in Claude Code holds a token whose audience is the endpoint. The tools answer as
alice's actor, and `whoami` shows her `sub`.

A REST token is refused at the MCP endpoint, and an MCP token at REST:

```sh
# From deploy/dev-stack. Compose reads keycloak/.env into Keycloak; this shell does not, until sourced.
# set -e and pipefail stop the shell when the token request fails, before the two curls below.
# jq prints nothing and exits unless access_token is a non-empty string, so REST is never the word null.
set -euo pipefail
set -a && . ./keycloak/.env && set +a
REST=$(curl -sf -d grant_type=client_credentials -d client_id=rest-builder \
  -d client_secret="$REST_BUILDER_CLIENT_SECRET" \
  http://localhost:8190/realms/livepeer/protocol/openid-connect/token \
  | jq -er 'select(.access_token | type == "string" and length > 0) | .access_token')
curl -s -i -H "Authorization: Bearer $REST" http://127.0.0.1:8080/v1/me     # 200: REST's audience
curl -s -i -X POST -H "Authorization: Bearer $REST" -H 'Accept: application/json, text/event-stream' \
  -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' \
  http://localhost:8080/mcp                                                  # 401: not the resource
```

## Notes

- **Dev only.** The realm runs over http (`sslRequired: none`, `LPB_JWT_ALLOW_HTTP=true`) with
  `start-dev`, and `keycloak/.env` holds the passwords. It is git-ignored. `localhost` is a secure
  context, so Keycloak marks the session cookie `Secure`; a browser still sends it there.
- **Access tokens live 300 seconds**, under the engine's `LPB_JWT_MAX_LIFETIME_S` (3600). Claude Code
  refreshes them.
- **Nobody is an admin by token here.** The overlay leaves `LPB_JWT_ROLE_CLAIM` unset, so admin commands
  take the engine's own admin key ([the role claim](../../../docs/contracts/access.md#the-role-claim)).
- **The `claude-code` client is pre-registered and asks for no consent.** Keycloak publishes a
  registration endpoint, but its default Trusted Hosts policy refuses anonymous registration (403),
  so an MCP host cannot register itself. A deployment registers each MCP host with its identity
  provider as here ([the ISS-30 guide](../../../docs/design-docs/m4-guides/iss-30-mcp.md)).
