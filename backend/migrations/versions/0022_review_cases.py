"""Store confirmed feedback cases and human decisions on retests."""
import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("review_cases"):
        op.create_table(
            "review_cases",
            sa.Column("id", sa.String(40), primary_key=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("feedback_id", sa.String(40), sa.ForeignKey("review_records.id"), unique=True, nullable=False),
            sa.Column("answer_sha256", sa.String(64), nullable=False),
            sa.Column("snapshot_sha256", sa.String(64), nullable=False),
            sa.Column("standard", sa.JSON(), nullable=False),
        )
    if "review_case_id" not in {column["name"] for column in inspector.get_columns("question_runs")}:
        if bind.dialect.name == "sqlite":
            op.execute("ALTER TABLE question_runs ADD COLUMN review_case_id VARCHAR(40) "
                       "CONSTRAINT fk_question_runs_review_case REFERENCES review_cases (id)")
        else:
            op.add_column("question_runs", sa.Column("review_case_id", sa.String(40), nullable=True))
            op.create_foreign_key("fk_question_runs_review_case", "question_runs", "review_cases",
                                  ["review_case_id"], ["id"])
        op.create_index("ix_question_runs_review_case_id", "question_runs", ["review_case_id"])
    if not inspector.has_table("review_case_decisions"):
        op.create_table(
            "review_case_decisions",
            sa.Column("id", sa.String(40), primary_key=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("run_id", sa.String(40), sa.ForeignKey("question_runs.id"), unique=True, nullable=False),
            sa.Column("answer_sha256", sa.String(64), nullable=False),
            sa.Column("verdict", sa.String(24), nullable=False),
            sa.Column("reason", sa.Text(), nullable=False),
        )


def downgrade():
    op.drop_table("review_case_decisions")
    op.drop_index("ix_question_runs_review_case_id", table_name="question_runs")
    if op.get_bind().dialect.name == "sqlite":
        # Fresh databases may already have this table-level constraint from
        # revision 0001's metadata.create_all. Upgraded databases have an inline FK.
        schema = op.get_bind().exec_driver_sql(
            "SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = 'question_runs'"
        ).scalar_one()
        if "FOREIGNKEY(REVIEW_CASE_ID)" in "".join(schema.upper().split()):
            with op.batch_alter_table("question_runs", recreate="always") as batch:
                batch.drop_constraint("fk_question_runs_review_case", type_="foreignkey")
                batch.drop_column("review_case_id")
        else:
            op.execute("ALTER TABLE question_runs DROP COLUMN review_case_id")
    else:
        op.drop_constraint("fk_question_runs_review_case", "question_runs", type_="foreignkey")
        op.drop_column("question_runs", "review_case_id")
    op.drop_table("review_cases")
