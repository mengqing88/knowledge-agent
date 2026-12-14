"""Store near-match evidence and user-confirmable memory suggestions."""
import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade():
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("answer_revisions")}
    if "reference_evidence" not in columns:
        op.add_column("answer_revisions", sa.Column("reference_evidence", sa.JSON(),
                                                     nullable=False, server_default="[]"))
    if "memory_suggestions" not in columns:
        op.add_column("answer_revisions", sa.Column("memory_suggestions", sa.JSON(),
                                                     nullable=False, server_default="[]"))


def downgrade():
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("answer_revisions")}
    if "memory_suggestions" in columns:
        op.drop_column("answer_revisions", "memory_suggestions")
    if "reference_evidence" in columns:
        op.drop_column("answer_revisions", "reference_evidence")
