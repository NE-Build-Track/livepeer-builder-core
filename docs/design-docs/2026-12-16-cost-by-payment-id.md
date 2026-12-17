# Costs by payment id

**Status:** proposed on 16 December 2026, for Mike and John, and amended the same day after John's review. Nothing here
is built.
**Would replace:** the matching half of D20, and part of D79 ([decisions](index.md)).
**Read at:** livepeer/node `7fafb26` (v1.0.13), Batteries `3ce0471`, the Python SDK `livepeer-gateway` 1.1.0, and
`releases/m4` at `ec6df607`, which has #294 to #301 and #307.

**What the review changed:** each job causes one cost follow-up, and never a series of checks ([section
3](#3-one-follow-up-for-each-job)). Signings are counted, because `SequenceNumber` repeats after a lost answer. A
cost's settlement is stored. The upgrade no longer stops an engine.

## In short

When the engine pays for a job, it does not record which charge at Batteries is the job's. It works that out
later, from an id that is not unique. And it asks for new charges every 30 seconds, whether a job ran or not.

The signer's answer already names the charge. This design records that name when the payment is signed. Then:

- a charge is looked up by its id, and never guessed;
- each paid job causes one cost follow-up, a minute after it ends, and an idle engine asks every 6 hours;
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
| `unanswered` | The engine asked and got no answer, or stopped while it waited for one. Each one may be a charge |
| Neither | The signer refused, or answered 482 (nothing to pay this time) |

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

A cost becomes final at the job's follow-up, a minute after its end, or later, and never before. Another job's read can
bring the charges earlier; the cost still waits. Only one payment does not wait: a new one whose first answer was lost,
or whose `AuthID` could not be read. Its cost is `uncertain` at once ([below](#when-something-goes-wrong)). A payment
from before the upgrade has rules of its own ([Upgrading](#upgrading)). From the follow-up on, the cost follows from the
charges that are applied, for each payment session:

| Charges | The cost |
| --- | --- |
| Fewer than `answered` | `pending`: a charge is known to be missing, and the sum would be too low |
| All of `answered` and `unanswered` | Final: no other charge can come |
| In between | Final after a successful read that began at least a minute after the job ended, with every charge stored by then |

Today a long call's cost is final at its first charge, and then corrected as the others come.

**The decision that a cost is final is stored, with its reason.** A stored cost stands until the job's evidence version
changes (`projection_stands`), so time alone would never close one. The worker in section 3 writes the decision and
raises the version in one transaction. Reads use the stored decision and never judge the time, so a read and the stored
cost cannot disagree.

### 3. One follow-up for each job

**Every paid job has one moment when paying is over: the funding has stopped and the job's end is written.** One cost
follow-up is due a minute later. No job asks about its cost before that, and none asks twice.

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
jobs. Two things start it:

| When | What it is for |
| --- | --- |
| **Jobs are due** | A minute after they ended. One read takes every job that is due by then, and two reads start at least 5 seconds apart |
| **The sweep** | 6 hours after the last read (`LPB_COST_SYNC_INTERVAL_S`). Also when the engine starts, and when an admin asks (`sync_now`) |

For the jobs that are due, a worker:

1. looks at the charges already stored. If all are there, also one for each unanswered signing, it asks nobody;
2. makes the one read otherwise, and gives each charge to the job that holds its id;
3. stores each cost that is final now, and marks every job it took as followed up, also when the read failed.

**A cost that is still incomplete stays `pending`, and causes no request of its own.** The next read settles it,
whatever started that read. On a busy engine that is soon. On a quiet one it is the sweep, which also finds a charge
with no job, and one that came after its job was settled. The sweep counts from the last read, also a failed one, so
an outage at Batteries causes no retries.

**What is due is read from the database:** a job that has ended, has payments, and has no mark. So the job's end and
its follow-up are one write, also for an async result and for a job that a restart resolved (`recover_interrupted`),
and a restart forgets nothing. The end of a job only wakes the worker, as it does for the async queue. The counts are
stored before the job's end. Where that failed, they are unknown, as after a crash
([below](#when-something-goes-wrong)).

A job that is still `pending` after `LPB_COST_PENDING_ALERT_S` (an hour) raises the alert it raises today. The ages are
counted at the end of a sync now, which would make them hours old, so they are counted from the database on a short
timer, without a request to Batteries.

**What this costs:**

- **A cost comes about a minute after the job.** Today it takes up to 30 seconds, and the time Batteries takes. The
  minute gives the charges time to arrive. How long they take is not measured yet: the paid run measures it, and the
  minute follows.
- **On a quiet engine, a late charge or a failed read can leave a cost `pending` for up to 6 hours,** and a
  `cost.corrected` can be as late. The alert can therefore show for a charge that Batteries already has. `sync_now`
  clears it.
- **A busy engine can ask more often than now:** every 5 seconds at most, where it is every 30 today.
- **`cost_sync_at` can be 6 hours old on a healthy engine.** An operator who alerts on it has to know.
- **Reconciliation can read as unbalanced until the next read,** because Batteries' figure is live. Ask for a sync
  first.

`LPB_COST_SYNC_INTERVAL_S` keeps its name, and its default goes from 30 to 21600. It is now the gap before a sweep and
nothing else. An operator who has set it to 30 keeps a request every 30 seconds, also on an idle engine: a cost that is
still `pending` after its follow-up is then settled sooner. But no cost is said before the minute, and no job gets a
second follow-up.

### 4. What an application sees

The same events and the same routes. `cost.observed` comes about a minute after the job, once, and `cost.corrected`
becomes rare. The billing contract says how late either can be.

## When something goes wrong

| Case | What happens |
| --- | --- |
| **The first answer is lost,** or is a 503 that followed a charge (#302) | There is no id. The job is `uncertain`, as now, and its cost is `uncertain` at once. If Batteries did charge, the charge is `unattributed` and the totals balance. [Below](#a-lost-first-answer) |
| **A later answer is lost,** or the call ends while a signing is under way | It counts as `unanswered`: there may be one charge more. From the follow-up on, the [charge table](#2-look-the-charge-up) decides: the cost is `pending` while fewer charges than `answered` are there, and a read that failed settles nothing. Otherwise it is final with every charge stored by then. Batteries refuses payments when its accounting falls a minute behind, but that does not cover an event still waiting at the signer. So a minute is a wait and not a proof, and a charge that comes later is a `cost.corrected` |
| **The signer refuses** | Nothing was signed, as now |
| **Batteries sets a charge aside** (quarantine) | It is never applied. The cost stays `pending`, with the alert, until an operator has dealt with it at Batteries, as now, or writes it off here ([Upgrading](#upgrading)) |
| **`AuthID` is missing or unreadable** | The job runs. Its cost is `uncertain`, an error is logged and health reports it. It is never a silent `pending` |
| **The engine stops during a long call** | The id is stored, but the counts are not, and are stored as unknown and never as 0. The cost stays `pending` until the first successful read after `LPB_COST_PENDING_ALERT_S`, and is then said with what has arrived. The attempt was cut off, so its class is `uncertain` and nothing of it is billed. A later charge is a `cost.corrected` |
| **Batteries is down or behind** | The cost stays `pending`, the cursor stays where it was, and the next read continues there |
| **The cursor is refused** | The sync reads from the start, as now. A charge read twice is stored once |

### A lost first answer

Today the `manifest_id` can still find such a charge, and this design gives that up. What it costs:

- **Nobody is billed differently.** An attempt whose payment is unknown is in the `uncertain` class with or without
  its charge, and only `delivered` fees are billable.
- **The operator loses a link.** The fee is shown as `unattributed` on the allocation, and not on the job. The
  `manifest_id` is on both, so the two can be compared by hand.

**Open, for Mike: does the charge stay unmatched?** This design assumes yes, as Mike decided on 16 December 2026. The
question is open again because this document then gave only the figure for a `manifest_id` of 4 random bytes. From a
livepeer/node runner it has 10, so a wrong match would be very unlikely there.

The other way is one automatic rule for this case: a payment with no id takes the one charge that has its allocation
and `manifest_id` and belongs to nobody. It would keep part of the guess, and of the code that protects it, which this
design is meant to remove. **The old matching is not deleted before Mike has answered.**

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
| **Confirmed (`paid`), with no match** | Its job may have been delivered, so it stays `pending`, with the alert. It is marked as one from before, so that two rules do not make it `uncertain` and unbillable: the one for an unreadable `AuthID`, and the one that closes unknown counts after `LPB_COST_PENDING_ALERT_S`. Only the new command closes it. With an id, it is then treated as a matched one |
| **`ambiguous`** | Its cost stays `uncertain` |
| **Outcome `unknown`** | It may never have been charged, and is not billed either way. It gets the rule for a lost first answer |
| **`unpaid`** | Left as it is |

The migration marks every job that has ended as followed up, so an upgrade does not start a wave of them.

**A new command settles what stays open.** With it an operator gives a payment the `payment_session_id` they found at
Batteries, or writes the charge off. Who did it and why is stored. It also serves for a charge that Batteries set aside.

**Settling first is advice and not a condition:** stop new jobs, and wait until every `paid` payment has its match. A
report lists what is still open, before and after the upgrade.

**What breaks for an embedder:** a supplied transport reports the payment session id as well as the manifest
(`OnSigned`) and both counts of signings, and a supplied store no longer needs `match_sessions`.
`SignedSession.match` is never `ambiguous`.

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
- [ ] Two answered signings, one lost renewal, and one charge after the minute's read: `pending`, and no
      `cost.observed`.
- [ ] Several lost renewals in a row, and one unanswered signing that was never charged: the cost is final, and right.
- [ ] A call that ends while a signing is under way: the cost is said once, after the minute, with the extra charge if
      it has come. One that comes later corrects it.
- [ ] Three signings and one charge so far: `pending`, from the stored cost and from a read.
- [ ] Each kind of job, also after a failover: no follow-up before paying is over, and then one.
- [ ] To submit an async job, or to download its result again, causes no follow-up.
- [ ] A charge is missing at the follow-up: the job causes no other request, and the next read settles it, whatever
      started it.
- [ ] Jobs that end together share one read. Jobs that end all the time cause one every 5 seconds at most.
- [ ] Every charge is stored already, also one for each unanswered signing: no request at the follow-up.
- [ ] Another job's read brings every charge ten seconds after the end: the cost is said at the follow-up, and not
      before.
- [ ] The read fails: the jobs stay `pending`, and nothing asks again before the next read is due.
- [ ] No usage request for 6 hours after the last one, when no job ends. A pending cost still raises its alert on time.
- [ ] A charge that comes after the alert: the sweep finds it, and the cost is said.
- [ ] The wait is over and no new charge came: the stored cost and a read are both final.
- [ ] A lost first answer, and a 503 that followed a charge: `uncertain` at once, the charge `unattributed`, nothing
      billed, the totals balanced.
- [ ] The write at `on_signed` fails: the id is stored at the end. A persistent session stores its last counts.
- [ ] A lost answer, a cancel, and an async result that cannot be stored each keep the right id and counts.
- [ ] An engine killed during a long call while Batteries is behind: no final cost before the time is up.
- [ ] An engine killed between a job's end and its follow-up: the job is settled after the restart, and nothing is
      counted twice.
- [ ] A charge that is read before its id is stored: the job gets it, also when a sync and a purge run between.
- [ ] A purge and a sync at once on PostgreSQL, without the lock: no charge is lost or counted twice. Also with a late
      id, an operator's answer, and a cursor that starts again.
- [ ] `lpb costs verify` on a healthy database: no difference, also after an operator's answer and after a late charge.
- [ ] The upgrade with unmatched, `ambiguous`, unknown and purged payments: the engine starts, and the report names what
      is open. A `paid` one with no match is still `pending` after the alert and a sweep. An id or a write-off settles
      it, and the answer is kept. A match made before the upgrade gives the same cost after it, also for a call that
      paid many times.
- [ ] The pinned signer and the installed SDK: `_state` is a dict, and `AuthID` is in the JSON of its inner `state`.
      Without `_state`, an engine that pays refuses to start and says why.
- [ ] One paid run: each job's cost against Batteries' own figure, and how long each charge took to arrive.

## Decided

| Question | Answer |
| --- | --- |
| Do the operators' engines shut down when idle? | No. They stay up, so push is not part of this design (John) |
| How does a job ask for its cost? | Once, a minute after it ended, in a read it shares with every job that is due. Two reads are at least 5 seconds apart (John) |
| How often does the sweep run? | 6 hours after the last read, as a setting (John) |
| Where is it kept that a follow-up is due? | As a mark on the job, with no table of its own (John) |

## To decide

1. **For Mike, the upgrade:** one release, with the old code deleted and an engine that always starts
   ([Upgrading](#upgrading))? The first version of this document proposed a migration that refuses to run.
2. **For Mike, a lost first answer:** does its charge stay unmatched, also with a `manifest_id` of 10 random bytes
   ([above](#a-lost-first-answer))?
