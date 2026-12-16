# Costs by payment id

**Status:** proposed on 16 December 2026, for Mike and John. Nothing here is built.
**Would replace:** the matching half of D20, and part of D79 ([decisions](index.md)).
**Read at:** livepeer/node `7fafb26` (v1.0.13), Batteries `3ce0471`, and this repository with #294 to #301. What is
not on `releases/m4` yet is marked with its pull request.

## In short

When the engine pays for a job, it does not record which charge at Batteries is the job's. It works that out
later, from an id that is not unique. And it asks for new charges every 30 seconds, whether a job ran or not.

The signer's answer already names the charge. This design records that name when the payment is signed. Then:

- a charge is looked up by its id, and never guessed;
- the engine asks for charges only while a paid job waits for one;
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
| **The match is a guess** | A `manifest_id` is 4 random bytes. Two sessions of one allocation can share one: about a 1% chance by 10,000 sessions ([payments.md](../contracts/payments.md#correlation)) |
| **The guess needs protection** | `ambiguous` matches. And in #298, which makes a purge safe: a day in which they may still resolve, a lock between the sync and the purge, and a record of every key a purge touched |
| **An idle engine keeps asking** | 2,880 times a day at the default, with no job running |
| **A cost is late** | By up to 30 seconds, and by the time Batteries takes to apply the charge |
| **Some costs stay `pending` for ever** | The signer's answer was lost, or was its one text for every 503 (#302), and nothing was charged. No charge will come, and the engine cannot know that |

## The design

### 1. Record the charge's id when the payment is signed

`state` in the signer's answer is Base64 JSON. The engine reads two of its fields, in one function:

| Field | What it is | Used for |
| --- | --- | --- |
| `AuthID` | Batteries' `payment_session_id` | Finding the job's charges |
| `SequenceNumber` | The number of this signing in its session, from 0 | Knowing how many charges to expect |

**The id** is stored with the attempt in the write that already records the payment as signed (`on_signed`), before
the paid request goes out.

**The number** cannot be stored there: `on_signed` runs once, and a long call signs again every 3 seconds. It is read
when the funding has stopped, and stored with the end of the attempt. A transport therefore reports, for each
payment session, the id when it is signed, and the number of signings with its answer or its error, where it
reports `manifest_ids` now.

**One signing is one charge.** The signer writes one event for each signing, however many tickets it holds, and
Batteries stores one usage row for each event. So the last number plus one is the number of rows to expect.

The fee in `state` is not used. What Batteries charged stays the only figure.

**`state` itself is never stored or logged.** While an approval is cached it works as a credential
(livepeer/node, `docs/http-api.md`).

### 2. Look the charge up

A charge belongs to the attempt that holds its `payment_session_id`, on the attempt's own allocation. There is no
other rule. `cost_classes.py` classifies the job as it does now.

Who owns a charge is worked out when a cost is read, and is never stored on the charge. So it does not matter which
comes first. The signer stores its event before it answers, and another job's sync can read the charge before the
engine has stored the id. The charge then waits in `lpb_usage_rows` with no owner, and has one as soon as the id is
there.

A cost is final when the job has ended and every expected charge has arrived: for each payment session, as many
applied rows as it had signings. While one session has fewer, the cost is `pending`. The stored cost and one that is
computed for a read follow the same rule, so no read shows a sum that is too low as final. Today a long call's cost is
final at its first charge, and then corrected as the others come.

### 3. Ask only while a job waits

| When | The engine asks |
| --- | --- |
| A paid job has ended and its cost is not said yet | After 2 s, then at growing intervals up to 30 s, until the cost is said |
| Nothing is waiting | Not at all, but for a slow check (proposed: every hour) |
| The engine starts | Once |

Whoever it asks for, the engine reads every new charge after its cursor, and works out the cost of each job that got
one. So the slow check also finds what nobody waits for: a charge with no job, or one that came after its job was
settled.

A job that still waits after `LPB_COST_PENDING_ALERT_S` (an hour) raises the alert it raises today, and from then on
only the slow check asks for it. Its cost stays `pending`, because a charge is known to be missing and the cost would
be too low. When the charge comes, the cost is said. That is for a job whose number of signings is known. Where it
never will be, because the engine stopped during the call, the cost is closed at the alert
([below](#when-something-goes-wrong)). What waits is read from the database, so a restart forgets nothing.

### 4. What an application sees

The same events and the same routes. `cost.observed` comes sooner, and `cost.corrected` becomes rare.

## When something goes wrong

| Case | What happens |
| --- | --- |
| **The first answer is lost,** or is a 503 that followed a charge (#302) | There is no id. The job is `uncertain`, as now, and its cost is `uncertain` at once. If Batteries did charge, the charge is `unattributed` and the totals balance. [Below](#a-lost-first-answer) |
| **A later answer is lost,** or the call ends while a signing is under way | The engine knows that it asked and got no answer, so there may be one charge more than it counted. The cost stays `pending` until the counted charges are there, and for at least a minute after the call ended: the first figure an application bills should include the extra one. A minute is how far Batteries lets its accounting fall behind before it refuses payments. The engine goes on asking until then, and asks once more just before it says the cost, which includes every charge stored for the session by then. Only one that comes after that is a `cost.corrected` |
| **The signer refuses** | Nothing was signed, as now |
| **Batteries sets a charge aside** (quarantine) | It is never applied. The cost stays `pending`, with the alert, until an operator has dealt with it at Batteries, as now |
| **`AuthID` is missing or unreadable** | The job runs. Its cost is `uncertain`, an error is logged and health reports it. It is never a silent `pending` |
| **The engine stops during a long call** | The id is stored, but not the number of signings. Waiting a few quiet minutes proves nothing, because Batteries may be behind. The cost stays `pending` until `LPB_COST_PENDING_ALERT_S` has passed, and is then said with what has arrived. The attempt was cut off, so its class is `uncertain` and nothing of it is billed. A later charge is a `cost.corrected` |
| **Batteries is down or behind** | The job keeps waiting, and the cursor continues where it stopped |
| **The cursor is refused** | The sync reads from the start, as now. A charge read twice is stored once |

### A lost first answer

Today the `manifest_id` can still find such a charge, and this design gives that up. What it costs:

- **Nobody is billed differently.** An attempt whose payment is unknown is in the `uncertain` class with or without
  its charge, and only `delivered` fees are billable.
- **The operator loses a link.** The fee is shown as `unattributed` on the allocation, and not on the job. The
  `manifest_id` is on both, so the two can be compared by hand.

**Decided (Mike, 16 December 2026): the charge stays unmatched.** The other way was one automatic rule for this case:
a payment with no id takes the one charge that has its allocation and `manifest_id` and belongs to nobody. It would
have kept part of the guess, and of the code that protects it, which this design is meant to remove.

## What goes and what stays

**Deleted:**

- `store/matching.py`: `match_payment_sessions` and `_match_key`, and what #298 adds to them: `unsettle_matches`,
  `keys_were_purged`, `settled`, `_past_its_day` and `lock_books`. With #298 that is 213 of its 371 lines, and
  `in_use` becomes one condition.
- `store/purged.py` (#298): `key_was_purged` and `_remember_keys`. `lpb_purged_keys` becomes a list of session ids.
- The `ambiguous` match, its one-day window, and the index on (allocation, manifest).
- `CostRepo.match_sessions`, and the tests of all of these.

**Kept:** the usage reader and its cursor, the classes, reconciliation, the totals of what retention deleted (D79,
#298), `lpb costs verify` (#298), and the events feed (#295). They do not depend on how a charge was matched.

`lock_books` (#298) goes because no match is stored any more, so a purge cannot come between the reads and the write
of one. A charge that still waits for its id is seconds old, and a purge takes only rows that are at least a day old.
That has to be shown on PostgreSQL before the lock is removed.

## Upgrading

Records made before the upgrade have no id unless they were matched.

**Proposed: settle first, then upgrade.** The operator stops new jobs, and waits until every payment the signer
confirmed (`paid`) has its match. **The migration refuses to run while one has none, and lists them.** Its job may have
been delivered, and without its charge it would never be billed. For each one listed, an operator can give the
migration its answer, which is stored with the payment: the `payment_session_id` they found at Batteries, or that the
charge is written off, by whom and why.

A payment whose outcome is `unknown` holds nothing up: it may never have been charged, and is not billed either way. It
gets the rule for a lost first answer. An `unpaid` one is left as it is.

A match already made keeps its id: `payment_session_id` is stored with the payment today, in the column the new rule
reads. It has no number of signings, and never will, so such a payment is not held to one. Its cost stands as it was
stored, and a later charge corrects it, as now. The old code is then deleted in the same release.

The other way is to keep the old matching for old records until a later release. Nothing is marked `uncertain`, but
both ways run side by side for that time.

**What breaks for an embedder:** a supplied transport reports the payment session id as well as the manifest
(`OnSigned`) and the number of signings, and a supplied store no longer needs `match_sessions`.
`SignedSession.match` is never `ambiguous`.

## What this design brings with it

1. **It reads a field that is not promised to us.** The signer's documentation says to pass `state` back unchanged,
   and in October the SDK's maintainer did not want its content to be a public contract (D20, T11). Two things make
   it less fragile than it sounds. Batteries reads `AuthID` from the same record when it authorizes, so a rename
   breaks Batteries too, and the signer's documentation shows `SequenceNumber` in it. And the reading is ours, so
   the SDK promises nothing.
2. **The SDK has no public access to it.** The engine reads `LivePaymentSession._state`. One function does it, and a
   test against the pinned SDK fails if it moves.
3. **A lost first answer is no longer matched** ([above](#a-lost-first-answer)). A caller reference stored by
   Batteries would close this, and can be added without changing the rest.
4. **A busy engine may ask more often than now.** With jobs ending all the time, it asks every few seconds and not
   every 30. The shortest interval is a setting. This is where push would help.
5. **An idle engine is not yet silent.** Discovery reads the runner list every 15 seconds. That is a separate
   change: read it when a job needs it and the list is old.

## Push and Kafka

Neither is needed for the above, and both can be added to it. They change when the engine asks, and not how a charge
finds its job.

- **Batteries to the engine.** Its Kafka topic holds the signer's events from before Batteries accepts them, and a
  read credential sees every tenant's. If Batteries published accepted charges, a clearinghouse could read them and
  tell each engine that there is something to fetch.
- **The engine to an application.** #124, over the feed that #295 adds.

Push matters most for an engine that shuts down completely when idle, because something has to wake it.

## Tests that decide it

- [ ] Two jobs on one allocation with the same `manifest_id` each get their own cost.
- [ ] A long call with several payments is final once, with every charge. One signing of many tickets is one charge.
- [ ] A call that ends while a signing is under way: the cost is said once, with every charge stored by
      then, also one that came after the minute and before the last counted one. One that comes later corrects it.
- [ ] The same call, when the counted charges are there at once and the extra one comes before the minute is over: it is
      in the first figure.
- [ ] Three signings and one charge so far: `pending`, from the stored cost and from a read.
- [ ] A charge that comes after the alert: the slow check finds it, and the cost is said.
- [ ] A lost first answer, and a 503 that followed a charge: `uncertain` at once, the charge `unattributed`, nothing
      billed, the totals balanced.
- [ ] An engine killed during a long call while Batteries is behind: no final cost before the time is up.
- [ ] A charge that is read before its id is stored: the job gets it, also when a sync and a purge run between.
- [ ] No usage request in a day without jobs, but for the slow check.
- [ ] A restart while a job waits: it is settled.
- [ ] A purge and a sync at once on PostgreSQL, without the lock: no charge is lost or counted twice.
- [ ] The migration with a payment of unknown outcome: it runs, and the cost is `uncertain`. With a confirmed payment
      that has no match: it refuses, and names it. With an id or a write-off for it: it runs, and the answer is kept.
      A match made before the upgrade gives the same cost after it, also for a call that paid many times.
- [ ] The pinned signer and SDK: both fields are there, with these names.
- [ ] One paid run: each job's cost against Batteries' own figure.

## To decide

1. **Upgrade:** settle first and delete the old code at once (proposed), or keep both for a release?
2. **For John:** do the operators' engines shut down when idle, or stay up and quiet? If they shut down, push belongs
   in this design.
