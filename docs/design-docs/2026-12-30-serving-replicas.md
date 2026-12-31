# Serving replicas beside one owning engine

**Status:** proposed on 30 December 2026. Not approved: the design changes the "No HA" decision in
[engine.md](../contracts/engine.md#deployment-performance-and-recovery-assumptions) (D-decision to come), and
AGENTS.md says to escalate a change to an accepted decision to a human. The scaffold on this branch adds the
opt-in setting and the start-time gate only; nothing about a second process is safe to land until this
proposal is reviewed.
**Read at:** `main` at `4b1737ff`.

## In short

The engine is one process per database today ([engine.md](../contracts/engine.md#deployment-performance-and-recovery-assumptions),
tech debt [T22](../exec-plans/tech-debt-tracker.md) and
[T44](../exec-plans/tech-debt-tracker.md)). This proposal splits it into:

- **one owner per database** — the process that owns the queue: claims and runs jobs, syncs costs, purges
  retention, resolves interrupted jobs at start, and holds the live sessions and their watchers;
- **any number of serving replicas** — stateless HTTP processes over the same database. They authenticate,
  read, and write through the statements that are already safe for concurrent writers.

The split is **one flag** (`LPB_OWNS_WORK = false`), **no new wire protocol**, and **no schema change**.
Default behaviour is byte-for-byte what it is today: `LPB_ROLE` keeps choosing which *half* a deployment
runs, and the new flag chooses which *process* of that half owns the work.

## What the code does today (verified seams)

| Fact | Where |
| --- | --- |
| The engine is one process; DB is external Postgres (or SQLite) via SQLAlchemy async | `store/sql.py` (`SqlStore.connect`, `create_engine`), `store/schema.py` |
| Background loops, started per process: `lpb-discovery` always; `lpb-cost-sync`, `lpb-retention`, `lpb-async-jobs` where `runs_jobs` | `runtime/engine.py` (`start()`), gated by `EngineSettings.runs_jobs` (`config.py`) |
| Restart recovery runs at every start: `jobs.recover_interrupted()` and `sessions.recover()` resolve whatever the previous start left `running` | `runtime/engine.py` (`start()`), `services/failover.py` (`recover_interrupted`), `services/session_opening.py` (`recover_found`) |
| Live sessions are process-bound: `SessionService._live` holds `LiveSession`s (watcher tasks, in-flight counts) in memory; rows in `lpb_sessions` carry state, keepalive and the stop address, but a watcher exists only in the opening process | `services/sessions.py`, `services/session_live.py`, `runtime/session_parts.py`, `store/schema.py` (`sessions`) |
| The async queue is safe for concurrent *statements*: every move is a conditional UPDATE on the job's state, claims carry a fencing number, and the queue limit is held by a PostgreSQL advisory lock (`QUEUE_LOCK`) | `store/job_queue.py` (`claim_job`, `held`, `end_running`, `room`) |
| The worker's *wake* path is in-process only: a submit raises an `asyncio.Event` in the submitting process; the loop's own count is a memory, updated at start and on each step. A job queued by another process is seen only at the next `poll_s` look or the next step | `services/async_jobs.py` (`run`, `queued`, `count_queue`); its docstring: "a submit raises the count in this process, which is the only one that writes the queue (one engine process per database)" |
| Session `seq` numbering is read-then-insert guarded by an in-process lock; it holds because one process owns a database | `store/sql.py` (`_evidence_lock`), tech debt T22 |
| Serving an engine you did not start is already supported: `create_app(engine, manage_lifecycle=False)`; the schema check at start is explicitly designed for a rolling deploy of replicas | `http/app.py`, `runtime/engine.py` (`_require_current_schema`) |
| "One engine, not two" (pymthouse): two engines on one payer give it two balances; the clearinghouse hands a key once | `pymthouse/deploy/builder/README.md`, "Design decisions" |
| The role machinery this design extends: `Role = both | work | clearinghouse`, `ROLE_HALVES`, `runs_jobs`, `delivers_allocation_keys` | `contracts/health.py`, `http/listeners.py`, `config.py` |

## Why not two full engines

Not a deployment option, for three reasons the code shows:

1. **Recovery races.** A second engine's `start()` resolves or requeues the first's running jobs as
   `interrupted` (T44). A job at a runner is ended under it; the answer that comes back is paid for and
   dropped (`failed_after_payment`).
2. **Sessions cannot be shared.** A session's watcher, its idle clock and its in-flight count live in one
   process. A second engine would answer `open` for a session it cannot watch, and `forward`/`connect`
   would 404 for traffic that lands elsewhere.
3. **Admission and queue counts are per-process memories.** Two engines each admit `LPB_MAX_CONCURRENT_JOBS`
   and each count the queue for itself; the limits double and the health numbers disagree.

The store layer is *statement*-level safe for a second writer (conditional claims, claim-number fencing,
the advisory lock — `tests/unit/test_async_one_owner.py` already tests a claim taken by "a second engine on
the database"). What is unsafe is every *process-level* behaviour: recovery, watchers, admissions, wakes.
That is exactly the set this design gates.

## The design

### One owner, chosen by configuration, not elected

The first step is a deployment decision, not a runtime election: exactly one engine process per database
carries `LPB_OWNS_WORK=true`, every other process in the deployment carries `LPB_OWNS_WORK=false`.

- **Default is ownership** (`true`): every existing deployment is unchanged and keeps every loop, every
  recovery step and the session service exactly as today.
- **The role is untouched.** `LPB_ROLE` still chooses the half (which routes, which payment ports).
  Ownership is orthogonal: a `both`, `work` or `clearinghouse` engine may own or serve.
- **No leader election in this step.** Election (an advisory-lock heartbeat, `pg_try_advisory_lock` on a
  fixed key, released on connection loss) is the *scale-out* step, once serving replicas exist and more
  than one owner must be possible for failover. The seam for it is already identified: the
  `QUEUE_LOCK` advisory-lock pattern in `store/job_queue.py` is the same mechanism. Election is deliberately
  **not** in the scaffold: it changes what `start()` means and deserves its own review.

### What the owner does (unchanged behaviour)

Queue claims and the async worker; cost sync and the cost schedule; retention purge; restart recovery
(`recover_interrupted`, `sessions.recover`); live sessions and their watchers; admission limits; the
engine's own health counters. All of it stays exactly where it is — `runtime/engine.py` — and stays gated
by `runs_jobs and owns_work`.

### What a serving replica does

- authenticates, authorizes, and serves every route of its role, including the job routes;
- **immediate jobs** (`jobs.run`), **streaming**, **sessions `open`/`close`/`forward`/`connect`**: these
  are paid runner calls, and the runner call is stateless with respect to the queue. A replica runs them
  itself: it resolves the actor's allocation from the shared store, signs at the signer, calls the runner,
  and records attempts, payment evidence and the job's end through the same conditional statements the
  owner uses. Concurrent writers are already safe at the statement level (see the seams above).
- **async jobs** (`jobs.submit`): written to `lpb_jobs` + `lpb_job_requests` in one transaction with the
  queue limit held by the advisory lock — the same statement the owner's submit uses. The owner sees the
  job at its next poll (`LPB_ASYNC_POLL_S`, default 1 s) or when a step runs. The wake is cross-process
  invisible; the latency cost is at most one poll interval, and this step accepts it. (A `NOTIFY` wake is
  a later, Postgres-only optimisation; SQLite keeps the poll.)
- **reads**: jobs, costs, offerings, runners, sessions, events, allowance — all through the store's read
  statements, which are safe concurrently.

What a replica deliberately does **not** do: claim or run the queue, run cost sync or retention, resolve
interrupted jobs at start, hold session watchers, or run its own admission counts against the owner's
limits (a replica admits for its own in-flight calls; the owner's `LPB_MAX_CONCURRENT_JOBS` still bounds
the queue's workers).

### The inter-component protocol: the database, not a relay

Serving talks to the shared database directly. No HTTP/gRPC relay to the owner is added. Reasons:

1. **The seams already exist.** The store is SQLAlchemy Core behind `protocols/` ports; every queue move is
   a conditional statement; the claim number is a fencing token. A relay would re-implement these ports
   over HTTP and add a failure mode (owner down = serving down) the database does not have.
2. **The owner is already reachable as "the engine you didn't start".** `create_app(engine,
   manage_lifecycle=False)` and the rolling-deploy-aware schema check show the codebase accepts processes
   that serve an engine whose lifecycle lives elsewhere.
3. **One exception stays relay-shaped**: nothing in this step needs the owner to answer a request. If a
   future feature needs owner-side state that is not in the database (e.g. an election heartbeat read),
   it gets a narrow read port, not a general relay.

The cost of the direct-database choice: replicas need the same `LPB_DATABASE_URL` and the same schema
revision (the start-time check already enforces "neither behind nor ahead" when `LPB_AUTO_MIGRATE=false`),
and every replica writes. That is the contract change this proposal asks for, and it is why T22 (session
`seq` numbering) must be fixed **before** replicas are allowed to write session rows — see Migration risk.

### Session traffic in this step

Persistent sessions stay **owner-only** in this step. A watcher, an idle clock and an in-flight count are
process state (`services/session_live.py`), and the scaffold therefore does not build a `SessionService`
on a replica at all (`runtime/assembly.py`): a replica's session routes answer through the existing
`ReservedSessions` placeholder — the caller's permission first, then a loud 501 that names the reason,
exactly as they answer on a clearinghouse engine today. No session row is written by a replica, so the
T22 numbering question does not arise in this step either.

Serving a replica's session traffic (reading rows, or proxying to the owner that holds the watcher) is a
later step, after a stickiness decision. This step's scope is stateless serving of jobs, reads and async
submission.

## What moves, what stays

| Piece | Today | After (replica) |
| --- | --- | --- |
| `lpb-discovery` loop | every engine that starts | replicas keep it (read-only: a snapshot in memory, no DB writes — `services/discovery.py` never writes the store) |
| `lpb-cost-sync` | `runs_jobs` engines | owner only |
| `lpb-retention` | `runs_jobs` engines | owner only |
| `lpb-async-jobs` | `runs_jobs` engines | owner only (replicas submit; the queue is the hand-off) |
| `recover_interrupted` + `sessions.recover` at start | every `runs_jobs` start | owner only — **this is the race the flag removes** |
| `SessionService` watchers, `drain` | every `runs_jobs` engine | owner only; a replica builds no `SessionService` and its session routes answer 501 through `ReservedSessions` |
| job writes (submit, cancel, usage report), reads, payments, keys | all engines | unchanged everywhere: conditional statements are concurrent-safe |
| admission | per process | owner: queue workers. replicas: their own immediate/stream/session calls (bounded by their own `LPB_ASYNC_WORKERS`-equivalent; see open question 3) |
| `create_app(engine, manage_lifecycle=False)` | exists | unchanged; it is how an embedded owner exposes its app to replicas' pattern |

Backward compatibility: with `LPB_OWNS_WORK` unset (the default), every code path above runs exactly as
today. The scaffold's gate is `runs_jobs and owns_work`, and `owns_work` is `True` unless the deployment
says otherwise.

## The scaffold on this branch (minimal, reversible)

1. `EngineSettings.owns_work: bool = True` — one setting, `LPB_OWNS_WORK`, with a validator refusal in
   the repo's style (names the setting, echoes no value).
2. `BuilderEngine.start()` gates recovery and the three job loops on `runs_jobs and owns_work`; the log
   line gains `owns_work`; a non-owning engine still requires the discovery address, checks the schema and
   serves. `stop()` is unchanged (draining nothing is safe).
3. Tests: settings refusals, the gate in `test_roles.py`'s loop vocabulary, and a unit test that a
   non-owning engine starts, resolves nothing, and runs no loop but discovery.

Deliberately **not** scaffolded: the serving-role route changes, cross-process wakes, election, session
stickiness. Each is a later, separately reviewable step (the exec plan lists them).

## Open questions for review (AGENTS.md: escalate money/decision changes)

1. **Decision change.** This amends "No HA. One engine process per database" in
   [engine.md](../contracts/engine.md#deployment-performance-and-recovery-assumptions). Needs Mike's
   review as a new D-decision before any of it lands beyond the opt-in setting.
2. **T22 first.** Session `seq` numbering must move into the locked transaction (the debt's own exit
   condition) before a replica may write session rows. Until then, replicas serve session rows read-only
   and the owner is the only writer — which the scaffold's flag already achieves by keeping sessions
   owner-bound.
3. **Replica admission.** Should a replica's immediate/stream calls count against the owner's
   `LPB_MAX_CONCURRENT_JOBS` (a shared counter in the database, e.g. a row of in-flight claims) or run
   under their own limit? The scaffold leaves replicas unbounded for immediate calls and says so; a
   shared counter is a store change and a decision.
4. **Wake latency.** One `LPB_ASYNC_POLL_S` (default 1 s) of submission latency is accepted; a Postgres
   `NOTIFY` wake removes it. Decide whether 1 s is the contract or `NOTIFY` is required.
5. **Session stickiness** at the load balancer, or sessions stay owner-only, is the enterprise's call;
   the engine should publish the session's liveness honestly either way (it does: rows carry state).

## Migration risk

- **Existing deployments: nothing changes.** The new setting defaults to ownership; no loop, recovery
  step or route changes when it is unset. `lpb smoke`, the dev stack and the compose projects are
  unaffected (the scaffold adds no env file entry).
- **The owner's restart is the sharp edge of this step.** `recover_interrupted` resolves every `running`
  job in the database (T44's race, now between an owner restart and its replicas): an immediate job a
  replica has at a runner is ended `interrupted` under it, and the answer that comes back is paid for and
  dropped (`failed_after_payment`). Until a lease epoch fences recovery (T44's exit condition), an owner
  restart with replicas running loses those jobs. Operational rule for a split deployment: drain or stop
  the replicas before restarting the owner, and accept that an owner crash still ends its replicas'
  in-flight immediate jobs. The async queue is safe: an unstarted claimed job goes back to the queue.
- **Upgrade order for a split deployment:** migrate the database first (`lpb migrate`; the start-time
  check refuses a replica on a stale revision when `LPB_AUTO_MIGRATE=false`), then start the owner, then
  the replicas. A replica started before its owner sees an empty queue and serves reads — harmless, but
  pointless.
- **Advisory locks across versions:** `QUEUE_LOCK` is a fixed key already taken by every submit
  transaction; a replica's submits take the same lock, so the queue limit holds across the split with no
  version concern. A future election lock must use a *different* fixed key and be documented in
  `store/job_queue.py` beside it.
- **Downgrade:** an owner running with replicas cannot be downgraded to "one engine" while replicas
  write: their in-flight immediate jobs would be resolved `interrupted` by the downgraded engine's
  recovery, exactly as T44 describes. Drain replicas first (stop accepting), then downgrade.
- **SQLite:** the split is a PostgreSQL feature. SQLite's single-writer model makes cross-process writes
  serialize but not unsafe; the advisory-lock branch in `room()` already degrades for it. The scaffold's
  gate works on both; the docs should say the supported split target is PostgreSQL.
- **Sessions:** owner-only in this step (a replica answers 501), so T22 (session `seq` numbering) gates
  no part of the scaffold. It gates the later step where replicas write session rows.