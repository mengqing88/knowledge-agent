"""Store each account's personal chat model and encrypted credential."""
import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade():
    if not sa.inspect(op.get_bind()).has_table("personal_models"):
        op.create_table(
            "personal_models",
            sa.Column("user_id", sa.String(40), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("revision", sa.String(40), nullable=False),
            sa.Column("base_url", sa.String(512), nullable=False),
            sa.Column("model", sa.String(200), nullable=False),
            sa.Column("encrypted_key", sa.Text, nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False),
        )


def downgrade():
    op.drop_table("personal_models")
