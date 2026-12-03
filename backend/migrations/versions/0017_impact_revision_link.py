"""Link a review decision to the revision run launched from it (task 50)."""
import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade():
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(
        "answer_impact_reviews")}
    additions = [
        ("revision_run_id", sa.Column("revision_run_id", sa.String(length=40),
                                      sa.ForeignKey("question_runs.id"), nullable=True)),
        ("revision_initiator_id", sa.Column("revision_initiator_id", sa.String(length=40),
                                            sa.ForeignKey("users.id"), nullable=True)),
        ("revision_impact_sha256", sa.Column("revision_impact_sha256", sa.String(length=64), nullable=True)),
        ("revision_snapshot_id", sa.Column("revision_snapshot_id", sa.String(length=40), nullable=True)),
        ("revision_created_at", sa.Column("revision_created_at", sa.DateTime(timezone=True), nullable=True)),
    ]
    for name, column in additions:
        if name not in columns:
            op.add_column("answer_impact_reviews", column)
    if "ix_answer_impact_reviews_revision_run_id" not in {
            index["name"] for index in sa.inspect(op.get_bind()).get_indexes("answer_impact_reviews")}:
        op.create_index("ix_answer_impact_reviews_revision_run_id", "answer_impact_reviews",
                        ["revision_run_id"])


def downgrade():
    op.drop_index("ix_answer_impact_reviews_revision_run_id", table_name="answer_impact_reviews")
    for name in ("revision_created_at", "revision_snapshot_id", "revision_impact_sha256",
                 "revision_initiator_id", "revision_run_id"):
        op.drop_column("answer_impact_reviews", name)
