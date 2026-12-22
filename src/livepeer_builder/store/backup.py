"""Backup and restore for the SQLite store (docs/RELIABILITY.md#backup-and-restore).

SQLite uses the online backup API, so a backup is consistent even while the engine runs. Restore
writes a verified backup over the live database and must run with the engine stopped. PostgreSQL
deployments use pg_dump/pg_restore; these commands refuse non-SQLite URLs with that guidance.
"""

import asyncio
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from sqlalchemy.engine import make_url

from livepeer_builder.errors import InvalidRequest, UnsupportedForBackend
from livepeer_builder.store.migrate import head_revision, known
from livepeer_builder.store.schema import VERSION_TABLE, event_log


def sqlite_path(database_url: str) -> Path:
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite":
        raise UnsupportedForBackend(
            "backup/restore here is SQLite-only; use pg_dump and pg_restore for PostgreSQL"
        )
    if url.database in (None, "", ":memory:"):
        raise UnsupportedForBackend("an in-memory database cannot be backed up")
    return Path(url.database)


async def backup(database_url: str, destination: Path) -> Path:
    source = sqlite_path(database_url)
    if not source.exists():
        raise InvalidRequest(f"database {source} does not exist")
    await asyncio.to_thread(_copy, source, destination)
    await asyncio.to_thread(verify, destination)
    return destination


async def restore(database_url: str, backup_file: Path) -> None:
    """Replace the database with a verified backup. Stop the engine first.

    The restored event log is behind its readers, so it gets a new epoch and they resync (ISS-46). The epoch
    is set on a staging copy, which is then installed in one backup step: a restore that stops between the
    two leaves the live database as it was, and never the backup under the old epoch, whose readers would
    skip new events (review of #106)."""
    target = sqlite_path(database_url)
    revision = await asyncio.to_thread(verify, backup_file)
    if not known(revision):  # restored, no engine of this release would start on it
        raise InvalidRequest(
            f"{backup_file} is at schema revision {revision}, which this package (at {head_revision()}) does "
            "not know: another release made it. Restore it with that release. The database was not changed"
        )
    await asyncio.to_thread(_install, backup_file, target)


def verify(path: Path) -> str:
    """Integrity-check a database file and return its schema revision."""
    if not path.exists():
        raise InvalidRequest(f"{path} does not exist")
    try:
        return _verify(path)
    except sqlite3.DatabaseError as exc:  # not a SQLite database at all (e.g. a truncated copy)
        raise InvalidRequest(f"{path} is not a readable SQLite database: {exc}") from exc


def _verify(path: Path) -> str:
    with closing(sqlite3.connect(path)) as conn:
        status = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if status != "ok":
            raise InvalidRequest(f"{path} failed integrity_check: {status}")
        try:
            row = conn.execute(f"SELECT version_num FROM {VERSION_TABLE}").fetchone()  # noqa: S608 - constant
        except sqlite3.OperationalError as exc:
            raise InvalidRequest(f"{path} is not a livepeer-builder database") from exc
    if row is None:
        raise InvalidRequest(f"{path} has no schema revision")
    return str(row[0])


def _install(backup_file: Path, target: Path) -> None:
    """The staging copy is in a folder of its own beside the target, which only the owner can enter: SQLite
    makes a new file with the process's umask, and the snapshot holds the whole database (review of #332)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    # mode 0700; a short name of its own, since the database's may already be as long as a name can be
    private = Path(tempfile.mkdtemp(prefix=".lpb-restore-", dir=target.parent))
    staging = private / target.name
    try:
        _copy(backup_file, staging)
        _new_epoch(staging)
        _copy(staging, target)  # one backup step: SQLite writes it to the target as one transaction
    finally:
        shutil.rmtree(private, ignore_errors=True)


def _copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Each connection is closed, not only committed: an open one keeps the file on Windows (review of #332).
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(destination)) as dst:
        src.backup(dst)


def _new_epoch(path: Path) -> None:
    with closing(sqlite3.connect(path)) as conn, conn:  # committed, then closed
        conn.execute(f"UPDATE {event_log.name} SET epoch = ?", (str(uuid4()),))  # noqa: S608 - constant
