"""Preserve launch origin without guessing the origin of historical runs."""
from alembic import op
import sqlalchemy as sa

revision = "20261214_01"
down_revision = "20261103_02"
branch_labels = depends_on = None


def upgrade():
    # The initial migration creates the current ORM schema on fresh installs.
    if not op.get_context().as_sql and any(
        c["name"] == "source" for c in sa.inspect(op.get_bind()).get_columns("runs")
    ):
        return
    op.add_column("runs", sa.Column("source", sa.Text(), nullable=False, server_default="unknown"))


def downgrade():
    op.drop_column("runs", "source")
