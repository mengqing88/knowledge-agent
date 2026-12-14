"""Durable cache invalidation and reviewed dispatch decisions."""
from alembic import op
from app.core.models import PolicyOutbox, RoutingDecision

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade():
    for model in (PolicyOutbox, RoutingDecision):
        model.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    for model in (RoutingDecision, PolicyOutbox):
        model.__table__.drop(op.get_bind(), checkfirst=True)
