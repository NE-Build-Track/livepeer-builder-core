# Operate the engine

This guide is for the person who keeps an engine running. It covers what to watch, how to stop and upgrade it, how to
back it up and restore it, and what to do when something has gone wrong.

It assumes an engine that is [installed](install.md) and, if it pays for jobs, [set up to pay](payments-setup.md).

**How to run the commands.** Each one is written as `lpb …` and reads the engine's own settings:

| Installation | Run it as |
| --- | --- |
| Python package | `lpb …`, in the engine's folder, after `set -a; . ./engine.env; set +a` |
| Docker image | `docker exec livepeer-engine lpb …` |
| Compose project | `docker compose exec -T engine lpb …`, in the project's folder |

## Three rules

1. **Run one engine process for each database.** A second one is not detected. When it starts, it ends or requeues the
   jobs the first is running. A rolling deployment, which starts the new copy before it stops the old one, breaks this
   rule.
2. **Keep `LPB_SECRET_KEY` apart from the backups.** It opens the users' payment keys, which are in the database. A
   backup without the key cannot pay; whoever has both can.
3. **Never run a job again because its result is unclear.** A job in the state `uncertain` may have been paid for. The
   engine does not repeat it, and neither should a script.

## Watch it

Ask `/readyz` every minute. It needs no credential, reads nothing from the network and spends nothing:

```sh
curl -s http://127.0.0.1:8080/readyz | jq
```

**`"ready": true` says only that the engine has started.** It stays `true` when the engine cannot read the network or
its charges. Alert on these fields instead:

| Alert when | It means | Do this |
| --- | --- | --- |
| No answer, or `ready` is `false` | The engine is down or still starting | Read the last lines of its log |
| `discovery_fresh` is `false` for 5 minutes | The list of orchestrators is old. Jobs still go to the ones it knew last | [Discovery fails](#discovery-fails) |
| `oldest_queued_s` keeps growing | Background jobs are waiting and none is being taken | [Background jobs do not start](#background-jobs-do-not-start) |
| `costs_pending_too_long` is above 0 | A job ended over an hour ago and its charge is not known | [A cost stays pending](#a-cost-stays-pending) |
| `payments_without_id` is above 0 | The signer did not name a payment, so its charge cannot be matched to its job | [A payment has no id](#a-payment-has-no-id) |
| `cost_sync_error` is set for over an hour | The engine cannot read its charges. Jobs still run | [A cost stays pending](#a-cost-stays-pending) |
| `cost_sync_set_aside` has grown | The payment service sent a charge the engine could not read. It is in no job's cost | Look for `costs.usage_set_aside` in the log. It has the charge and the reason |

Three things that look like faults and are not:

- **`cost_sync_at` is up to an hour old.** An idle engine reads its charges once an hour.
- **`queued_jobs` is high** while `oldest_queued_s` stays low. The queue is long and moving.
- **`payments_without_id` went back to 0.** It counts since the process started, so a restart clears it. The log keeps
  each case.

`/readyz` does not know the wallet. **Watch the deposit as well**, because no job runs without it: see
[Keep it working](payments-setup.md#keep-it-working). The engine has no metrics endpoint for Prometheus; a monitor has
to read the JSON.

### Read the log

The engine writes one JSON object a line to standard error. Each of the engine's own lines has an `event`. To see what
went wrong:

```sh
docker compose logs --no-log-prefix engine | jq -cR 'fromjson? | select(.level != "info") | {ts, event, message}'
```

To follow one job, look for its id:

```sh
docker compose logs --no-log-prefix engine | jq -cR 'fromjson? | select(.job_id == "<job id>")'
```

These are worth an alert of their own:

| `event` | What happened |
| --- | --- |
| `jobs.payment_without_id` | [A payment has no id](#a-payment-has-no-id) |
| `runner.signer_error` | The signer refused a payment. `detail` has its words, for example `payer funds unavailable` for an empty wallet |
| `signer.not_ready` | The signer did not answer |
| `http.engine_error` | A request ended with a 500. `error` says why |
| `jobs.async_end_failed` | The database refused the end of a background job. The engine tries again by itself |
| `store.purge_failed` | Old records were not deleted. The next purge tries again |

[Every event the engine writes](../RELIABILITY.md#log-events) is listed with its level. No line holds a key or a token.
Lines can hold user ids and the addresses of services, so treat the log as private.

## Stop and restart it

Stop it with SIGTERM or Ctrl+C, and **give it 90 seconds** before anything kills it. It takes no new work, then waits
for open streams (30 s), background jobs (30 s) and sessions (10 s) to end. Docker kills a container after 10 seconds
unless you say otherwise:

```sh
docker compose stop --timeout 90 engine
```

If a service manager starts the engine, stop it there, and allow it the same 90 seconds: `TimeoutStopSec=90` in a systemd
unit.

The log has `engine.stopped` once everything is written. A few lines of the web server follow. After Ctrl+C they end
with Python's `KeyboardInterrupt`, which is no error here.

After a crash or a kill, start it again. It settles by itself what it left behind:

| A job that was | Becomes |
| --- | --- |
| Queued | Queued still, and it runs |
| Running, with nothing sent | Queued again, up to three times |
| Running, and perhaps paid | `uncertain` or `failed`. It is not run again |

The event `jobs.recovered` counts them.

## Back it up

Keep a copy of each of these on another machine:

| What | Where it is |
| --- | --- |
| The engine's database | Where `LPB_DATABASE_URL` says |
| `LPB_SECRET_KEY` | In the engine's settings |
| If you run Batteries, the budgets and what was spent of them | On the Docker volume `paid-state`. [The engine's backup does not contain them](#the-budgets-if-you-run-batteries) |
| If you hold the wallet, its key file and password | See below |

**Keep the two databases apart from the two keys.** In a Compose project the keys and passwords are in files, and a new
machine needs all of them:

| Project | Files to keep |
| --- | --- |
| [deploy/dev-stack/](../../deploy/dev-stack/README.md) | `engine.env`, `.env` and `secrets/`, which holds the wallet's key file and password too |
| [deploy/clearinghouse/](../../deploy/clearinghouse/README.md) | `.env`, `secrets/`, `config/discovery.toml`, and the folder that `WALLET_KEY_DIR` in `.env` names. **The wallet is only in that folder**, outside the project |
| [deploy/enterprise/](../../deploy/enterprise/README.md) | `engine.env`, or the file that `ENGINE_ENV_FILE` names, `.env`, and `secrets/`. It has no wallet and no Batteries |

### The engine's database

**SQLite.** The engine can keep running. **Use a new name each time:** `backup` replaces a file that has the same name.
`verify` prints the file's revision.

With the Python package, in the engine's folder:

```sh
lpb backup ./engine-2026-12-22.db
lpb verify ./engine-2026-12-22.db
```

In a container the file has to be on the volume, `/data`. Copy it out from there:

```sh
docker compose exec -T engine lpb backup /data/engine-2026-12-22.db
docker compose exec -T engine lpb verify /data/engine-2026-12-22.db
docker compose cp engine:/data/engine-2026-12-22.db .
chmod 600 engine-2026-12-22.db              # Docker made it readable by every user of this machine
```

With the Docker image alone, use `docker exec livepeer-engine lpb …` and
`docker cp livepeer-engine:/data/engine-2026-12-22.db .`, and the same `chmod`.

Then copy the file to another machine. A backup that is only on the engine's volume is lost with it.

**PostgreSQL.** `lpb backup` refuses it. Use PostgreSQL's own tool, which also works while the engine runs:

```sh
pg_dump -Fc -d <database> -f engine-2026-12-22.dump
```

A backup holds job records, and the requests and results of background jobs, unencrypted. Protect it as you protect
those.

### The budgets, if you run Batteries

Batteries has no backup command. Stop it and copy its whole volume. The signer keeps the charges it has yet to report
there, so stop the signer too. **Paid jobs fail until both run again.**

**Back up the engine first, and then Batteries.** The engine remembers how far it has read Batteries' list of charges. Put
back beside an older Batteries, it can miss new charges.

```sh
umask 077; set -C                           # the copy is readable by you alone, and replaces no other
BATTERIES=$(docker compose config --services | grep -xE 'batteries|clearinghouse')   # its name differs by project
docker compose stop --timeout 90 signer $BATTERIES
docker compose run --rm --no-deps -T --entrypoint tar $BATTERIES -C /data -czf - . > paid-state-2026-12-22.tgz
docker compose up -d --force-recreate --no-build signer      # starts Batteries as well
tar -tzf paid-state-2026-12-22.tgz                           # lists clearinghouse.db and signer-events.sqlite
```

**Protect this copy as you protect the wallet's key.** It holds payment keys that Batteries has issued, unencrypted.
Whoever has one can spend that user's budget.

Keep the two files of one day together.

## Restore it

Restoring replaces every record since the backup.

> **Warning: a restore can make the engine pay for a job twice.** A background job that waited in the queue when you made
> the backup may have run since. The restored engine does not know that, and runs it again when it starts
> ([#364](https://github.com/NE-Build-Track/livepeer-builder-core/issues/364)). Give up the old queue before the first
> start: the first start has `LPB_ASYNC_QUEUE_TTL_S=1`, **in every kind of installation**. A job that has waited longer
> than a second then fails, and nothing is paid for it.

**If you run Batteries, and its volume `paid-state` is still there, leave it as it is.** It is newer than any copy. If it
is lost too, [restore the budgets](#restore-the-budgets) before you start.

### 1. Stop the engine, and restore the backup

Follow the part for your installation. Each begins in the folder that holds the backup, `engine-2026-12-22.db`, copied
back from the other machine, and leaves the engine stopped. For PostgreSQL, stop the engine as your part says, and then
restore [as below](#postgresql).

#### Compose project

In the project's folder:

```sh
docker compose stop --timeout 90 engine
docker compose run --rm --no-deps -T engine sh -c \
  'f=$(mktemp /data/restore-XXXXXX) && cat > "$f" && lpb restore "$f" --yes; s=$?; rm -f "$f"; exit $s' \
  < engine-2026-12-22.db
```

The second command copies the backup to a new file on the volume, restores that file and deletes it. It never uses a
backup that is already on the volume, which may be another one. **Go on only if it prints `restored_from`.** If the copy
is empty or cut short, `lpb restore` refuses it and leaves the database as it was: run the command again.

#### Docker image

```sh
docker stop -t 90 livepeer-engine
docker run --rm -i -v livepeer-engine-data:/data livepeer-builder-engine:0.5.0 sh -c \
  'f=$(mktemp /data/restore-XXXXXX) && cat > "$f" && lpb restore "$f" --yes; s=$?; rm -f "$f"; exit $s' \
  < engine-2026-12-22.db
```

The second command does what it does [in a Compose project](#compose-project), and the same holds: go on only if it prints
`restored_from`. It needs `-i`, or the copy is empty.

**If you set `LPB_DATABASE_URL` for the engine, the second command needs it too.** Add `--env-file <your settings file>`,
or `-e LPB_DATABASE_URL=<your database URL>`, after `docker run --rm -i`. This is a new container, and it does not have
the old one's settings. Without the address it restores into the image's own file, `/data/livepeer-builder.db`, and
prints `restored_from` all the same. The engine then starts on the database you meant to replace.

#### Python package

Stop `lpb serve` with Ctrl+C. If a service manager starts the engine, stop the service there, for example with
`systemctl stop <your service>`. **Go on only when the log has `engine.stopped`:** `lpb restore` does not notice an
engine that still runs, and replaces the database under it.

Then, in the engine's folder, with its settings loaded:

```sh
lpb restore ./engine-2026-12-22.db --yes
```

It writes to the database that `LPB_DATABASE_URL` names.

#### PostgreSQL

Into an empty database:

```sh
pg_restore -d <database> engine-2026-12-22.dump
lpb events new-epoch
```

`lpb events new-epoch` tells applications that read the events feed to read their data again. Without it they would
miss events, because the restored engine uses the same event numbers a second time. `lpb restore` does it for you.
The engine is stopped, so in a Compose project run it as `docker compose run --rm --no-deps -T engine lpb …`. With
the Docker image, run it as `docker run --rm -e LPB_DATABASE_URL=<your database URL> livepeer-builder-engine:0.5.0 lpb …`,
or with `--env-file` and your settings file in place of `-e` if you keep the URL in one.

### 2. Start it once without the old queue

**Compose project:**

```sh
echo LPB_ASYNC_QUEUE_TTL_S=1 >> engine.env
docker compose up -d --no-deps engine
```

The engine in `deploy/clearinghouse/` runs no jobs, so it has no queue, no costs of its own and no `engine.env`. Start it
with the second command alone, and leave out steps 3 and 4. To see that it reaches Batteries and the signer, run
`docker compose exec -T engine lpb payments check`.

**Docker image.** A container keeps the settings it was made with, so make a new one. The records are on the volume, but
**the settings are not: a setting you leave out is gone**. Without `LPB_SECRET_KEY` the engine starts and says
`"ready": true`, and cannot open the users' payment keys. Without `LPB_DATABASE_URL` it leaves PostgreSQL for an SQLite
file. List the names of the settings the old container has, before you remove it:

```sh
docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' livepeer-engine | cut -d= -f1 | grep ^LPB_
```

`LPB_HTTP_HOST`, `LPB_HTTP_PORT` and `LPB_DATABASE_URL` are always in the list, because the image sets them. You need the
last one only if you gave the engine another database than the image's `sqlite+aiosqlite:////data/livepeer-builder.db`.

Then make the new one with all of them, and `LPB_ASYNC_QUEUE_TTL_S=1`. If you gave the old one a settings file:

```sh
docker rm livepeer-engine
docker run -d --name livepeer-engine -p 127.0.0.1:8080:8080 -v livepeer-engine-data:/data \
  --env-file <your settings file> -e LPB_ASYNC_QUEUE_TTL_S=1 livepeer-builder-engine:0.5.0
```

If you gave it only the discovery address, as [the install guide](install.md#install-the-docker-image) does at first:

```sh
docker rm livepeer-engine
docker run -d --name livepeer-engine -p 127.0.0.1:8080:8080 -v livepeer-engine-data:/data \
  -e LPB_DISCOVERY_URL=<your discovery address> -e LPB_ASYNC_QUEUE_TTL_S=1 livepeer-builder-engine:0.5.0
```

**Python package.** The setting is for this one command, and is written nowhere:

```sh
LPB_ASYNC_QUEUE_TTL_S=1 lpb serve
```

If a service manager starts the engine, add the line `LPB_ASYNC_QUEUE_TTL_S=1` to the settings file it reads, and start
the service.

### 3. Wait for the queue, then start it as usual

Wait until the queue is empty:

```sh
curl -s http://127.0.0.1:8080/readyz | jq .queued_jobs      # 0
```

The log has `jobs.queue_expired` with the number of jobs it gave up, if there were any. **Then start the engine
again without the setting.** While it is there, new background jobs fail as well unless they start at once.

- **Compose project:**

  ```sh
  sed -i '/^LPB_ASYNC_QUEUE_TTL_S=1$/d' engine.env
  docker compose up -d --no-deps engine
  ```

- **Docker image:** `docker stop -t 90 livepeer-engine`, then the same `docker rm` and `docker run` as in step 2,
  settings file included, without `-e LPB_ASYNC_QUEUE_TTL_S=1`.
- **Python package:** stop it with Ctrl+C, and start it with `lpb serve`. If a service manager starts the engine, take the
  line out of the settings file again, and restart the service.

Each job it gave up is `failed`, with the reason `queue_expired`. Before its owner sends it again, they should check
their own records for its result: it may be one that ran.

### 4. Check the costs

```sh
lpb costs verify
```

It works every cost out again from the payment service's records and prints `"ok": true` when they agree. The payment
service knows of charges made after the backup, whose jobs the restored database does not have. They appear in
[reconciliation](administration.md#check-that-the-books-balance) as charges of no job.

### Restore the budgets

Do this only if the volume `paid-state` is lost, and before you restore the engine. Use the copy that was made together
with the engine's backup.

On a new machine, first get the project of the same release and put back [the files you kept](#back-it-up). In
`deploy/clearinghouse/`, `WALLET_KEY_DIR` in `.env` has to name the wallet's folder on this machine. Build the project
with `docker compose build`. Then, in its folder:

```sh
BATTERIES=$(docker compose config --services | grep -xE 'batteries|clearinghouse')   # its name differs by project
docker compose stop --timeout 90 signer $BATTERIES
tar -tzf paid-state-2026-12-22.tgz >/dev/null && docker compose run --rm --no-deps -T --entrypoint sh $BATTERIES -c \
  '[ -z "$(ls -A /data)" ] || { echo "the volume is not empty"; exit 1; }; tar -C /data -xzpf - && echo copied' \
  < paid-state-2026-12-22.tgz
```

**Go on only if it prints `copied`.** If it does not, leave Batteries and the signer stopped: started now, Batteries would
make new, empty budgets. The command first reads the whole copy, and does not touch the volume if the copy is cut short or
damaged. It also refuses a volume that holds something.

If it stopped part way, because the disk was full or the machine went down, the volume holds a part of the copy. **Only
then,** and only if Batteries has not run since, delete the volume and run the command above again:

```sh
BATTERIES=$(docker compose config --services | grep -xE 'batteries|clearinghouse')
docker compose rm -sf signer $BATTERIES
docker volume rm "$(docker compose config --format json | jq -r '.volumes["paid-state"].name')"
```

Then start Batteries and the signer, and what else a new machine does not run yet. The engine comes last,
[after its own restore](#1-stop-the-engine-and-restore-the-backup):

```sh
docker compose up -d --force-recreate --no-build signer      # starts Batteries as well
OTHERS=$(docker compose config --services | grep -xE 'discovery|onchain-discovery|signer-relay') &&
  docker compose up -d --no-build $OTHERS                    # not the engine
```

**Batteries has now forgotten what was spent after the copy was made.** Each user can spend that much again, beyond their
budget. The wallet's real deposit is in `chain ticketbroker get` ([Fund the wallet](payments-setup.md#3-fund-the-wallet)).

### What a restore cannot bring back

- **Jobs that were made after the backup.** Their charges stay at the payment service. The engine has also forgotten each
  `operation_ref`, so an application that sends one of those jobs again pays for it again.
- **Access keys that were made after the backup.** They are refused, 401. [Make new ones](administration.md#manage-keys).
- **A user's budget that was made after the backup.** The money is still set aside for them, but the engine does not know
  the user: their jobs answer 402, `not_provisioned`, and a request to replace their payment key answers 404. What to do
  depends on who keeps the budgets.

**With your own Batteries,** list what it holds. Each name is the tenant's id and the user, or the label you gave them:

```sh
BATTERIES=$(docker compose config --services | grep -xE 'batteries|clearinghouse')
docker compose exec -T $BATTERIES clearinghouse allocation list --config-file /etc/$BATTERIES.toml \
  | jq -c '.[] | {name, status, allocated_usd, spent_usd}'
```

For each user the engine does not know, [give them a budget](administration.md#give-a-user-a-budget-and-add-to-it) again, **with the
same first amount and the same label**. Batteries recognizes the command and answers with the budget the user already has,
later top-ups included. Nothing is set aside twice.

- **`idempotency key was already used with different parameters`** (409) means that the first amount or the label was
  another one. Nothing has changed. `allocated_usd` is the first amount plus every top-up.
- **Do not end the old budget at Batteries first.** The engine would then get back a budget that has ended: it shows the
  user as `active`, with nothing to spend. If that has happened, end the user's budget through the engine, and give them
  a new one.

**With a payment clearinghouse,** the clearinghouse refuses a second budget for the user. The tenant's admin ends the
first one at the clearinghouse, and you give the user a new one through your engine, under a new reference
([a key that never arrived](../contracts/payments.md#the-key-an-enterprises-engine-is-handed)).

## Upgrade it

There is no downgrade. The way back is the backup you take first, so do not skip it.

1. **Read the release's notes,** and the [breaking changes](../contracts/rest.md#breaking-changes).
2. **Back up,** and check the file with `lpb verify`.
3. **Stop the engine.** Two releases must not run on one database.
4. **Install the new release, and migrate the database,** as below. `lpb revision` prints `"up_to_date": true` and exits 0.
5. **Start it,** and look at `version`, `ready` and `discovery_fresh` in `/readyz`.

By default the engine also migrates when it starts. `LPB_AUTO_MIGRATE=false` turns that off, and it then refuses to start
on a database that is not up to date.

**Python package,** in the engine's folder, with its settings loaded:

```sh
pip install "livepeer-builder[server]==<version>"
lpb migrate
lpb revision
```

**Compose project,** in the project's folder. `exec` works only in a running engine, so these use `run`:

```sh
git fetch --depth 1 origin tag v<version>
git checkout v<version>
docker compose build engine
docker compose run --rm --no-deps -T engine lpb migrate
docker compose run --rm --no-deps -T engine lpb revision
docker compose up -d --no-deps engine
```

This leaves Batteries and the signer as they are. If the release's notes say that one of them is new,
[back up the budgets](#the-budgets-if-you-run-batteries) first, and then run `docker compose up -d --build` and
`docker compose up -d --force-recreate --no-build signer`.

**Docker image,** in the folder you built it from:

```sh
git fetch --depth 1 origin tag v<version>
git checkout v<version>
docker build -f deploy/dev-stack/engine/Dockerfile -t livepeer-builder-engine:<version> .
docker run --rm -v livepeer-engine-data:/data livepeer-builder-engine:<version> lpb migrate
docker run --rm -v livepeer-engine-data:/data livepeer-builder-engine:<version> lpb revision
```

If you set `LPB_DATABASE_URL`, both `docker run` commands need it, as [in a restore](#docker-image). Then make a new
container from the new image: a container keeps the image and the settings it was made with, so `docker start` would run
the old release again. Step 2 of [Restore it](#2-start-it-once-without-the-old-queue) shows how to list the old one's
settings and make the new one. Leave out `LPB_ASYNC_QUEUE_TTL_S=1`.

**To go back:** stop the engine, install the old release in the same way but without `lpb migrate`, and follow
[Restore it](#restore-it) with that release, its first start without the old queue included. Jobs run since the backup are
lost from the engine's records, though not from the payment service's. Leave Batteries as it is.

A database made by a release before 0.4.3 cannot be upgraded. The engine refuses it and leaves it unchanged. Start with
an empty one.

## Decide how long to keep records

By default the engine keeps jobs, charges and events for ever, and a background job's result for 7 days.

| Setting | Deletes | Default |
| --- | --- | --- |
| `LPB_RETENTION_RESULTS_DAYS` | The results of background jobs. The job's record stays | 7 |
| `LPB_RETENTION_JOBS_DAYS` | Jobs that ended, with their attempts and costs. An `uncertain` job is never deleted | Never |
| `LPB_RETENTION_USAGE_DAYS` | Charges that no remaining job needs | Never |
| `LPB_RETENTION_EVENTS_DAYS` | Old events. A reader that had not reached them starts again | As long as jobs |

The engine deletes every 6 hours. `lpb purge` does it now and prints what it deleted. **A deleted record comes back only
from a backup**, so choose a time longer than your invoices can be disputed for.

## When something goes wrong

### Discovery fails

`discovery_error` says which kind of failure it is, and the event `discovery.failed` has the details.

| Code | Cause, and what to do |
| --- | --- |
| `unavailable` | The address does not answer, or answers with an error. Open `LPB_DISCOVERY_URL` with `curl` from the engine's host |
| `invalid_answer` | It answers with something that is not a runner list. Check that the address ends in `/discovery` |

The engine tries again every `LPB_DISCOVERY_INTERVAL_S` and needs no restart.

### Background jobs do not start

Look at `running_jobs` in `/readyz` first.

- **It is as high as `LPB_ASYNC_WORKERS` or `LPB_MAX_CONCURRENT_JOBS`:** the engine is full. Wait, or raise the limit.
- **It is low:** no orchestrator offers the job's app, or all of them are full. Look for the app in `/v1/offerings`.
- **The log repeats `jobs.async_step_failed`:** the engine cannot reach its database.

A job that waits longer than `LPB_ASYNC_QUEUE_TTL_S` (1 hour) fails with `no_capacity`. Nothing is paid for it.

### A cost stays pending

A job's charge normally arrives within minutes of its end. First read the charges again, then list what is still open.
Both are safe beside a running engine:

```sh
curl -s -X POST http://127.0.0.1:8080/v1/costs/sync -H "Authorization: Bearer <admin key>"
lpb costs open
```

If the first command fails, the payment service cannot be read: `costs.sync_failed` has the reason. Mend that, and the
costs settle by themselves.

If it works and a payment is still listed, `open_for` says what it waits for:

- **`wait`:** nothing to do. The engine closes it at a later reading.
- **`charge`:** a charge is known to be missing. Look for the payment in the payment service's usage. If it will never
  come, write it off:

```sh
lpb costs settle --job <job id> --write-off --by "<your name>" --reason "<why no charge will come>"
```

**A write-off is a statement of fact, and it is kept with your name.** It makes the job's cost final with the charges
that have arrived. Exit code 0 means it was written; 2 means it was refused, and the message says why. The command reads
the payment service first, so a charge that has just arrived is used and not written off.

[Settling what stays open](../contracts/payments.md#settling-what-stays-open) covers the rest: several attempts, and many
payments at once.

### A payment has no id

The signer paid and did not say which payment it was. The job may have succeeded; its cost is `uncertain`, and the
engine bills it to nobody. `jobs.payment_without_id` names the job.

Find the payment in the payment service's usage by its time and allocation, then tell the engine:

```sh
lpb costs settle --job <job id> --payment-session <id> --by "<your name>" --reason "<where you found it>"
```

**If it happens again, stop taking paid work and look at the signer.** Every such payment is a cost nobody is billed for.
Check that you run the signer image this release's Compose project builds.

### A job is `uncertain`

The engine paid, or may have, and does not know how the job ended: the answer was lost, or the engine stopped. **Do not
run the job again before someone has looked at it.** Read its record and its cost:

```sh
curl -s http://127.0.0.1:8080/v1/jobs/<job id> -H "Authorization: Bearer <admin key>" | jq '{state, failure, attempts}'
curl -s http://127.0.0.1:8080/v1/jobs/<job id>/cost -H "Authorization: Bearer <admin key>" | jq '{status, fees, billable}'
```

`fees` is what the network charged. The state stays `uncertain`: no command changes it. Whether to charge your customer,
and whether to run the work again as a new job, is your application's decision.

### The books do not balance

Run `lpb costs verify`. It changes nothing. If it exits 0, the engine agrees with the payment service, and the
difference is in charges that belong to no job:
[Check that the books balance](administration.md#check-that-the-books-balance). If it exits 1, it prints what differs.

### The secret key is lost

`LPB_SECRET_KEY` cannot be recovered, and no command changes it. With a different key the engine starts, and each user's
first paid job answers 500. The log says `a stored secret could not be decrypted with LPB_SECRET_KEY`. Nothing is paid.

Set a new key with `lpb gen-secret-key`, restart the engine, and then give each user a new payment key. The budget stays
as it was:

```sh
curl -s -X POST http://127.0.0.1:8080/v1/clearinghouse/tenants/<tenant id>/actors/<user>/allocation/rotate-payment-key \
  -H "Authorization: Bearer <admin key>" -H 'Content-Type: application/json' \
  -d '{"operation_ref":"new-key-<user>"}' | jq '{actor_id, status}'
```

The users' access keys are not affected. An engine that uses a clearinghouse has no such route: call
`engine.payments.rotate_payment_key` from Python, as
[`allot.py`](../../deploy/enterprise/allot.py) calls `allot`.

### The last admin key is lost

`lpb bootstrap-admin` refuses while an admin key exists, even one that nobody has any more, and no command removes it.
**So make a second clearinghouse admin key now,** and keep it somewhere else:
[Give another person an admin key](administration.md#give-another-person-an-admin-key). Whoever has the second key
revokes the lost one.

## How this guide was checked

On 22 December 2026, on Linux, with a build of the code this page came with, SQLite and PostgreSQL 16:

- **Run:** backup, verify and restore on SQLite; dump, restore and `new-epoch` on PostgreSQL; `lpb costs verify`,
  `lpb costs open`, `lpb purge` and `lpb revision` on an engine with no jobs; a changed secret key, and the new payment
  key that mends it; the restore steps with a background job waiting in the queue; and, with Batteries, a budget made
  after the backup, given again with the same amount, with another, and after it was ended at Batteries first.
- **Run in a test of the engine, with a scripted app:** a job that ran after the backup ran a second time after the
  restore. With `LPB_ASYNC_QUEUE_TTL_S=1` it did not.
- **Run on 23 December 2026, in containers:** the backup and the restore, in a Compose project and with the Docker image,
  on a volume that was there and on a new one; a backup cut short, which was refused; the backup and the restore of the
  budgets, in `deploy/dev-stack/` with 32 charges and in `deploy/clearinghouse/` with one budget, after which every budget
  and charge was the same, and a copy cut short and a damaged one, which were refused; and an upgrade from
  0.4.3 to a build of the code for 0.5.0, before its release, in a Compose project and with the Docker image.
- **Run on 23 December 2026, with the Python package:** a stop with SIGTERM, which a service manager sends, and with
  Ctrl+C's signal; and a restore beside a running engine, which it did not notice.
- **Not run from this page:** a paid job after the budgets were restored; a paid job with a budget that was given again; a
  budget made after the backup at a payment clearinghouse, which the engine's tests cover; an upgrade of the Python
  package; an upgrade between two database revisions, because only one exists;
  `lpb costs settle` on a real payment; and the alerts, which were not made to fire. The engine's tests cover what
  `settle` writes and what a restart does with each job.
