"""Bitemporal publication history, isolated proposals and local policy inspections."""
from alembic import op
from app.core.models import (
    Paper,
    PaperVersion,
    ParseRevision,
    PolicyAudit,
    PolicyDraft,
    PolicyPublication,
    now,
    uid,
)
from app.knowledge.publications import today
from sqlalchemy import select

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade():
    # 0001 creates current metadata for fresh installations.
    for model in (PolicyPublication, PolicyDraft, PolicyAudit):
        model.__table__.create(op.get_bind(), checkfirst=True)
    db = op.get_bind()
    # Old databases did not record legal validity. Only claim what was observed at upgrade.
    seen = set()
    active = db.execute(select(Paper.corpus_id, Paper.id, PaperVersion.id)
                        .join(PaperVersion, PaperVersion.paper_id == Paper.id)
                        .where(Paper.deleted.is_(False), PaperVersion.status == "ready",
                               PaperVersion.is_active.is_(True),
                               ~Paper.id.in_(select(PolicyPublication.paper_id)))).all()
    for corpus_id, paper_id, version_id in active:
        parse_id = db.scalar(select(ParseRevision.id).where(
            ParseRevision.paper_version_id == version_id, ParseRevision.status == "ready")
            .order_by(ParseRevision.created_at.desc(), ParseRevision.id.desc()).limit(1))
        db.execute(PolicyPublication.__table__.insert().values(
            id=uid(), created_at=now(), paper_id=paper_id, version_id=version_id, parse_id=parse_id,
            action="observed", effective_on=today(), note="升级时首次观测，之前的生效时间未知"))
        seen.add(corpus_id)
    for cid in seen:
        db.execute(PolicyAudit.__table__.insert().values(id=uid(), created_at=now(), corpus_id=cid))


def downgrade():
    if op.get_bind().scalar(select(PolicyDraft.id).where(PolicyDraft.status != "published").limit(1)):
        raise RuntimeError("存在未发布的隔离草案，降级会丢失访问边界，请恢复升级前的备份。")
    for model in (PolicyAudit, PolicyDraft, PolicyPublication):
        model.__table__.drop(op.get_bind(), checkfirst=True)
