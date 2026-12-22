"""#115: ``lpb_actors.secret_ref`` is unbounded text, on SQLite and PostgreSQL.

SQLite ignores a column's length and PostgreSQL enforces it. The actor row is written after the provider key
is funded, so a length would leave a funded allocation with no record when a supplied secret store's
reference is longer (a vault path). A reference is opaque text of any length.
"""

from collections.abc import AsyncIterator

import pytest
from sqlalchemy import Text, insert, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from livepeer_builder.contracts import ActorAllocation, SecretRef
from livepeer_builder.store import SqlStore, current_revision, head_revision
from livepeer_builder.store import schema as t
from livepeer_builder.testing import FixedClock

LONG = "vault:kv/data/livepeer/" + "p" * 5000


@pytest.fixture
async def sql(database_url: str) -> AsyncIterator[SqlStore]:
    store = await SqlStore.connect(database_url)
    yield store
    await store.close()


def actor(
    clock: FixedClock, actor_id: str = "alice", allocation_id: str = "a1", ref: str = "db:1"
) -> ActorAllocation:
    return ActorAllocation(
        tenant_id="default", actor_id=actor_id, grant_id="g", allocation_id=allocation_id,
        api_key_id="k1", secret_ref=SecretRef(ref=ref), currency="USD", status="active",
        created_at=clock.now(), updated_at=clock.now(), label="Alice",
    )  # fmt: skip


async def secret_ref_length(engine: AsyncEngine) -> int | None:
    """The declared length of the column in the database itself; ``None`` is unbounded."""
    async with engine.connect() as conn:
        columns = await conn.run_sync(lambda sync: inspect(sync).get_columns("lpb_actors"))
    [column] = [column for column in columns if column["name"] == "secret_ref"]
    return getattr(column["type"], "length", None)


def test_the_schema_declares_the_reference_as_unbounded_text() -> None:
    column = t.actors.c.secret_ref
    assert isinstance(column.type, Text) and column.type.length is None and column.nullable is False


async def test_the_migrated_column_has_no_length(sql: SqlStore) -> None:
    assert await current_revision(sql.engine) == head_revision()
    assert await secret_ref_length(sql.engine) is None


async def test_an_actor_keeps_a_secret_reference_of_any_length(sql: SqlStore, clock: FixedClock) -> None:
    """On PostgreSQL this write was refused: "value too long for type character varying(200)"."""
    saved = actor(clock, ref=LONG)
    await sql.save_actor(saved)
    assert await sql.get_actor("default", "alice") == saved
    rotated = await sql.set_actor_key(
        "default", "alice", "a1", "k2", SecretRef(ref=LONG + "/v2"), clock.now(), only_from="k1"
    )
    assert rotated is not None and rotated.secret_ref.ref == LONG + "/v2"
    assert await sql.list_actors("default") == [rotated]


async def test_an_allocation_belongs_to_one_actor_and_a_label_defaults(
    sql: SqlStore, clock: FixedClock
) -> None:
    saved = actor(clock)
    await sql.save_actor(saved)
    with pytest.raises(IntegrityError):
        await sql.save_actor(actor(clock, actor_id="bob", allocation_id="a1"))
    values = saved.model_dump(exclude={"secret_ref", "label"}) | {"secret_ref": saved.secret_ref.ref}
    async with sql.engine.begin() as conn:
        await conn.execute(insert(t.actors).values(values | {"actor_id": "carol", "allocation_id": "a3"}))
        label = await conn.execute(select(t.actors.c.label).where(t.actors.c.actor_id == "carol"))
        assert label.scalar_one() == ""
