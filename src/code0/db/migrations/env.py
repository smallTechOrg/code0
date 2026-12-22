"""Alembic environment: URL from ``sqlalchemy.url`` (set programmatically by tests) or
``CODE0_DATABASE_URL`` via settings."""

from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine, pool

from code0.config import as_process_role, get_settings
from code0.db.models import Base

config = context.config
target_metadata = Base.metadata


def _url() -> str:
    url = config.get_main_option("sqlalchemy.url")
    if url:
        return url
    with as_process_role("migrate"):  # the migrate job gets no CODE0_SESSION_SECRET
        return get_settings().database_url


def run_migrations_offline() -> None:
    context.configure(url=_url(), target_metadata=target_metadata, literal_binds=True,
                      compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
