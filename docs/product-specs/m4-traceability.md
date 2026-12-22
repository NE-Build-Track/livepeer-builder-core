# M4 traceability: isolation, recovery, accounting replay and restore

What checks that one tenant or actor never reaches another's records, that a job survives the engine's
death without running twice, and that the costs can be rebuilt and restored (ISS-35,
[Network-Engineering-SPE#49](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/49); design in the
[guide](../design-docs/m4-guides/iss-35-isolation-recovery-replay.md), decision D79 in
[m4-decisions.md](../design-docs/m4-decisions.md)). It extends
[m3-traceability.md](m3-traceability.md), which holds the first journey's checks. Update this file in the
same change that adds, renames or removes a check.

**Every row says what kind of evidence it is**, and the two are never mixed:

| Evidence | Meaning |
| --- | --- |
| `injected` | A failure, a ledger or a caller the test makes. It shows what the engine does, given that. It runs in CI |
| `observed` | Seen once on real components, and recorded. It shows what they do. **ISS-35's four were run on the release, `v0.4.0`, on 19 December 2026, and passed** ([the record](../references/evidence/2026-12-19-iss-35-recovery.md); a first pass on 16 December was made before ISS-49). The [steps are below](#observed-runs-still-to-do), and spend money |

Checks are cited as `tests/<path>.py::<test name>`. `scripts/check_docs.py` (check 7) fails when a cited test
does not exist, and `tests/structure/test_traceability.py` when a row has neither tag. A check under
`tests/store` runs on SQLite and on PostgreSQL unless its row says otherwise.

## Isolation

| Behavior | Check | Evidence |
| --- | --- | --- |
| Every REST route that names a job or a session reaches exactly the principals its row says: the owner, another actor, the same name in another tenant, an auditor and an admin of the tenant and of another, a clearinghouse admin. A route with no row fails | `tests/unit/test_isolation_sweep.py::test_every_route_that_names_a_job_or_a_session_reaches_whom_its_row_says` | injected |
| The same for every member of the facade. A member with no row fails | `tests/unit/test_isolation_sweep.py::test_every_facade_member_that_names_a_record_reaches_whom_its_row_says`, `tests/unit/test_isolation_sweep.py::test_every_facade_member_has_a_row` | injected |
| The same for every MCP tool. A tool with no row fails | `tests/unit/test_isolation_sweep.py::test_every_tool_reaches_whom_its_row_says` | injected |
| No list, on REST or the facade, carries the id of another actor's job, session, allocation or key | `tests/unit/test_isolation_sweep.py::test_no_list_shows_an_outsider_a_record_of_hers`, `tests/unit/test_isolation_sweep.py::test_no_facade_list_shows_an_outsider_a_record_of_hers` | injected |
| No admin member of the facade takes an actor, or another tenant's admin or auditor, and the payment provider hears nothing of it | `tests/unit/test_isolation_sweep.py::test_no_facade_admin_member_takes_an_actor_or_another_tenants_admin` | injected |
| A payment key, a revoked or rotated key, an expired token and a credential of another `LPB_AUTH` are 401 on every operation and at MCP, under `api_keys`, `jwt` and `jwt,api_keys` | `tests/unit/test_isolation_sweep.py::test_a_credential_that_is_none_is_401_on_every_operation_and_at_mcp` | injected |
| No credential is 401 and no permission is 403 on every operation, under three authenticators | `tests/unit/test_access_sweep.py::test_no_credential_is_401_with_the_challenge_on_every_operation_but_the_public_ones`, `tests/unit/test_access_sweep.py::test_a_credential_with_no_permission_is_403_on_every_operation_but_the_open_ones` | injected |
| Every admin route refuses an actor, every admin write an auditor, by key and by token | `tests/unit/test_admin_route_sweep.py::test_every_admin_route_is_denied_to_actor_and_auditor_keys_and_needs_a_credential`, `tests/unit/test_jwt_role_sweep.py::test_every_admin_route_refuses_a_token_with_no_role_and_every_admin_write_an_auditors` | injected |
| A tenant admin reaches nothing of another tenant, by key and by token | `tests/unit/test_tenant_from_credential.py::test_every_path_that_names_a_tenant_refuses_a_tenant_credential_its_own_tenant_included`, `tests/unit/test_jwt_role_sweep.py::test_a_tenant_admin_by_token_reaches_nothing_of_another_tenant` | injected |
| A clearinghouse admin reaches every tenant, a tenant admin its own alone, and an auditor of A cannot read B (D46, D83) | `tests/unit/test_access.py::test_an_auditor_stays_in_its_tenant`, `tests/unit/test_tenant_admin_policy.py::test_a_tenant_admin_does_in_its_own_tenant_what_an_admin_does_and_nothing_in_another` | injected |
| At a payment clearinghouse the private routes are 404 on the public listener, and each listener takes its own credentials | `tests/unit/test_listeners.py::test_the_private_routes_are_404_on_the_public_listener_with_a_credential_or_without`, `tests/unit/test_listeners.py::test_a_clearinghouse_admin_key_is_403_on_every_route_of_the_public_listener`, `tests/unit/test_listeners.py::test_the_private_listener_refuses_every_credential_but_a_clearinghouse_admins` | injected |
| An actor's payment key goes to that tenant's own admin or a clearinghouse admin, and no other listener or caller is handed one | `tests/unit/test_listeners.py::test_no_listener_hands_an_allocations_key_to_the_caller_or_serves_a_signer_path`, `tests/unit/test_admin_route_sweep.py::test_every_route_that_names_a_tenant_is_403_for_another_tenants_admin_before_any_provider_call` | injected |
| On real components: two tenants at a payment clearinghouse read nothing of each other | [M4 clearinghouse proofs](../references/evidence/2026-11-26-payment-clearinghouse-proofs.md), from ISS-31 | observed |

## Recovery

| Behavior | Check | Evidence |
| --- | --- | --- |
| The engine dies at any of six points of a paid job, in each of the four modes (immediate, streamed, async, session), and the next one starts on its database: nothing that may have reached a runner runs again, the job ends `uncertain` when the signer may have charged, its cost is never `none`, and the charge that arrives later is its own when the payment's id was stored. With no id stored (the engine died before the signer answered) the cost is `uncertain` at once, and that charge stays `unattributed` (D88) | `tests/store/test_recovery_points.py::test_a_job_the_engine_died_in_is_never_run_again_and_its_cost_is_never_lost` | injected |
| An async job that was never dispatched runs once after the restart | the `before-dispatch` row of the same test, `tests/store/test_async_restart.py::test_a_queued_job_and_one_claimed_with_no_attempt_each_run_once_after_a_restart` | injected |
| The write of a job's end fails once: no second run, `final_save_failed`, the cost `pending` | `tests/store/test_recovery_points.py::test_an_end_the_store_refused_once_is_never_a_second_run`, `tests/unit/test_async_ends.py::test_an_end_the_store_refused_is_written_by_a_later_step` | injected |
| A session open at a restart is stopped from its stored address and ends `interrupted`, its cost kept | `tests/unit/test_sessions.py::test_a_restart_stops_what_it_finds_open_from_the_stored_address`; its cost: the `session` cases of `tests/store/test_recovery_points.py::test_a_job_the_engine_died_in_is_never_run_again_and_its_cost_is_never_lost` | injected |
| Every failure says what it is about and what is safe next, whatever the mode | `tests/unit/test_recovery.py::test_each_failure_reads_its_category_and_recovery`, `tests/unit/test_stream_recovery.py::test_each_stream_end_reads_its_category_and_recovery`, `tests/unit/test_session_recovery.py::test_a_session_a_restart_found_is_checked_never_resumed` | injected |
| A client that disconnects from a streamed job ends it `uncertain` (`abandoned`), its runner stream closed and its slot freed, before the headers or after them; one that disconnects as the runner finishes still gets `succeeded` | `tests/unit/test_stream_http.py::test_a_client_disconnect_ends_the_job_and_frees_the_slot`, `tests/unit/test_stream_http.py::test_a_disconnect_before_the_headers_settles_like_any_other`, `tests/unit/test_stream_http.py::test_a_client_that_disconnects_as_the_runner_finishes_still_succeeds` | injected |
| On real components: the engine is killed during a paid job | [run 1](#run-1-the-engine-is-killed-during-a-paid-session); seen on [19 December](../references/evidence/2026-12-19-iss-35-recovery.md) and [20 December](../references/evidence/2026-12-20-m4-rerun.md) | observed |
| On real components: the signer is killed with a signed ticket it may not have delivered | [run 3](#run-3-the-signer-is-killed-after-it-signed); seen on [19 December](../references/evidence/2026-12-19-iss-35-recovery.md) and [20 December](../references/evidence/2026-12-20-m4-rerun.md) | observed |

## Accounting replay

| Behavior | Check | Evidence |
| --- | --- | --- |
| The costs rebuilt from nothing equal the ones the engine kept, for every kind of job: delivered, failed over, two payments under one manifest, refused, a lost first answer, waiting, waited for, written off, from before the ids, corrected, free, running | `tests/store/test_replay.py::test_one_delivered_job_rebuilds_to_what_the_engine_stored`, `tests/store/test_replay.py::test_every_kind_of_job_rebuilds_to_what_the_engine_stored` | injected |
| **Whatever the order of things, the end is the same**: pages of any size, rows delivered twice, late rows, a sync killed before or after any of its writes, a cursor the provider refuses, a charge before its job paid and long after, purges. The costs equal one clean pass and the books balance | `tests/store/test_replay_properties.py::test_any_history_ends_in_the_costs_of_one_clean_pass_and_balances` | injected |
| A sync that died between its commits is finished by the next | `tests/store/test_replay.py::test_a_sync_that_died_between_its_commits_is_no_difference`, `tests/store/test_charges.py::test_a_charge_whose_page_was_stored_before_the_read_failed_is_not_lost` | injected |
| Two syncs at once count each row once | `tests/store/test_two_syncs_at_once.py::test_an_admin_s_sync_and_the_loop_s_over_the_same_page_both_end_and_count_it_once` | injected |
| `lpb costs verify` finds a wrong cost, a skipped row, a row the provider changed or does not list, a wrong total of purged fees, and rows its cursor passed that the engine no longer holds (exit 1). What the engine's next sync would take up from its own cursor, or from the first page when the provider refuses it, is no difference (exit 0) | `tests/store/test_replay.py::test_what_was_deleted_without_a_record_of_it_is_found`, `tests/store/test_replay.py::test_rows_from_the_engine_s_cursor_on_are_the_ones_not_synced_yet`, `tests/store/test_replay.py::test_a_cursor_the_provider_refuses_is_read_from_the_start_as_the_next_sync_would`, `tests/unit/test_costs_verify.py::test_rows_the_cursor_passed_and_the_engine_no_longer_holds_exit_1`, `tests/unit/test_costs_verify.py::test_an_engine_behind_its_provider_exits_0`, `tests/unit/test_costs_verify.py::test_a_cursor_the_provider_refuses_is_read_from_the_start_and_exits_0`, `tests/store/test_replay.py::test_a_stored_cost_that_is_wrong_is_found`, `tests/store/test_replay.py::test_a_row_the_sync_skipped_is_found_by_what_it_cost`, `tests/store/test_replay.py::test_a_row_the_provider_changed_after_it_was_synced_is_found`, `tests/store/test_replay.py::test_a_cached_row_the_provider_does_not_list_is_found`, `tests/store/test_replay.py::test_a_wrong_total_of_purged_fees_is_found` | injected |
| It changes nothing the live database holds (a SQLite engine that stopped without closing its file has its log folded in, as its next start would) and leaves no file beside a stopped engine's SQLite database, refuses a user that could not remove the files SQLite makes, and the provider is only sent GET requests | `tests/store/test_replay.py::test_the_check_writes_nothing_to_the_live_database`, `tests/store/test_replay.py::test_the_live_database_is_opened_so_that_a_write_fails`, `tests/store/test_replay.py::test_the_database_file_of_a_stopped_engine_stays_as_it_is`, `tests/store/test_replay.py::test_a_database_file_this_user_cannot_write_is_refused_and_nothing_is_left_beside_it`, `tests/unit/test_costs_verify.py::test_costs_that_rebuild_exit_0_and_the_provider_is_only_read` | injected |
| It names each set-aside row with its content, which is kept though the engine dies before its log line | `tests/unit/test_costs_verify.py::test_a_set_aside_row_is_named_with_its_content_and_exits_0`, `tests/store/test_usage_set_aside.py::test_the_content_is_kept_though_the_engine_dies_before_its_log_line` | injected |
| R1: a purge never moves a fee from one job to another, whatever manifests they share (D88) | `tests/store/test_retention_effects.py::test_r1_two_jobs_under_one_manifest_keep_their_own_fees_whatever_is_purged`, `tests/store/test_retention_effects.py::test_r1_a_charge_stored_before_its_id_is_the_job_s_though_a_purge_runs_between` | injected |
| R2 and R3: the books balance after any purge, and no row counts twice when the ledger is read again | `tests/store/test_retention_effects.py::test_r2_a_purged_job_s_fees_are_reported_as_such_and_not_as_unattributed`, `tests/store/test_retention_effects.py::test_r3_the_books_balance_after_the_job_and_then_its_rows_are_purged`, `tests/store/test_retention_effects.py::test_r3_a_ledger_read_again_from_the_start_counts_nothing_twice`, `tests/store/test_retention_effects.py::test_r3_two_purges_at_once_count_each_row_once` | injected |
| R4: a kept job's cost is never computed again from fewer rows | `tests/store/test_retention_effects.py::test_r4_a_kept_job_s_rows_outlive_the_cutoff_and_a_later_charge_adds_to_them` | injected |
| **Costs by payment id (ISS-49, D88).** The signer's `AuthID` is stored at signing, signings are counted, and both end with the job | `tests/unit/test_payment_reports.py::test_the_id_is_stored_before_the_paid_request_and_the_counts_once_paying_is_over`, `tests/unit/test_payment_reports.py::test_a_renewal_with_no_usable_answer_is_counted_as_a_charge_there_may_be`, `tests/unit/test_payment_reports.py::test_a_job_whose_counts_cannot_be_written_has_not_ended` | injected |
| A cost is final when every charge is in, by one rule in Python and in SQL | `tests/store/test_charges.py::test_the_store_and_the_classification_agree_on_every_payment_session`, `tests/store/test_charges.py::test_a_cost_is_final_when_no_other_charge_can_come_or_one_was_waited_for` | injected |
| Usage is read 5 seconds after a job, at 5 and 30 minutes while it is open, and hourly | `tests/store/test_cost_schedule.py::test_a_missing_charge_is_looked_for_twice_more_and_then_every_hour`, `tests/store/test_cost_schedule.py::test_jobs_that_end_all_the_time_share_reads_five_seconds_apart`, `tests/store/test_cost_schedule.py::test_an_idle_engine_asks_once_an_hour` | injected |
| An operator settles what stays open. (The upgrade that this row also covered went with v0.4.3, which starts on an empty database: D90) | `tests/store/test_payment_answers.py::test_the_report_names_each_open_payment_and_who_can_close_it`, `tests/store/test_payment_answers.py::test_an_id_is_refused_when_its_charge_is_not_this_payment_s_to_take`, `tests/store/test_payment_answers.py::test_an_id_for_a_lost_answer_on_a_job_that_succeeded_bills_nobody`, `tests/store/test_payment_answers.py::test_an_id_is_refused_when_retention_counted_one_of_its_charges_that_is_gone` | injected |
| On real components: Batteries is away during a sync, and the costs rebuild from its real ledger | [run 2](#run-2-batteries-is-away-during-a-sync), [run 4](#run-4-the-costs-rebuild-from-the-real-ledger); seen on [19 December](../references/evidence/2026-12-19-iss-35-recovery.md) and [20 December](../references/evidence/2026-12-20-m4-rerun.md) | observed |

## Migration and restore

| Behavior | Check | Evidence |
| --- | --- | --- |
| One database has a row in every table and a job in every state and mode. A table added later fails until it has one | `tests/store/test_integrated_database.py::test_the_database_has_every_kind_of_record` | injected |
| A database another release made is refused and left as it is. (This row was that every record survives the upgrade from each older revision; those upgrades went with v0.4.3: D90) | `tests/store/test_migrations.py::test_a_database_another_release_made_is_refused_and_left_as_it_is` | injected |
| A backup taken during a sync restores every record as it was, and an engine starts on it and reads the same (SQLite) | `tests/store/test_integrated_database.py::test_a_backup_taken_during_a_sync_restores_every_record_as_it_was`, `tests/store/test_integrated_database.py::test_an_engine_starts_on_a_restored_database_and_its_reads_are_equal` | injected |
| A sync after a restore applies each newer row once, and the costs rebuild (SQLite) | `tests/store/test_integrated_database.py::test_a_sync_after_a_restore_applies_each_newer_row_once` | injected |
| Restored without its `LPB_SECRET_KEY`, the first paid job fails before any call and signs nothing (SQLite) | `tests/store/test_integrated_database.py::test_a_restore_without_its_secret_key_fails_the_first_paid_job_and_signs_nothing` | injected |
| A reader of the event log is refused after a restore, resyncs, and holds what the store does (SQLite) | `tests/store/test_integrated_database.py::test_a_reader_of_the_event_log_resyncs_after_a_restore_and_holds_what_the_store_does` | injected |

**Not covered:** `pg_dump` and `pg_restore` are PostgreSQL's own and are not exercised here. After
`pg_restore` the operator runs `lpb events new-epoch`
([RELIABILITY.md](../RELIABILITY.md#backup-and-restore)).

## What upstream evidence cannot show

Limits of what the engine is told. No check here removes them.

| Limit | What follows |
| --- | --- |
| Usage rows are assumed never to change under one id (T6) | The engine keeps its first copy. `lpb costs verify` reports a row that changed |
| A manifest is 32 bits the orchestrator picks (T13, T16) | Two sessions of one allocation can share one. Their fees are `unattributed`, and no record says whose each was |
| node sends no event for a ticket the orchestrator rejected after it was signed (D21) | The charge stands, as `failed_after_payment`: expected value at signing, not settlement |
| A charge can reach Batteries with no ticket behind it (builder console issue 19) | The engine counts what Batteries reports. An issue in livepeer/node is John's to file |
| `/v1/usage` takes no time filter | A rebuild reads the ledger from its first page, however long it is |
| The signer delivers its events at least once | Batteries removes the repeats. The engine counts a row id once, and cannot tell two ids for one ticket apart |

## Observed runs, still to do

**Run on the release, `v0.4.0`, on 19 December 2026:** all four passed
([the record](../references/evidence/2026-12-19-iss-35-recovery.md)). A first pass on `ec6df607` is in
[the evidence of 16 December](../references/evidence/2026-12-16-iss-35-recovery.md), from before ISS-49. Run
again on `releases/m4` at `f8f70159` on 20 December: all four passed
([the record](../references/evidence/2026-12-20-m4-rerun.md)). Run on 22 December with the one first migration,
on SQLite and on PostgreSQL: all four passed on both
([the record](../references/evidence/2026-12-22-one-migration.md)). The steps
stay here for the next release. Each needs the paid [dev stack](../../deploy/dev-stack/README.md) and a funded
wallet. The four cost about four image jobs together, $0.08 at the prices of 19 December
([ISS-36's cost table](../exec-plans/completed/iss-36-funded-matrix.md)). Stop if a step does not do what it says,
and write down what was seen.

Before the first run, with the stack up and alice allotted as its README says. `ADMIN`, `TENANT` and `ALICE`
are the README's:

```sh
cd deploy/dev-stack
ENGINE=http://127.0.0.1:8080; EV=$(mktemp -d); IMAGE_APP=text-to-image
IMAGE_MODEL=black-forest-labs/FLUX.2-klein-4B   # the runner's own, from discovery (two paid requests without it got a 400 on 19 December, cause unknown)
as() { curl -sS -H "Authorization: Bearer $1" -H 'Content-Type: application/json' "${@:2}"; }
record() {  # record NAME: the states, the costs and the books, as the engine has them now
  as "$ALICE" "$ENGINE/v1/jobs" > "$EV/$1-jobs.json"
  as "$ALICE" "$ENGINE/v1/costs/projections" > "$EV/$1-costs.json"
  as "$ADMIN" "$ENGINE/v1/costs/reconciliation?tenant_id=$TENANT&actor_id=alice" > "$EV/$1-books.json"
  curl -sS "$ENGINE/readyz" > "$EV/$1-readyz.json"
}
image() { as "$ALICE" "$ENGINE/v1/jobs" -d "{\"app\":\"$IMAGE_APP\",\"path\":\"/v1/images/generations\",\"max_attempts\":1,\"operation_ref\":\"$1\",\"payload\":{\"model\":\"$IMAGE_MODEL\",\"prompt\":\"a red kite\",\"n\":1,\"size\":\"512x512\"}}"; }
session() { as "$ALICE" "$ENGINE/v1/sessions" -d "{\"app\":\"media/ffmpeg-live\",\"operation_ref\":\"$1\",\"max_duration_s\":60,\"keepalive_path\":\"/healthz\"}"; }
docker compose exec -T engine lpb payments check   # exit 0
docker compose exec -T engine lpb costs verify     # exit 0: start from clean books
record before
```

### Run 1: the engine is killed during a paid session

A job has to be running when the engine is killed. An image takes about 1.5 seconds on the runner of
19 December, too short to stop the engine inside it, so this run kills the engine during a session, which
pays every 3 seconds while it is open. It costs a fraction of a cent.

1. `session iss35-kill > "$EV/kill-session.json"`, and keep the session in use:
   `as "$ALICE" "$ENGINE/v1/sessions/<id>/app/status"` every few seconds.
2. About 12 seconds in: `docker compose kill engine`.
3. `docker compose start engine`, wait for `/readyz`, then `record killed`.
4. **Expect:** the job is `uncertain`, `interrupted` / `restart`, `check`; one attempt, `paid`, its counts
   unknown; the session `closed`, `interrupted`. `docker compose logs engine` has `jobs.recovered` and
   `sessions.recovered`, and no call to a runner after the restart. Its cost is `pending`.
5. `session iss35-kill` again: 200, the same session, `closed`. Nothing is paid. (The same request again
   for an immediate job, `POST /v1/jobs`, answers 409 naming the job.)
6. Wait for the read 5 minutes after the job ended (its counts are unknown, so its cost waits that long for a
   charge there may still be), then `record killed-settled`. **Expect:** the cost is final, class `uncertain`,
   billable 0, and the books `balanced`.

### Run 2: Batteries is away during a sync

1. `image iss35-away`, and wait for the answer.
2. `docker compose stop clearinghouse`, then `as "$ADMIN" -X POST "$ENGINE/v1/costs/sync"`. **Expect:** an
   error, `cost_sync_error: unavailable` in `/readyz`, and the job's cost `pending`. `record away`.
3. `docker compose exec -T engine lpb costs verify; echo $?`. **Expect:** 2, not 1: it could not say.
4. `docker compose start clearinghouse`, then, because the signer shares its network,
   `docker compose up -d --force-recreate --no-build signer`.
5. Wait for the read 5 minutes after the job ended (a read that failed is not tried again sooner; an admin's
   `POST /v1/costs/sync` reads at once), then `record back`. **Expect:** the cost is final and the books
   `balanced`. Until then the books of that allocation do not balance: the provider has the charge. Note whether
   Batteries refused payments with 503 while its Kafka caught up (T28), and for how long.

### Run 3: the signer is killed after it signed

1. `image iss35-signer &`. As soon as its attempt is `paid` in `GET /v1/jobs` (the signer logs refusals,
   not signings): `docker compose kill signer`.
2. The image still comes back: the ticket was sent. `record signer-down`. The cost is `pending` if the event
   was still in the signer's outbox. If the charge is there already, the event had been delivered: say so,
   and try once more at most.
3. `docker compose up -d --force-recreate --no-build signer`. Its outbox is in the `paid-state` volume.
4. After the read 5 minutes after the job ended, `record signer-back`. **Expect:** exactly one charge for the
   job (`row_count` 1), and the books `balanced`.

### Run 4: the costs rebuild from the real ledger

1. `docker compose exec -T engine lpb costs verify > "$EV/verify.json"; echo $?; cat "$EV/verify.json"` (not
   through `tee`, whose own status `$?` would be). **Expect:** 0, with every job of the runs above in
   `jobs`, and `set_aside` empty. If it is not empty, each row is named: add them to the evidence.
2. Back up, restore and check again, with the engine stopped for the restore:
   `docker compose exec -T engine lpb backup /data/iss35.db`, `docker compose stop engine`,
   `docker compose run --rm --no-deps engine lpb restore /data/iss35.db --yes`,
   `docker compose start engine`, then the first step again. **Expect:** 0.
3. `record after`. Keep the files of `$EV` in the evidence page, read for a credential first.
