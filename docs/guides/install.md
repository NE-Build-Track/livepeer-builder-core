# Install the engine

This guide is for the person who runs the engine. At its end you have an engine service that lists what the
Livepeer network offers, an admin key, and an access key for one user.

The engine pays for nothing yet. Until payments are set up it refuses every job with 402, `not_provisioned`.
[Set up payments](payments-setup.md) is the next step.

To run the engine inside a Python application instead of as a service, read
[Choose an integration](choosing-an-integration.md) first.

## Choose how to install it

| | Python package | Docker image |
| --- | --- | --- |
| Good for | Trying the engine, or a host you already run Python services on | A host that runs containers |
| You need | Python 3.12 or later, with `venv` | Docker |
| You get it from | PyPI: `livepeer-builder` | Docker Hub: `tztcloud/livepeer-builder`, for `amd64` processors only |
| Its records are in | A SQLite file, or PostgreSQL | The same, with the file on a Docker volume |

If you will pay with your own wallet, skip to [Set up payments](payments-setup.md#self-hosted-payments). Its Compose
project builds the engine together with the services that pay.

## Before you start

**A discovery address.** The engine has no built-in list of orchestrators, the operators whose machines run the
jobs. It reads the list from an address you give it, and it does not start without one. The examples here use one
orchestrator's own public list:

```text
https://orch-eu-central.open-pool.com:443/discovery
```

It is enough to try the engine. It names one orchestrator, so replace it before you depend on it: the self-hosted
payment stack runs a discovery service over the whole network, and a payment clearinghouse serves a runner list.
Give the whole address, `/discovery` included.

**`curl` and `jq`,** which the checks below use.

**bash.** The commands are written for it. If your terminal runs another shell, start `bash` first.

## Install the Python package

### 1. Install, and check the package

On Ubuntu and Debian, `venv` is a package of its own: `sudo apt install python3-venv`.

```sh
umask 077                         # the files made here hold keys: only you can read them
set -C                            # and no step replaces one that exists
mkdir livepeer-engine
cd livepeer-engine
python3 -m venv .venv
. .venv/bin/activate
pip install "livepeer-builder[server]==0.5.0"
lpb smoke
```

**Keep `set -C` on, and set both lines again in each new terminal.** Some steps below save a key that is shown once. Run
twice, such a step would replace your only copy with an error message. With `set -C` the shell answers `cannot
overwrite existing file` instead, and the file stays as it was.

`lpb smoke` creates a throwaway database, starts an engine, checks it and stops it. It prints `"ok": true` and exits
0. The line `discovery failed` and `"discovery_fresh": false` are expected here: the smoke test has no network to
read.

Add `postgres` for a PostgreSQL database and `mcp` for the MCP endpoint, for example
`livepeer-builder[server,postgres,mcp]`.

### 2. Write the settings

```sh
cat > engine.env <<'EOF'
LPB_DATABASE_URL=sqlite+aiosqlite:///./livepeer-builder.db
LPB_DISCOVERY_URL=https://orch-eu-central.open-pool.com:443/discovery
EOF
set -a; . ./engine.env; set +a    # every command below reads these from the environment
```

The database path is relative to the folder you start the engine in. For a service, write an absolute path, which
has four slashes: `sqlite+aiosqlite:////var/lib/livepeer/livepeer-builder.db`. Every setting is in
[RELIABILITY.md](../RELIABILITY.md#configuration).

### 3. Create the database and the first admin key

```sh
lpb migrate
lpb bootstrap-admin > admin.json
```

`lpb migrate` prints `"revision": "0100"`. `lpb bootstrap-admin` works once for each database and shows the key once,
so keep `admin.json` as you keep a password. The engine stores only a hash of the key and cannot show it again.

### 4. Start it

```sh
lpb serve
```

It listens on `127.0.0.1:8080` until you stop it with Ctrl+C. Change the address with `LPB_HTTP_HOST` and
`LPB_HTTP_PORT`.

### 5. Check it

In a second terminal, in the same folder. The first check asks again, up to 30 times, until the engine answers:

```sh
ENGINE=http://127.0.0.1:8080
curl -sf -m 5 --retry 30 --retry-delay 1 --retry-all-errors $ENGINE/readyz | jq '{ready, discovery_fresh, discovery_error, version}'
curl -s $ENGINE/v1/offerings | jq 'map({app, modes, ready_count})'
curl -s -o /dev/null -w '%{http_code}\n' -X POST $ENGINE/v1/jobs -H 'Content-Type: application/json' -d '{"app":"x"}'
```

| Check | Expect |
| --- | --- |
| `readyz` | `"ready": true`, `"discovery_fresh": true` and no `discovery_error` |
| `offerings` | A list that is not empty. Each entry is an app the network can run |
| The job with no key | `401`: nobody runs a job without a credential |

`"ready": true` alone does not prove that the engine can reach the network. It stays `true` when discovery fails, so
read `discovery_fresh` as well.

### 6. Give one user a key

```sh
umask 077; set -C
ADMIN=$(jq -r .token admin.json)
curl -s $ENGINE/v1/keys -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -d '{"kind":"actor","actor_id":"alice","tenant_id":"default","operation_ref":"key-alice"}' > alice.json
curl -s $ENGINE/v1/me -H "Authorization: Bearer $(jq -r .token alice.json)" | jq
```

The last command answers with who the key belongs to: `alice`, in the tenant `default`, with the permissions
`discover`, `jobs.run`, `jobs.read` and `costs.read`.

- An **actor** is one user of the engine, or one application. The engine records each job and its cost against it.
- A **tenant** is an organization whose actors share a budget. Here it is only a name. When you set up payments, the
  tenant gets an id from its budget, and you issue its actors' keys again with that id.
- `operation_ref` names this command, so that sending it twice issues one key.

**If the answer was lost,** `alice.json` is empty. Delete it and send the command again. When the engine had already
issued the key, it answers `"replayed": true` and `"token": null`: it cannot show the token a second time. Replace the
key, under a new reference, and save that answer:

```sh
rm alice.json
KEY=$(curl -s $ENGINE/v1/keys -H "Authorization: Bearer $ADMIN" | jq -r '.[] | select(.actor_id == "alice" and .revoked_at == null) | .key_id')
curl -s -X POST $ENGINE/v1/keys/$KEY/rotate -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -d '{"operation_ref":"rotate-alice"}' > alice.json
```

If your users already sign in through an identity provider, they need no engine key. The engine can accept that
provider's tokens: [Let people sign in with your identity provider](enterprise-sign-in.md).

## Install the Docker image

The published image is for `amd64` processors, those of Intel and AMD: `uname -m` prints `x86_64` on one.

**On another kind,** such as `arm64`, build the image first, which needs Git. The commands further down then use your
build, because it has the same name:

```sh
git clone --depth 1 --branch v0.5.0 https://github.com/NE-Build-Track/livepeer-builder-core.git
docker build -f livepeer-builder-core/deploy/dev-stack/engine/Dockerfile -t tztcloud/livepeer-builder:0.5.0 \
  livepeer-builder-core
```

Keep your keys out of that clone. Git would offer to commit them, and the next build would copy them into the image.

**On every processor:**

```sh
umask 077; set -C                 # as in step 1 above: only you read the keys, and no step replaces one
mkdir livepeer-engine
cd livepeer-engine
docker run --rm tztcloud/livepeer-builder:0.5.0 lpb smoke
docker run -d --name livepeer-engine -p 127.0.0.1:8080:8080 -v livepeer-engine-data:/data \
  -e LPB_DISCOVERY_URL=https://orch-eu-central.open-pool.com:443/discovery tztcloud/livepeer-builder:0.5.0
curl -sf -m 5 --retry 30 --retry-delay 1 --retry-all-errors -o /dev/null http://127.0.0.1:8080/readyz  # wait for it
docker exec livepeer-engine lpb bootstrap-admin > admin.json
```

The image has every extra, runs as an unprivileged user, and keeps its database on the volume. It creates the database
when it starts. Continue with [step 5](#5-check-it), in the folder that holds `admin.json`.

Once you have more settings, put them in a file that only you can read and replace `-e` with `--env-file`. Docker
passes the file's lines as they are written, so do not quote the values.

## Before other people depend on it

| Do this | Because |
| --- | --- |
| Run **one engine process for each database** | A second one is not detected, and its start ends or requeues the jobs the first is running. Do not start several workers or replicas ([engine.md](../contracts/engine.md#deployment-performance-and-recovery-assumptions)) |
| Put a proxy with TLS in front of it, and publish only the proxy | The engine serves plain HTTP, and every request carries a key |
| Keep the admin routes away from the public address | By default one listener serves everything. `LPB_HTTP_PRIVATE_PORT` moves the clearinghouse admin's routes to a second, private one ([access.md](../contracts/access.md#listeners)) |
| Back up the database, and keep `LPB_SECRET_KEY` somewhere else | You need both to restore payments. The key is part of [payment setup](payments-setup.md) ([back it up](operations.md#back-it-up)) |
| Watch `/readyz` | It reports discovery, cost sync and the job queue. `/livez` says only that the process answers |
| Decide between SQLite and PostgreSQL now | Nothing copies records from one to the other. For PostgreSQL set `LPB_DATABASE_URL=postgresql+asyncpg://…` |

To run it from day to day, read [Operate the engine](operations.md).

## When something goes wrong

| What you see | Cause, and what to do |
| --- | --- |
| `LPB_DISCOVERY_URL is required to start the engine` | The setting is not in the environment of the process. In a new terminal, load `engine.env` again |
| `/v1/offerings` is `[]` and `discovery_error` is set | The engine cannot read the discovery address. Open the address with `curl`; check that it ends in `/discovery` |
| `an admin key already exists` | `lpb bootstrap-admin` has run on this database. Use the key it printed, in `admin.json` |
| `cannot overwrite existing file` | The step has run before, and its file is kept. Use the file |
| 401 with a key you have just saved | Look at the saved answer. `"token": null` means that a repeat was answered: [replace the key](#6-give-one-user-a-key) |
| `ensurepip is not available` | Python's `venv` is not installed. On Ubuntu and Debian: `sudo apt install python3-venv` |
| The admin key is lost, and no other admin key exists | No command issues a second first key. On an engine with nothing to keep, start again with a new database |
| `LPB_MCP=true needs: pip install 'livepeer-builder[mcp]'` | Install the `mcp` extra |
| The engine refuses to start and names two revisions | The database belongs to another release ([migrations](../contracts/persistence.md#migrations)) |
| A job answers 402, `not_provisioned` | The user has no allocation. This is expected until you [set up payments](payments-setup.md) |

## How this guide was checked

On 24 December 2026, on Linux (`amd64`), with version 0.5.0: the package on Python 3.14, in an empty Ubuntu 26.04
container; the published image; and an image built from the tag. macOS, Windows and other processors were not tried.
