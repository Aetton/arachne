"""Global and per-user defaults for interactive scenario forms."""
from alembic import op
import sqlalchemy as sa

revision = "20261215_01"
down_revision = "20261214_01"
branch_labels = depends_on = None


def create_missing(name, *columns):
    if op.get_context().as_sql or not sa.inspect(op.get_bind()).has_table(name):
        op.create_table(name, *columns)


def upgrade():
    create_missing(
        "parameter_defaults",
        sa.Column("key", sa.String(96), primary_key=True),
        sa.Column("value", sa.String(1024), nullable=False),
    )
    create_missing(
        "user_parameter_defaults",
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("key", sa.String(96), sa.ForeignKey("parameter_defaults.key", ondelete="CASCADE"), primary_key=True),
        sa.Column("value", sa.String(1024), nullable=False),
    )


def downgrade():
    op.drop_table("user_parameter_defaults")
    op.drop_table("parameter_defaults")
