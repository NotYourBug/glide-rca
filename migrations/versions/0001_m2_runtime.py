"""Initial M2 schema."""
from alembic import op

from gala.storage.models import metadata, worker_state

revision = "0001_m2_runtime"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    # Keep this baseline metadata frozen when introducing a future schema revision.
    metadata.create_all(op.get_bind(), checkfirst=False)
    op.get_bind().execute(worker_state.insert().values(slot=1, token=0, lease_expires_ms=0, heartbeat_ms=0))


def downgrade():
    raise RuntimeError("Restore a verified backup instead of downgrading")
