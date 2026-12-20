"""The database a schema message names shows no credential (review of #106)."""

from sqlalchemy.ext.asyncio import create_async_engine

from livepeer_builder.store.maintenance import SqlMaintenance


async def test_the_named_database_hides_the_password_and_every_query_option() -> None:
    """PostgreSQL takes a password as a query option too, and ``hide_password`` masks only the URL's own."""
    engine = create_async_engine(
        "postgresql+asyncpg://lpb:urlpass@db:5432/lpb?password=querypass&sslmode=require"
    )
    try:
        named = SqlMaintenance(engine).database
    finally:
        await engine.dispose()
    assert "urlpass" not in named and "querypass" not in named and "?" not in named
    assert named == "postgresql+asyncpg://lpb:***@db:5432/lpb"
