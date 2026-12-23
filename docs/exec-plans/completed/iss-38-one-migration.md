# ISS-38: one first migration

## Status

- **Owners:** Mike decides and reviews. John reviews.
- **Ticket:** ISS-38
  ([Network-Engineering-SPE#58](https://github.com/Cloud-SPE/Network-Engineering-SPE/issues/58)). This is
  the first change of M5, and the rest of M5 starts after it.
- **Decision:** D90 in [m5-decisions.md](../../design-docs/m5-decisions.md), which carries out D89 point 3.
- **Progress:** done on 22 December 2026. It is released as `v0.4.3`, and both apps are pinned to it.

## Goal

A deployment starts on an empty database made by one script, and the engine holds no code for a record that
an earlier release wrote. Upgrades that M5 promises start from here.

## Acceptance

- [x] The 27 revisions are one script, `0100`, and it makes the database they made, on SQLite and on
  PostgreSQL.
- [x] A database of another release is refused with a message that says what to do, and is left as it is.
- [x] The code, the contract values and the tests that were only for records of an earlier release are gone.
- [x] The documents of today describe no earlier release.
- [x] The live runs pass on a new SQLite and on a new PostgreSQL database.
- [x] ChatLPT and the inference gateway pass on the same commit, on new databases.
- [x] Mike and John have reviewed it, `v0.4.3` is tagged, and both apps are pinned to it.

## Progress

- [x] 22 December 2026: the schema `0100` makes was compared with the one the 27 revisions made, on both
  databases. They are equal but for the version number, the order of the columns in three tables,
  `lpb_payment_sessions.recorded`, which is gone, and two columns that are now `NOT NULL`
  (`lpb_purged_usage.counted` and `lpb_usage_set_aside.content`): only a row an earlier release wrote had none.
- [x] 22 December 2026: code, contracts, tests and documents.
- [x] 22 December 2026: [deploy/postgres/](../../../deploy/postgres/README.md), a Compose override, so the
  live runs can be made on PostgreSQL.
- [x] 22 December 2026: every live run, on both databases
  ([the evidence](../../references/evidence/2026-12-22-one-migration.md)), $0.281489.
- [x] 22 December 2026: ChatLPT, whose own four revisions are one script the same way, and the inference gateway,
  whose accounting database had upgrade steps of its own, now one script too. Both pass every test and every live
  check on this commit, on new databases: $0.040339 and $0.017400. Their pull requests wait for `v0.4.3`.
- [x] 22 December 2026: John approved
  [#356](https://github.com/NE-Build-Track/livepeer-builder-core/pull/356) and Mike merged it. `v0.4.3` is on PyPI,
  and both apps pin it on `main` ([ChatLPT #45](https://github.com/NE-Build-Track/chatlpt-sample-enterprise-app/pull/45),
  [inference-gateway #49](https://github.com/NE-Build-Track/inference-gateway/pull/49)).

## Decision log

- 22 December 2026 (Mike): D90, and its number `0100`.
- 22 December 2026 (Mike): the engine's store tests and its live runs are made on both databases. The rest of
  the engine's tests and the two apps' are made on SQLite. The live runs may cost $1 in all.
- 22 December 2026: `LPB_JWT_ADMIN_SCOPE` and `LPB_JWT_ADMIN_READ_SCOPE` are still refused with `jwt`. That
  checks a setting, not a record: ignored, it would leave an admin without the role they expect.
- 22 December 2026: the words the operation ledger hashes are today's, and the text of the provider
  idempotency keys is unchanged.
