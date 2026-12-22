# PostgreSQL for the engine

An override for any of the Compose projects here ([../README.md](../README.md)). The engine keeps its
records in PostgreSQL 16 instead of a SQLite file. It is optional and not part of CI.

Do the project's own setup first, from its README, up to its first `docker compose` command. That setup makes
`.env`: run after the lines below, it stops because `.env` exists, or writes over it and drops the password.

Then, from the project's folder (`deploy/dev-stack`, `deploy/clearinghouse` or `deploy/enterprise`):

```sh
umask 077
echo "LPB_POSTGRES_PASSWORD=$(openssl rand -hex 24)" >> .env     # once; it goes in a URL, so letters and digits only
docker compose -f compose.yaml -f ../postgres/compose.yaml up -d
docker compose -f compose.yaml -f ../postgres/compose.yaml exec engine lpb revision
```

- **Name both files in every command.** A command that names `compose.yaml` alone recreates the engine on
  its SQLite file. `export COMPOSE_FILE=compose.yaml:../postgres/compose.yaml` names both for one shell.
- **It starts empty.** The engine creates its tables when it starts. Nothing is copied from a SQLite file.
- **The password is fixed when the volume is made.** Changing it in `.env` later locks the engine out:
  change it in PostgreSQL too (`ALTER ROLE lpb PASSWORD ...`).
- **Backup:** `lpb backup` is for SQLite. Use `pg_dump` and `pg_restore`, then `lpb events new-epoch`
  before the engine starts ([RELIABILITY.md](../../docs/RELIABILITY.md#backup-and-restore)). Keep the file in
  `secrets/`, which git and the image build leave out:

  ```sh
  docker compose -f compose.yaml -f ../postgres/compose.yaml exec -T postgres pg_dump -U lpb -Fc lpb > secrets/engine.dump
  ```
