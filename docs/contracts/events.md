# Events contract

**Decisions:** [D10](../design-docs/m2-decisions.md), [D75](../design-docs/m4-decisions.md) and D83 (ISS-46).
**Code:** `contracts/events.py` (`EngineEvent`, `EventPage`), `protocols.EventFeed` and `EventRepo`,
`services/events.py`, `store/events.py` (writing) and `store/event_log.py` (reading).
**Tests:** `tests/store/test_event_log.py`, `tests/store/test_event_feed_reads.py`,
`tests/unit/test_events_feed.py`, `tests/unit/test_fake_events.py`.

An application keeps its own records (a bill, a usage report, a dashboard) in step with the engine by reading
a versioned feed of what changed, and picks up where it left off. It needs no Batteries credential. The
engine pushes nothing: the application asks.

Events carry **network cost**, what the jobs cost the allocation. What an application charges its own
users is its own record, and is never in an event.

## Event

| Field | Meaning |
| --- | --- |
| `sequence` | The cursor; strictly increasing. One reader sees gaps where other readers' events are |
| `id` | Stable, and written once in one `epoch`; consumers drop duplicates by `id`, and forget the ids they hold at a [resync](#resync) |
| `type` | See below |
| `schema_version` | Starts at 1; a breaking payload change increments it |
| `occurred_at` | When the change happened. Order by `sequence`, never by this |
| `tenant_id`, `actor_id`, `job_id`, `operation_ref` | Correlation |
| `payload` | The whole record after the change: a `Job`, or a `JobCost` (with per-attempt cost classes) |

| `type` | `id` | Written when | `payload` |
| --- | --- | --- | --- |
| `job.created` | `job:{job_id}:created` | The job is stored: before it runs, or when it is queued | `Job` |
| `job.finished` | `job:{job_id}:finished` | It ended: `succeeded`, `failed` or `uncertain`. A cancelled job is `failed` with reason `cancelled` | `Job` |
| `usage.reported` | `job:{job_id}:usage` | The application reported the job's usage. A repeated report writes nothing | `Job` |
| `cost.observed` | `cost:{job_id}:r1` | The job's cost is final for the first time | `JobCost` |
| `cost.corrected` | `cost:{job_id}:r{n}` | A final cost changed: its fees, or an attempt's class or fees | `JobCost` |

- **A payload is a snapshot.** Replace what you hold for that job or that cost with it. Never add it to a
  total: a correction carries the new cost whole, and not the difference.
- **An event is there exactly when its change is.** The same transaction writes both, so a failure of
  either leaves neither. A reader that fails, or never comes, changes nothing about a job.
- **A cost follows its job** by seconds, when its charges are there by then ([when usage is read](payments.md#when-usage-is-read)).
  A late charge is found within the hour, and so is one that makes a `cost.corrected`. While it is `pending` there is no cost event, and
  `GET /v1/jobs/{job_id}/cost` can be ahead of the feed by one sync. The feed cannot restore evidence the
  payment provider never sent: such a cost stays `pending`.
- **A job stored before the engine was upgraded** (migration 0024) gets no event for its past. So expect
  `job.finished` or `cost.corrected` for a job you never saw created.
- **A queued job that starts** writes nothing: there is no `job.started`.

## Reading

`GET /v1/events?after=<cursor>&limit=<n>&epoch=<epoch>`, and in process
`engine.events.after(actor, cursor, limit, epoch)`, answer an `EventPage`:

| Field | Meaning |
| --- | --- |
| `events` | Those after the cursor, in order, at most `limit` (1 to 1000; default 500) |
| `next_cursor` | Send it as the next `after`. On an empty page it is the cursor you sent |
| `epoch` | Names this log. Send it back with the cursor |

1. Start with `after=0` and no `epoch`.
2. Apply the page, and store `next_cursor` and `epoch` with what you applied, in one transaction of your own.
3. Ask again at once while pages have events; wait a little after an empty one.

**Who reads what.** It takes the `events.read` permission (403, `access_denied`), which the feed checks before
anything else. Over REST the credential comes first (401), then the query (422), and then this permission. An
actor reads its own events. An auditor, a tenant admin and a clearinghouse admin
read every actor's, of their own tenant. No credential reads two tenants' events. An application that
bills for all its users reads with an **auditor** key, which can read and do nothing else. An engine API
key of an actor holds `events.read` only when it was issued with it.

**A reader needs two more permissions to recover.** A [resync](#resync) lists the jobs (`jobs.read`) and reads
their costs (`costs.read`). Issue an actor's key for the feed with `events.read`, `jobs.read` and `costs.read`: with
the first alone it reads until its first 410, and then gets a 403. The auditor and the two admins have them all.

A payload shows what the same reader is shown by `GET /v1/jobs/{job_id}`: in a persistent session's job, an
actor reads a keyed hash in place of each manifest id ([engine.md](engine.md#persistent-sessions)).

A `limit` or an `after` out of range is 422 from REST, and `InvalidRequest` in process.

## When a cursor expires

The engine answers **410** with `code: cursor_expired` (in process, `CursorExpired`) when it cannot promise
that nothing is missing after the cursor:

- **Events after it were deleted** by the purge ([retention](#retention)).
- **The database was restored.** The `epoch` sent is not this log's, or the cursor is past the last event you may
  read. `lpb restore` (SQLite) gives the restored log a new epoch itself. After `pg_restore` the operator runs
  `lpb events new-epoch` before the engine starts ([RELIABILITY.md](../RELIABILITY.md#backup-and-restore)):
  until then a restored PostgreSQL log keeps its old epoch.

| Field of the problem | Meaning |
| --- | --- |
| `resume_after` | The cursor to go on from **after** a resync. It skips events, so never go on from it without one |
| `epoch` | The log's name now |
| `floor` | The highest sequence deleted. Every event after it is still kept |

### Resync

1. Keep `floor`, `resume_after` and `epoch` from the 410, and forget the event ids you hold. An `id` is unique
   only within one `epoch`: a restored database issues the same ids again, for events you have not applied.
2. Read every job (`GET /v1/jobs`, [paged](rest.md)) and each job's cost (`GET /v1/jobs/{job_id}/cost`), and
   replace what you hold with them. This takes `jobs.read` and `costs.read`, as the same reader.
3. Read the events from `floor` up to and including `resume_after`, with the new `epoch`, and apply only those of
   jobs step 2 did not find. The engine's own retention deleted these jobs, and may have kept their events
   ([retention](#retention)). A job that is in neither: keep yours.
4. Go on reading from `resume_after`, with the new `epoch`, and apply every event again.

What changes while you rebuild is after `resume_after`, so step 4 brings it. It may already be in what you
read, and replacing it again does no harm. A 410 in step 3 or 4 means that more was deleted meanwhile: start again
at step 1.

**Always send `epoch`.** After a restore, sequences are used again for other events. A reader that sends no
epoch is told only when its cursor is past its last event, and may otherwise go on and miss events.

**A cursor belongs to its reader.** One saved by an auditor may be past an actor's last event, and is then
refused.

**What a reader can tell of the others.** Never whose events there are, or what is in them. But sequences are
shared by the whole engine, so a gap between two of your own says how many others were written between them.
`floor` is one number for every reader too (D75 point 4): once retention has deleted events, it says about
how many the engine had written by then. It can also be raised past a cursor of yours when none of your own
events were deleted: you then resync once, and have missed nothing.

## Retention

| `LPB_RETENTION_JOBS_DAYS` | `LPB_RETENTION_EVENTS_DAYS` | Events are kept |
| --- | --- | --- |
| unset | unset | For ever |
| set | unset | As many days as jobs |
| either | set | That many days, shorter or longer than jobs |

The purge ([persistence.md](persistence.md#retention)) deletes the oldest part of the log: everything up to the
last event older than that many days.

**If you bill from events, set `LPB_RETENTION_EVENTS_DAYS` when you set job retention.** With job retention alone,
a reader that is away for longer than that finds neither the job nor its cost. A large number, such as `36500`,
keeps events for about a hundred years.

- Any number of days is allowed, whatever job retention is. A reader that is away for longer gets a 410.
- A reader with nothing new for that long, though it missed nothing, gets one too, and resyncs.
- **An event can outlive its job.** A payload holds the job's record (never its request or its result's bytes).
  When jobs are kept for less time than events, the events are all that is left of a deleted job, which is why a
  resync reads them.

**To keep what is deleted.** The engine writes no archive and does not compact the log. Either copy events as they
come, with a reader of your own that holds an auditor key and stores each page (one for each tenant, never further
behind than the days above), or back up the database before you turn retention on
([RELIABILITY.md](../RELIABILITY.md#backup-and-restore)). Payloads are whole snapshots, so the last job event and the
last cost event of a job are enough to know how it ended and what it cost.

## An engine without a feed

An engine in its `clearinghouse` role runs no jobs and has no `/v1/events` route. A supplied store without
the optional `EventRepo` protocol leaves the feed unbuilt: 501, `not_implemented`. A deployment can supply
its own feed (`EngineSupply.events`).

## In tests

`FakeEngine.events` is this feed over the jobs the fake stored, with the same ids, scope and refusals. The
fake syncs no costs: `engine.record_cost(cost)` stores one as a sync would, and writes its event.
