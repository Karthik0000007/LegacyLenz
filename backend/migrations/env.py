"""Run migrations against DATABASE_URL, or a connection supplied by the caller."""

import os

from alembic import context
from sqlalchemy import Connection, create_engine

from legacylens.core.models import Base


def migrate(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=Base.metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


supplied = context.config.attributes.get("connection")
if supplied is not None:
    migrate(supplied)
else:
    with create_engine(os.environ["DATABASE_URL"]).connect() as own_connection:
        migrate(own_connection)
