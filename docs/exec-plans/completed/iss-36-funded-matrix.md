# ISS-36: funded journeys across the acceptance matrix

## Status

- **Owners:** Mike decides, watches every paid run and reviews; an agent drives. John was to review the
  written evidence afterwards; on 19 December Mike decided that is not needed.
- **Ticket:** ISS-36
  ([Network-Engineering-SPE#50](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/50)), amended
  on 18 November 2026 (the second payment configuration is a payment clearinghouse).
- **Guide:** [iss-36-funded-matrix.md](../../design-docs/m4-guides/iss-36-funded-matrix.md). Its locked
  answers and D80 in [m4-decisions.md](../../design-docs/m4-decisions.md) stand: seven rows, a $3 cap for
  dry and final runs together, evidence in this repository, the agent runs and Mike watches.
- **Current state:** the evidence collector, its tests and the [runbook](#runbook) below are built, and Mike
  approved the [seven rows](#the-rows) on 16 December 2026, with row D on `media/ffmpeg-live` since 19
  December. On 19 December 2026 [the dry run](#the-dry-run-of-19-december-2026) and then the final run passed
  all seven rows on `v0.4.0`: [the evidence](../../references/evidence/2026-12-19-m4-matrix.md). Row G was run
  again in a browser that day, for its two observations. ISS-36 was closed the same day: Mike decided that
  John's review is not needed.
- **Depends on:** ISS-33, ISS-34 and ISS-35, all closed; the final run is on merged code.

## Goal

Seven funded journeys, each from one credential to one reconciled charge, which together show every
execution mode, interface, integration mode, kind of access and payment configuration at least once. Each
leaves one JSON record that a script wrote from what the services answered, and the records are explained
on one evidence page with their limits.

## Acceptance

From ISS-36, as amended on 18 November 2026.

- [ ] Complete the matrix selected in ISS-19: all seven outcomes across the required modes and
  integration and payment configurations, with pinned versions and real payment observations.
- [ ] Retain reproducible commands, results and correlation evidence with explicit limitations. There is
  no obligation to test every combination; final artifacts are rechecked in ISS-39.

## The rows

**Approved by Mike on 16 December 2026, all seven.** They replace D80's. Rows A to D were to run through the builder console. On 15 December
2026 Mike decided that ChatLPT is the reference app, and the console is being archived. ChatLPT embeds the
engine, so it cannot show REST against an engine server. The smallest change is to keep each row's job and
drive rows A to D with a documented `curl` against the dev stack's engine server. Bold is what changes.

| Row | As first locked (D80, 13 November) | Approved, 16 December |
| --- | --- | --- |
| A | Chat, streamed; immediate; REST (console); service; engine key; configuration 1 | Chat, streamed; immediate; REST (**`curl`**); service; engine key; configuration 1 |
| B | Image, FLUX schnell; immediate; REST (console); service; enterprise sign-in through the console; configuration 1 | Image, **FLUX.2 klein**; immediate; REST (**`curl`**); service; enterprise sign-in (**an access token from the dev stack's Keycloak**); configuration 1 |
| C | Image, FLUX schnell; async; REST (console); service; engine key; configuration 1 | Image, **FLUX.2 klein**; async; REST (**`curl`**); service; engine key; configuration 1 |
| D | `realtime-transcription`, or the CPU fallback; persistent; REST (console); service; engine key; configuration 1 | **`media/ffmpeg-live`** (until 19 December, `live/voice-agent`); persistent; REST (**`curl`**); service; engine key; configuration 1 |
| E | Chat; immediate; MCP (Claude Code); service; JWT; configuration 1 | Unchanged |
| F | Image, FLUX schnell; async; MCP (status and result tools); service; JWT; configuration 2 | Image, **FLUX.2 klein**; async; MCP (status and result tools, **queued over REST**); service; **engine key**; configuration 2 |
| G | Chat, streamed; immediate; facade; embedded (ChatLPT); ChatLPT's own sign-in; configuration 2 | Unchanged |

Every value is still covered:

| Dimension | Values and their rows |
| --- | --- |
| Mode | immediate A, B, E, G; async C, F; persistent D |
| Interface | REST A, B, C, D; MCP E, F; facade G |
| Integration | service A to F; embedded G |
| Access | engine key A, C, D, F; enterprise sign-in B, E; the application's own sign-in G |
| Payment configuration | 1: A to E; 2: F, G |

Why the other changes:

- **The image app.** No approved orchestrator offers FLUX schnell. The network's image app is
  `text-to-image`, FLUX.2 klein 4B on `ai1`, which every paid run since 18 November used.
- **Row D.** D70 point 4 was amended on 9 December: `live/voice-agent` is accepted in place of
  `realtime-transcription`. With `curl` alone the row opens, uses, holds and ends a session but speaks no
  turn. Spoken turns are in [the evidence of 9 December](../../references/evidence/2026-12-09-iss-27-live-sessions.md).
  On 19 December no orchestrator offered `live/voice-agent`, and Mike moved row D to `media/ffmpeg-live`, a
  persistent app at the same price on `ai1` (see the decision log).
- **Row F.** No MCP tool queues an async job ([mcp.md](../../contracts/mcp.md#tools)), so the job is queued
  over REST and read back through MCP. With sign-in that needs two tokens of one person, because a token for
  the MCP endpoint is refused at REST, and the local realm issues no REST token to a person. An engine key
  works for both. Sign-in stays shown by B and E.
- **Row B.** The realm's REST client is a service account, so the row shows a token of the enterprise's
  identity provider and not a person at a browser. Row E has the person.

What Mike was asked, and approved as it is written above:

1. **Row D speaks no turn.** It shows a session over REST that is opened, paid for, reconciled and closed.
   It stays on REST and does not move to ChatLPT's voice call, so no WebSocket client is needed. Spoken
   calls have evidence of their own.
2. **Row F uses an engine key** and not a token. Sign-in through MCP is row E's.

## What stands in the way

Read on 15 December 2026. The prices are from the orchestrators' public `/discovery`, read that day.

| Obstacle | What it does to the matrix |
| --- | --- |
| **The image runner may refuse a first paid request, and charges for it** (T13 in ChatLPT's tracker). It answered 400 and then drew in both sessions of 9 December and in ISS-32's proof; on 15 December it also drew a first request | Rows B, C and F: expect two charges of $0.02. The refusal is `failed_after_payment` and not billable. `max_attempts` is 1 and one resubmit is allowed |
| **The image runner was reported to answer 404 on `/generate`, also charged** ([#285](https://github.com/NE-Build-Track/livepeer-builder-core/issues/285), not reproduced) | The image job **can be used**, at `/v1/images/generations`: ISS-32's proof drew there on 15 December. Never use `/generate`. A 404 is a stop |
| **A session is billed about 14 seconds whatever its length** ([#282](https://github.com/NE-Build-Track/livepeer-builder-core/issues/282)) | Row D on `live/voice-agent`: a 60-second session costs what a 14-second one does. `media/ffmpeg-live`, which row D uses since 19 December, pays per signing instead: 20 usage rows in 60 seconds |
| **A closed session's slot is offered again only after discovery refreshes** ([#283](https://github.com/NE-Build-Track/livepeer-builder-core/issues/283)), and the runner takes one session | Row D: wait a minute between the dry run and the final run. A refused open is `no_capacity` and unpaid |
| **Chat priced per token cannot be paid**: the engine refuses the unit. `hky` offers only that | Rows A, E and G use `blueclaw/chat/qwen3.8-27b` on `open-pool` ($0.0000138889 a second, at least 10 seconds), or `chat` on `ai1` (a fixed $0.00012). The `chat` server was reported stopped on 15 December while it was still listed |
| **Each chat app has one runner** that the engine can pay | No failover. If it is down, the row waits |
| **The signer's 400 `payer funds unavailable`** can be temporary ([#263](https://github.com/NE-Build-Track/livepeer-builder-core/issues/263)) | The job fails `payment_refused` and unpaid. Read the signer's `/readyz`, wait, and send it again |
| **One wallet, one signer at a time** | Configuration 1 is finished and its signer stopped before configuration 2 starts |
| **An actor allotted before its engine served it cannot pay** ([#242](https://github.com/NE-Build-Track/livepeer-builder-core/issues/242)) | Rows F and G: new actors, allotted by their own engine only |

## Cost

Stated per row before it runs. "Likely" counts the image runner's refusal.

| Row | Best | Likely | Basis |
| --- | --- | --- | --- |
| A | $0.00014 | $0.00014 | 10 seconds at `open-pool`'s rate; a reply over 10 seconds was $0.00021. The second job, with the allocation paused, is $0 |
| B | $0.0201 | $0.0402 | `text-to-image`, a fixed $0.02, charged as $0.020002 to $0.020175 |
| C | $0.0201 | $0.0402 | as B |
| D | $0.000000024 | $0.000000024 | `media/ffmpeg-live` at $0.00000000028 a second, paid as the session runs: a 60-second session was $0.000000024 in 20 usage rows on 19 December |
| E | $0.00014 | $0.00014 | as A |
| F | $0.0201 | $0.0402 | as B |
| G | $0.00014 | $0.00014 | as A, with the image tool off |
| **One pass** | **$0.061** | **$0.121** | |
| **Dry and final** | **$0.12** | **$0.24** | the cap is $3 |

Each actor is allotted only what its row needs: $0.05 for an image row and $0.01 for the others. That bounds
a mistake, and not exactly: Batteries checks that a balance is left and reserves nothing, so a last job can
overshoot by its own price.

## Runbook

Mike watches. Do a whole dry run first, fix what it shows, pin again, then the final run. Nothing here goes
in a terminal that is recorded, except variable names.

### What counts as a pass

A row passes when all of these are true:

- the collector exits 0 and writes `<row>.json`;
- `limitations` in the record is empty, or each entry is accepted by Mike and repeated on the page;
- `3_rate` says `known_before_the_job: true`;
- the row's own observation below was seen;
- a person read the record before it was committed.

The matrix passes when the seven final records pass, on one pinned candidate, under the cap.

### Stop rules

Stop, write down what was seen, and repeat no paid row until the cause is known, when:

- the running total reaches $1 (ask Mike) or would pass $3;
- a rate at the gate is higher than the cost table says;
- an image request is refused twice, or answers 404;
- a job is `uncertain`, or a cost class is not the expected one;
- reconciliation is still unbalanced, or a cost still pending, five minutes after the job ended.

### 0. Preconditions

- [ ] ISS-33, ISS-34 and ISS-35 are merged, and one candidate is tagged. Both stacks run it, and ChatLPT
  pins it. `lpb --version` in each engine says so.
- [ ] The wallet's deposit and reserve are funded, and no other stack signs with it.
- [ ] `lpb payments check` exits 0 on each engine, and so does `lpb costs verify` (ISS-35) on each engine
  that runs jobs.
- [ ] The prices in the cost table are read again.
- [ ] Each configuration's tenant grant covers its rows' allotments: `unallocated` in `GET
  /v1/clearinghouse/tenants/$TENANT/grant`. On 19 December the dev stack's had $0.03 left.

In one `bash` shell, from a clone at the candidate:

```sh
umask 077
CORE=$PWD EV=$(mktemp -d) PASS=dry          # PASS=final for the final run; $EV is outside the repository
OUT=$EV/$PASS                               # final records: OUT=$CORE/docs/references/evidence/m4-matrix
ENGINE=http://127.0.0.1:8080                # configuration 1, the dev stack
IMAGE_APP=text-to-image CHAT_APP=blueclaw/chat/qwen3.8-27b
as() { curl -sS -H "Authorization: Bearer $1" -H 'Content-Type: application/json' "${@:2}"; }
catalog() { curl -sS --get --data-urlencode "app=$2" "$1/v1/offerings" | tee "$EV/$3-catalog.json" \
  | jq '.[] | {app, stale, ready_count, unit: .rate_low.unit, usd: .rate_low.price_usd}'; }
```

`catalog` is the free gate before each row. Go on only when the app is listed, `ready_count` is above 0, it
is not stale, the unit is `fixed` or `seconds`, and the price is the expected one. It also saves the rate
that was known before the job, which the collector reads.

### 1. Configuration 1: the stack and its readers

Start the [dev stack](../../../deploy/dev-stack/README.md) with the
[Keycloak overlay](../../../deploy/dev-stack/keycloak/README.md), which serves engine keys, sign-in and MCP
at once. Then give the collector its two read-only credentials.

Batteries needs a token that reads usage and nothing else, and its management API published on this host
only:

```sh
cd $CORE/deploy/dev-stack
READ_TOKEN=$(openssl rand -hex 32)
printf '\n[[credentials]]\nid = "evidence"\nsecret = "%s"\n[credentials.management]\nallow = ["usage.read"]\n' \
  "$READ_TOKEN" >> secrets/clearinghouse.toml
printf 'services:\n  clearinghouse:\n    ports: ["127.0.0.1:8181:8081"]\n' > $EV/read.yaml
printf 'services:\n  engine:\n    environment: {LPB_DISCOVERY_URL: "http://127.0.0.1:9/discovery"}\n' > $EV/hold.yaml
dc() { docker compose -f compose.yaml -f keycloak/compose.yaml -f $EV/read.yaml "$@"; }
dc up -d --force-recreate clearinghouse && dc up -d --force-recreate --no-build signer   # in this order
dc up -d && dc exec -T engine lpb payments check
```

`ADMIN` is the clearinghouse admin's key and `TENANT` the tenant, both from the dev stack's README. Each row
has an actor of its own in each pass, so one allocation is one row:

```sh
key() {   # key KIND ACTOR: an access key of this tenant, on stdout
  as "$ADMIN" "$ENGINE/v1/keys" -d "{\"kind\":\"$1\",\"actor_id\":\"$2\",\"tenant_id\":\"$TENANT\",\"operation_ref\":\"key-$2\"}" | jq -r .token
}
fund() {  # fund ACTOR USD: the operator's funding step, which Mike is shown
  as "$ADMIN" "$ENGINE/v1/clearinghouse/tenants/$TENANT/actors/$1/allocation" \
    -d "{\"amount\":{\"amount\":\"$2\",\"currency\":\"USD\"},\"operation_ref\":\"allot-$1\"}" | jq '{actor_id, status, allocation_id}'
}
AUDITOR=$(key auditor iss36-evidence-$PASS)
PINS="--pin node=$(dc images signer --format json | jq -r '.[0].Tag') \
  --pin batteries=$(dc images clearinghouse --format json | jq -r '.[0].Tag') \
  --pin discovery=$(dc images discovery --format json | jq -r '.[0].Tag') \
  --pin sdk=$(dc exec -T engine python -c 'from importlib.metadata import version; print(version("livepeer-gateway"))')"
export LPB_EVIDENCE_URL=$ENGINE LPB_EVIDENCE_TOKEN=$AUDITOR \
  LPB_EVIDENCE_BATTERIES_URL=http://127.0.0.1:8181 LPB_EVIDENCE_BATTERIES_TOKEN=$READ_TOKEN
collect() {  # collect ROW FUNDING_REF --job ID [--job ID] ...
  (cd $CORE && uv run --frozen python scripts/collect_evidence.py --row $1 --out "$OUT" \
    --catalog "$EV/$1-catalog.json" --command "$EV/$1-command.txt" --funding "$2" $PINS "${@:3}")
}
sent() { grep -i '^livepeer-job-id:' "$1" | tr -d '\r' | cut -d' ' -f2; }   # the job id in a saved answer
```

Before each `collect`, save the row's command as it was run, with variable names for credentials, in
`$EV/<row>-command.txt`. The collector refuses a file that holds a credential. Costs follow in up to 30
seconds; `as "$ADMIN" -X POST $ENGINE/v1/costs/sync` brings them at once.

### 2. Row A: chat, streamed, over REST

**Expected: $0.00014.** Also shows a failure before payment, for $0.

```sh
KEY_A=$(key actor iss36-a-$PASS); fund iss36-a-$PASS 0.01; catalog $ENGINE $CHAT_APP A
CHAT='{"app":"'$CHAT_APP'","path":"/v1/chat/completions","max_attempts":1,"operation_ref":"REF","payload":{"stream":true,"max_tokens":64,"messages":[{"role":"user","content":"In one short sentence, what is the capital of France?"}]}}'
as "$KEY_A" -N -D $EV/A1 "$ENGINE/v1/jobs?stream=true" -d "${CHAT/REF/iss36-a-$PASS-1}"
status() { as "$ADMIN" "$ENGINE/v1/clearinghouse/tenants/$TENANT/actors/iss36-a-$PASS/allocation/status" -d "{\"status\":\"$1\"}" | jq .status; }
status paused
as "$KEY_A" -D $EV/A2 "$ENGINE/v1/jobs" -d "${CHAT/REF/iss36-a-$PASS-2}" | jq '{code, detail}'
status active
collect A allot-iss36-a-$PASS --job $(sent $EV/A1) --job $(sent $EV/A2)
```

See: the reply arrives in pieces. The second job is refused 403, `payment` / `not_authorized`,
`payment_sent` false, cost `none`.

### 3. Row B: an image, signed in through the identity provider

**Expected: $0.0201, likely $0.0402.** The token lives 300 seconds, so it is fetched again before a
resubmit.

```sh
set -a; . ./keycloak/.env; set +a
token() { curl -sf -d grant_type=client_credentials -d client_id=rest-builder -d client_secret="$REST_BUILDER_CLIENT_SECRET" \
  http://localhost:8190/realms/livepeer/protocol/openid-connect/token | jq -er .access_token; }
SUBJECT=$(as "$(token)" $ENGINE/v1/me | jq -r .actor_id); fund $SUBJECT 0.05; catalog $ENGINE $IMAGE_APP B
IMAGE='{"app":"'$IMAGE_APP'","path":"/v1/images/generations","max_attempts":1,"operation_ref":"REF","payload":{"model":"black-forest-labs/FLUX.2-klein-4B","prompt":"A watercolor lighthouse at sunset","n":1,"size":"512x512"}}'
as "$(token)" -D $EV/B1 -o $EV/B1.out $ENGINE/v1/jobs -d "${IMAGE/REF/iss36-b-$PASS-1}"; head -1 $EV/B1
# only if it answered a 400 from the runner, once:
as "$(token)" -D $EV/B2 -o $EV/B2.out $ENGINE/v1/jobs -d "${IMAGE/REF/iss36-b-$PASS-2}"; head -1 $EV/B2
collect B allot-$SUBJECT --job $(sent $EV/B1) --job $(sent $EV/B2)      # leave out the second if it was not sent
```

The subject is the same in both passes. In the final run `fund` is a repeat of one reference and adds
nothing: top the allocation up instead, at `.../allocation/top-up` with the same body and the reference
`topup-$SUBJECT-final`, and give that reference to `collect`. The dry run's charges are then in the final record's
`earlier_rows_on_the_allocation`, with their sum. Say how many they are, `--earlier 1` or `--earlier 2`, after the
reference: without it the collector takes any charge from before the first listed job for a job that was left out.

See: `1_credential` names the issuer and the subject, and the actor holds no engine key.

### 4. Row C: an image, queued, across a restart

**Expected: $0.0201, likely $0.0402.** The engine is started with a discovery address that answers nothing,
so the job must wait: it cannot be claimed and paid before the restart. Both restarts are free.

```sh
KEY_C=$(key actor iss36-c-$PASS); fund iss36-c-$PASS 0.05; catalog $ENGINE $IMAGE_APP C
QUEUED=${IMAGE/\"max_attempts\"/\"mode\":\"async\",\"max_attempts\"}
dc -f $EV/hold.yaml up -d engine; until curl -s $ENGINE/livez; do sleep 1; done
as "$KEY_C" -D $EV/C1 $ENGINE/v1/jobs -d "${QUEUED/REF/iss36-c-$PASS-1}" | jq '{id, state}'     # 202, queued
sleep 10; as "$KEY_C" $ENGINE/v1/jobs/$(sent $EV/C1) | jq '{state, attempts}'                    # still queued, []
dc up -d engine; until curl -sf $ENGINE/readyz >/dev/null; do sleep 1; done                      # the restart
as "$KEY_C" $ENGINE/v1/jobs/$(sent $EV/C1) | jq '{state, failure, result}'                       # until it ends
as "$KEY_C" -o $EV/C1.png $ENGINE/v1/jobs/$(sent $EV/C1)/result; sha256sum $EV/C1.png
collect C allot-iss36-c-$PASS --job $(sent $EV/C1)
```

If the runner refused it, queue it once more as `-2`, with no hold, and list both jobs. See: the job is
queued with no attempt before the restart and succeeds after it, and the file's SHA-256 equals the record's.

### 5. Row D: a persistent session

**Expected: $0.000000024** for 60 seconds, paid as the session runs. `media/ffmpeg-live` is on `ai1`.

```sh
KEY_D=$(key actor iss36-d-$PASS); fund iss36-d-$PASS 0.01; catalog $ENGINE media/ffmpeg-live D
as "$KEY_D" $ENGINE/v1/sessions -d '{"app":"media/ffmpeg-live","operation_ref":"iss36-d-'$PASS'","max_duration_s":60,"keepalive_path":"/healthz"}' | tee $EV/D1 | jq '{id, state}'
SESSION=$(jq -r .id $EV/D1)
as "$KEY_D" $ENGINE/v1/sessions/$SESSION/app/status | jq '{state, capacity}'   # the app's own status, through the proxy
sleep 65; as "$KEY_D" $ENGINE/v1/sessions/$SESSION | jq '{state, ending, opened_at, closed_at}'
collect D allot-iss36-d-$PASS --job $SESSION                              # a session's id is its job's
```

See: the app answers through the proxy, the session ends `max_duration` by itself, its job is `succeeded`,
and it pays as it runs: one usage row per signing, 20 in 60 seconds on `media/ffmpeg-live`.
`live/voice-agent`, which row D used until 19 December, billed about 14 seconds in two rows (#282), and the
answer of its `POST /session` holds a secret: do not save it.

### 6. Row E: chat through MCP, signed in

**Expected: $0.00014.** Connect Claude Code with OAuth as the overlay's README shows (`lpb-oauth`), and sign
in as alice. `ALICE` is her subject, pinned in the realm. She must hold no engine key. Add `lpb-oauth` in the
folder `claude -p` runs from: a server added with the default scope belongs to that folder. The model may call
`run_job` and `get_job_cost` and nothing else.

```sh
ALICE=3c446b40-7123-45f1-bbdd-482f8025d1d5
fund $ALICE 0.01; catalog $ENGINE $CHAT_APP E                             # the final run tops up, as row B
claude --version
claude -p "Call run_job of lpb-oauth exactly once, with app $CHAT_APP, path /v1/chat/completions, max_attempts 1, operation_ref iss36-e-$PASS and payload {\"max_tokens\":64,\"messages\":[{\"role\":\"user\",\"content\":\"In one short sentence, what is the capital of France?\"}]}. Then call get_job_cost for that job. Call no other paying tool. Give me the job id." \
  --tools "" --permission-mode default --allowedTools mcp__lpb-oauth__run_job mcp__lpb-oauth__get_job_cost < /dev/null
JOB_E=...                                                                 # the id it gave
PINS="$PINS --pin mcp_client=claude-code-$(claude --version | cut -d' ' -f1)" collect E allot-$ALICE --job $JOB_E
```

See: one job only. The model decides what it calls, so the allocation is small, and the collector fails if
a second paid job was made.

Then stop configuration 1: `dc stop engine signer`. No other signer may run while this one does.

### 7. Configuration 2: the clearinghouse, the enterprise and ChatLPT

Follow steps 0 to 3 of [the proof runbook](../../../deploy/README.md#proof-runbook) from new volumes, with
`GRANT=0.15`, `ALLOT=0.05` and both tenants, and without its second enterprise: ChatLPT is tenant two. Its
`config/discovery.toml` must list `ai3` and `open-pool`. Two additions, both free:

- The enterprise's engine serves MCP: a second Compose file with `LPB_MCP: "true"` under
  `services.engine.environment`, given to `ent up`.
- An auditor key of each tenant at the clearinghouse, and one at the enterprise's engine:

```sh
read_key() { tenant $1 $PUBLIC$OWN/keys -H 'Content-Type: application/json' \
  -d "{\"kind\":\"auditor\",\"actor_id\":\"iss36-evidence\",\"operation_ref\":\"key-evidence-$1\"}" | jq -r .token; }
READ_ONE=$(read_key one) READ_TWO=$(read_key two)
WORK_AUDITOR=$(as "$(cat $ES/admin-key)" $WORK/v1/keys \
  -d "{\"kind\":\"auditor\",\"actor_id\":\"iss36-evidence\",\"tenant_id\":\"$ONE\",\"operation_ref\":\"key-evidence\"}" | jq -r .token)
```

The funding shown to Mike is the clearinghouse admin's onboarding (the grant) and the tenant admin's
allotment. Set `PINS` again from this stack's images, whose services are `batteries`, `signer` and
`discovery`.

### 8. Row F: an image, queued, read through MCP

**Expected: $0.0201, likely $0.0402.** The actor is `iss36-f-$PASS`: `issue` and `allot.py` of the proof
runbook, then `catalog $WORK $IMAGE_APP F`. Queue the job as in row C, at `$WORK`, with no hold. Then read it
from Claude Code, connected with the same key. The key goes in a file given with `--mcp-config` and deleted
afterwards: `claude mcp add` would keep it in Claude Code's settings. The model may call the three read tools
and nothing else:

```sh
jq -n --arg k "$KEY_F" '{mcpServers: {"lpb-work": {type: "http", url: "http://127.0.0.1:8280/mcp",
  headers: {Authorization: ("Bearer " + $k)}}}}' > $EV/mcp-f.json
claude -p "With lpb-work, call get_job for $JOB_F until it has ended, then get_job_result and get_job_cost. Call run_job never." \
  --mcp-config $EV/mcp-f.json --strict-mcp-config --tools "" --permission-mode default \
  --allowedTools mcp__lpb-work__get_job mcp__lpb-work__get_job_result mcp__lpb-work__get_job_cost < /dev/null
rm $EV/mcp-f.json                                                         # it holds the key
PINS="$PINS --pin mcp_client=claude-code-$(claude --version | cut -d' ' -f1)" \
  LPB_EVIDENCE_URL=$WORK LPB_EVIDENCE_TOKEN=$WORK_AUDITOR LPB_EVIDENCE_CLEARINGHOUSE_URL=$PUBLIC \
  LPB_EVIDENCE_CLEARINGHOUSE_TOKEN=$READ_ONE collect F <the allotment's reference> --job $JOB_F
```

See: the picture comes back through `get_job_result`, and the charge is in tenant one's usage. The answer is
about 620 KB, over Claude Code's limit for a tool's output, so Claude Code keeps it in a file of its session
(`tool-results/`) and tells the model where: that file holds the picture.

### 9. Row G: ChatLPT, embedded

**Expected: $0.00014.** Run ChatLPT as a worker, as its `docs/references/payment-stack.md` describes, with
tenant two's key and id, `LPB_CLEARINGHOUSE_URL=$PUBLIC`, `LPB_SIGNER_URL=$SIGNER`,
`CHATLPT_TOOLS_ENABLED=false` (one reply is then one job), `CHATLPT_USER_ALLOTMENT_USD=0.01` and an
`LPB_DATABASE_URL` that names a file. Save the rate from the enterprise's engine, which reads the same
runner list: `catalog $WORK $CHAT_APP G`. Serve ChatLPT's web pages built from the pinned commit
(`pnpm build` in `web/`). In a browser, sign up a new user for each pass and send one message. If its reply
is too short to see it stream, send one longer message with the developer tools open. Read the job ids from
the conversation (`job_id` in `GET /api/conversations/{id}`), and list each one. Then make the account an
admin (`uv run chatlpt make-admin <email> --allow-unverified`, with the worker's settings), and open the admin
page.

The collector runs in **ChatLPT's** environment, so that it reads the database with the engine ChatLPT runs:

```sh
cd <ChatLPT's checkout>
LPB_EVIDENCE_DATABASE=<the file> LPB_EVIDENCE_CLEARINGHOUSE_URL=$PUBLIC LPB_EVIDENCE_CLEARINGHOUSE_TOKEN=$READ_TWO \
  uv run python $CORE/scripts/collect_evidence.py --row G --out "$OUT" --catalog $EV/G-catalog.json \
  --command $EV/G-command.txt --funding chatlpt-allot-<the user's id> $PINS --pin application=$(git rev-parse --short HEAD) --job <id>
```

See: the reply arrives in pieces in the browser, and ChatLPT's admin page shows the record's network cost.
`curl` shows neither: a reply read with it is the collector's check alone.

### 10. Afterwards

- Add up `spent_usd` of every record, both passes', and of any job outside them, and compare with the cap.
  Where a pass went on with an earlier one's allocation (row B), its `earlier_rows_on_the_allocation` is what
  that one cost: a check, and not an amount to add again.
- Remove the `evidence` credential from `secrets/clearinghouse.toml`, revoke the auditor keys, drop the two
  override files, run `claude mcp remove lpb-oauth` in the folder it was added from, and stop both stacks.
- Write `docs/references/evidence/<date>-m4-matrix.md` the same day, in the style of
  [ISS-32's](../../references/evidence/2026-12-15-iss-32-clearinghouse-proof.md): the pins, a section per row
  with its outcomes and its observation, the limits, and what was not covered. Link it from
  [the references](../../references/index.md).

## The collector

`scripts/collect_evidence.py` writes one record from the job ids. It sends GET requests only, and takes an
auditor credential only.

**It fails, and writes nothing,** when a cost is pending (it names the payment that waits); a job has not
ended or is uncertain; reconciliation is unbalanced or could not be read; the engine's fees for an attempt
differ from the provider's rows; a usage row since the row's first job belongs to no listed job; no job was
delivered; the jobs' mode, the engine's role or the actor's access is not the row's; a credential is in the
command or the record; or the record exists already.

**It cannot see,** so a person states it and the page says so:

- which interface sent the job. The job's record does not say REST, MCP or facade;
- which of an actor's keys was used, or that a token was used at all. It shows that the actor held exactly
  one key, or none;
- the versions of the node signer, Batteries, discovery and the MCP client, which no route it reads
  reports. The runbook takes them from the images' tags;
- that the operator's funding step happened as stated, beyond the allocation's amounts;
- what the chain settled. A fee is a ticket's expected value at signing;
- that the runner's answer was any good. It records a size and a hash;
- that the Batteries token can only read. Batteries has no route that says so;
- a charge that Batteries has not accounted when the record is written. Both books are then behind alike.

**Row G.** An embedded engine serves no REST. The collector copies its SQLite file with the online backup,
opened read-only, builds an engine over the copy that is never started, and reads that engine's own REST
app in its own process. Every check is then the same code as for the other rows, and a change to the
database cannot be misread in silence: a database of another release is refused. The alternatives were worse:

- `lpb serve` on the application's database would write to it. A start resolves running jobs and begins to
  sync costs.
- Reading the tables with SQL would be a second copy of the cost rules, which could drift.
- A route in ChatLPT would change the application to suit the evidence.

The copy is given a read-only clearinghouse key of the collector's own, and none of the application's
settings or secrets. It works for an engine in its `work` role on SQLite, which is what row G is.

## The dry run of 19 December 2026

On `v0.4.0`: configuration 1 on the dev stack with real payments, configuration 2 from new volumes. Rows A,
B, C, E, F and G passed. The collector wrote each record with no limitations, each rate was read before its
job, and each row's own observation was seen, apart from row G's (below). They cost $0.061 together.
`lpb costs verify` was clean afterwards on the dev stack's engine and on the enterprise's. A dry run's
records are not evidence, and they are not kept.

- **Row D ran last, on `media/ffmpeg-live`.** `live/voice-agent` is not offered. Mike approved the change the
  same day, and row D's dry run then passed: the app answered `/app/status` through the proxy, the session
  ended `max_duration` after 60 seconds, and it paid as it ran (20 usage rows, $0.000000024).
- **The dev stack's tenant grant had $0.03 left.** Row C's allotment was refused, and its first job failed
  402 before anything was paid. The grant was topped up by $0.20, and a precondition now reads it.
- **The dev stack did not list `open-pool`**, and so not the chat app of rows A and E. Since #325 it polls
  `open-pool`'s own `/discovery`.
- **`text-to-image` is on `ai3` now, not `ai1`.** Configuration 2's list names `ai3` (step 7). Its new build
  drew every first request: T13's refusal was not seen, and no row paid twice.
- **The runner draws the same picture, to the byte, for the same prompt and size.** Rows B, C and F stored
  one PNG. A record's SHA-256 is of the runner's JSON answer, which differs by its `created` time.
- **Claude Code does not hand row F's result to the model.** It keeps the answer in a file; row F's "See"
  says so. The key now goes in a deleted `--mcp-config` file, not Claude Code's settings. In rows E and F
  the model can call only the row's tools, whatever it decides.
- **Row E's rate was read at row A's step,** five minutes before its job, for the same app on the same
  engine. Its own read was skipped by mistake, and the collector found the rate known before the job (337
  seconds). The final run reads it in the row.
- **A row run again takes a new actor.** Row A ran as `iss36-a-dry2`, because `iss36-a-dry` was used on 16
  December.
- **Not checked:** row G's reply was read as a stream with `curl`, not in a browser, and ChatLPT's admin page
  was not opened to see its network cost. The final run of row G was at first read the same way, and was run
  again in a browser (below).

## Progress

- [x] **13 November 2026.** Q1 to Q4 are locked (D80).
- [x] **18 November 2026.** The guide is amended for the payment clearinghouse.
- [x] **15 December 2026.** The collector and `tests/unit/test_collect_evidence.py`. The tests run jobs on
  the real engine over the shared fakes and read its real REST app; configuration 2 and row G use two real
  engines. Batteries is a mock of its usage route. Nothing was paid.
- [x] **15 December 2026.** This plan: the proposed rows, the obstacles, the costs and the runbook. Its
  commands have not been run against a stack.
- [x] **16 December 2026.** Mike approved the seven rows as proposed. `ROWS` in the collector and the table
  above say the same, and change together if they ever do.
- [x] **19 December 2026.** The dry run of every row, and what it fixes
  ([above](#the-dry-run-of-19-december-2026)). Row D ran last, on `media/ffmpeg-live`.
- [x] **19 December 2026.** The final run on `v0.4.0`, the seven records and
  [the evidence page](../../references/evidence/2026-12-19-m4-matrix.md): $0.060798, and $0.121868 for ISS-36
  in all. Row G was run again in a browser, after the review of #326 found its observations missing.
- [x] **19 December 2026.** Mike's review.
- [x] **19 December 2026.** No separate review by John: Mike decided it is not needed. ISS-36 is closed, and
  the plan is in `completed/`.

## Decision log

- **15 December 2026, the reference app.** ChatLPT, not the builder console, which is being archived.
  Source: Mike.
- **15 December 2026, the rows.** Proposed above and not decided. D80's text is unchanged. Source: the
  agent, for Mike.
- **15 December 2026, the collector refuses a credential that can write.** The guide asks for an auditor
  credential; the script checks it with `GET /v1/me` before it reads anything else. Source: the agent, for
  Mike's review.
- **15 December 2026, a usage row nobody claims fails the row.** It compares every provider row on the
  allocation since the row's first job, and not only those of the listed manifests, so a refused and charged
  first image cannot be left out. Source: the agent, for Mike's review.
- **15 December 2026, manifests are labels.** The guide asks for `manifest_id`. A session's manifest is a
  handle on it, and at 32 bits a hash could be undone, so a record says `<manifest-1>` beside Batteries'
  payment session id, as the captures of 9 December do. The tenant is `<tenant>`. Source: the agent, for
  Mike's review.
- **16 December 2026, the rows are approved.** All seven, as proposed on 15 December, with row D speaking no
  turn and row F under an engine key. They amend D80's rows; its cap, its evidence and who runs and watches
  stand. Source: Mike.
- **19 December 2026, row D runs on `media/ffmpeg-live`.** `live/voice-agent` is offered by no orchestrator.
  `media/ffmpeg-live` is a persistent app at the same price on `ai1`, and its session is opened, used through
  the proxy, paid for and closed as row D's was to be. The collector's `ROWS` names no app, so it is unchanged.
  Source: Mike.
- **19 December 2026, row D's observation.** On `media/ffmpeg-live` a session pays as it runs, one usage row
  per signing, and not the two rows of `live/voice-agent`. Source: Mike.
- **19 December 2026, row G is seen in a browser.** The review of #326 found that row G was counted as passed
  with its reply read by `curl` and the admin page never opened. Mike ran it again in a browser and read the
  admin page. A row passes only when its own observation is seen, and a clean record is not that. Source:
  the review of #326, and Mike.
- **19 December 2026, no separate review by John.** The evidence was reviewed by Mike and by the evidence
  review on each pull request (#326 to #329). ISS-36 closes without John's review of the written evidence,
  which D80's Q4 had planned. Source: Mike.
