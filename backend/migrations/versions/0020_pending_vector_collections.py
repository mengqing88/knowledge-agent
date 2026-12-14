"""Track Milvus collections created before an ingestion commit."""
import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

TABLE = "pending_vector_collections"
INDEX = "ix_pending_vector_collections_cleanup"


def upgrade():
    if not sa.inspect(op.get_bind()).has_table(TABLE):
        op.create_table(
            TABLE,
            sa.Column("index_revision_id", sa.String(40), primary_key=True),
            sa.Column("collection", sa.String(120), nullable=False),
            sa.Column("target_sha256", sa.String(64), nullable=False),
            sa.Column("cleanup_after", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index(INDEX, TABLE, ["target_sha256", "cleanup_after"])


def downgrade():
    # An unresolved entry can be the only remaining record of its Milvus collection.
    if op.get_bind().execute(sa.text(f"SELECT 1 FROM {TABLE} LIMIT 1")).scalar():
        raise RuntimeError("请先检查待回收的 Milvus 集合，再降级")
    op.drop_table(TABLE)
