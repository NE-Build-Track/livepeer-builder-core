# Set up payments

This guide is for the person who runs the engine. At its end, one user has a budget and has run one paid job, and you
have read what the job cost.

**This spends real money.** A paid job sends ETH-backed payments on Arbitrum One to the orchestrator that runs it.
Nothing before the first job pays an orchestrator, but funding a wallet is itself a transaction. Each step below
says what it costs.

## Five terms

| Term | What it is | Does money move? |
| --- | --- | --- |
| **Wallet** | The Ethereum account that pays orchestrators. A service called the **signer** holds its key and signs each payment | When a job runs |
| **Deposit and reserve** | ETH the wallet has locked in Livepeer's TicketBroker contract. Payments are drawn from the deposit; the reserve backs them if the deposit runs out | When you fund them |
| **Grant** | A tenant's budget: a figure in the ledger of **Batteries**, the service that approves each payment and records its charge | No |
| **Allocation** | One user's share of the grant. A user without one cannot run a job | No |
| **Fee** | What a job cost. Batteries charges it to the user's allocation | When the job runs |

A grant is not backed by anything: you can create a grant of $100 on an empty wallet, and its jobs will be refused.
Keep the deposit above the total of the grants you have not spent.

**An allocation limits spending, but not exactly.** Batteries approves a payment while the balance is above zero and
charges it afterwards, so a job can take the balance below zero ([allowance](../contracts/payments.md#allowance)).

## Choose who holds the wallet

| | Self-hosted payments | A payment clearinghouse |
| --- | --- | --- |
| Who holds the wallet and its ETH | You | The clearinghouse's operator |
| What you run | The engine, Batteries, the signer and discovery | The engine |
| What you need | A funded wallet and an Arbitrum One RPC address | Four values from the operator |
| Whom you trust with payments | Nobody else | The operator, with your budget and your usage records |
| Choose it when | You can keep a wallet's key safe and keep it funded | You want to pay for jobs without holding ETH |

Jobs run the same way in both, and your application's code is the same. **In both, the orchestrator that runs a job
sees its input and its output.** A clearinghouse sees neither.

This project does not operate a
clearinghouse; someone has to run one for you, or [you run one for others](#run-a-clearinghouse-for-others). The
two arrangements are drawn in [deployment topologies](../design-docs/architecture-diagrams.md#12-deployment-topologies).

MCP does not affect this choice. It can be turned on in an engine with either arrangement.

## Self-hosted payments

The Compose project [deploy/dev-stack/](../../deploy/dev-stack/README.md) runs everything on one host, its own engine
included. If the engine of the [install guide](install.md) is running, stop it first: both use port 8080.

**You need:**

- Docker with Compose, Git, Python 3, `curl`, `jq` and `openssl`;
- an Arbitrum One RPC address, from a node of your own or an RPC provider;
- ETH on Arbitrum One: for the deposit, the reserve and the gas of one transaction.

**Use a wallet that no other signer uses.** Each signer has a Batteries ledger of its own, and neither ledger knows
what the other has approved. Together they can promise more than the wallet holds, and neither shows all that was
spent. Several applications can still share one wallet, as users of one engine or as tenants of one
[clearinghouse](#run-a-clearinghouse-for-others): then one signer signs every payment, and one ledger holds them all.

**Run the commands in bash.** Another shell may refuse some of them, `read -s` for one. To be sure, start `bash` first.

### 1. Get the project and make its secrets

```sh
git clone --depth 1 --branch v0.5.0 https://github.com/NE-Build-Track/livepeer-builder-core.git
cd livepeer-builder-core/deploy/dev-stack
umask 077                                   # every file made here is readable by you alone
set -C                                      # and no step replaces a file that exists
python3 config/init-secrets.py              # the credentials the services use with each other
read -rsp 'Arbitrum One RPC address: ' RPC && [ -n "$RPC" ] && printf %s "$RPC" > secrets/rpc-url; unset RPC
```

**Keep `set -C` on, and set both lines again in each new terminal.** Some steps make a key or a password that exists
nowhere else. Run twice, such a step would replace it, and what it protected would be lost.

Then write the two settings files. Compose reads `.env`; the engine reads `engine.env`.

```sh
[ -s secrets/rpc-url ] && printf 'IMAGE_REGISTRY=\nLIVEPEER_ONCHAIN_DISCOVERY_RPC_URL=%s\n' "$(cat secrets/rpc-url)" > .env
{
  grep -v '=$' engine.env.example           # the example, without its three empty values
  echo "LPB_BATTERIES_TOKEN=$(cat secrets/engine-token)"
  echo "LPB_BATTERIES_GRANTS_TOKEN=$(cat secrets/grant-desk-token)"
  echo "LPB_SECRET_KEY=$(openssl rand -base64 32 | tr '+/' '-_')"
} > engine.env
```

If there is no `.env` afterwards, the RPC address was not saved. Run the `read` line again, and then this block. The shell
refuses to replace `engine.env`, which is already good.

`LPB_SECRET_KEY` encrypts the payment keys in the engine's database. **Keep a copy of it apart from the database's
backups.** Without it the stored payment keys cannot be read.

### 2. Add the wallet

Build the signer's image. The first build compiles it from source, so it takes a while:

```sh
docker compose build signer
```

To make a new wallet:

```sh
openssl rand -hex 32 | tr -d '\n' > secrets/keystore-password
docker run --rm --network none --user 0:0 -v "$PWD/secrets:/keys" --entrypoint livepeer-chain \
  livepeer-builder-dev/node:9edd18d account create \
  --keystore-file /keys/keystore.json --keystore-password-file /keys/keystore-password
```

It prints the wallet's address. **Back up both files now.** Whoever has them has the ETH, and nobody can recover it
without them.

To use a wallet you have, copy its encrypted key file to `secrets/keystore.json` and its password to
`secrets/keystore-password`, with no newline at the end.

### 3. Fund the wallet

`chain` runs the node's own wallet tool with the stack's files. Nothing it does is sent to the network unless you add
`--submit`.

```sh
docker compose up -d --build clearinghouse  # the wallet tool uses this container's network
chain() {
  docker compose run --rm --no-deps --entrypoint livepeer-chain signer --config "" --data-dir /tmp/chain \
    --rpc-url-file /run/secrets/rpc-url --keystore-file /run/secrets/keystore.json \
    --keystore-password-file /run/secrets/keystore-password "$@"
}
chain account get                           # the address, and the ETH it holds
```

Send ETH on Arbitrum One to that address, and check with `chain account get` that it arrived. Then see what the
funding transaction would do:

```sh
chain ticketbroker fund --deposit <ETH> --reserve <ETH>
```

It prints the amounts, the gas and `Submitted: false`. It fails with `transaction simulation failed` when the wallet
holds less ETH than the two amounts and the gas. If the figures are right, run the same command with `--submit`. **This
moves the ETH from the wallet into the contract**, and costs gas. Check the result:

```sh
chain ticketbroker get                      # Deposit and Reserve, both above zero
```

**How much?** Both must be above zero, and the signer signs no single payment ticket worth more than the deposit. The
smallest amounts that work have not been measured. This project's own paid tests ran with 0.2188 ETH deposited and
0.12 ETH in reserve. One orchestrator can claim only a small part of a reserve (0.0012 ETH of that one), so a very
small reserve may be refused.

**To take the ETH back,** run `chain ticketbroker unlock --submit`. `chain ticketbroker get` then shows the funding
status `Unlocking`, and `Withdraw round`, the round in which you can withdraw. (`Projected withdraw round` is only a
forecast, for a wallet that is still locked.) When the status is `Unlocked`, run `chain ticketbroker withdraw --submit`.
The unlock period was two rounds when this was written.

### 4. Start it, and check both halves

```sh
docker compose up -d --build
sleep 30                                    # the signer reads the chain before it is ready
docker compose exec -T engine lpb payments check | jq '{ok, probes: [.probes[] | {name, outcome}]}'
docker compose exec -T clearinghouse curl -s -w ' %{http_code}\n' http://127.0.0.1:8938/readyz
```

This costs nothing. You need both answers:

- `lpb payments check` reports `"ok": true`, with `signer`, `batteries` and `batteries_grants` each `ok`. It proves that
  the services answer the engine. **It passes with an empty wallet.**
- The signer's `readyz` answers `200`. It checks the wallet's funds and the chain. With an empty wallet it answers
  `signer payment dependencies unavailable 503`.

The service named `clearinghouse` here is Batteries; it keeps the upstream program's name.

### 5. Give a tenant a grant, and a user an allocation

```sh
ENGINE=http://127.0.0.1:8080
docker compose exec -T engine lpb bootstrap-admin > secrets/admin.json
admin() { curl -s -H "Authorization: Bearer $(jq -r .token secrets/admin.json)" -H 'Content-Type: application/json' "$@"; }

admin $ENGINE/v1/clearinghouse/tenants \
  -d '{"name":"Acme","amount":{"amount":"5","currency":"USD"},"operation_ref":"onboard-acme"}' > secrets/acme.json
TENANT=$(jq -r .tenant_id secrets/acme.json)

admin $ENGINE/v1/clearinghouse/tenants/$TENANT/actors/alice/allocation \
  -d '{"amount":{"amount":"1","currency":"USD"},"operation_ref":"allot-alice"}' | jq '{actor_id, status}'

admin $ENGINE/v1/keys \
  -d '{"kind":"actor","actor_id":"alice","tenant_id":"'$TENANT'","operation_ref":"key-alice"}' > secrets/alice.json
```

This costs nothing. Acme now has a grant of $5, and alice may spend $1 of it: her allocation is `active`.

- **The tenant's id is its grant's id.** Use it as the `tenant_id` of each of the tenant's users.
- `secrets/acme.json` holds the tenant's own admin key, shown once, at `.admin_key.token`. With it Acme's admin can
  manage Acme's users and nobody else's.
- Each command has an `operation_ref`. If an answer is lost, send the command again with the same reference: nothing is
  created or paid out twice.

#### If an answer was lost

Its file is empty or holds an error, and `set -C` keeps the command from writing to it again. Look before you delete
anything.

**Acme's:**

```sh
jq '{tenant_id, name}' secrets/acme.json    # an id means that the file is good: keep it
```

If there is no id, delete that one file, and send the onboarding command and the `TENANT=` line again, unchanged. The
answer has the tenant's id. It cannot show the key a second time. If `jq .admin_key.token secrets/acme.json` prints
`null`, Acme's admin key is lost, so issue another one:

```sh
admin $ENGINE/v1/clearinghouse/tenants/$TENANT/keys \
  -d '{"kind":"tenant_admin","actor_id":"acme-admin-2","operation_ref":"key-acme-admin-2"}' > secrets/acme-admin.json
```

**Alice's key.** Delete the file only if it holds no key, and send the same command again:

```sh
jq -e .token secrets/alice.json > /dev/null || rm secrets/alice.json    # a file with a key stays
admin $ENGINE/v1/keys \
  -d '{"kind":"actor","actor_id":"alice","tenant_id":"'$TENANT'","operation_ref":"key-alice"}' > secrets/alice.json
jq '{has_key: (.token != null), replayed}' secrets/alice.json
```

| The last command prints | What to do |
| --- | --- |
| `"has_key": true` | Nothing: you have the key |
| `"has_key": false, "replayed": true` | The engine had already issued the key, and cannot show it a second time. Replace it, as below |
| `"has_key": false, "replayed": null` | The engine refused, and the file holds its reason. Read it, and run the block again |
| Nothing | This answer was lost too. Run the block again |

To replace the key, run this. The new one is saved in the same file, and the lost one stops working:

```sh
jq -e .token secrets/alice.json > /dev/null || rm secrets/alice.json
KEY=$(admin "$ENGINE/v1/keys?tenant_id=$TENANT" | jq -r '.[] | select(.actor_id == "alice" and .revoked_at == null) | .key_id')
admin -X POST $ENGINE/v1/keys/$KEY/rotate -d '{"operation_ref":"rotate-alice"}' > secrets/alice.json
jq '{has_key: (.token != null), replayed}' secrets/alice.json
```

If this answer is lost too, run the second block again with another `operation_ref`, such as `rotate-alice-2`. Neither
block replaces a key you have: the shell answers `cannot overwrite existing file` and does not send the request.

### 6. Run a paid job

First look at what is offered and at what price:

```sh
curl -s $ENGINE/v1/offerings | jq 'map({app, modes, usd: .rate_low.price_usd, per: .rate_low.unit, high: .rate_high.price_usd})'
```

If the list is empty, wait a minute and ask again: discovery reads the network every 30 seconds.

**Read the price before you run a job.** Orchestrators set their own, and one may charge many times what another does
for the same app. Choose an app whose `modes` include `single-shot`. This example is a chat model priced by the
second; use an app from your own list. If `usd` is `null`, the orchestrator states no price in USD, and the
job is not free: `.rate_low.amount` is the same price in wei (10¹⁸ wei are one ETH), for each `per`.

Then see what the app takes. A job's `path` and `payload` are the app's own, and many runners list their paths in the
`metadata` they publish:

```sh
alice() { curl -s -H "Authorization: Bearer $(jq -r .token secrets/alice.json)" -H 'Content-Type: application/json' "$@"; }
alice "$ENGINE/v1/runners?app=blueclaw/chat/qwen3.8-27b" | jq '.[0].metadata | fromjson? | .endpoints'
```

Each entry has a `path`, and a `profile` that names the format of the request: `openai.chat.v1` is OpenAI's chat
completions. If the command prints nothing, the runner publishes no list: ask whoever offers the app.

Now run the job:

```sh
alice -D headers.txt $ENGINE/v1/jobs -d '{
  "app": "blueclaw/chat/qwen3.8-27b", "path": "/v1/chat/completions", "operation_ref": "first-job",
  "payload": {"model": "qwen3.8-27b", "max_tokens": 500,
              "messages": [{"role": "user", "content": "Say hello in three words."}]}}' | jq
JOB=$(grep -i '^livepeer-job-id:' headers.txt | tr -d '\r' | cut -d' ' -f2)
alice $ENGINE/v1/jobs/$JOB | jq '{state, attempts: [.attempts[] | {outcome, payment_sent}]}'
```

**This costs the price of one job,** or of two if the first orchestrator takes the payment and then refuses the work.
[How to estimate the cost](for-agents.md#rules) has the steps. An orchestrator is paid before the app reads the request,
so a payload the app rejects is still charged.

`state` is `succeeded` and `payment_sent` is `true`. **The answer may still hold no text.** This model reasons before it
answers, and `max_tokens` limits both together. If `finish_reason` is `length` and `content` is `null`, it reached the
limit while it was reasoning. The job ran and is charged. To try again, raise the limit and give the job a new
`operation_ref`: with the old one, the engine answers 409, `operation_conflict`. A longer answer takes more seconds, and
costs more.

A few seconds later, read the cost:

```sh
admin -X POST $ENGINE/v1/costs/sync | jq
alice $ENGINE/v1/jobs/$JOB/cost | jq '{status, fees, billable}'
alice $ENGINE/v1/allowance | jq '{granted, spent, available}'
```

`fees` is what the network charged for the job, and the same amount is in alice's `spent`. The engine also reads new
charges by itself, so the first command is only for reading one at once. While the charge is on its way the status is
`pending`.

## Use a payment clearinghouse

You run only the engine. The clearinghouse's operator gives you four values:

| Value | Setting |
| --- | --- |
| The clearinghouse's address | `LPB_CLEARINGHOUSE_URL`: a scheme, a host and a port, with no path |
| Its signer's address | `LPB_SIGNER_URL` |
| Your tenant's id | `LPB_CLEARINGHOUSE_TENANT_ID` |
| Your tenant's admin key, a secret | `LPB_CLEARINGHOUSE_TOKEN` |

### 1. Give the engine its settings

Start with [the installed package](install.md#1-install-and-check-the-package), in a new folder with its own database.
Create the settings with your four values:

```sh
umask 077; set -C                           # no step replaces a file that exists
{
  cat <<'EOF'
LPB_ROLE=work
LPB_DATABASE_URL=sqlite+aiosqlite:///./livepeer-builder.db
LPB_CLEARINGHOUSE_URL=<the clearinghouse's address>
LPB_SIGNER_URL=<its signer's address>
LPB_CLEARINGHOUSE_TENANT_ID=<your tenant's id>
LPB_CLEARINGHOUSE_TOKEN=<your tenant's admin key>
EOF
  echo "LPB_SECRET_KEY=$(lpb gen-secret-key)"
} > engine.env
set -a; . ./engine.env; set +a
```

- `LPB_ROLE=work` says that this engine runs jobs and that a clearinghouse holds the wallet.
- `LPB_SECRET_KEY` encrypts the payment keys the clearinghouse hands over. **Keep a copy of it apart from the
  database's backups.** The clearinghouse keeps no copy of those keys.
- `LPB_DISCOVERY_URL` is not needed. The engine reads the clearinghouse's runner list. Set it to use another list.
- Set no `LPB_BATTERIES_*` variable. The engine refuses to start with one in this role.

### 2. Check the connection

```sh
lpb payments check | jq '{ok, probes: [.probes[] | {name, outcome}], tenant}'
```

It costs nothing. `ok` is `true`, and `tenant` shows your grant: its total, and what is still unallocated. The check
does not tell you whether the clearinghouse's wallet is funded; its operator can.

### 3. Give a user an allocation

An engine in the `work` role has no HTTP route that allots. An application that embeds the engine calls
`engine.payments.allot`. For a service, use the script this repository ships:

```sh
lpb migrate
mkdir -p secrets
lpb bootstrap-admin > secrets/admin.json
curl -fsSO https://raw.githubusercontent.com/NE-Build-Track/livepeer-builder-core/v0.5.0/deploy/enterprise/allot.py
python allot.py alice 1 allot-alice        # user, amount in USD, a reference for this command
```

It costs nothing. It takes $1 from your grant and prints `"status": "active"` and `"key_kept_by": "secret_store"`: your
engine holds the user's payment key.

**Allot through your engine, never at the clearinghouse directly.** The clearinghouse hands the payment key to
whoever allots, once. If that is not your engine, your engine cannot pay for that user.

### 4. Start the engine and run a job

Start it with `lpb serve`. In a second terminal, in the same folder, define what the job commands use, wait until the
engine answers, and issue alice's key with your tenant's id:

```sh
umask 077; set -C
ENGINE=http://127.0.0.1:8080
curl -sf -m 5 --retry 30 --retry-delay 1 --retry-all-errors $ENGINE/readyz | jq .ready    # true
TENANT=$(sed -n 's/^LPB_CLEARINGHOUSE_TENANT_ID=//p' engine.env)
admin() { curl -s -H "Authorization: Bearer $(jq -r .token secrets/admin.json)" -H 'Content-Type: application/json' "$@"; }
admin $ENGINE/v1/keys \
  -d '{"kind":"actor","actor_id":"alice","tenant_id":"'$TENANT'","operation_ref":"key-alice"}' > secrets/alice.json
```

If the answer was lost, [the steps for alice's key](#if-an-answer-was-lost) work here too. Then follow
[Run a paid job](#6-run-a-paid-job), which is the same from here.

[deploy/enterprise/](../../deploy/enterprise/README.md) is a Compose project for this engine.

## Run a clearinghouse for others

A clearinghouse is the engine in its `clearinghouse` role with Batteries, the signer and a funded wallet. It pays for
other organizations' jobs and runs none itself.

[deploy/clearinghouse/](../../deploy/clearinghouse/README.md) is a Compose project for it, and
[the proof runbook](../../deploy/README.md#proof-runbook) takes it from an empty host to paid jobs by two tenants, with
the result to expect at each step. Its [limits](../../deploy/README.md#limits) matter if anyone outside your host will
use it: the project has no TLS, and payment keys cross its published addresses.

Read the wallet report's **amounts**, not only its `signer.ready`. That field says the signer answers, and it is `true`
with an empty wallet.

## Keep it working

- **Watch the deposit.** Nothing sends an alert when it runs low. With this stack, use `chain ticketbroker get`; a
  clearinghouse's wallet report shows it.
- **After Batteries restarts, recreate the signer.** The signer uses Batteries' network and stays on the old one:
  `docker compose up -d --force-recreate --no-build signer`. Until then every payment fails, `signer_unavailable`.
- **Back up four things:** the engine's database, `LPB_SECRET_KEY`, Batteries' volume, which holds the budgets, and the
  wallet's key file with its password. [Back it up](operations.md#back-it-up) has the commands.
- **To give a user or a tenant more,** and to pause or remove one, read
  [Manage tenants, budgets and keys](administration.md).
- **To watch the engine, back it up and upgrade it,** read [Operate the engine](operations.md).
- **For more than one host,** or for users outside it, add TLS and your own secret storage. The Compose projects are
  arrangements to copy from, not production deployments.

## When a payment fails

`GET /v1/jobs/{id}` reports the last failure in `failure`. Check `failure.payment_sent` to see whether any attempt sent a
payment: a job that went on to another orchestrator may have paid the first one.

| What you see | Cause, and what to do |
| --- | --- |
| 402, `not_provisioned` | The user has no allocation. Allot one. If you did, check that the key's `tenant_id` is the tenant's id |
| 402, `allowance_exhausted` | The allocation is spent. Top it up |
| `the signer refused payment (HTTP 400)` | The signer rejected this payment. The engine's log has the signer's words in the event `runner.signer_error`. `payer funds unavailable` means the wallet's deposit or reserve is empty |
| `signer_unavailable` | The engine cannot reach the signer, or the signer cannot reach Batteries. If Batteries restarted, recreate the signer |
| `not_authorized` | Batteries refused the user's payment key. The tenant or the allocation may be paused |
| `lpb payments check`: `clearinghouse_grant` is `unexpected` | The tenant's id and the tenant's admin key belong to different tenants |
| An allotment answers 409, `already has an allocation` | The clearinghouse knows this user, and your engine does not hold the payment key: the allotment was made elsewhere, or its answer was lost. The tenant's admin revokes the allocation at the clearinghouse; then allot again through your engine ([a key that never arrived](../contracts/payments.md#the-key-an-enterprises-engine-is-handed)) |
| `lpb payments check` exits 2 | The settings contradict each other. The message names them; nothing was sent |

Every reason, and what an application should do about it, is in [the failure table](../contracts/engine.md#failures).

## How this guide was checked

On Linux:

- **With version 0.5.0, on 24 December 2026:** both arrangements, from an empty folder to one paid job each, with a
  wallet that already had its deposit and reserve. The engine that used a clearinghouse used one started on the same
  host for the test. Each job cost $0.000138, and allowed the model 16 tokens where the example now allows 500.
- **With version 0.4.3, on 22 December 2026:** making a new wallet. Its funding transaction was simulated, not submitted.
- **Not run from this page:** funding a new wallet, and taking the ETH back.
