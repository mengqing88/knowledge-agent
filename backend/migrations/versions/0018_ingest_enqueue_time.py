"""Track when each ingestion attempt becomes eligible to run."""
import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade():
    columns = sa.inspect(op.get_bind()).get_columns("paper_versions")
    if not any(column["name"] == "queued_at" for column in columns):
        op.add_column("paper_versions", sa.Column("queued_at", sa.DateTime(timezone=True), nullable=True))
    # Earlier rows compared monotonic seconds with a wall-clock timestamp.
    timings = sa.table("ingestion_timings", sa.column("queue_seconds", sa.Float()))
    op.execute(timings.update().where(timings.c.queue_seconds == 0).values(queue_seconds=None))


def downgrade():
    op.drop_column("paper_versions", "queued_at")
