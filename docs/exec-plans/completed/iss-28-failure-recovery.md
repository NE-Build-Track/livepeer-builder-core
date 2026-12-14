# ISS-28: failure classification and recovery across baseline modes

## Status

- **Owners:** Mike decides and reviews; John owns the engine design.
- **Ticket:** ISS-28
  ([Network-Engineering-SPE#42](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/42)), amended
  on 13 November 2026 (the runner contract v1 criterion moved to ISS-48).
- **Guide:** [iss-28-failure-recovery.md](../../design-docs/m4-guides/iss-28-failure-recovery.md), with its
  test plan marked as slices land.
- **Decisions:** D71 in [m4-decisions.md](../../design-docs/m4-decisions.md), and the guide's amendment of
  18 November 2026 (the recovery value `operator` is `admin`, D83).
- **Branches:** one pull request per slice, stacked with ISS-27, ISS-29 and ISS-30 in dependency order,
  each based on the one before it. Slice 3a (`tasks/m4/iss-28-classification`) follows ISS-30's shared
  error description, and slice 3b (`tasks/m4/iss-28-connect-phase`, the connect-phase split) follows
  it. The pending-cost count (Q4) comes later in the stack. The rows
  for streams after a release (T17) and for sessions come after ISS-27's sessions.
- **Progress:** **done** in the engine. All four slices are merged into `releases/m4`: the
  classification ([#218](https://github.com/NE-Build-Track/livepeer-builder-core/pull/218)) and the connect-phase split ([#219](https://github.com/NE-Build-Track/livepeer-builder-core/pull/219)) on 3 December 2026, and T17 with the
  session rows ([#230](https://github.com/NE-Build-Track/livepeer-builder-core/pull/230)) and the costs pending too long ([#231](https://github.com/NE-Build-Track/livepeer-builder-core/pull/231)) on 8 December 2026. The consumer
  apps' switch to `recovery` is theirs, under #116.

## Goal

A failed job says what its failure is about and what is safe next, the same way in every mode, through
every interface and from the FakeEngine, and keeps the evidence for a timeout, a restart, an uncertain
outcome and a failed final save. Recovery reads the existing job before anything is sent again, and
success is never inferred from payment.

## Acceptance

From ISS-28, as amended on 13 November 2026.

- [x] Distinguish validation, access, capacity, execution, payment and reporting failures across the
  baseline modes (immediate, streamed, async, persistent); keep the evidence for a timeout, a restart, an
  uncertain outcome and a failed final save. Every job carries the computed fields `category` and
  `recovery`, read from its own record (`contracts/recovery.py`). Both are nullable: a failed or
  uncertain job with a recorded `failure` has both; a queued job is `(None, resume)`; a running or
  succeeded job, and a failed or uncertain one with no `failure` recorded, is `(None, None)` (the last
  is pinned by `tests/unit/test_error_description.py`). `restart`, `final_save_failed`, `queue_expired`,
  `not_connected` and `released` keep the evidence. Shown by `tests/unit/test_recovery.py` (a row for
  every failure kind and reason and for the succeeded, running and queued jobs, and the properties under
  Hypothesis),
  `tests/unit/test_connect_phase.py`, `tests/unit/test_released_streams.py`,
  `tests/unit/test_session_recovery.py` and the migrations' tests in `tests/store/`. The guide's table
  also has lines that are not a job's own fields: answers refused before any job exists (400, 401, 403,
  422, admission's `NoCapacity`) carry their category and recovery in the error body
  (`tests/unit/test_error_description.py`); an async job a restart requeued reads `resume` as every
  queued job does; and `reporting` / `admin` is what reconciliation attaches to a cost left `pending`,
  not a change to its job.
- [x] Recovery checks existing work before supported retries and does not infer success from payment
  alone. Generic cancellation, automatic failover and exactly-once execution are not promised. D57's
  closed list of what a repeated `operation_ref` dispatches again sits beside the classifier. A paid
  job is never `retry`, an `uncertain` one is `check`, and a `retry` job never reached a runner (the
  Hypothesis properties in `tests/unit/test_recovery.py`, which check eligibility). The dispatch itself
  is shown by `tests/unit/test_connect_phase.py`: after connect-only failures the same reference makes a
  new job and another transport call; once an attempt may have sent work, it raises `OperationExists`.
  Usage that confirms a payment the signer never answered marks the manifest paid and leaves the job in
  state `uncertain`, with category `payment` and recovery `check`
  (`test_a_signer_that_gives_no_answer_keeps_the_manifest_and_an_uncertain_job`
  in `tests/unit/test_signing_intent.py`). Costs left `pending` too long are counted in health and
  listed by reconciliation (`tests/unit/test_pending_costs.py`, `tests/store/test_pending_costs.py`).

## Progress

- [x] **13 November 2026.** Q1 to Q4 are locked (D71).
- [x] **2 December 2026, slice 3a: the classification.** `Job.category` and `Job.recovery`, computed
  from the job's own record by `contracts/recovery.py` and never stored; the guide's table for every
  kind and reason; a job read back from its JSON computes them again. `FailureReason` gains `restart`,
  `final_save_failed` and `queue_expired`: a restart names its reason, a job whose runner answered and
  whose end the engine lost is `interrupted` / `final_save_failed`, `uncertain` and never `succeeded`
  (G3), and a queue expiry is `no_capacity` / `queue_expired` (T47, closed). The cost class follows the
  job (Q1): a succeeded attempt is `delivered` only when its job succeeded (G4). D57's closed list moves
  to `contracts/recovery.py`, beside the classifier. Shown by `tests/unit/test_recovery.py`: one row per
  line of the table, and three properties under Hypothesis (a paid job is never `retry`, an `uncertain`
  job is `check`, a `retry` job never reached a runner). Migration 0018 changes no row; its downgrade
  sets the three new reasons to `null`, which the release at 0017 reads
  (`tests/store/test_failure_reasons_migration.py`), and the upgrade notes are in `contracts/index.md`.
- [x] **2 December 2026, slice 3b: the connect-phase split (Q2).** A runner request the engine could not
  connect (aiohttp's `ClientConnectorError`, a bare `ConnectionRefusedError`, or aiohttp's
  `ConnectionTimeoutError`) records the attempt outcome `not_connected`, which fails over as
  `unreachable` does; a job such attempts end fails `unreachable` / `not_connected`, `retry`, and is on
  D57's closed list, so the same `operation_ref` dispatches again. A paid one stays `uncertain`.
  Migration 0019 changes no row and its downgrade writes the outcome back as `unreachable`. Shown by
  `tests/unit/test_connect_phase.py` (a real refused connection in `test_runner_call.py`) and
  `tests/store/test_not_connected_migration.py`.
- [x] **2 December 2026, slice 3d: costs pending too long (Q4).** Health counts the ended jobs whose
  cost stayed `pending` past `LPB_COST_PENDING_ALERT_S` (default 3600) and the oldest's age
  (`costs_pending_too_long`, `oldest_pending_cost_s`), counted after each cost sync, `null` when a sync
  could not count them; reconciliation lists the reconciled allocation's (`pending_too_long`, `reporting` /
  `admin`, the oldest 100, and their count): the jobs whose waiting payment session is on an attempt that
  allocation paid, read in its snapshot. The store answers with one query (`store/pending_costs.py`) that
  applies cost classification's pending rule, so no live classification pass is needed: health through
  `PendingCostReads`, reconciliation through `PendingCostSnapshot.pending_costs_for`. The job and its cost class do not change.
  Shown by `tests/store/test_pending_costs.py` and `tests/unit/test_pending_costs.py`.
- [x] **2 December 2026, slice 3c: T17 and the session rows.** `RunnerStream.released` reads the SDK
  payment loop's result (a renewal 404), and a stream that ends after a release ends `uncertain`,
  `abandoned` with the new reason `released`, `execution` / `check`, however cleanly the runner ended it
  (`services/streams.py`). Migration 0022 changes no row; its downgrade clears the reason. The
  session-end rows this slice pins, already on the base from ISS-27 (#225): a session that was open ends
  its job `succeeded` (its `ending` says why); one that never opened is classified as its failure says;
  a session a restart found ends `interrupted` / `restart`, `check`, never `resume` — an open session's
  attempt stays `in_flight`, and `final_save_failed` is the end only when its attempt had already
  succeeded and the job's end was lost. T17 is closed. Shown by
  `tests/unit/test_released_streams.py` (the loopback signer's renewal 404),
  `tests/store/test_released_migration.py` and `tests/unit/test_session_recovery.py`.
- [x] **8 December 2026, merged.** Slices 3a and 3b merged into `releases/m4` on 3 December 2026
  ([#218](https://github.com/NE-Build-Track/livepeer-builder-core/pull/218), [#219](https://github.com/NE-Build-Track/livepeer-builder-core/pull/219)), and slices 3c and 3d on 8 December 2026 ([#230](https://github.com/NE-Build-Track/livepeer-builder-core/pull/230), [#231](https://github.com/NE-Build-Track/livepeer-builder-core/pull/231)).
- [-] The consumers (ChatLPT and inference-gateway) switch to `recovery`. Not part of ISS-28's
  acceptance: it is a change in each consumer app, which pins the engine through
  [#116](https://github.com/NE-Build-Track/livepeer-builder-core/issues/116).

## Decision log

- **2 December 2026, slice 3d (Q4).** The age is counted from the job's end, not from its last cost
  sync, and health's figure is as of the last sync, so `/readyz` reads no database. Reconciliation
  lists the reconciled actor's jobs (or the tenant's), whatever allocation paid them. Source: this pull
  request, for Mike's review. **Changed 4 December 2026** (Cursor, #231): reconciliation answers for one
  allocation (#115, C9), so the list and its count are that allocation's, read in its snapshot.
  **Changed 8 December 2026** (review of #231): a job whose stored projection still stands for it
  (stored after it ended, from its current evidence) and is not `pending` is not counted, whatever its
  usage rows say now. Classification reads that projection in place of the rows, and
  `LPB_RETENTION_USAGE_DAYS` deletes rows while keeping their jobs, so the raw rule alone counted
  observed costs again once retention ran.

- **2 December 2026, slice 3c.** A session released by its orchestrator ends its job `succeeded`, not
  `failed` / `final` when no traffic flowed as #73's table proposed: the session was open and paid for,
  its `ending` (`released`) says what happened, and nothing is left to recover (the decision of ISS-27's
  slice 3). A stream's release is different: the answer the caller holds may be cut short, so it is
  `uncertain`. Source: this pull request, for Mike's review.

- **13 November 2026, D71.** Q1: the cost class follows the job. Q2: a connect-phase failure with
  nothing paid is `retry`, on a closed list. Q3: a runner's own 4xx is `validation` / `fix_request`,
  revisited with the runner standard. Q4: health and reconciliation report costs left `pending` past a
  threshold. Source: Mike.
- **18 November 2026, D83.** The recovery value `operator` is `admin`. Source: the guide's amendment.
- **2 December 2026, where the guide is silent (slice 3a).**
  - The classifier lives in `contracts/recovery.py`, not `services/recovery.py`: `Job.category` and
    `Job.recovery` are computed fields, and a contract may not import a service. D57's closed list
    moved with it, and `services/operations.py` re-exports it.
  - A queued job reads `recovery` `resume` and no category; a running or succeeded job reads neither.
    The engine does not record that a queued job was requeued by a restart, so every queued job reads
    the same.
  - A cancelled queued job is `execution` / `final`: its owner gave it up, and `GET .../result` answers
    410 for it. Its reference still queues a new job (D57).
  - A `payment` failure with no reason (the signer refused every orchestrator) is `retry`, as REST
    already answers it with `Retry-After: 10`.
  - A `refused` or `payment` job that is not on the closed list is `final` when anything was paid and
    `check` when not, since an earlier unpaid `unreachable` or `timeout` attempt may have reached a free
    runner.
  - The new reasons come with migration 0018, which changes nothing on the way up. The release at
    0017 cannot read them, and ISS-26 set the precedent: a revision whose downgrade rewrites what the
    earlier release cannot read, so that release refuses to start against a database this one wrote.
  - A failed final save is `uncertain` also when the runner was free: the work ran and its answer is
    lost. Its cost is `none`.
  - The connect phase (Q2) is a new attempt outcome, `not_connected`, and a failure reason of the same
    name on `unreachable`: D57's closed list reads attempts, so the fact has to be on each one. The
    errors that count are the signer's rule (ISS-12, Q3) plus aiohttp's own connect timeout, which only
    a stream's call raises; a timeout of a whole immediate call stays `timeout`. A paid attempt that could
    not connect stays `uncertain`, as a paid `unreachable` one: Q2 is about unpaid ones, and how a signed
    payment is treated is not changed here.
  - Q4 (costs left `pending`) moves after ISS-29's error model. Cost sync stores a projection only for
    a job new usage touched, so an ended job whose usage never came, or came while it ran, has none,
    and a count needs a pass that classifies those jobs live at each sync. It is its own slice.
  - The guide's test "a same-ref retry re-dispatches only when recovery == retry" holds one way only: a
    `retry` job's reference dispatches again, and so does a `not_provisioned` (`admin`) job's once an
    admin allots. The repeat rule stays D57's closed list, and the property is tested one way.

  Source: this pull request, for Mike's review.
- **2 December 2026, the in-process lost end.** A final write that fails while the process is still
  up takes the same end as a restart that finds a `succeeded` attempt: `error_end` returns
  `interrupted_end`. An async `final_save_failed` is `uncertain`, and `result_not_stored` stays
  `failed_after_payment`. Source: review of this pull request, against D71 (1) and G3.
- **2 December 2026, a stream connect the first-byte deadline cuts off.** That deadline starts before
  `sock_connect`, so a handshake that never finishes is a plain `TimeoutError`. It is `not_connected`
  when no connection exists, and `timeout` once one does. `not_connected` is the job's reason only
  when every attempt is that outcome. Source: review of this pull request, against D71 Q2.
- **8 December 2026, the reason's migration is 0022, not 0021 (stack update).** ISS-27's `0021`, the
  session's `relay` column, joined the stack first, and two revisions cannot share a number: this
  branch's revision was renumbered to `0022`, revising `0021`. Its downgrade still clears the reason to
  the release at 0021, which reads the same closed set the release at 0020 did. Source: stack update
  after #227's review fix (#229, `ecac9ede`).
