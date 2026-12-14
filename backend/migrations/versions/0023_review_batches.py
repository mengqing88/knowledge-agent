"""Persist personal review batches, attempts and assistant usage."""
import sqlalchemy as sa
from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None

def identity_columns():
    return (sa.Column("id", sa.String(40), primary_key=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("review_batches"):
        op.create_table("review_batches", *identity_columns(),
                        sa.Column("owner_id", sa.String(40), sa.ForeignKey("users.id"), nullable=False),
                        sa.Column("idempotency_key", sa.String(128), nullable=False),
                        sa.Column("request_sha256", sa.String(64), nullable=False),
                        sa.Column("comparison", sa.Boolean(), nullable=False),
                        sa.Column("manifest", sa.JSON(), nullable=False), sa.UniqueConstraint("owner_id", "idempotency_key"))
        op.create_index("ix_review_batches_owner_id", "review_batches", ["owner_id"])
    if not inspector.has_table("review_batch_attempts"):
        op.create_table("review_batch_attempts", *identity_columns(),
                        sa.Column("batch_id", sa.String(40), sa.ForeignKey("review_batches.id"), nullable=False),
                        sa.Column("position", sa.Integer(), nullable=False),
                        sa.Column("number", sa.Integer(), nullable=False),
                        sa.Column("retry_key", sa.String(128)),
                        sa.Column("run_id", sa.String(40), sa.ForeignKey("question_runs.id"), unique=True),
                        sa.Column("status", sa.String(24), nullable=False), sa.Column("error", sa.Text()),
                        sa.UniqueConstraint("batch_id", "position", "number"))
        op.create_index("ix_review_batch_attempts_batch_id", "review_batch_attempts", ["batch_id"])
        op.create_index("ix_review_batch_attempts_status", "review_batch_attempts", ["status"])
    if not inspector.has_table("review_assist_calls"):
        op.create_table("review_assist_calls", *identity_columns(),
                        sa.Column("feedback_id", sa.String(40), sa.ForeignKey("review_records.id"), nullable=False),
                        sa.Column("run_id", sa.String(40), sa.ForeignKey("question_runs.id")),
                        sa.Column("role", sa.String(40), nullable=False),
                        sa.Column("model", sa.String(200), nullable=False),
                        sa.Column("status", sa.String(24), nullable=False), sa.Column("usage", sa.JSON(), nullable=False))
        op.create_index("ix_review_assist_calls_feedback_id", "review_assist_calls", ["feedback_id"])
        op.create_index("ix_review_assist_calls_run_id", "review_assist_calls", ["run_id"])


def downgrade():
    for name in ("review_assist_calls", "review_batch_attempts", "review_batches"):
        op.drop_table(name)
