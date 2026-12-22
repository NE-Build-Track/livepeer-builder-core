"""Alembic migrations shipped inside the package, run on the engine's own connection.

``lpb migrate`` and ``SqlStore.connect(migrate=True)`` both land here. The migrations directory is
package data, so installed wheels migrate exactly like a source checkout (the livepeer-core
prototype lost its migrations when installed; tests/store/test_packaging.py guards this).

The first revision is ``0100``, the whole schema, and a database starts there, empty. One whose revision
this package does not know is refused as it is: it is neither upgraded nor changed. There is no downgrade.
"""

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy.engine import URL, Connection
from sqlalchemy.ext.asyncio import AsyncEngine

from livepeer_builder.errors import InvalidRequest
from livepeer_builder.store.schema import VERSION_TABLE

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def alembic_config(connection: Connection | None = None) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    config.attributes["connection"] = connection
    return config


def head_revision() -> str:
    head = ScriptDirectory.from_config(alembic_config()).get_current_head()
    if head is None:
        raise RuntimeError(f"no migrations found in {MIGRATIONS_DIR}")
    return head


def database_name(url: URL) -> str:
    """A database for a message: its URL with the password hidden and no query options, which can carry a
    password of their own (``?password=``, review of #106)."""
    return url.set(query={}).render_as_string(hide_password=True)


def schema_mismatch(database_revision: str | None, database: str) -> str | None:
    """Why ``database`` cannot run with this package, or None when its schema is at this package's head.

    The message names the database that was checked: ``lpb migrate`` migrates ``LPB_DATABASE_URL``, and a
    supplied store may be another one. It says to migrate only when that can work: a revision this
    package does not know was made by another release, and ``lpb migrate`` from here cannot change it."""
    package = head_revision()
    if database_revision == package:
        return None
    here = f"the database {database} is at schema revision {database_revision or 'none'}"
    if database_revision is not None and not known(database_revision):
        return (
            f"{here}, which this package (at {package}) does not know: another release made it. It was not "
            "changed, and this package cannot upgrade it. Point LPB_DATABASE_URL at an empty database, or "
            "run the release that made this one. A database from before v0.4.3 is never upgraded"
        )
    return (
        f"{here} and this package needs {package}: run `lpb migrate` with this package, with "
        "LPB_DATABASE_URL pointing at that database"
    )


def known(revision: str) -> bool:
    try:
        return ScriptDirectory.from_config(alembic_config()).get_revision(revision) is not None
    except CommandError:
        return False


async def upgrade(engine: AsyncEngine, revision: str = "head") -> None:
    """Migrate the database. ``InvalidRequest``, with nothing changed, for one another release made."""
    async with engine.begin() as conn:
        await conn.run_sync(_upgrade, revision)


async def require_head(engine: AsyncEngine) -> str:
    """The database's revision, which is this package's: ``InvalidRequest`` for any other."""
    found = await current_revision(engine)
    mismatch = schema_mismatch(found, database_name(engine.url))
    if mismatch is not None:
        raise InvalidRequest(mismatch)
    return head_revision()


async def current_revision(engine: AsyncEngine) -> str | None:
    async with engine.connect() as conn:
        return await conn.run_sync(_current)


def _upgrade(connection: Connection, revision: str) -> None:
    found = _current(connection)
    if found is not None and not known(found):
        raise InvalidRequest(schema_mismatch(found, database_name(connection.engine.url)))
    command.upgrade(alembic_config(connection), revision)


def _current(connection: Connection) -> str | None:
    return MigrationContext.configure(
        connection, opts={"version_table": VERSION_TABLE}
    ).get_current_revision()
