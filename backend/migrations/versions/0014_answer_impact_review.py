"""Persist reviewer decisions on published answers whose documents changed."""
import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

TABLE = "answer_impact_reviews"


def upgrade():
    schema = sa.inspect(op.get_bind())
    if TABLE in schema.get_table_names():
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("corpus_id", sa.String(40), sa.ForeignKey("corpora.id", ondelete="CASCADE"), nullable=False),
        sa.Column("answer_id", sa.String(40), sa.ForeignKey("answer_revisions.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("run_id", sa.String(40), sa.ForeignKey("question_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("paper_id", sa.String(40), sa.ForeignKey("papers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("snapshot_version_id", sa.String(40), nullable=False),
        sa.Column("snapshot_sha256", sa.String(64), nullable=False),
        sa.Column("detected_version_id", sa.String(40), nullable=True),
        sa.Column("detected_sha256", sa.String(64), nullable=True),
        sa.Column("reason", sa.String(32), nullable=False),
        sa.Column("impact_sha256", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("reviewer_id", sa.String(40), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("answer_id", "paper_id", name="ux_answer_impact_reviews_answer_paper"),
    )
    op.create_index("ix_answer_impact_reviews_corpus_id", TABLE, ["corpus_id"])
    op.create_index("ix_answer_impact_reviews_answer_id", TABLE, ["answer_id"])
    op.create_index("ix_answer_impact_reviews_run_id", TABLE, ["run_id"])
    op.create_index("ix_answer_impact_reviews_paper_id", TABLE, ["paper_id"])


def downgrade():
    op.drop_index("ix_answer_impact_reviews_paper_id", table_name=TABLE)
    op.drop_index("ix_answer_impact_reviews_run_id", table_name=TABLE)
    op.drop_index("ix_answer_impact_reviews_answer_id", table_name=TABLE)
    op.drop_index("ix_answer_impact_reviews_corpus_id", table_name=TABLE)
    op.drop_table(TABLE)
