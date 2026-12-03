"""Persist owner-scoped idempotency keys for snapshot creation."""
import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

INDEX = "ux_snapshots_owner_idempotency_key"


def upgrade():
    schema = sa.inspect(op.get_bind())
    columns = {column["name"] for column in schema.get_columns("snapshots")}
    if "idempotency_key" not in columns:
        op.add_column("snapshots", sa.Column("idempotency_key", sa.String(128), nullable=True))
    if "request_sha256" not in columns:
        op.add_column("snapshots", sa.Column("request_sha256", sa.String(64), nullable=True))
    if INDEX not in {index["name"] for index in schema.get_indexes("snapshots")}:
        op.create_index(INDEX, "snapshots", ["owner_id", "idempotency_key"], unique=True)


def downgrade():
    op.drop_index(INDEX, table_name="snapshots")
    op.drop_column("snapshots", "request_sha256")
    op.drop_column("snapshots", "idempotency_key")
