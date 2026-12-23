# Call the engine over HTTP

This guide is for the people who write an application that calls the engine's REST service, in any language. It follows
one job from choosing an app to reading what it cost, and shows each call with `curl`.

If your backend is one Python process, you may not need HTTP at all: read
[Choose an integration](choosing-an-integration.md).

**You need** the engine's address, and a key for one user who has a budget. Whoever runs the engine makes both
([Manage tenants, budgets and keys](administration.md)). If your users sign in through your identity provider, send
their token in the place of the key. The commands are for bash.

```sh
ENGINE=http://127.0.0.1:8080
read -rsp 'Engine key: ' KEY
call() { curl -sS -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' "$@"; }
call $ENGINE/v1/me | jq
```

The last line answers with the user the key belongs to, and what they may do. **Keep keys on your server.** A browser
should call your backend, not the engine.

## Choose an app

An **app** is something an orchestrator offers to run, such as a chat model. The engine lists what the network offers
now:

```sh
call $ENGINE/v1/offerings | jq '.[] | {app, modes, ready_count, price: .rate_low.price_usd, per: .rate_low.unit, highest: .rate_high.price_usd}'
```

You name the app in each job. The engine chooses the orchestrator, and tries another if the first cannot take the job.
**It does not choose the cheapest.** Look at the highest price too, because a job may be paid for at that one, and
sometimes for a second try as well. [How to estimate the cost of a job](for-agents.md#rules) has the steps. A price that
is `null` is set in ETH and not in USD: look at the whole of `rate_low` and `rate_high`.

What to send to an app is the app's own affair: `path` and `payload` go to it unchanged. An app that is compatible with
OpenAI takes `/v1/chat/completions` and OpenAI's request body, for example.

## Choose how to get the answer

| | Wait for it | Stream it | Run it in the background |
| --- | --- | --- | --- |
| Good for | Short jobs | Chat, and anything a person watches | Jobs that take minutes, or that must survive a lost connection |
| You send | `POST /v1/jobs` | The same, with `?stream=true` | The same, with `"mode": "async"` |
| You get | The app's answer | The app's answer, piece by piece | A job id at once. You ask for the answer later |
| The engine keeps the answer | No | No | Up to 16 MiB for 7 days by default |
| If your connection breaks | The job runs on, and its answer is lost | The job stops soon after, and is still paid for | The job continues. You can fetch a stored answer until it expires |

**Check the expected answer size before choosing a background job.** If the answer exceeds
`LPB_ASYNC_RESULT_MAX_BYTES` (16 MiB by default), the job fails with `result_not_stored`. The runner is paid,
but the engine saves none of the answer. If you expect a larger answer, ask the app for a smaller one or
[wait for the answer](#run-a-job-and-wait-for-its-answer) instead.

All three cost the same and are paid for the same way.

## Run a job, and wait for its answer

```sh
call -D headers.txt -o result.json $ENGINE/v1/jobs -d '{
  "app": "example/echo", "path": "/run", "payload": {"text": "hello"}, "operation_ref": "order-1234"}'
JOB=$(grep -i '^livepeer-job-id:' headers.txt | tr -d '\r' | cut -d' ' -f2)
cat result.json
```

- **The body is the app's own answer, with its own status and content type.** The job's id is in the header
  `Livepeer-Job-Id`.
- **Save the answer now.** The engine does not keep it. If the answer holds a link to a file, fetch the file soon: such
  links often expire.
- **Give your HTTP client more time than the job has.** A job may take `timeout_s` seconds, 300 unless you send another
  number. A client that gives up earlier loses an answer that is still paid for.
- **To give the app a file,** send its URL in the payload. The orchestrator fetches it, so the URL must be reachable
  from the internet.

## Stream the answer

```sh
call -N "$ENGINE/v1/jobs?stream=true" -D headers.txt -d '{
  "app": "example/echo", "path": "/v1/chat/completions", "operation_ref": "chat-77",
  "payload": {"stream": true, "messages": [{"role": "user", "content": "hello"}]}}'
```

**There are two switches.** `?stream=true` tells the engine to pass the answer on as it arrives. `"stream": true` in the
payload tells the app to produce it in pieces; that name is OpenAI's, and another app may use another one.

- **A failure before the first piece** is an ordinary error with a status, as below.
- **A failure after it** cuts the connection, without an error in the text. Most clients report an incomplete transfer.
  The engine cannot write an error into a format it does not know, so **when a stream ends badly, read the job.**
- **To stop early, close the connection.** To stop reading is not enough: while the connection is open, the job can go
  on, and be paid for, until `timeout_s` runs out. When the engine notices that you have gone, it gives the app a short
  time to finish by itself, one second unless the operator changed `LPB_STREAM_SETTLE_S`. Then it closes its own
  connection to the app and stops paying. The app may still work on for a while.
- **After you stop a stream, read the job and its cost.** The job can end `uncertain`, which means that it may have been
  paid for. What was used is paid for.

Two more limits apply to a stream: `first_byte_timeout_s` and `idle_timeout_s`, 60 seconds each, for the wait before the
first piece and between pieces.

## Run a job in the background

```sh
call -D headers.txt $ENGINE/v1/jobs -d '{
  "app": "example/echo", "path": "/run", "payload": {"text": "a long one"},
  "mode": "async", "operation_ref": "order-1235"}' | jq '{id, state}'
JOB=$(grep -i '^livepeer-job-id:' headers.txt | tr -d '\r' | cut -d' ' -f2)
```

The answer is 202, and the job's state is `queued`. Ask for the job until it has ended:

```sh
while state=$(call $ENGINE/v1/jobs/$JOB | jq -r .state); [ "$state" = queued ] || [ "$state" = running ]; do sleep 1; done
echo "$state"
```

Only fetch the answer if the job succeeded. You can read it again until it expires.

```sh
if [ "$state" = succeeded ]; then
  call --fail -o result.json $ENGINE/v1/jobs/$JOB/result
else
  call $ENGINE/v1/jobs/$JOB | jq
fi
```

- **There is no callback.** The engine does not call your application when a job ends. Ask for the job, or read
  [the events feed](#keep-your-own-records-in-step).
- **Only the job's own user can read its answer.** An administrator can read the job, and gets 404 for the answer.
- **A job that is still queued can be cancelled,** and costs nothing: `POST /v1/jobs/{job_id}/cancel`. One that has
  started cannot.
- **A job that finds no orchestrator** waits up to an hour, and then fails with `no_capacity`. Nothing is paid.

## Send a request again safely

A network can lose an answer after the job has run. **Give every job an `operation_ref`**, a name of your own such as
your order number, and store it before you send.

**Check how long the engine keeps jobs before retrying.** An `operation_ref` lasts only as long as its job.
If the operator sets `LPB_RETENTION_JOBS_DAYS`, the engine purges old jobs that succeeded or failed and frees
their references. After that, the same request can run and be paid for again. For older requests, check your own
order and payment records before deciding whether to send them again.

Within the retention window, retry with exactly the same request and reference.

| What became of the first request | The same request again answers |
| --- | --- |
| It never arrived | Runs the job |
| It failed before any orchestrator took it, and nothing was paid | Runs it as a new job |
| The job is still running | 409, `operation_in_progress`, with the job |
| The job ran and its record still exists | 409, `operation_exists`, with the job. No second run or payment |
| It was a background job | 200, with the same job. The exception is a job that failed before any orchestrator took it with nothing paid, or that you cancelled: it is queued again, and paid for |

**A different request with a reference the engine still holds** is 409, `operation_conflict`. The engine compares what
the job is: the app, `path`, `method`, `payload` or raw body, `content_type`, `headers`, `capability`, `model`,
`return_http_errors`, and whether it runs in the background.

**It does not compare the limits:** `timeout_s`, `max_attempts`, `first_byte_timeout_s` and `idle_timeout_s`. A request
that changes only these is the same request, and the table above applies to it. So if the first one failed before any
orchestrator took it, the second one runs, with its own limits, and is paid for.

A new name is a new job, and is paid for.

An answer you waited for cannot be had a second time, only the record that the job ran. If losing one would hurt, run the
job in the background.

## Read what it cost

```sh
call $ENGINE/v1/jobs/$JOB/cost | jq '{status, fees, billable}'
call $ENGINE/v1/allowance | jq '{granted, spent, available}'
call "$ENGINE/v1/costs/summary" | jq '{start, end, jobs_with_cost, jobs_pending, by_app}'
```

| Field | Meaning |
| --- | --- |
| `status` | `pending` until the charge has arrived, usually within minutes. Then `observed`, or `corrected` if it changed later. `none` means that nothing was paid |
| `fees` | What the network charged for the job |
| `billable` | The part of it for work that was delivered. It is less than `fees` when a job failed after it was paid for |

These are the **network's** charges, in ETH and in USD. Your price to your customer is your own. **`pending` is not
zero:** do not send an invoice from it.

`allowance` is the user's budget. A job that begins while a little is left may take it below zero; the next one is then
refused. The summary covers the last 30 days unless you send `start` and `end`.

## List a user's jobs

```sh
call -D headers.txt "$ENGINE/v1/jobs?limit=50" | jq '.[] | {id, app, state, created_at}'
grep -i '^link:' headers.txt
```

The newest come first. While there are more, the answer has a `Link` header with the address of the next page. Follow it
as it is, and stop when there is none.

## When a job fails

An error has a status and a JSON body of the type `application/problem+json`:

```sh
call $ENGINE/v1/jobs -d '{"app": "nobody/offers-this", "path": "/run"}' | jq '{status, code, detail, kind, recovery}'
```

**Decide by `recovery`.** It says what is safe to do next:

| `recovery` | What to do |
| --- | --- |
| `retry` | Nothing was paid. Wait as many seconds as `Retry-After` says, then send the same request with the same `operation_ref` |
| `check` | It may have run, or been paid for. Read the job and its cost first. **Do not send it again by itself** |
| `fix_request` | The app refused what you sent, or the key may not do this. Change it |
| `admin` | The user's budget is missing, paused or spent. Someone has to [give them more](administration.md#manage-a-users-budget) |
| `final` | It ran and failed. A new attempt is a new job, and a new cost |

`detail` is written for a person, and `code` and `kind` are for your program. Every `kind` is in
[the failure table](../contracts/engine.md#failures), and every `code` in
[the problems table](../contracts/engine.md#problems). Accept a value you do not know: a later release may add one.

**A job in the state `uncertain`** was paid for, or may have been, and nobody knows whether it finished. The engine never
runs it again by itself. Show it to your user as such, or to someone who can decide.

## Keep your own records in step

If your application keeps bills or usage of its own, read the events feed instead of asking for every job. It has one
entry when a job is created, when it ends, and when its cost becomes final or changes.

```sh
call "$ENGINE/v1/events?after=0&limit=100" | jq '{next_cursor, epoch, events: [.events[] | {type, job_id}]}'
```

The key needs the permission `events.read`, which a user's key has only if it was made with it. **To follow all of a
tenant's users, use an auditor's key.** Store `next_cursor` and `epoch` together with what you did, and send both the
next time. [The events contract](../contracts/events.md#reading) has the rules, among them what to do when the engine
answers 410.

## Longer connections

A job is one request and one answer. An app that needs a conversation, such as live video or a WebSocket, runs in a
**session**: `POST /v1/sessions` opens it, and it is paid for until it is closed. Read
[persistent sessions](../contracts/engine.md#persistent-sessions) before you use one.

Every route, with its fields, is in [the OpenAPI file](../generated/openapi.json), from which most languages can generate
a client. A running engine shows the same at `/docs`.

## How this guide was checked

On 22 December 2026, on Linux, with a build of the code this page came with:

- **Run as written:** every command, against a real engine and REST service with a scripted app in the place of the
  network. Nothing was paid, so each cost stayed `pending`. Repeated requests were sent as well, and answered as the
  table says.
- **Not run from this page:** a job on the network. [Set up payments](payments-setup.md#6-run-a-paid-job) has one, and
  says how it was tested. Cutting a stream half way is covered by the engine's tests.
