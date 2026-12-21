# Costs by payment id

**Status:** proposed on 16 December 2026, amended on 17 December after review, and approved by Mike and John (#309).
Built on 17 December 2026: the [plan](../exec-plans/completed/iss-49-cost-by-payment-id.md) says what the building
changed, and the contract is [payments.md](../contracts/payments.md#correlation). The paid runs were made on 17
and 18 December 2026 (the plan's progress), and it is released in `v0.4.0`.
**Replaces** (D88): the matching half of D20, and part of D79 ([decisions](index.md)).
**Read at:** livepeer/node `7fafb26` (v1.0.13), Batteries `3ce0471`, the Python SDK `livepeer-gateway` 1.1.0, and
`releases/m4` at `ec6df607`, which has #294 to #301 and #307.

**What the review changed:** a job's cost is read seconds after it ends, with two retries in reads that all jobs share
([section 3](#3-one-follow-up-for-each-job)). Signings are counted, because `SequenceNumber` repeats after a lost
answer. A cost's settlement is stored. The upgrade no longer stops an engine.

## In short

When the engine pays for a job, it does not record which charge at Batteries is the job's. It works that out
later, from an id that is not unique. And it asks for new charges every 30 seconds, whether a job ran or not.

The signer's answer already names the charge. This design records that name when the payment is signed. Then:

- a charge is looked up by its id, and never guessed;
- a job's cost is asked for seconds after it ends, in a read that all jobs share, and an idle engine asks once an hour;
- no change is needed at the signer, the SDK or Batteries.

## Today

1. A runner asks for payment, with a `manifest_id`. The engine stores it, then asks the signer to sign.
2. The signer asks Batteries, which opens a payment session with an id of its own (`payment_session_id`).
3. The signer answers with the payment and its signed `state`. The engine keeps the payment, and gives `state` back
   unread with the next one.
4. Batteries records the charge under its `payment_session_id`, with the `manifest_id` beside it.
5. Every `LPB_COST_SYNC_INTERVAL_S` (30 s) the engine reads the new charges and looks for the one job with the same
   allocation and `manifest_id`. It stores the cost and writes the event.

| Problem | Why |
| --- | --- |
| **The match is a guess** | A runner chooses the `manifest_id`, and nothing makes it unique. go-livepeer uses 4 random bytes: about a 1% chance that two sessions of one allocation share one by 10,000 sessions ([payments.md](../contracts/payments.md#correlation)). livepeer/node uses 10, which makes it very unlikely |
| **The guess needs protection** | `ambiguous` matches. And in #298, which makes a purge safe: a day in which they may still resolve, a lock between the sync and the purge, and a record of every key a purge touched |
| **An idle engine keeps asking** | 2,880 times a day at the default, with no job running |
| **A cost is late** | By up to 30 seconds, and by the time Batteries takes to apply the charge |
| **Some costs stay `pending` for ever** | The signer's answer was lost, or was its one text for every 503 (#302), and nothing was charged. No charge will come, and the engine cannot know that |

## The design

### 1. Record the charge's id when the payment is signed

`state` in the signer's answer is an object with two entries, `state` and `sig`, and the SDK keeps it as a dict. Its
inner `state` is Base64 JSON (livepeer/node, `signer/service.go`). The engine reads one field of that JSON, in one
function: `AuthID`, which is Batteries' `payment_session_id`. It is stored with the attempt in the write that already
records the payment as signed (`on_signed`), before the paid request goes out.

**One signing is one charge.** The signer writes one event for each signing, however many tickets it holds, and
Batteries stores one usage row for each event. So the engine counts its signings, for each payment session:

| Count | What is in it |
| --- | --- |
| `answered` | The signer answered with a payment. Each one is a charge |
| `unanswered` | The engine asked and got no payment, and the signer may have signed: no usable answer, any 5xx, or the engine stopped while it waited. Each one may be a charge |
| Neither | The signer did not sign, as `refused_by_signer` says today (`adapters/signer_failures.py`): a 400, 401, 402, 403 or 481, a 480 (refresh first), a 482 (nothing to pay this time), or a request that never reached it |

`SequenceNumber`, in the same JSON, cannot be the count. After a lost answer the SDK signs again from the `state` it
had, so two charges carry the same number. With SDK 1.1.0 and a stub signer, one lost answer gave the numbers 0, 1, 2,
2, 3: five charges, where the last number plus one says four. The SDK logs such a failure and does not report it, so
the engine counts where it calls the signer, in its own subclass of the SDK's payment session.

**The counts are final when the funding has stopped.** A long call signs again about every 3 seconds. The transport then
reports, for each payment session, the id and both counts, with its answer, its error, a stream's close or a
reservation's end. The id goes with them again, because the write at `on_signed` can fail and only be logged.

**One entry for each payment session, not for each manifest.** Two sessions of one attempt can share a `manifest_id`,
and today the second is dropped (`with_evidence`, `_append_sessions`).

The fee in `state` is not used. What Batteries charged stays the only figure.

**`state` itself is never stored or logged.** While an approval is cached it works as a credential
(livepeer/node, `docs/http-api.md`).

### 2. Look the charge up

A charge belongs to the attempt that holds its `payment_session_id`, on the attempt's own allocation. There is no
other rule, and a unique index on `payment_session_id` keeps it to one attempt. `cost_classes.py` classifies the job
as it does now.

Who owns a charge is worked out when a cost is read, and is never stored on the charge. So it does not matter which
comes first. The signer stores its event before it answers, and another job's sync can read the charge before the
engine has stored the id. The charge then waits in `lpb_usage_rows` with no owner, and has one as soon as the id is
there.

A cost can be final as soon as the job has ended, whichever read brought its charges. One payment waits for no charge: a
new one whose first answer was lost, or whose `AuthID` could not be read. Its cost is `uncertain` at once
([below](#when-something-goes-wrong)). A payment from before the upgrade has rules of its own
([Upgrading](#upgrading)). For every other payment session, the cost follows from the charges that are applied:

| Charges | The cost |
| --- | --- |
| Fewer than `answered` | `pending`: a charge is known to be missing, and the sum would be too low |
| All of `answered` and `unanswered` | Final: no other charge can come |
| In between | Final after a successful read that began at least 5 minutes after the job ended, with every charge stored by then. On a quiet engine that is the first retry |

When the engine stopped during the call, the counts are unknown. A stored id means that at least one signing was
answered, so `answered` is taken as one and `unanswered` as unknown: `pending` with no charge, and the last row with
one or more.

Today a long call's cost is final at its first charge, and then corrected as the others come.

**The decision that a cost is final is stored, with its reason.** A stored cost stands until the job's evidence version
changes (`projection_stands`), so time alone would never close one. The worker in section 3 writes the decision and
raises the version in one transaction. Reads use the stored decision and never judge the time, so a read and the stored
cost cannot disagree.

### 3. One follow-up for each job

**Every paid job has one moment when paying is over: the funding has stopped and the job's end is written.** Its cost
follow-up is due 5 seconds later. No job asks about its cost before that.

| Job | Paying is over when | What does not end it |
| --- | --- | --- |
| **Immediate** | The whole reply is read, and the outcome is recorded | |
| **Async** | The result and the job's end are committed, or the failure is recorded | The answer to the submission. Nothing is paid while the job is queued |
| **Streamed** | The stream completes, fails, is cancelled or is abandoned, and the outcome is recorded | The response headers, or a single chunk |
| **Persistent session** | The reservation closes or is released, and its job has ended | The answer to the reservation, or one proxied request or WebSocket |
| **Media that does not pass through the engine** | The engine's own job or reservation ends, as above | A media URL in the reply, or a connection that is set up |

In each case the funding has stopped first. A job that failed over, or that has several payment sessions, has one
follow-up for all of them. To download a stored async result again causes none.

**There is one way to read usage,** the one there is now (`sync_once`): every new charge after the cursor, for all
jobs. It starts:

| When | For what |
| --- | --- |
| **5 seconds after a job ended** | The follow-up |
| **5 and 30 minutes after a job ended** | The two retries, only while its cost is `pending` |
| **An hour after the last read** (`LPB_COST_SYNC_INTERVAL_S`) | Always: a cost that is still open, a charge with no job, and one that came after its job was settled |
| **The engine starts, or an admin asks** (`sync_now`) | As now, but it waits for a read that is running |

For the jobs that are due, a worker:

1. looks at the charges already stored. If they make every one of these costs final, it asks nobody;
2. makes the one read otherwise, and gives each charge to the job that holds its id;
3. stores each cost that is final now, and takes the mark off its job.

**It is safe when jobs end all the time:**

- **One read at a time, and two start at least 5 seconds apart.** Each takes every job that is due, so 10,000 jobs cause
  no more reads than a few. A read asks for 1,000 charges at a time, so its requests follow the number of new charges.
- **Retries add no reads on a busy engine.** Any read that starts after a job's 5 or 30 minutes is its retry. Only a
  quiet engine makes a read for one.
- **A failed read counts as one.** An outage at Batteries uses up the two retries, and then there is the hourly read.
- **No count of retries is stored.** What is due follows from when the job ended and when the last read started.
- **To find the open costs stays fast.** A partial index, by the time the job ended, holds only the marked
  jobs, so it does not grow with the history. The store has such indexes already (`store/schema.py`).
- **A backlog is not worked out again at every read.** A read works out the marked jobs whose evidence is newer than
  their stored cost, and those that reached one of their times since the last successful read: 5 seconds, 5 minutes or
  30 minutes. Only the first read after a start takes all that are open, in chunks.

**A paid job carries a mark: its cost is open.** The mark, the counts of signings and the job's end are written in one
transaction (`end_running`, `store/job_queue.py`), also for an async result and for a job that a restart resolved
(`recover_interrupted`). So a restart forgets nothing, and a delivered job always has its counts: if they cannot be
written, the job has not ended. The end of a job only wakes the worker, as it does for the async queue.

**The mark goes back on when an ended job's evidence changes:** a charge is stored for it, or its payment is reported
late. Both raise the evidence version today (`bump_evidence`), and the mark is set in that transaction. So a charge is
not lost when the read that stored it fails on a later page. The worker takes the mark off only if the version is
still the one it worked the cost out from.

A job that is still `pending` after `LPB_COST_PENDING_ALERT_S` (an hour) raises the alert it raises today. The ages are
counted at the end of a sync now, which would make them hours old, so they are counted from the database on a short
timer, without a request to Batteries.

**What this costs:**

- **A job's read is due 5 seconds after its end,** and starts within 10, or when a read that is still running ends.
  The cost comes when it is done, if its charges have arrived: a target and not a limit. In 20 paid calls on 16 and 17
  December, Batteries' timestamp on the charge was before the end of the attempt for 19, and 0.2 s after it for the
  other. That is not when the row could be read, so the 5 seconds are provisional until the paid run measures it.
- **A charge that is later than the 30 minutes** is found within an hour. So the alert can show for up to an hour for a
  charge that Batteries already has. `sync_now` clears it.
- **A correction to a cost that is final** can be an hour late on a quiet engine.
- **A busy engine can read more often than now:** every 5 seconds at most, where it is every 30 today.
- **An idle engine asks about 24 times a day,** where it is 2,880 today.
- **`cost_sync_at` can be an hour old on a healthy engine.** An operator who alerts on it has to know.
- **Reconciliation can read as unbalanced until the next read,** because Batteries' figure is live. Ask for a sync
  first.

`LPB_COST_SYNC_INTERVAL_S` keeps its name, and its default goes from 30 to 3600. It is the longest time without a
read, whether a cost is open or not. An operator who has set it to 30 keeps a request every 30 seconds, also on an
idle engine.

### 4. What an application sees

The same events and the same routes. `cost.observed` comes seconds after the job, once, and `cost.corrected`
becomes rare. The billing contract says how late either can be.

## When something goes wrong

| Case | What happens |
| --- | --- |
| **The first answer is lost,** or is a 503 that followed a charge (#302) | There is no id. The job is `uncertain`, as now, and its cost is `uncertain` at once. If Batteries did charge, the charge is `unattributed` and the totals balance. [Below](#a-lost-first-answer) |
| **A later answer is lost,** or is a 5xx, such as a 503 that followed a charge (#302), or the call ends while a signing is under way | It counts as `unanswered`: there may be one charge more. The [charge table](#2-look-the-charge-up) decides: the cost is `pending` while fewer charges than `answered` are there, and a read that failed settles nothing. Otherwise it is final with every charge stored by then. The 5 minutes are a wait and not a proof: a charge that comes later is a `cost.corrected` |
| **The signer refuses** | Nothing was signed, as now |
| **Batteries sets a charge aside** (quarantine) | Batteries does not charge it, never applies it later, and stores it without its payment session (`internal/store/ingest.go`). So the engine cannot tell whose it was, and the [charge table](#2-look-the-charge-up) decides. With fewer charges than `answered`, the cost stays `pending`, with the alert, until an operator writes the missing one off ([Upgrading](#upgrading)). Otherwise it is final with what Batteries charged |
| **`AuthID` is missing or unreadable** | The job runs. Its cost is `uncertain`, an error is logged and health reports it. It is never a silent `pending` |
| **The engine stops during a long call** | The id is stored, but the counts are not, and are stored as unknown and never as 0. Only an attempt that was cut off can be in this row. The [charge table](#2-look-the-charge-up) says when the cost is final. The attempt was cut off, so its class is `uncertain` and nothing of it is billed. A later charge is a `cost.corrected`. If the write at `on_signed` had failed too, there is no id. The payment is still stored as `unknown`, from before the signing, so it is a lost first answer (the first row) |
| **Batteries is down or behind** | The cost stays `pending`, the cursor stays where it was, and the next retry or hourly read continues there |
| **The cursor is refused** | The sync reads from the start, as now. A charge read twice is stored once |

### A lost first answer

Today the `manifest_id` can still find such a charge, and this design gives that up. What it costs:

- **Nobody is billed differently.** An attempt whose payment is unknown is in the `uncertain` class with or without
  its charge, and only `delivered` fees are billable.
- **The operator loses a link.** The fee is shown as `unattributed` on the allocation, and not on the job. The
  `manifest_id` is on both, so the two can be compared by hand.

**Decided (Mike, 17 December 2026): the charge stays unmatched,** also with livepeer/node's `manifest_id` of 10 random
bytes. It is rare, and the totals still show it.

The other way was one automatic rule for this case: a payment with no id takes the one charge that has its allocation
and `manifest_id` and belongs to nobody. It would have kept part of the guess, and of the code that protects it, which
this design is meant to remove.

## What goes and what stays

**Deleted:**

- `store/matching.py`: `match_payment_sessions` and `_match_key`, and what #298 adds to them: `unsettle_matches`,
  `keys_were_purged`, `settled`, `_past_its_day` and `lock_books`. With #298 that is 213 of its 371 lines, and
  `in_use` becomes one condition.
- `store/purged.py` (#298): `key_was_purged` and `_remember_keys`. `lpb_purged_keys` becomes a list of session ids.
- The `ambiguous` match, its one-day window, and the index on (allocation, manifest).
- `CostRepo.match_sessions`, and the tests of all of these.

**Kept:** the usage reader and its cursor, the classes, reconciliation, the totals of what retention deleted (D79,
#298), and the events feed (#295). They do not depend on how a charge was matched.

**Changed: `lpb costs verify`** (#298). It clears every `payment_session_id` and works them out again
(`reset_derived`, `store/replay.py`). With the matching gone it could not, and a healthy database would show
differences. The ids, the counts, the settlement decisions and an operator's answers become records that it keeps, and
it rebuilds only the costs. It no longer checks which job a payment belongs to.

`lock_books` (#298) goes because no match is stored any more, so a purge cannot come between the reads and the write
of one. A charge that still waits for its id is seconds old, and a purge takes only rows that are at least a day old.
That has to be shown on PostgreSQL before the lock is removed, also for a charge whose id comes late, for an operator's
answer, and for a cursor that starts again.

## Upgrading

Records made before the upgrade have no id unless they were matched.

**The old code is deleted in the same release, and the engine always starts.** A migration that refuses to run would
stop it: `LPB_AUTO_MIGRATE` is on by default, and an `ambiguous` match may never resolve.

| A payment from before the upgrade | What happens |
| --- | --- |
| **Matched** | It keeps its id: `payment_session_id` is stored with the payment today, in the column the new rule reads. It has no counts, so it is not held to any. Its cost stands as it was stored, and a later charge corrects it, as now |
| **Confirmed (`paid`), with no match** | Its job may have been delivered, so it stays `pending`, with the alert. It is marked as one from before, so that the rule for an unreadable `AuthID` does not make it `uncertain` and unbillable. Only the new command closes it |
| **`ambiguous`** | Its cost stays `uncertain` |
| **Outcome `unknown`** | It may never have been charged, and is not billed either way. It gets the rule for a lost first answer |
| **`unpaid`** | Left as it is |

The migration marks an ended job's cost as open only when it is `pending` and has an id, so no read is made for a
payment that only an operator can settle. The alert counts both.

**A new command settles what stays open.** With it an operator gives a payment the `payment_session_id` they found at
Batteries, or writes the charge off. Who did it and why is stored. An id is stored with the payment, the evidence
version goes up, the cost is open again, and it is worked out from the charge with that id. One charge is enough,
because an old payment has no counts.

- **The command reads usage first, and refuses an id with no stored charge.** It is a typing error, or a charge that
  retention deleted (`LPB_RETENTION_USAGE_DAYS`), and no later read would bring it.
- **A write-off makes the cost final with the charges that are there.** It can take every open payment of one
  allocation in a time range. Batteries sets aside each charge of a USD allocation that has no USD fee, so one price
  failure can leave thousands.

**Stop every process of the earlier release before the migration,** as for 0017. One that still runs ends paid jobs
with no counts and no mark, and nothing would follow them.

**Settling first is advice and not a condition:** stop new jobs, and wait until every `paid` payment has its match. A
report lists what is still open, before and after the upgrade.

**What breaks for an embedder:** a supplied transport reports the payment session id as well as the manifest
(`OnSigned`) and both counts of signings, and a supplied store takes the counts and the mark in `finish_job` and
`finish_job_with_result`. It no longer needs `match_sessions`. `SignedSession.match` is never `ambiguous`.

## What this design brings with it

1. **It reads a field that is not promised to us.** The signer's documentation says to pass `state` back unchanged,
   and in October the SDK's maintainer did not want its content to be a public contract (D20, T11). It is less fragile
   than it sounds: Batteries reads `AuthID` from the same record when it authorizes, so a rename breaks Batteries too.
   And the reading is ours, so the SDK promises nothing.
2. **The SDK has no public access to it.** The engine reads `LivePaymentSession._state`, in one function. If the field
   moved, every new job would be paid, `uncertain` and not billed. Our package accepts any SDK from 1.1.0 on, and our
   lockfile does not bind who installs it. So the range gets an upper limit at the tested minor version, and an engine
   that pays refuses to start when the SDK's session has no `_state`. Before the first payment it is `None`, so the
   start cannot check `AuthID`: that is checked at each signing. A test reads and counts with the installed SDK. It also
   holds how the engine calls the SDK: with its `validate_url` option, which we do not pass, the renewals go past our
   count.
3. **A lost first answer is no longer matched** ([above](#a-lost-first-answer)). A caller reference stored by
   Batteries would close this, and can be added without changing the rest.
4. **A busy engine may ask more often than now,** and a late charge on a quiet one is seen late
   ([section 3](#3-one-follow-up-for-each-job)).
5. **An idle engine is not yet silent.** Discovery reads the runner list every 15 seconds. That is a separate
   change: read it when a job needs it and the list is old.

## Push and Kafka

Neither is needed for the above, and both can be added to it. They change when the engine asks, and not how a charge
finds its job.

- **Batteries to the engine.** Its Kafka topic holds the signer's events from before Batteries accepts them, and a
  read credential sees every tenant's. If Batteries published accepted charges, a clearinghouse could read them and
  tell each engine that there is something to fetch.
- **The engine to an application.** #124, over the feed that #295 adds.

Push matters most for an engine that shuts down completely when idle, because something has to wake it. The operators'
engines do not (John, 16 December 2026), so push is not part of this design.

## Tests that decide it

- [ ] Two jobs on one allocation with the same `manifest_id` each get their own cost.
- [ ] Two payment sessions of one attempt with the same `manifest_id`: each keeps its charges.
- [ ] A long call with several payments is final once, with every charge. One signing of many tickets is one charge.
- [ ] Two answered signings, one lost renewal, and one charge after the first retry: `pending`, and no `cost.observed`.
- [ ] Two answered signings, a renewal that was charged and then got a 503, and two charges stored: `pending` until the
      third is stored, or until a successful read that began at least 5 minutes after the job ended.
- [ ] Several lost renewals in a row, and one unanswered signing that was never charged: the cost is final, and right.
- [ ] A call that ends while a signing is under way: the cost is said once. With the extra charge it is final at
      once, and without it at the first successful read after 5 minutes. A charge that comes later corrects it.
- [ ] Three signings and one charge so far: `pending`, from the stored cost and from a read.
- [ ] Each kind of job, also after a failover: no read for it before paying is over. Then one is due after
      5 seconds, and starts within 10 when no other is running. When a long one is, it starts as that one ends.
- [ ] To submit an async job, or to download its result again, causes no follow-up.
- [ ] A charge is missing at the follow-up: the two retries look for it, and no read is made for it alone when another
      one covers the time.
- [ ] 10,000 jobs end in a minute: one read every 5 seconds at most, never two at once, with one request for each
      1,000 new charges. The query for what is due uses the partial index on both databases.
- [ ] An engine that is never quiet, so that no hourly read comes: a lost answer and a crash are still closed on time,
      also when the read at that time failed.
- [ ] Every charge is stored already, also one for each unanswered signing: no request at the follow-up.
- [ ] Another job's read brings every charge before the follow-up: the cost is final then, and is said once.
- [ ] Batteries is down for 10 minutes on a quiet engine: the second retry settles the job, and no alert is raised.
- [ ] Batteries stays down, with one job: reads at 5 seconds, 5 minutes and 30 minutes, and then one every hour.
- [ ] No usage request for an hour after the last one, when no job ends and no retry is due. A pending cost
      still raises its alert on time.
- [ ] A charge that comes after the alert: the hourly read finds it, and the cost is said.
- [ ] The wait is over and no new charge came: the stored cost and a read are both final.
- [ ] Batteries sets a charge aside: `pending` until a write-off when fewer charges than `answered` are left, and final
      with the others when not.
- [ ] A lost first answer, and a 503 that followed a charge: `uncertain` at once, the charge `unattributed`, nothing
      billed, the totals balanced.
- [ ] The write at `on_signed` fails: the id is stored at the end. If the engine is killed before that: `uncertain`, the
      charges `unattributed`, nothing billed. A persistent session stores its last counts.
- [ ] The counts cannot be written: the job has not ended. No delivered job has unknown counts.
- [ ] A lost answer, a cancel, and an async result that cannot be stored each keep the right id and counts.
- [ ] An engine killed during a long call: `pending` with no charge. With one, final at the first retry, and no alert.
- [ ] An engine killed between a job's end and its follow-up: the job is settled after the restart, and nothing is
      counted twice.
- [ ] A read stores a charge and then fails on a later page: the next read works out its job, also a settled one, which
      gets a `cost.corrected`.
- [ ] A charge that is read before its id is stored: the job gets it, also when a sync and a purge run between.
- [ ] A purge and a sync at once on PostgreSQL, without the lock: no charge is lost or counted twice. Also with a late
      id, an operator's answer, and a cursor that starts again.
- [ ] `lpb costs verify` on a healthy database: no difference, also after an operator's answer and after a late charge.
- [ ] The upgrade with unmatched, `ambiguous`, unknown and purged payments: the engine starts, and the report names
      what is open. A `paid` one with no match is still `pending` after the alert and an hourly read. An id settles it
      from its charge, and an id with no charge is refused. A write-off settles it too, also for a whole allocation,
      and the answer is kept. A match made before the upgrade gives the same cost after it, also for a call that paid
      many times.
- [ ] The pinned signer and the installed SDK: `_state` is a dict, and `AuthID` is in the JSON of its inner `state`.
      Without `_state`, an engine that pays refuses to start and says why.
- [ ] One paid run: each job's cost against Batteries' own figure, and how long each charge took to arrive.

## Decided

| Question | Answer |
| --- | --- |
| Do the operators' engines shut down when idle? | No. They stay up, so push is not part of this design (John) |
| How does a job ask for its cost? | 5 seconds after it ended, and again after 5 and 30 minutes if it is still `pending`, in reads that all jobs share. Two reads start at least 5 seconds apart. The first 5 seconds are provisional until the paid run (Mike and John) |
| What is read beyond that? | One read an hour after the last one, whether a cost is open or not (Mike and John) |
| Where is it kept that a cost is open? | As a mark on the job, with no table of its own (John) |
| How does the upgrade go? | One release, the old matching deleted, and an engine that always starts (Mike) |
| Does a charge after a lost first answer stay unmatched? | Yes, also with a `manifest_id` of 10 random bytes (Mike) |
