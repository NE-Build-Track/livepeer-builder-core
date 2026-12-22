# ISS-26: asynchronous jobs and durable recovery handles

## Status

- **Owners:** Mike decides and reviews; John owns the engine design.
- **Ticket:** ISS-26
  ([Network-Engineering-SPE#40](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/40)), amended
  on 13 November and on 25 November 2026. The first M4 engine ticket after the payment clearinghouse
  (ISS-31).
- **Guide:** [iss-26-async-jobs.md](../../design-docs/m4-guides/iss-26-async-jobs.md), with its current
  state brought up to date and its test plan marked.
- **Decisions:** D69 in [m4-decisions.md](../../design-docs/m4-decisions.md), and the guide's amendment of
  18 November 2026 (async jobs are the work half's; `tenant_id`).
- **Branch:** `tasks/m4/iss-26-async-jobs`, based on `releases/m4`. One pull request, #184, and a
  follow-up for the queue's limit, #197.
- **Progress:** **done.** Merged into `releases/m4` as
  [#184](https://github.com/NE-Build-Track/livepeer-builder-core/pull/184) on 25 November 2026 and
  [#197](https://github.com/NE-Build-Track/livepeer-builder-core/pull/197) on 26 November 2026; ISS-26
  closed on 26 November 2026.

## Goal

A job outlives the request that created it. An async job is queued in the engine's own database, a
worker in the engine's process runs it through the same paid call as an immediate job, and its owner
reads its state and its stored result back by id. A disconnect or a restart keeps the job's identity and
recovery references and never starts a replacement execution.

## Acceptance

From ISS-26, as amended on 25 November 2026: the supported handle is the engine's own, and a provider
request id is ISS-48's.

- [x] A job outlives its original request and exposes durable status and an eventual result or
  failure, through the supported handle: the engine's own job id, the `operation_ref`, and each
  attempt's manifest and payment session, read with `GET /v1/jobs/{id}` and
  `GET /v1/jobs/{id}/result` ([engine.md](../../contracts/engine.md#async-jobs)). Shown by
  `test_async_jobs.py`, `test_async_http.py`, `test_async_results.py` and `test_async_repeats.py`, all
  in `tests/unit/`.
- [x] A disconnect and a restart preserve the job's identity and recovery references without submitting
  a replacement execution ([restart and stop](../../contracts/engine.md#restart-and-stop)). Shown by
  `tests/unit/test_async_client_gone.py` and `tests/store/test_async_restart.py`: a queued job and one
  claimed with no attempt each run once after a restart, and a job with a paid attempt in flight is
  never run again.

## Progress

- [x] **13 November 2026.** Q1 to Q8 are locked (D69).
- [x] **19 November 2026.** The tidy slice: the paid call, the job writes, the FakeEngine's modules and
  the cost class each move to a module of their own, with no behavior change.
- [x] **19 November 2026.** The queue and the results: `jobs.submit`, the worker, restart and stop, the
  queue's limits, stored results, the result route, the cancel of a queued job, health, migration 0016,
  and the FakeEngine's parity.
- [x] **19 November 2026.** Retention of stored results; the clearinghouse role refuses async jobs; a
  queued job on both sets of payment adapters; the client going away; the documents.
- [x] **20 November 2026, review fixes.** A submit stores its job and tells the worker in one task the
  request's cancellation cannot stop, so a job stored just before its request was cancelled is not left
  waiting for the next submit. A worker's step notes each claim as it is made, so a job claimed before a
  later claim failed still runs and gives its admission slot back. `LPB_ASYNC_RESULT_MAX_BYTES` bounds
  what a worker holds of a reply, not only what is stored: the reply is read in pieces through the new
  optional `BoundedRunnerTransport`.
- [x] **20 November 2026, review fixes, second pass.** A count of the queue is kept only if nothing newer
  is known when its answer arrives, so one that was being read while a job was queued no longer stores an
  empty queue over that job. A woken loop looks at the queue once whatever the count says: a submit and
  the end of a job are each a reason by themselves. A step cancelled while its claim was being written
  resolves that job at once (back to the queue, or `failed` after its third claim) instead of leaving it
  `running` until a restart; the admission slot was never lost there. A runner's error answer and its
  402 challenge are no longer read whole: 16 KiB of an error (its first 4096 characters are kept, as
  before) and 64 KiB of a challenge, on the call path immediate jobs and streams share.
- [x] **23 November 2026, carried forward.** The branch is on the direct-signer design and the roles
  (#183, #185). Migration 0016 follows the new 0015, credential custody. Async jobs stay the work
  half's: their routes are in the work group of the listener table, and an engine in its `clearinghouse`
  role queues none, starts no worker and serves none of them, with the transport that role is given
  too. An engine in its `work` role signs for a queued job at the published signer itself, at dispatch.
  An exit of `serve()` that does not wait for callers still stops the engine, so a running async job is
  drained or cancelled and its end written before the database closes
  (`tests/unit/test_async_forced_exit.py`).
- [x] **25 November 2026, rework after three reviews.** A claimed job has one owner
  (`services/async_held.py`): the worker's cap, the admission slot and the job's id are taken in one
  call before the claim (`AdmissionLimiter.async_lane`), which `stop()` closes first, and every write
  after the claim checks the claim's number. A job's `timeout_s` is one deadline for all its attempts,
  for an immediate job too. A paid answer that was not stored is `failed_after_payment` in every case.
  The worker writes again an end the store refused, backs off after a failed step, and steps past a
  job whose claim raises. A queued job waits for a runner, for room and for a readable credential.
  `drain()` waits for every ending write. Tests: `test_async_one_owner.py`, `test_async_ends.py`,
  `test_async_waiting.py`, `test_async_deadline.py`, `test_job_deadline.py`, `test_admission_lane.py`,
  `tests/store/test_claim_fence.py`.
- [x] **25 November 2026, finishing the rework.** A downgrade of migration 0016 rewrites every kept
  job's `result` and `failure` into what revision 0015 reads. A claim's number is issued once:
  `lpb_jobs.claims` only grows, and a claim given back is counted in `claims_given_back`. A result's
  bytes go to the job's owner only, by a rule of the engine's own (`check_result_owner`). The
  `FakeEngine` agrees with the engine on a paid answer that was not stored, a result's `data`,
  `expires_at` and content type, and health's count of the queue. The guide, the contracts and the
  neighbouring guides say what is built. Tests: `tests/store/test_async_migration.py`,
  `tests/store/test_claim_fence.py`, `test_async_results.py`, `test_async_http.py`,
  `test_fake_engine_async.py`.
- [x] **25 November 2026, review of 19986ef.** No runner call begins after a job's deadline, also when
  the attempt's own write used up the time; the drain stops a hand-driven step that outlasts it; a
  queued job is asked about its actor first, and an app that waits is looked at once a poll interval;
  results that have their time are purged with no retention setting on.
- [x] **25 November 2026, merged.** ISS-26 is merged into `releases/m4`:
  [#184](https://github.com/NE-Build-Track/livepeer-builder-core/pull/184).
- [x] **26 November 2026, the queue's limit.** A claimed job that may go back to the queue keeps its
  place, so a claim and a give-back do not free one, and a repeat that loses the last place is answered
  with the job that holds its reference. Merged into `releases/m4`:
  [#197](https://github.com/NE-Build-Track/livepeer-builder-core/pull/197).

## Decision log

- **13 November 2026, D69.** Q1 to Q8: a repeated submit returns the existing job; only a `running` job
  with no attempt is requeued, three times at most; a cancel for queued jobs only; a paid answer that
  could not be stored is `failed_after_payment`; stored inputs and results are not encrypted; the
  defaults; polling only; a job whose access key is revoked while it waits still runs. Source: Mike.
- **18 November 2026.** Async jobs are the work half's, and the actor's snapshot says `tenant_id`.
  Source: the guide's amendment (D82 to D86).
- **19 November 2026, where the guide is silent.** A cancelled job is `failed` with kind `abandoned`
  and reason `cancelled`, needs `jobs.run`, and answers 200 with itself when cancelled again; a repeat
  after a cancel or a queue expiry queues a new job (D57's closed list); an actor with no allocation is
  failed `not_provisioned` at submit, as `run` fails it; a job stopped before its first attempt goes
  back to the queue; the queue's limit was counted before the insert (T45, closed on 25 November: it is
  asked in the transaction that stores the job); results retention alone
  purges first one interval after start, so the default settings add no write at start; `start()`
  counts the queue before the worker's loop runs. Source: the guide's rules, applied; for Mike's review.
- **20 November 2026, review of #184.** The result limit is applied while the reply is read. The bound
  reaches the transport through an optional protocol, `BoundedRunnerTransport` (`call_bounded`), as
  streaming reached it through `open` (D33): `RunnerTransport` and `call` are unchanged, a supplied
  transport without it is called as before, and an immediate job is read whole. `RunnerReply` gains
  `size_bytes` and `sha256`, optional. A reply over the limit is still read to its end, so the job
  keeps the true size and hash (D69 (4)). The submit's shield adds no idle query. Source: the review,
  applied; for Mike's review.
- **25 November 2026, after three reviews of #184.** The design is kept (the database is the queue,
  one conditional claim, an in-process worker, the result stored with the job's end, no job with an
  attempt run again). Decided: (1) every write after a claim checks the claim's number, and a writer
  that misses stops and does not end the job; (2) one gate, taken before the claim with no await,
  holds the worker cap, the admission slot, the job's id and "closed", and `stop()` closes it before
  it waits for streams; (3) `timeout_s` is one deadline for all of a job's attempts, from the claim
  for an async job and from the start of the job for an immediate one, which until now gave each
  attempt the whole of it: with none left the job ends `timeout` with no further paid call, and a
  stream's opening is left as it is; (4) a paid answer that was not stored costs
  `failed_after_payment` whatever kept it from being stored (Q4, applied to a failed finishing write
  and to a restart); (5) the worker owns an end it could not write and writes it again, keeping no
  answer bytes for that; (6) a queued job waits through what may pass, when nothing was attempted (no
  runner listed, no room, a credential that cannot be read), and fails `no_capacity` only at
  `LPB_ASYNC_QUEUE_TTL_S`, the wait never using the three claims. `JobRepo` changes for a supplied
  store are in [the upgrade notes](https://github.com/NE-Build-Track/livepeer-builder-core/blob/v0.4.2/docs/contracts/index.md#upgrading-to-async-jobs), and what a
  second engine still breaks is in T44. Source: Mike.
- **25 November 2026, where those decisions are silent.** A job stopped on its third claim before its
  first attempt ends `interrupted` at stop as at the next start (Q2). A job given back, or whose claim
  raised, is left alone for one poll interval, doubling up to 32, so a cause that lasts costs a claim
  now and then and the jobs behind it are still reached. A job whose end is owed keeps its worker and
  its slot until the end is written, which bounds what the worker keeps to one job per worker. The
  worker's backstop is 5 seconds past the deadline, the grace a stream's opening has, with no setting
  of its own. A job scripted `no_offering` stays queued in the `FakeEngine`. Source: the decisions
  above, applied; for Mike's review.
- **25 November 2026, a result is its owner's alone.** `jobs.result` and `GET /v1/jobs/{id}/result`
  answer only the actor the job belongs to; an auditor, a tenant admin and a clearinghouse admin, who
  read the job as a record, get the 404 the contract states. `jobs.cancel` is left as it is. Source:
  Mike.
- **25 November 2026, the ticket's wording.** "The supported provider handle" is the engine's own
  handle: the job id, the `operation_ref`, and each attempt's manifest and payment session. A provider
  request id is ISS-48's. Source: the ticket, as amended.
- **25 November 2026, where that decision and the reviews are silent.** The owner rule sits in the
  engine, after the access policy's checks, so a supplied policy can narrow it and cannot widen it;
  the owner is the actor of the job's tenant. Given-back claims are counted in a second column,
  `lpb_jobs.claims_given_back`, in migration 0016, and the three claims of Q2 are
  `claims - claims_given_back`. The downgrade of 0016 maps what revision 0015 has no word for:
  `ResultRef.expires_at` is removed; a reference's `location` becomes null and its `storage` is kept;
  the kind `result_not_stored` becomes `runner_error`, the kind a paid answer gets here when the
  finishing write failed; the reason `cancelled` becomes null on `abandoned`; each message is kept.
  In the `FakeEngine`, a paid answer that was not kept is scripted `Fails(kind="result_not_stored")`
  with `body` as the answer; a scripted `health` wins over the fake's own count of the queue; a
  stored result expires 7 days after its job ended. Source: the decision and the reviews, applied;
  for Mike's review.
- **25 November 2026, from the review of 19986ef.** Five points, each with a test that failed first.
  (1) The time a job has left is measured again once an attempt's row is written, and with none left
  the runner is not called: the row is ended `refused`, unpaid, with no status code, because that is
  the outcome whose every consequence is true of a call the engine itself did not make (nothing ran,
  nothing paid, the reference may run again), where `timeout` would say a runner was asked and may
  have run. (2) Each step of the worker runs in a task of the worker's own, so `drain()` cancels and
  awaits a step driven with `run_once()` that outlasts it, as it does the loop's; what the step
  claimed goes back to the queue, and its caller is answered 0, not cancelled. (3) and (5) A queued
  job is asked about its actor before its runners, so a revoked allocation fails it `not_provisioned`
  whatever the runners say, and a job that does not pay goes on to runners that advertise no room. An
  app nobody can run now is still set aside for a step, after one of its due jobs was claimed as a
  look, at most once a poll interval for each app, so a waiting queue costs one claim an app in an
  interval and every waiting job is looked at in turn. An immediate job and a stream are asked in the
  order they always were. (4) The retention loop runs in every engine that runs jobs, so a result
  that already has an `expires_at` is deleted when it is due with no retention setting on; the first
  purge still waits one interval unless job or usage retention is on. Where the review is silent,
  for Mike's review: the `refused` record of (1); when a job that was looked at did not have to wait
  (it ran, or it failed with an answer), the next job of its app is looked at at once, not a poll
  interval on, so jobs that can run are not held to one an interval; with one worker the look takes
  that worker for a moment, and another app's job is claimed in the step that follows. Who could run
  a job moved to `services/job_runners.py` to keep `services/dispatch.py` under its size limit.
  Source: the review, applied.
- **19 November 2026, not built.** No worker lease (T44): #112 left the detection of a second engine to
  ISS-26's leases, and the locked guide builds none. No events feed (ISS-46) and no provider request id
  (ISS-48); their seams are kept. Source: the guide and D64.
