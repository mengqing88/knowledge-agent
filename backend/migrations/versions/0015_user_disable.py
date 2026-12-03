"""Account lifecycle: disable and password reset for trial accounts (task 40)."""
import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade():
    schema = sa.inspect(op.get_bind())
    columns = {column["name"] for column in schema.get_columns("users")}
    if "disabled" not in columns:
        op.add_column("users", sa.Column("disabled", sa.Boolean(), nullable=False,
                                         server_default=sa.false()))


def downgrade():
    op.drop_column("users", "disabled")
