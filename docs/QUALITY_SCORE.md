# Quality score

Grades: **A** done and tested · **B** works, with known gaps · **C** defined only · **D** missing.
Update this file in the same change that moves a grade.

| Domain / layer | Grade | Evidence | Gap |
| --- | --- | --- | --- |
| Contracts | A | Frozen models; structural money/float check | — |
| Access | B | `test_access.py` (policy, keys, chain, bootstrap) | Trusted backend is C (not built, not in M5: D91, T7, [#362](https://github.com/NE-Build-Track/livepeer-builder-core/issues/362)) |
| Discovery | B | `test_adapters.py`, unit jobs tests | Capability resolution (T3) |
| Jobs (immediate) | A | `test_jobs.py`: failover, uncertain, write ordering, recovery, admission, idempotency; `test_job_deadline.py`: one deadline for all of a job's attempts | |
| Jobs (streaming) | B | `test_streaming.py`, `test_stream_lifecycle.py`, `test_stream_deadlines.py`, `test_stream_http.py`; the `FakeEngine` contract (`test_fake_engine_contract.py`) | |
| Jobs (async) | B | `test_async_jobs.py`, `test_async_results.py`, `test_async_repeats.py`, `test_async_http.py`, `test_async_paying.py`, `test_async_roles.py`, `test_async_retention.py`, `test_async_client_gone.py`, `test_async_settings.py`, `test_async_one_owner.py`, `test_async_ends.py`, `test_async_waiting.py`, `test_async_deadline.py`, `test_admission_lane.py`; store tests `test_job_queue.py`, `test_claim_fence.py`, `test_async_restart.py`, `test_async_migration.py` on SQLite and PostgreSQL; the `FakeEngine` (`test_fake_engine_async.py`) | No worker lease (T44); results live in the database (T46) |
| Jobs (persistent sessions) | C | Built (ISS-27): `test_sessions.py`, `test_session_routes.py`, `test_session_recovery.py`, `test_session_relay.py`; store test `test_sessions_migration.py` | The grade predates the build and is not reviewed yet |
| Payments | A | `test_payments.py`: explicit allotment, idempotency, custody, rotation; the payment clearinghouse, which replaced Mode B (D82): `test_work_through_a_clearinghouse.py` | — |
| Costs | A | `test_costs.py`: classification, corrected, reconciliation, cursor. `test_replay_properties.py`: any order of syncs, crashes and purges ends in one clean pass's costs | — |
| Events | C | Built (ISS-46): `test_events_feed.py`, `test_events_resync.py`; store tests `test_event_log.py`, `test_event_feed_reads.py` | The grade predates the build and is not reviewed yet; the plan's close-out is open |
| Store | A | Store suite on SQLite and PostgreSQL; migrations, drift, restart, backup, retention | — |
| HTTP | B | `test_http.py` | Metrics endpoint (T4) |
| CI | A | Green on PRs; coverage, per-layer and diff-coverage gates | — |
| Docs | B | `scripts/check_docs.py` | The doc-gardening routine isn't automated yet |

## Test coverage

Branch coverage is measured on every CI run. Three gates hold it, and any one can fail the build:

| Gate | Floor | Where it lives |
| --- | --- | --- |
| Whole package | 95% | `[tool.coverage.report] fail_under` in `pyproject.toml` |
| `services`, `store`, `contracts` | 95% | `FLOORS` in `scripts/check_coverage.py` |
| `adapters`, `runtime`, `http` | 90% | `FLOORS` in `scripts/check_coverage.py` |
| Lines changed by a pull request | 90% | `diff-cover` step in `.github/workflows/ci.yml` |

The baseline when the gates went in was 98% overall, and at least 97% in every layer.
Floors only go up. Raise one when a layer has stayed well above it, and never lower one to make a change pass.
Cover the gap, or explain in the pull request why the line can't be reached.

How the suite is built:

- **Fakes, not mocks, at the seams.** `livepeer_builder.testing` fakes the transport, the usage feed,
  the payment manager and the clock. Tests drive real services through the engine.
- **Real storage.** Store tests run against SQLite files and, in CI, PostgreSQL 16. In-memory
  SQLite is only used where persistence is not under test.
- **Wire formats at the boundary.** Batteries and the SDK are exercised through `httpx.MockTransport`
  and monkeypatched SDK entry points. Tests assert on the requests themselves: route, body and
  `Idempotency-Key`.
- **Properties for money.** Hypothesis checks that fees add up however usage is split, that every
  attributed charge is counted once, that missing usage is `pending` and never zero, and that money
  survives the store exactly.
- **No sleeps for ordering.** Concurrency tests coordinate with `asyncio.Event`; the stream-cancellation
  tests use short sleeps only to let a reader task start before they cancel it. Background-loop
  tests use short intervals and assert on outcomes.
- **Coverage follows async code.** `concurrency = ["greenlet", "thread"]` is set because SQLAlchemy runs
  queries in greenlets.
- `src/livepeer_builder/store/migrations/env.py` is omitted. Alembic loads it by file path; the
  migration tests exercise it.
