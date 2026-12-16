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
| **Some costs stay `pending` for ever** | The signer refused and nothing was charged, but the engine cannot tell (#302) |

## The design

### 1. Record the charge's id when the payment is signed

`state` in the signer's answer is Base64 JSON. The engine reads two of its fields, in one function:

| Field | What it is | Used for |
| --- | --- | --- |
| `AuthID` | Batteries' `payment_session_id` | Finding the job's charges |
| `SequenceNumber` | The number of this payment in its session, from 0 | Knowing how many charges to expect |

The id is stored with the attempt in the write that already records the payment as signed, before the paid request
goes out. The number is stored when the attempt ends, because a long call or a session pays many times.

The fee in `state` is not used. What Batteries charged stays the only figure.

**`state` itself is never stored or logged.** While an approval is cached it works as a credential
(livepeer/node, `docs/http-api.md`).

### 2. Look the charge up

A charge belongs to the attempt that holds its `payment_session_id`, on the attempt's own allocation. There is no
other rule. `cost_classes.py` classifies the job as it does now.

A cost is final when the job has ended and every expected charge has arrived. Today a long call's cost is final at
its first charge, and then corrected as the others come.

### 3. Ask only while a job waits

| When | The engine asks |
| --- | --- |
| A paid job has ended and charges are missing | After 2 s, then at growing intervals up to 30 s, until they have all arrived |
| Nothing is waiting | Not at all, but for a slow check (proposed: every hour) |
| The engine starts | Once |

The slow check finds what nobody waits for: a charge with no job, or one that came after its job was settled. A job
that still waits after `LPB_COST_PENDING_ALERT_S` (an hour) raises the alert it raises today, and is left to the
slow check. What waits is read from the database, so a restart forgets nothing.

### 4. What an application sees

The same events and the same routes. `cost.observed` comes sooner, and `cost.corrected` becomes rare.

## When something goes wrong

| Case | What happens |
| --- | --- |
| **The signer's answer is lost** | There is no id. The job is `uncertain`, as now. Its cost is `uncertain` at once, not `pending` for ever. If Batteries did charge, the charge is `unattributed`: the totals still balance, and an operator can compare the `manifest_id` |
| **The answer to a later payment is lost** | The next payment repeats the number, so one charge more arrives than was expected. The slow check finds it, and the cost is corrected |
| **The signer refuses** | Nothing was signed, as now |
| **Batteries sets a charge aside** (quarantine) | It is never applied, so the job waits until the alert, as now |
| **`AuthID` is missing or unreadable** | The job runs. Its cost is `uncertain`, an error is logged and health reports it. It is never a silent `pending` |
| **The engine stops during a long call** | The id is stored, but not how many payments there were. The cost is final once no new charge has come for two minutes |
| **Batteries is down or behind** | The job keeps waiting, and the cursor continues where it stopped |
| **The cursor is refused** | The sync reads from the start, as now. A charge read twice is stored once |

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

`lock_books` (#298) goes because no match is made any more: the id is stored before the charge exists, so a purge cannot
come between the two. That has to be shown on PostgreSQL before the lock is removed.

## Upgrading

Records made before the upgrade have no id unless they were matched.

**Proposed: settle first, then upgrade.** The operator waits until no cost is pending. The migration keeps every
match already made, and marks the rest `uncertain`. The old code is then deleted in the same release.

The other way is to keep the old matching for old records until a later release. Nothing is marked `uncertain`, but
both ways run side by side for that time.

**What breaks for an embedder:** a supplied transport reports the payment session id as well as the manifest
(`OnSigned`), and a supplied store no longer needs `match_sessions`. `SignedSession.match` is never `ambiguous`.

## What this design brings with it

1. **It reads a field that is not promised to us.** The signer's documentation says to pass `state` back unchanged,
   and in October the SDK's maintainer did not want its content to be a public contract (D20, T11). Two things make
   it less fragile than it sounds. Batteries reads `AuthID` from the same record when it authorizes, so a rename
   breaks Batteries too, and the signer's documentation shows `SequenceNumber` in it. And the reading is ours, so
   the SDK promises nothing.
2. **The SDK has no public access to it.** The engine reads `LivePaymentSession._state`. One function does it, and a
   test against the pinned SDK fails if it moves.
3. **A lost answer is no longer matched.** Today the `manifest_id` can still find that charge. Here an operator has
   to. A caller reference stored by Batteries would close this, and can be added without changing the rest.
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
- [ ] A long call with several payments is final once, with every charge.
- [ ] A lost answer: `uncertain` at once, the charge `unattributed`, the totals balanced.
- [ ] No usage request in a day without jobs, but for the slow check.
- [ ] A restart while a job waits: it is settled.
- [ ] A purge and a sync at once on PostgreSQL, without the lock: no charge is lost or counted twice.
- [ ] The pinned signer and SDK: both fields are there, with these names.
- [ ] One paid run: each job's cost against Batteries' own figure.

## To decide

1. **Upgrade:** settle first and delete the old code at once (proposed), or keep both for a release?
2. **A lost answer:** is `uncertain`, with the charge left to an operator, good enough? (proposed: yes)
3. **For John:** do the operators' engines shut down when idle, or stay up and quiet? If they shut down, push belongs
   in this design.
