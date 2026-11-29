"""Add M3 tables without rewriting existing runtime rows."""
from alembic import op

from gala.storage.agent_models import metadata

revision = "0002_m3_agent"
down_revision = "0001_m2_runtime"
branch_labels = None
depends_on = None


def upgrade():
    metadata.create_all(op.get_bind(), checkfirst=False)


def downgrade():
    raise RuntimeError("Restore a verified backup instead of downgrading")
