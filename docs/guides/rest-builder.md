# REST builder: jobs, history and results

Your application calls the engine's REST service (`lpb serve`) with an engine key. This guide is the
path through a job, its result and your history. The rules live in the contract:
[engine.md, inputs and results in M3](../contracts/engine.md#inputs-and-results-in-m3); this page links
them instead of repeating them. The schema is [generated/openapi.json](../generated/openapi.json).
The other mode, importing the engine in Python, is [embedded-mode.md](embedded-mode.md).

```sh
ENGINE=https://engine.example     # your engine's URL
KEY=lpk_...                       # an actor key with jobs.run, jobs.read and costs.read
```

## 1. Run a job, and keep what it returns

```sh
curl -sS -D headers.txt -o result.bin "$ENGINE/v1/jobs" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"app": "example/echo", "path": "/run", "payload": {"image_url": "https://..."}, "operation_ref": "order-1234"}'
```

- **The response body is the runner's answer, once.** The engine does not keep it, so save it now.
  The job's id is in the `Livepeer-Job-Id` header ([results](../contracts/engine.md#results)).
- **A URL in the payload goes to the runner unchanged**, and the runner fetches it. Make sure the runner
  can reach it ([inputs](../contracts/engine.md#inputs)).
- **A URL in the answer may be the model provider's**, and expire. Save the file when the job returns,
  or ask the runner for inline output where it offers one
  ([provider-hosted assets](../contracts/engine.md#provider-hosted-assets)).
- **Send an `operation_ref`** so a retry after a lost response cannot run the job twice
  ([idempotency](../contracts/engine.md#idempotency)). Send a real one or leave it out: `""` is a 422.

Streaming (`?stream=true` or `Accept: text/event-stream`) is the same job delivered as it arrives
([REST streaming](../contracts/engine.md#rest-d37)).

## 2. Read the job

```sh
JOB=$(grep -i '^livepeer-job-id:' headers.txt | cut -d' ' -f2 | tr -d '\r')
curl -sS "$ENGINE/v1/jobs/$JOB" -H "Authorization: Bearer $KEY"
```

The job carries its state, attempts, failure and `result`, a `ResultRef` (size and sha256 of the bytes
you received). To check a saved copy, compare its hash:

```sh
sha256sum result.bin    # equals the job's result.sha256
```

The engine does not keep an immediate job's answer: `GET /v1/jobs/{id}/result` answers 410 for it.
Another actor's job is 404 ([access.md](../contracts/access.md#answers)). The job's network cost is
`GET /v1/jobs/{id}/cost` ([payments.md](../contracts/payments.md#cost-classification)).

**A job the engine keeps the answer of** is an async job ([engine.md](../contracts/engine.md#async-jobs)):
submit it, poll it, then read its result, which the engine stores for `LPB_RETENTION_RESULTS_DAYS`
(7 by default).

```sh
curl -sS -D headers.txt "$ENGINE/v1/jobs" -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -d '{"app": "example/echo", "path": "/run", "payload": {"x": 1}, "mode": "async",
       "operation_ref": "order-1235"}'     # 202 and the queued job; Location names it
JOB=$(grep -i '^livepeer-job-id:' headers.txt | cut -d' ' -f2 | tr -d '\r')
curl -sS -i "$ENGINE/v1/jobs/$JOB" -H "Authorization: Bearer $KEY"   # Retry-After: 1 until it ends
curl -sS -o result.bin "$ENGINE/v1/jobs/$JOB/result" -H "Authorization: Bearer $KEY"
curl -sS -X POST "$ENGINE/v1/jobs/$JOB/cancel" -H "Authorization: Bearer $KEY"   # while queued
```

A repeat of the submit with the same `operation_ref` answers 200 with the same job and
`Idempotent-Replayed: true`, so a submit whose answer was lost is safe to send again. The exception is a
job that failed before any runner accepted it and with no payment sent, a cancelled one included: repeating
its submit queues a new job, and that job is paid for when it runs
([idempotency](../contracts/engine.md#idempotency)). To learn a job's state, read it; do not submit it again.
The result route
answers 409 with `Retry-After` until the job has ended, the job's failure once it failed, and 410 once
the stored result has expired. It answers the key of the actor the job belongs to and no other: an
admin's or an auditor's key reads the job (`GET /v1/jobs/{id}`) and gets 404 for its result.

## 3. Page through your history

```sh
curl -sS -D headers.txt "$ENGINE/v1/jobs?limit=50" -H "Authorization: Bearer $KEY"
# next page: the URL in the Link header, rel="next", which carries an opaque cursor
grep -i '^link:' headers.txt
```

Newest first, your own jobs only; an admin or auditor key lists the tenant's
([job history](../contracts/engine.md#job-history)). A full page has a `Link: <...>; rel="next"` header:
follow it until a page has none. Pass the `cursor` back as it was given.

## 4. When a job fails

A failed `POST /v1/jobs` answers with a status from the failure and an RFC 9457 problem
(`application/problem+json`): `code` is `job_failed`, `detail` says what happened, and `kind`,
`reason`, `category`, `recovery` and the `job` itself are members of it
([problems](../contracts/engine.md#problems)). Branch on `recovery` for what to do next, on `kind`, and
on `reason` for a payment failure. `Retry-After` is there exactly when `recovery` is `retry`. Each row of [the failure table](../contracts/engine.md#failures) says what it means
and what to do, including whether the same `operation_ref` may run again.
