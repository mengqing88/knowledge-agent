"""Read-only evidence graph, historical views, isolated replay and local inspection."""
import logging
import sqlite3
from collections import Counter, defaultdict

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from app.agents.governance import digest
from app.agents.policy_change import clauses, unrelated_edit
from app.agents.policy_constraints import check
from app.agents.policy_lab import extract, investigate, query
from app.core.errors import DomainError
from app.core.models import (
    AnswerClaim,
    AnswerRevision,
    ClaimEvidence,
    EvidenceSpan,
    Paper,
    PaperVersion,
    ParseRevision,
    PolicyAudit,
    PolicyDraft,
    QuestionRun,
    Snapshot,
    SourceBlock,
    now,
)
from app.knowledge.impact import classify_citation_change, published_answers
from app.knowledge.publications import at_date, installed, parse_for, timeline, today, utc


def documents(db, corpus_id, *, events=None, draft=None):
    """Build a virtual manifest without altering the live retrieval context."""
    stmt = select(Paper, PaperVersion).join(PaperVersion, PaperVersion.paper_id == Paper.id).where(
        Paper.corpus_id == corpus_id, Paper.deleted.is_(False), PaperVersion.status == "ready")
    if events is not None:
        stmt = stmt.where(PaperVersion.id.in_([e.version_id for e in events.values()]))
    elif draft:
        stmt = stmt.where((PaperVersion.is_active.is_(True) & (PaperVersion.paper_id != draft.paper_id))
                          | (PaperVersion.id == draft.id))
    else:
        stmt = stmt.where(PaperVersion.is_active.is_(True))
    result = []
    for p, v in db.execute(stmt.order_by(Paper.id)):
        parse = events[p.id].parse_id if events is not None else parse_for(db, v.id)
        if not parse:
            continue
        result.append(dict(id=v.id, paper_id=p.id, title=p.title, sha256=v.sha256, parse=parse, blocks=[]))
    by_parse = {d["parse"]: d for d in result}
    if by_parse:
        for b in db.scalars(select(SourceBlock).where(SourceBlock.parse_revision_id.in_(by_parse.keys()))
                            .order_by(SourceBlock.page_index, SourceBlock.block_index, SourceBlock.id)):
            by_parse[b.parse_revision_id]["blocks"].append(
                dict(id=b.id, text=b.text, page=b.page_index + 1, section=b.section))
    return result


def manifest(docs):
    return [{k: v for k, v in d.items() if k != "blocks"} for d in docs]


def evidence_graph(db, corpus_id):
    """Only completed shared answers, with links tied to the actual run and its manifest."""
    stmt = (select(Paper, PaperVersion, SourceBlock, EvidenceSpan, AnswerClaim, QuestionRun, Snapshot)
            .select_from(AnswerClaim).join(AnswerRevision, AnswerRevision.id == AnswerClaim.answer_id)
            .join(QuestionRun, QuestionRun.id == AnswerRevision.run_id)
            .join(Snapshot, Snapshot.id == QuestionRun.snapshot_id)
            .join(ClaimEvidence, ClaimEvidence.claim_id == AnswerClaim.id)
            .join(EvidenceSpan, EvidenceSpan.id == ClaimEvidence.evidence_id)
            .join(SourceBlock, SourceBlock.id == EvidenceSpan.block_id)
            .join(ParseRevision, ParseRevision.id == SourceBlock.parse_revision_id)
            .join(PaperVersion, PaperVersion.id == ParseRevision.paper_version_id)
            .join(Paper, Paper.id == PaperVersion.paper_id)
            .where(Snapshot.corpus_id == corpus_id, Paper.corpus_id == corpus_id, Paper.deleted.is_(False),
                   QuestionRun.status == "completed", QuestionRun.review_case_id.is_(None),
                   ClaimEvidence.relation == "supports", EvidenceSpan.run_id == QuestionRun.id)
            .order_by(Paper.id, SourceBlock.id, AnswerClaim.id, EvidenceSpan.id))
    edges = []
    for paper, version, block, span, claim, run, snap in db.execute(stmt):
        if not any(m["parse_revision_id"] == block.parse_revision_id and m["paper_version_id"] == version.id
                   for m in snap.manifest):
            continue
        edges.append(dict(title=paper.title, paper_id=paper.id, version_id=version.id, block_id=block.id,
                          quote=span.quote, page=block.page_index+1, claim=claim.text, claim_id=claim.id,
                          answer_id=claim.answer_id, question=run.question, run_id=run.id,
                          current=version.is_active))
    return edges


def history(db, corpus_id, day, known, question):
    events = timeline(db, corpus_id)
    selected = at_date(events, day, known)
    docs = documents(db, corpus_id, events=selected)
    data = query(extract(docs), question, day)
    if data["status"] == "missing":
        # Excerpts remain unverified. Never substitute today's document for an unknown past.
        import re
        words = re.findall(r"[\w一-鿿]+", question)
        grams = {w[i:i+2] for w in words for i in range(len(w)-1)}
        hits = [(sum(t in b["text"] for t in grams), d, b) for d in docs for b in d["blocks"]]
        data["excerpts"] = [dict(title=d["title"], page=b["page"], quote=b["text"][:600],
                                 block_id=b["id"], version_id=d["id"]) for score, d, b in
                            sorted(hits, key=lambda hit: -hit[0])[:5] if score]
    return dict(day=day, known_at=known.isoformat(), answer=data, manifest=manifest(docs))


def inspect_corpus(db, corpus_id, docs, day, *, draft=False):
    rows = extract(docs)
    report = investigate(rows, day)
    published = published_answers(db, corpus_id)
    unresolved = Counter(run.question for run, ans in published if ans.evidence_status != "supported")
    report["unanswered"] = [{"question": q, "count": n} for q, n in unresolved.most_common(20)]
    active = {d["paper_id"]: d for d in docs}
    # Follow the reverse citation edges, without including a user's private retests.
    outdated = {}
    for edge in evidence_graph(db, corpus_id):
        doc = active.get(edge["paper_id"])
        if not doc or edge["version_id"] == doc["id"]:
            continue
        if classify_citation_change([edge["quote"]], [b["text"] for b in doc["blocks"]]) == "quote_changed":
            outdated[edge["answer_id"], edge["block_id"]] = dict(
                question=edge["question"], title=edge["title"], quote=edge["quote"], answer_id=edge["answer_id"])
    report["stale_quotes"] = list(outdated.values())
    report["manifest"] = manifest(docs)
    if not draft:
        report["ci"] = check(docs, day, report)
    report["fingerprint"] = digest(report)
    return report


def preview(db, corpus_id, version, proposal):
    live = documents(db, corpus_id)
    future = documents(db, corpus_id, draft=version)
    candidate = next((d for d in future if d["id"] == version.id), None)
    if not candidate or not candidate["blocks"]:
        raise DomainError("草案尚未完成解析和索引", 409)
    day = proposal.effective_on
    report = inspect_corpus(db, corpus_id, future, day, draft=True)
    report["base"] = manifest(live)
    before, after = extract(live), extract(future)
    by_answer = defaultdict(list)
    for edge in evidence_graph(db, corpus_id):
        if edge["paper_id"] == version.paper_id:
            by_answer[edge["answer_id"]].append(edge)
    texts = [b["text"] for b in candidate["blocks"]]
    prior = [b["text"] for d in live if d["paper_id"] == version.paper_id for b in d["blocks"]]
    edited = set(clauses(texts)) != set(clauses(prior))
    changes = []
    published = published_answers(db, corpus_id)
    for run, answer in published:
        edges = by_answer.get(answer.id, [])
        old = query(before, run.question, day)
        new = query(after, run.question, day)
        # Ignore irrelevant evidence relocation when neither the cited paper nor the outcome changes.
        if not edges and (old["message"], old["status"]) == (new["message"], new["status"]):
            continue
        quotes = [e["quote"] for e in edges]
        citation = classify_citation_change(quotes, texts)
        if new["status"] == "conflict":
            state = "conflict"
        elif new["status"] != "supported":
            state = "verify"
        elif old["message"] != new["message"]:
            state = "changed"
        else:
            # The same parsed amount does not rule out a new, unparsed condition.
            uncertain = edited and not unrelated_edit(run.question, quotes, texts, prior)
            state = "verify" if citation != "document_updated" or uncertain else "same"
        changes.append(dict(answer_id=answer.id, question=run.question, status=state, citation=citation,
                            previous=[e["claim"] for e in edges], before=old, after=new))
    report.update(scanned=len(published), changes=changes, counts=dict(Counter(c["status"] for c in changes)))
    report["ci"] = check(future, day, report)
    report["fingerprint"] = digest([proposal.id, proposal.base_event, report])
    return report


def run_inspection(db, task):
    docs = documents(db, task.corpus_id)
    report = inspect_corpus(db, task.corpus_id, docs, today())
    previous = db.scalar(select(PolicyAudit).where(PolicyAudit.corpus_id == task.corpus_id,
        PolicyAudit.status == "completed").order_by(PolicyAudit.created_at.desc()).limit(1))
    if previous:
        old = {p["question"]: p["answer"] for p in previous.report["probes"]}
        for probe in report["probes"]:
            if probe["question"] in old:
                probe["previous"] = old[probe["question"]]
        if previous.report["manifest"] == report["manifest"] and previous.report["day"] == report["day"]:
            task.decisions = previous.decisions.copy()
    # Assign after all queries: an autoflush followed by a nested JSON edit
    # would silently lose the comparison when a new session loads the report.
    task.report = report
    task.status = "completed"
    return task


def _sqlite_busy(exc):
    return (isinstance(exc, OperationalError) and isinstance(exc.orig, sqlite3.Error) and
            getattr(exc.orig, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))


def idle_inspection(sessions):
    """No remote calls. Run on spare worker cycles only; newer events supersede queued scans."""
    try:
        return _inspect_one(sessions)
    except OperationalError as exc:
        # A transient SQLite writer must not stop the local worker. The outer
        # transaction rolls back the claim, leaving this scan for the next tick.
        if _sqlite_busy(exc):
            logging.getLogger(__name__).warning("巡检暂遇数据库写入冲突，将自动重试")
            return False
        raise


def _inspect_one(sessions):
    from app.jobs.capacity import pending_jobs
    with sessions.begin() as db:
        if not installed(db):
            return False
        entry = db.scalar(select(PolicyAudit).where(PolicyAudit.status == "queued")
                          .order_by(PolicyAudit.created_at).limit(1))
        if not entry:
            return False
        if pending_jobs(db):
            return False
        tasks = list(db.scalars(select(PolicyAudit).where(PolicyAudit.status == "queued",
                                  PolicyAudit.corpus_id == entry.corpus_id).order_by(
                                      PolicyAudit.created_at.desc()).with_for_update(skip_locked=True)))
        if not tasks:
            return False
        if db.get_bind().dialect.name == "sqlite":
            # SQLite ignores FOR UPDATE. Acquire the writer before SAVEPOINT
            # rather than trying to promote a read transaction during flush.
            claimed = db.execute(update(PolicyAudit).where(PolicyAudit.id == tasks[0].id,
                PolicyAudit.status == "queued").values(status="running"))
            if not claimed.rowcount:
                return False
        for old in tasks[1:]:
            old.status = "superseded"
        # Avoid holding the admission lock while reading the corpus. An inspection
        # failure should never bring down the ingestion or question worker.
        try:
            with db.begin_nested():
                run_inspection(db, tasks[0])
        except Exception as exc:
            if _sqlite_busy(exc):
                raise
            logging.getLogger(__name__).exception("制度巡检失败")
            tasks[0].status = "failed"
        return True


def overview(db, corpus_id):
    events = timeline(db, corpus_id)
    last = {e.paper_id: e for e in events}
    current = manifest(documents(db, corpus_id))
    proposals = db.execute(select(PolicyDraft, PaperVersion, Paper)
        .select_from(PolicyDraft).join(PaperVersion, PaperVersion.id == PolicyDraft.version_id)
        .join(Paper, Paper.id == PaperVersion.paper_id).where(Paper.corpus_id == corpus_id,
            Paper.deleted.is_(False)).order_by(PolicyDraft.created_at.desc()))
    audit = db.scalar(select(PolicyAudit).where(PolicyAudit.corpus_id == corpus_id,
                      PolicyAudit.status == "completed").order_by(PolicyAudit.created_at.desc()))
    return dict(today=today(), known_at=now().isoformat(), documents=current, edges=evidence_graph(db, corpus_id),
                events=[dict(id=e.id, paper_id=e.paper_id, version_id=e.version_id, previous_id=e.previous_id,
                             effective_on=e.effective_on, recorded_at=utc(e.created_at).isoformat(),
                             action=e.action, actor=e.actor_id, note=e.note,
                             can_rollback=bool(last[e.paper_id].id == e.id and e.previous_id
                                               and e.action in ("publish", "upload"))) for e in reversed(events)],
                drafts=[dict(id=p.id, version_id=v.id, title=paper.title, filename=v.filename,
                             effective_on=p.effective_on, state=p.status, status=v.status, error=v.error,
                             fingerprint=p.fingerprint, report=p.report, decision=p.decision)
                        for p, v, paper in proposals],
                audit=dict(id=audit.id, report=audit.report, decisions=audit.decisions,
                           stale=audit.report["manifest"] != current or audit.report["day"] != today()) if audit else None)
