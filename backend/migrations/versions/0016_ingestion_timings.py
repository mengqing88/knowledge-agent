"""Per-attempt ingestion phase timings for the metrics panel (task 54)."""
import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade():
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "ingestion_timings" in tables:
        return
    op.create_table(
        "ingestion_timings",
        sa.Column("id", sa.String(length=40), primary_key=True),
        sa.Column("paper_version_id", sa.String(length=40), sa.ForeignKey("paper_versions.id"),
                  nullable=False, index=True),
        sa.Column("corpus_id", sa.String(length=40), sa.ForeignKey("corpora.id"), nullable=False, index=True),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("queue_seconds", sa.Float(), nullable=True),
        sa.Column("parse_seconds", sa.Float(), nullable=True),
        sa.Column("chunk_seconds", sa.Float(), nullable=True),
        sa.Column("index_seconds", sa.Float(), nullable=True),
        sa.Column("total_seconds", sa.Float(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.UniqueConstraint("paper_version_id", "attempt", name="uq_ingestion_timings_version_attempt"),
    )


def downgrade():
    op.drop_table("ingestion_timings")
