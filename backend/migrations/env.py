"""Alembic environment. Migrations run as app_owner, the only role that changes schema.

URL: ALEMBIC_DATABASE_URL if set (tests point it at citecheck_test), otherwise
MIGRATION_DATABASE_URL. Never app_rw.
"""

import asyncio
import os

from alembic import context
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine


def _url() -> str:
    url = os.environ.get("ALEMBIC_DATABASE_URL") or os.environ.get("MIGRATION_DATABASE_URL")
    if not url:
        raise RuntimeError("Set MIGRATION_DATABASE_URL (app_owner) to run migrations")
    if "://app_rw:" in url:
        raise RuntimeError("Refusing to migrate as app_rw; use the app_owner URL")
    return url


def _run(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=None, transaction_per_migration=True)
    with context.begin_transaction():
        context.run_migrations()


async def _main() -> None:
    engine = create_async_engine(_url())
    async with engine.connect() as connection:
        await connection.run_sync(_run)
    await engine.dispose()


if context.is_offline_mode():
    raise RuntimeError("Offline (SQL script) migrations are not supported")
asyncio.run(_main())
