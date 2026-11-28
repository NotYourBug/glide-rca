"""Run migrations on the CLI's explicitly opened SQLite transaction."""
from alembic import context

from gala.storage.models import metadata

conn = context.config.attributes.get("connection")
if conn is None:
    raise RuntimeError("Use glide init --config to migrate the local database")
context.configure(connection=conn, target_metadata=metadata, transactional_ddl=True)
with context.begin_transaction():
    context.run_migrations()
