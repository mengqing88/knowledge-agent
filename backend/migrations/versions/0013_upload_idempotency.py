"""Persist uploader-scoped idempotency keys for document uploads."""
import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

INDEX = "ux_paper_versions_upload_owner_key"


def upgrade():
    schema = sa.inspect(op.get_bind())
    columns = {column["name"] for column in schema.get_columns("paper_versions")}
    if "uploaded_by_id" not in columns:
        op.add_column("paper_versions", sa.Column("uploaded_by_id", sa.String(100), nullable=True))
    if "idempotency_key" not in columns:
        op.add_column("paper_versions", sa.Column("idempotency_key", sa.String(128), nullable=True))
    if "upload_request_sha256" not in columns:
        op.add_column("paper_versions", sa.Column("upload_request_sha256", sa.String(64), nullable=True))
    if INDEX not in {index["name"] for index in schema.get_indexes("paper_versions")}:
        op.create_index(INDEX, "paper_versions", ["uploaded_by_id", "idempotency_key"], unique=True)


def downgrade():
    op.drop_index(INDEX, table_name="paper_versions")
    op.drop_column("paper_versions", "upload_request_sha256")
    op.drop_column("paper_versions", "idempotency_key")
    op.drop_column("paper_versions", "uploaded_by_id")
