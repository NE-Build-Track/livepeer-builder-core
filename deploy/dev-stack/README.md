# Dev stack

An optional local stack for driving the engine against real Livepeer payment components. It is not
part of CI. Its engine is in the `both` role, the default: self-hosted payments, as one deployment with
one listener. A payment clearinghouse and an enterprise that uses it are the two projects beside this
one ([../README.md](../README.md)); there the upstream program this stack calls `clearinghouse` is the
service `batteries`, and "payment clearinghouse" means the engine in its `clearinghouse` role.
**Orchestrators and runners are assumed to exist on the network**, so the stack runs the payment side,
discovery and the engine:

| Service | What it is |
| --- | --- |
| `clearinghouse` | Clearinghouse Batteries `3ce0471` (v0.0.3 and three commits: Go 1.27.4 and a klauspost/compress fix): authorization webhook, management API, embedded Kafka, accounting |
| `signer` | livepeer/node `7fafb26` remote signer (v1.0.13). It only signs payments |
| `discovery` | livepeer/node `7fafb26` `livepeer-discovery` (v1.0.13), on `127.0.0.1:8939`. It polls four sources (`config/discovery.toml`): `onchain-discovery` below, `ai.eliteencoder.net:8936`'s discovery (ai1, ai2, hky, xodeapp), `controlcenter-api.livepeer.live`'s aggregate of orchestrators whose own `/discovery` does not answer, and `orch-eu-central.open-pool.com`'s own `/discovery`, which none of the others listed on 19 December 2026. When two sources list one runner, the newer `observed_at` wins. Its `GET /discovery` is all the engine reads ([contract](../../docs/contracts/discovery.md)) |
| `onchain-discovery` | [livepeer-onchain-discovery](https://github.com/NE-Build-Track/livepeer-onchain-discovery): the active orchestrators registered in the AI Service Registry on Arbitrum, in node's discovery format. It shares `discovery`'s network namespace and listens on its loopback (`127.0.0.1:8941`), so only `discovery` reaches it |
| `engine` | This repository, built from the checkout and served with `lpb serve` on `127.0.0.1:8080`. It reads runners from discovery (`LPB_DISCOVERY_URL`) |

Upstream sources are built from the pinned commits
([upstream-baseline](../../docs/references/upstream-baseline.md)), so the first build takes a while.
A daily GitHub Actions check
([upstream-baseline](../../docs/references/upstream-baseline.md#watching-for-updates)) compares the
SHAs on `main` and every `releases/*` branch with livepeer/node, Batteries and the SDK, and opens one
`upstream-update` issue per branch and dependency that has moved.

## Prerequisites

- A **payer keystore** whose account has a funded TicketBroker deposit and reserve on Arbitrum One.
- An **Arbitrum One RPC URL**. It may contain an API key; it lives only in `secrets/rpc-url`, which
  the signer reads, and in `.env` as `LIVEPEER_ONCHAIN_DISCOVERY_RPC_URL`, which `onchain-discovery`
  reads from its environment. No other container receives it: the engine's settings are a file of its own,
  `engine.env`.
- No orchestrator list. `onchain-discovery` reads the chain's registrations hourly (its directory
  interval) and GETs each registered orchestrator's `/discovery` every 30 seconds (`--refresh-interval`).
  `discovery` GETs its four sources every 30 seconds (`RefreshInterval`). Both use livepeer/node's
  collector: TLS is verified with the system trust store, and a runner without `observed_at`, or one
  stamped more than 30 seconds ahead, is dropped. The combined document was 2.25 MB on 14 December, under
  node's 3 MiB limit. The engine still refuses an untrusted certificate when it calls a runner.

## Start

```sh
cd deploy/dev-stack
python3 config/init-secrets.py            # Batteries creds, engine token, webhook, Kafka users
# add (mode 0600; no trailing newline): secrets/rpc-url, secrets/keystore.json, secrets/keystore-password
cp .env.example .env && chmod 600 .env     # fill LIVEPEER_ONCHAIN_DISCOVERY_RPC_URL
                                           #   (the address in secrets/rpc-url)
cp engine.env.example engine.env && chmod 600 engine.env
                                           # fill LPB_BATTERIES_TOKEN (secrets/engine-token),
                                           # LPB_BATTERIES_GRANTS_TOKEN (secrets/grant-desk-token;
                                           #   turns on the tenant desk, which onboards a tenant),
                                           # LPB_SECRET_KEY (uv run lpb gen-secret-key)
docker compose up -d --build clearinghouse signer
docker compose up -d --build engine
docker compose up -d discovery onchain-discovery
```

Both files come before the first `docker compose` command. Compose reads `.env` for the values
`compose.yaml` names, and hands it to no container, so the RPC URL reaches `onchain-discovery` alone. The
engine's `env_file` names `engine.env`, and Compose loads no service of the project without it ("env file
... not found"). The engine is handed every line of `engine.env` as written: an `LPB_` setting added there
reaches it, and a variable exported in the shell does not replace one, as it would a value Compose reads
from `.env`.

Check the signer: `docker compose exec clearinghouse curl -s http://127.0.0.1:8938/readyz` (it checks
chain funds and price policy). Check discovery: `curl -s http://127.0.0.1:8939/discovery` (the runners
the engine sees; its first entry lists each source that answered). Readiness is on the metrics port,
`127.0.0.1:8940/readyz`, which is not published. The chain's own count is onchain-discovery's `/readyz`
on discovery's loopback (`orchestrators` registered, `serving` answered); its image has no shell, so ask
from a throwaway container in that namespace:
`docker run --rm --network container:livepeer-builder-dev-discovery-1 curlimages/curl -s http://127.0.0.1:8941/readyz`.

## Use

```sh
docker compose exec engine lpb bootstrap-admin            # prints the clearinghouse admin token once
ADMIN=lpk_...
curl -s -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -d '{"name":"Dev","amount":{"amount":"5","currency":"USD"},"operation_ref":"dev-onboard"}' \
  http://127.0.0.1:8080/v1/clearinghouse/tenants        # onboards a tenant: its grant, and its admin key
TENANT=...                                              # "tenant_id" in the answer: the grant's id
curl -s -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -d '{"kind":"actor","actor_id":"alice","tenant_id":"'$TENANT'","operation_ref":"dev-key-alice"}' \
  http://127.0.0.1:8080/v1/keys                                                        # an actor key
curl -s -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -d '{"amount":{"amount":"1","currency":"USD"},"operation_ref":"dev-allot-alice"}' \
  http://127.0.0.1:8080/v1/clearinghouse/tenants/$TENANT/actors/alice/allocation  # explicit allotment
ALICE=lpk_...
curl -s http://127.0.0.1:8080/v1/offerings                                             # public, no key
curl -s -i -H "Authorization: Bearer $ALICE" -H 'Content-Type: application/json' \
  -d '{"app":"<app from offerings>","path":"/v1/embeddings","payload":{"model":"...","input":"hi"}}' \
  http://127.0.0.1:8080/v1/jobs
```

A tenant's id is its grant's id, so the allotment names no grant: it is allotted from the grant of the
tenant in the path ([payments.md](../../docs/contracts/payments.md#tenants)). Onboarding answers with the
tenant's first admin key too, shown once: the tenant's own admin allots with it, for that tenant only, at
`/v1/clearinghouse/actors/alice/allocation`, which names no tenant: the tenant is the key's. The path
that names the tenant is the clearinghouse admin's, and refuses the tenant's key.

`GET /v1/clearinghouse/tenants` lists the tenants with each grant's balance. A grant created with the
Batteries CLI (`grant create`) is a tenant as well: its id is the tenant's id.

Check attribution with `GET /v1/jobs/{id}/cost` and
`GET /v1/costs/reconciliation?actor_id=alice&tenant_id=$TENANT`.

For MCP and sign-in through an identity provider, add the Keycloak overlay:
[keycloak/README.md](keycloak/README.md). It runs the engine with `LPB_AUTH=jwt,api_keys` and
`LPB_MCP=true`.

## Status (19 October, at the pins of that day)

- **Session-log attribution works live** on node v1.0.2 and the NE-Build-Track pins: entries
  `matched`, reconciliation `balanced` ([evidence](../../docs/references/evidence/2026-10-19-dev-stack-session-log.md)).
- **Stacks created before 16 October** lack the `grant-desk` credential, and their `builder-engine`
  credential lacks `grants.fund`. Add both to `secrets/clearinghouse.toml` (as `config/init-secrets.py`
  writes them), save the grant-desk secret as `secrets/grant-desk-token`, set
  `LPB_BATTERIES_GRANTS_TOKEN` in `engine.env`, and recreate `clearinghouse` and `engine`. Without the
  grants token the engine starts with the tenant desk off (onboarding and the tenant list are absent).
- **Stacks created before 18 November 2026** have a `grant-desk` credential with `grants.read` and
  `grants.create` only. The tenant desk also needs `grants.fund` (to onboard a tenant with an amount),
  `grants.status` and `allocations.read`: add them to that credential in `secrets/clearinghouse.toml`
  and recreate `clearinghouse`. A stack that allotted actors under the tenant `default` from a grant
  made with the CLI keeps those allocations, and allots new ones under the grant's id
  ([payments.md](../../docs/contracts/payments.md#records-from-before-a-tenants-id-was-its-grants-id)).
- **T10 resolved:** the signer at `f970be6` pays orchestrators whose ticket recipient differs from
  their node address. Paid jobs on public orchestrators succeed and reconcile.
- **T9 resolved:** SDK PR 5 reads node's lower-case `"state"` key, so attempts record their `auth_id`
  with no shim.

See [the 14 October evidence](../../docs/references/evidence/2026-10-14-dev-stack-public-orchestrators.md)
and the [tech-debt tracker](../../docs/exec-plans/tech-debt-tracker.md).

## Notes

- **`secrets/`, `.env` and `engine.env` are git-ignored.** Keep the RPC URL and keys only there.
- **Image registry:** `IMAGE_REGISTRY` in `.env` prefixes the images this stack builds
  (`<registry>/livepeer-builder-dev/{clearinghouse,node,onchain-discovery,engine}`). This environment
  uses `registry.livepeer.tools`; leave it empty for local-only names. Builds never push; publishing an
  image is an explicit `docker compose push <service>`. Base images (`python`, Go) still come from
  Docker Hub.
- **Stacks on Batteries `ca09e47` need a rebuild** (`docker compose up -d --build clearinghouse`, then
  recreate the signer as below). v0.0.3 refuses a non-loopback bind without `unsafe@`, so the old
  `config/clearinghouse.toml` no longer starts it. On its first start it applies migrations `003` and
  `004` to the `paid-state` database; `ca09e47` then refuses to start on it ("unknown migration")
  ([the Batteries pin](../../docs/references/upstream-baseline.md#the-batteries-pin)).
- **Restarting `clearinghouse` needs the signer recreated.** The signer runs in clearinghouse's network
  namespace (`network_mode: service:clearinghouse`), so after clearinghouse restarts it stays on the old
  namespace and every payment fails `signer_unavailable`. Recreate it: `docker compose up -d
  --force-recreate --no-build signer` (seen live on 30 October,
  [evidence](../../docs/references/evidence/2026-10-30-m3-live-suite.md)).
- **Recreating `discovery` needs `onchain-discovery` recreated.** It runs in discovery's network
  namespace (`network_mode: service:discovery`), so after discovery is recreated it stays on the old
  namespace, `http://127.0.0.1:8941` no longer reaches it, and after 6 failed refreshes discovery drops
  the chain source. Recreate it: `docker compose up -d --force-recreate --no-build onchain-discovery`.
- **The signer container runs as root** (`user: "0:0"`) so its bind-mounted, owner-only secrets stay
  readable. Clearinghouse, discovery and onchain-discovery mount no secret and run as their images' own
  users. This is dev only.
- **Stacks created before 19 November 2026** have a `grant-desk` credential without `escrow.read`,
  which the wallet report (`GET /v1/clearinghouse/wallet`, #167) reads Batteries' escrow report with.
  Add it to that credential in `secrets/clearinghouse.toml` and recreate `clearinghouse`; until then
  the route answers 502. This stack runs Batteries without its on-chain listener, so the report's
  `escrow` is empty here: the deposit and reserve are reported once Batteries runs with
  `--enable-onchain-listener`, an RPC address of its own and the signer's address
  ([payments.md](../../docs/contracts/payments.md#the-wallet-report)).
- **The engine image runs as `lpb` (uid 10001)**, and `/.dockerignore` keeps `secrets/`, the env files,
  `.venv` and caches out of the build context. An `engine-data` volume created by an older, root-run
  image needs its ownership fixed once:
  `docker compose run --rm --user 0 engine chown -R 10001:10001 /data`.
- **The engine's management credential** (`builder-engine` in `secrets/clearinghouse.toml`) may
  `grants.fund` and has no `grants.*`. Batteries does not scope that permission to one grant, and a
  clearinghouse admin may top up any tenant's grant. `grant-desk` has what the tenant desk needs for
  `LPB_BATTERIES_GRANTS_TOKEN`. A stack created before that credential existed needs it added to
  `secrets/clearinghouse.toml`, plus `secrets/grant-desk-token`, before the engine can onboard or list
  tenants.
  Any deployment gives the engine the same permissions, which `config/init-secrets.py` writes:
  - `builder-engine` (`LPB_BATTERIES_TOKEN`): `grants.fund`, `allocations.create`, `allocations.fund`,
    `allocations.read`, `allocations.status`, `allocations.revoke`, `api_keys.create`, `api_keys.read`,
    `api_keys.revoke` and `usage.read`;
  - `grant-desk` (`LPB_BATTERIES_GRANTS_TOKEN`, optional): `grants.read`, `grants.create`,
    `grants.fund`, `grants.status`, `allocations.read` and, for the wallet report, `escrow.read`.
- **No pinned certificates.** The signer no longer discovers, so it needs no orchestrator certificates
  (T12 closed by D43). `config/pinned-certs/` is gone. The engine still verifies runner TLS against
  the system trust store.
- **Docker network error:** if Docker reports "all predefined address pools have been fully
  subnetted", run `docker network prune`.
