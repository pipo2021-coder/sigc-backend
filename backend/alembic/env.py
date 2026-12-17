import asyncio

from sqlalchemy.ext.asyncio import create_async_engine

from alembic import context
from app.core.config import settings
from app.models import Base

target_metadata = Base.metadata


def _include(obj, name, type_, reflected, compare_to):
    # PostGIS ships its own tables (spatial_ref_sys, tiger/topology); never manage them.
    return not (type_ == "table" and reflected and compare_to is None)


def _run(connection):
    context.configure(
        connection=connection, target_metadata=target_metadata, include_object=_include
    )
    with context.begin_transaction():
        context.run_migrations()


async def _run_online():
    engine = create_async_engine(settings.database_url)
    async with engine.connect() as connection:
        await connection.run_sync(_run)
    await engine.dispose()


asyncio.run(_run_online())
