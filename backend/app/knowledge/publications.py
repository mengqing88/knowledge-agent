"""Publication ledger. Effective dates are Shanghai civil dates, observation times are UTC."""
from datetime import timedelta, timezone

from sqlalchemy import inspect, select, update

from app.core.errors import DomainError
from app.core.models import (
    Paper,
    PaperVersion,
    ParseRevision,
    PolicyAudit,
    PolicyDraft,
    PolicyPublication,
    now,
)

LOCAL = timezone(timedelta(hours=8))


def today():
    return now().astimezone(LOCAL).date().isoformat()


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def installed(db):
    # Legacy migration acceptance still boots the service at 0022 and 0023.
    return inspect(db.connection()).has_table("policy_drafts")


def parse_for(db, version_id):
    return db.scalar(select(ParseRevision.id).where(
        ParseRevision.paper_version_id == version_id, ParseRevision.status == "ready"
    ).order_by(ParseRevision.created_at.desc(), ParseRevision.id.desc()).limit(1))


def latest(db, paper_id):
    return db.scalar(select(PolicyPublication).where(PolicyPublication.paper_id == paper_id)
                     .order_by(PolicyPublication.created_at.desc(), PolicyPublication.id.desc()).limit(1))


def record(db, version, previous, effective_on, action, actor=None, note="", key=None, parse_id=None):
    event = PolicyPublication(paper_id=version.paper_id, version_id=version.id, previous_id=previous,
                              parse_id=parse_id or parse_for(db, version.id), effective_on=effective_on,
                              action=action, actor_id=actor, note=note, request_key=key)
    db.add(event)
    db.flush()
    return event


def observe_existing(db, version):
    last = latest(db, version.paper_id)
    if not last or last.version_id != version.id:
        last = record(db, version, None, today(), "observed", note="旧库首次观测，之前的生效时间未知")
    return last


def switch(db, paper, version, previous, effective_on, action, actor=None, note="", key=None, parse_id=None):
    """Caller holds the paper lock. Never rewrite old snapshots or earlier publications."""
    if version.paper_id != paper.id or version.status != "ready" or paper.deleted:
        raise DomainError("目标版本不可用", 409)
    db.execute(update(PaperVersion).where(PaperVersion.paper_id == paper.id,
                                         PaperVersion.id != version.id).values(is_active=False))
    version.is_active = True
    event = record(db, version, previous, effective_on, action, actor, note, key, parse_id)
    from app.knowledge.policy_cache import queue_invalidation
    queue_invalidation(db, paper, event.id)
    db.add(PolicyAudit(corpus_id=paper.corpus_id))
    return event


def finish_index(db, paper, version, parse_id):
    if installed(db):
        proposal = db.scalar(select(PolicyDraft).where(PolicyDraft.version_id == version.id))
        if proposal:
            # Even a rejected or rolled-back version must never self-publish on reindex.
            if proposal.status != "published" or not version.is_active:
                version.is_active = False
                return
        last = latest(db, paper.id)
        if last and last.version_id != version.id and utc(version.created_at) <= utc(last.created_at):
            # An older reindex must not undo a later decision. Ordinary concurrent
            # ingests still compete by their original upload order.
            current = db.get(PaperVersion, last.version_id)
            if last.action in ("publish", "rollback") or utc(version.created_at) <= utc(current.created_at):
                version.is_active = False
                return
        other = db.scalar(select(PaperVersion).where(
            PaperVersion.paper_id == paper.id, PaperVersion.is_active.is_(True),
            PaperVersion.id != version.id, PaperVersion.status == "ready"))
        if other and utc(other.created_at) > utc(version.created_at) and not last:
            version.is_active = False
            return
        if other and not last:
            observe_existing(db, other)
        if last and last.version_id == version.id and version.is_active:
            if last.parse_id != parse_id:
                switch(db, paper, version, None, last.effective_on, "reindex", parse_id=parse_id)
            return
        switch(db, paper, version, other.id if other else None, today(), "upload",
               version.uploaded_by_id, parse_id=parse_id)
        return
    newest = db.scalar(select(PaperVersion.id).where(
        PaperVersion.paper_id == paper.id, PaperVersion.status == "ready").order_by(
        PaperVersion.created_at.desc(), PaperVersion.id.desc()).limit(1))
    if newest == version.id:
        db.execute(update(PaperVersion).where(PaperVersion.paper_id == paper.id,
                                             PaperVersion.id != version.id).values(is_active=False))
    version.is_active = newest == version.id


def timeline(db, corpus_id):
    return list(db.scalars(select(PolicyPublication).join(Paper).where(
        Paper.corpus_id == corpus_id, Paper.deleted.is_(False)).order_by(
        PolicyPublication.created_at, PolicyPublication.id)))


def at_date(events, day, known):
    chosen = {}
    for event in events:
        # A correction supersedes previous observations from its effective date.
        if event.effective_on <= day and utc(event.created_at) <= known:
            chosen[event.paper_id] = event
    return chosen
