"""Impact of document changes on already published answers.

An answer is bound to an immutable snapshot (``Snapshot.manifest``), and every
manifest entry records the exact ``paper_version_id`` and ``sha256`` that was
retrieved. A published answer therefore goes stale in only two ways:

* ``version_changed`` - the document has a newer active ready version.
* ``document_removed`` - the document was removed, or has no active ready version.

Changes to other documents in the same corpus never mark an answer, because the
comparison is per snapshot entry rather than per corpus.
"""
import hashlib
import re
from collections.abc import Iterable

from sqlalchemy import select

from app.core.errors import DomainError
from app.core.models import (
    AnswerClaim,
    AnswerImpactReview,
    AnswerRevision,
    ClaimEvidence,
    EvidenceSpan,
    Paper,
    PaperVersion,
    ParseRevision,
    QuestionRun,
    Snapshot,
    SourceBlock,
    now,
)

DECISIONS = {"reconfirmed", "revision_requested", "dismissed"}
QUOTE_LIMIT = 1200
SECTION_LIMIT = 3
HAN_LINE_WRAP = re.compile(
    r"(?<=[\u3400-\u4dbf\u4e00-\u9fff])[^\S\r\n]*[\r\n]\s*(?=[\u3400-\u4dbf\u4e00-\u9fff])"
)


def impact_key(answer_id: str, paper_id: str) -> str:
    return hashlib.sha256(f"impact:{answer_id}:{paper_id}".encode()).hexdigest()[:32]


def impact_sha256(answer_id: str, paper_id: str, snapshot_sha256: str, current_sha256: str,
                  reason: str) -> str:
    # Binds a decision to the exact pair of versions the reviewer saw.
    return hashlib.sha256(
        "\x1f".join([answer_id, paper_id, snapshot_sha256, current_sha256 or "", reason]).encode()
    ).hexdigest()


def _current_version(db, paper_id: str):
    return db.scalar(select(PaperVersion).where(
        PaperVersion.paper_id == paper_id, PaperVersion.status == "ready",
        PaperVersion.is_active.is_(True),
    ).order_by(PaperVersion.created_at.desc(), PaperVersion.id.desc()).limit(1))


def published_answers(db, corpus_id: str):
    """Published answers of one corpus: completed runs that still own a revision."""
    rows = db.execute(select(QuestionRun, AnswerRevision).join(
        Snapshot, Snapshot.id == QuestionRun.snapshot_id
    ).join(
        AnswerRevision, AnswerRevision.run_id == QuestionRun.id
    ).where(
        Snapshot.corpus_id == corpus_id, QuestionRun.status == "completed",
    ).order_by(QuestionRun.created_at.desc(), QuestionRun.id.desc())).all()
    return rows


def classify_citation_change(quotes: Iterable[str], current_texts: list[str]) -> str:
    """Whether the quotes an answer relied on still appear in the current version.

    - ``quote_changed``: some cited text is gone from the current version, so the
      answer's own evidence moved and a reviewer should look closely.
    - ``document_updated``: the document changed but every cited quote is still
      present, so the change is likely elsewhere in the document.
    - ``unknown``: the answer has no stored quotes, or the current version has no
      parsed text yet; a human must decide.
    """
    quotes = [normalized for quote in quotes if (normalized := _normalize_text(quote))]
    current_texts = [normalized for text in current_texts if (normalized := _normalize_text(text))]
    if not quotes or not current_texts:
        return "unknown"
    kept = all(any(quote in text for text in current_texts) for quote in quotes)
    return "document_updated" if kept else "quote_changed"


def _citation_context(db, rows, current):
    """Batch the quotes and current-version texts that classify_citation_change needs."""
    answer_ids = [answer.id for _, answer in rows]
    quotes = {}
    if answer_ids:
        published_quotes = select(AnswerClaim.answer_id, SourceBlock.parse_revision_id, EvidenceSpan.quote).join(
            ClaimEvidence, ClaimEvidence.claim_id == AnswerClaim.id).join(
            EvidenceSpan, EvidenceSpan.id == ClaimEvidence.evidence_id).join(
            SourceBlock, SourceBlock.id == EvidenceSpan.block_id).where(AnswerClaim.answer_id.in_(answer_ids))
        for answer_id, parse_id, quote in db.execute(published_quotes):
            quotes.setdefault((answer_id, parse_id), set()).add(quote)
    version_ids = [version.id for version in current.values() if version is not None]
    texts_by_version = {}
    if version_ids:
        revisions = {}
        for revision in db.scalars(select(ParseRevision).where(
                ParseRevision.paper_version_id.in_(version_ids),
                ParseRevision.status == "ready").order_by(ParseRevision.created_at.desc())):
            revisions.setdefault(revision.paper_version_id, revision.id)
        texts_by_revision = {}
        if revisions:
            for block in db.scalars(select(SourceBlock).where(
                    SourceBlock.parse_revision_id.in_(list(revisions.values())))):
                texts_by_revision.setdefault(block.parse_revision_id, []).append(block.text)
        texts_by_version = {vid: texts_by_revision.get(rid, []) for vid, rid in revisions.items()}
    return quotes, texts_by_version


def detect(db, corpus_id: str):
    """Return one entry per (published answer, changed document) pair."""
    papers = {p.id: p for p in db.scalars(select(Paper).where(Paper.corpus_id == corpus_id))}
    current = {pid: _current_version(db, pid) for pid in papers}
    decisions = {(d.answer_id, d.paper_id): d for d in db.scalars(
        select(AnswerImpactReview).where(AnswerImpactReview.corpus_id == corpus_id))}
    rows = published_answers(db, corpus_id)
    quotes_by_answer_and_parse, texts_by_version = _citation_context(db, rows, current)
    entries = []
    for run, answer in rows:
        snapshot = db.get(Snapshot, run.snapshot_id)
        for item in snapshot.manifest or []:
            paper = papers.get(item.get("paper_id"))
            if paper is None:
                continue
            version = current.get(paper.id)
            if paper.deleted or version is None:
                reason = "document_removed"
            elif version.sha256 != item.get("sha256"):
                reason = "version_changed"
            else:
                continue
            decision_record = decisions.get((answer.id, paper.id))
            snapshot_sha = item.get("sha256") or ""
            current_sha = "" if paper.deleted or version is None else version.sha256
            digest = impact_sha256(answer.id, paper.id, snapshot_sha, current_sha, reason)
            revision_active = bool(decision_record and decision_record.revision_run_id
                                   and decision_record.revision_impact_sha256 == digest)
            decision = decision_record
            # A saved decision only applies to the exact versions the reviewer
            # saw. After a newer version changes the digest, the entry is pending
            # again even though the old decision row is kept for the record.
            if decision is not None and decision.impact_sha256 != digest:
                decision = None
            citation_change = (classify_citation_change(
                quotes_by_answer_and_parse.get((answer.id, item.get("parse_revision_id")), ()),
                texts_by_version.get(version.id, []))
                if reason == "version_changed" else "unknown")
            entries.append({
                "id": impact_key(answer.id, paper.id),
                "run_id": run.id,
                "answer_id": answer.id,
                "question": run.question,
                "paper_id": paper.id,
                "title": paper.title,
                "reason": reason,
                "snapshot_version_id": item.get("paper_version_id"),
                "snapshot_sha256": snapshot_sha,
                "detected_version_id": None if reason == "document_removed" else version.id,
                "detected_sha256": current_sha or None,
                "status": decision.status if decision else "pending",
                "reviewer_id": decision.reviewer_id if decision else None,
                "note": decision.note if decision else None,
                "decided_at": decision.decided_at.isoformat() if decision and decision.decided_at else None,
                "impact_sha256": digest,
                "citation_change": citation_change,
                "answer_published_at": run.created_at.isoformat(),
                "revision_run_id": decision_record.revision_run_id if revision_active else None,
                "revision_initiator_id": decision_record.revision_initiator_id if revision_active else None,
            })
    return entries


def _manifest_item(snapshot, paper_id: str):
    for item in snapshot.manifest or []:
        if item.get("paper_id") == paper_id:
            return item
    raise DomainError("该答案未包含这份文档", 404)


def _normalize_text(value: str) -> str:
    value = HAN_LINE_WRAP.sub("", value)
    return re.sub(r"\s+", " ", value).strip()


def detail(db, answer_id: str, paper_id: str):
    """Original-answer quotes next to the same sections in the current version."""
    answer = db.get(AnswerRevision, answer_id)
    if not answer:
        raise DomainError("答案不存在", 404)
    run = db.get(QuestionRun, answer.run_id)
    snapshot = db.get(Snapshot, run.snapshot_id)
    paper = db.get(Paper, paper_id)
    if not paper or paper.corpus_id != snapshot.corpus_id:
        raise DomainError("文档不存在或不可访问", 404)
    item = _manifest_item(snapshot, paper_id)
    version = _current_version(db, paper_id)
    if paper.deleted or version is None:
        reason = "document_removed"
    elif version.sha256 != item.get("sha256"):
        reason = "version_changed"
    else:
        raise DomainError("该文档在答案绑定的版本上未发生变化", 409, "impact_resolved")

    old_blocks = {b.id: b for b in db.scalars(select(SourceBlock).where(
        SourceBlock.parse_revision_id == item.get("parse_revision_id")))}
    spans = [s for s in db.scalars(select(EvidenceSpan).where(EvidenceSpan.run_id == run.id))
             if s.block_id in old_blocks]
    span_index = {s.id: s for s in spans}
    claim_links = {}
    for link in db.scalars(select(ClaimEvidence).where(
            ClaimEvidence.evidence_id.in_(list(span_index) or [""]))):
        claim_links.setdefault(link.claim_id, []).append(link.evidence_id)
    claims = []
    for claim in db.scalars(select(AnswerClaim).where(AnswerClaim.answer_id == answer.id).order_by(
            AnswerClaim.position)):
        linked = [span_index[e] for e in claim_links.get(claim.id, []) if e in span_index]
        claims.append({
            "position": claim.position,
            "text": claim.text,
            "conditions": claim.conditions,
            "quotes": [{"block_id": s.block_id, "char_start": s.char_start, "char_end": s.char_end,
                        "quote": s.quote,
                        "location": _location(old_blocks.get(s.block_id))} for s in linked],
        })

    cited_sections = []
    cited_pages = set()
    for span in spans:
        block = old_blocks.get(span.block_id)
        if not block:
            continue
        cited_pages.add(block.page_index)
        if block.section and block.section not in cited_sections:
            cited_sections.append(block.section)

    revision = None
    if not paper.deleted and version is not None:
        revision = db.scalar(select(ParseRevision).where(
            ParseRevision.paper_version_id == version.id, ParseRevision.status == "ready",
        ).order_by(ParseRevision.created_at.desc()).limit(1))
    new_blocks = []
    if revision:
        quotes = {_normalize_text(span.quote) for span in spans} - {""}
        matched, nearby = [], []
        limit = SECTION_LIMIT * max(1, len(cited_sections) or len(cited_pages))
        for block in db.scalars(select(SourceBlock).where(
                SourceBlock.parse_revision_id == revision.id).order_by(SourceBlock.block_index)):
            normalized = _normalize_text(block.text)
            matches_quote = any(quote in normalized for quote in quotes)
            in_previous_location = (block.section in cited_sections or
                                    (not cited_sections and block.page_index in cited_pages))
            if not (matches_quote or in_previous_location):
                continue
            group = matched if matches_quote else nearby
            if len(group) >= limit:
                continue
            group.append({
                "block_id": block.id,
                "section": block.section,
                "location": _location(block),
                "text": block.text[:QUOTE_LIMIT],
                "matches_published_quote": matches_quote,
            })
        new_blocks = (matched + nearby)[:limit]

    review = db.scalar(select(AnswerImpactReview).where(
        AnswerImpactReview.answer_id == answer.id, AnswerImpactReview.paper_id == paper_id))
    successor = None
    if review and review.revision_run_id:
        successor = db.get(QuestionRun, review.revision_run_id)
    if successor is None:
        # Legacy path: revisions created before task 50 were ordinary follow-ups.
        successor = db.scalar(select(QuestionRun).where(
            QuestionRun.parent_run_id == run.id, QuestionRun.owner_id == run.owner_id,
        ).order_by(QuestionRun.created_at.desc()).limit(1))

    return {
        "id": impact_key(answer.id, paper.id),
        "answer_id": answer.id,
        "run_id": run.id,
        "question": run.question,
        "title": paper.title,
        "reason": reason,
        "snapshot_version_id": item.get("paper_version_id"),
        "snapshot_sha256": item.get("sha256"),
        "detected_version_id": version.id if version is not None and not paper.deleted else None,
        "detected_sha256": version.sha256 if version is not None and not paper.deleted else None,
        "impact_sha256": impact_sha256(answer.id, paper.id, item.get("sha256") or "",
                                       "" if paper.deleted or version is None else version.sha256, reason),
        "claims": claims,
        "published_quotes": [{"block_id": s.block_id, "quote": s.quote,
                              "location": _location(old_blocks.get(s.block_id))} for s in spans],
        "current_sections": new_blocks,
        "successor_run_id": successor.id if successor else None,
        "successor_status": successor.status if successor else None,
        "revision": ({
            "run_id": review.revision_run_id,
            "initiator_id": review.revision_initiator_id,
            "snapshot_id": review.revision_snapshot_id,
            "impact_sha256": review.revision_impact_sha256,
            "created_at": review.revision_created_at.isoformat() if review.revision_created_at else None,
        } if review and review.revision_run_id else None),
    }


def _location(block):
    if block is None:
        return None
    return {"page_index": block.page_index, "section": block.section,
            "char_start": None, "char_end": None}


def current_impact(db, answer: AnswerRevision, paper_id: str):
    run = db.get(QuestionRun, answer.run_id)
    snapshot = db.get(Snapshot, run.snapshot_id)
    paper = db.get(Paper, paper_id)
    if not paper or paper.corpus_id != snapshot.corpus_id:
        raise DomainError("文档不存在或不可访问", 404)
    item = _manifest_item(snapshot, paper_id)
    version = _current_version(db, paper_id)
    if paper.deleted or version is None:
        reason, current_sha, version_id = "document_removed", "", None
    elif version.sha256 != item.get("sha256"):
        reason, current_sha, version_id = "version_changed", version.sha256, version.id
    else:
        return None
    return {"snapshot_sha256": item.get("sha256") or "", "current_sha256": current_sha,
            "reason": reason, "detected_version_id": version_id,
            "impact_sha256": impact_sha256(answer.id, paper_id, item.get("sha256") or "", current_sha, reason)}


def decide(db, answer: AnswerRevision, paper_id: str, decision: str, seen_sha256: str,
           note: str | None, reviewer_id: str):
    if decision not in DECISIONS:
        raise DomainError("未知的复核决定")
    if decision in {"revision_requested", "dismissed"} and (not note or len(note.strip()) < 3):
        raise DomainError("请说明复核理由")
    current = current_impact(db, answer, paper_id)
    if current is None:
        raise DomainError("该文档在答案绑定的版本上未发生变化", 409, "impact_resolved")
    if seen_sha256 != current["impact_sha256"]:
        raise DomainError("文档或答案已变化，请重新查看后再决定", 409, "impact_changed")

    run = db.get(QuestionRun, answer.run_id)
    snapshot = db.get(Snapshot, run.snapshot_id)
    record = db.scalar(select(AnswerImpactReview).where(
        AnswerImpactReview.answer_id == answer.id, AnswerImpactReview.paper_id == paper_id))
    if record is None:
        record = AnswerImpactReview(
            id=impact_key(answer.id, paper_id), corpus_id=snapshot.corpus_id, answer_id=answer.id,
            run_id=run.id, paper_id=paper_id, snapshot_version_id=_manifest_item(snapshot, paper_id).get(
                "paper_version_id"),
            snapshot_sha256=current["snapshot_sha256"], detected_version_id=current["detected_version_id"],
            detected_sha256=current["current_sha256"] or None, reason=current["reason"],
            impact_sha256=current["impact_sha256"], status="pending")
        db.add(record)
    record.status = decision
    record.note = note
    record.reviewer_id = reviewer_id
    record.decided_at = now()
    record.impact_sha256 = current["impact_sha256"]
    record.snapshot_sha256 = current["snapshot_sha256"]
    record.detected_version_id = current["detected_version_id"]
    record.detected_sha256 = current["current_sha256"] or None
    record.reason = current["reason"]
    db.flush()
    return record


def revision_key(review_id: str, impact_sha256_value: str) -> str:
    """Stable idempotency key: one revision per reviewed version state."""
    return "impact-revision:" + hashlib.sha256(
        f"{review_id}:{impact_sha256_value}".encode()).hexdigest()[:40]


def start_revision(db, answer: AnswerRevision, paper_id: str, user_id: str, settings):
    """Launch a version-bound revision from a `revision_requested` review.

    The new run uses a snapshot built from the CURRENT document versions, so it
    cannot be a `parent_run_id` chain (create_run rejects a different snapshot).
    The review row keeps the association instead. Repeating the call with the
    same reviewed state restores the same run; a newer version changes the
    impact hash and yields a fresh run after re-confirmation.
    """
    run = db.get(QuestionRun, answer.run_id)
    snapshot = db.get(Snapshot, run.snapshot_id) if run else None
    if not snapshot:
        raise DomainError("答案不存在", 404)
    record = db.scalar(select(AnswerImpactReview).where(
        AnswerImpactReview.answer_id == answer.id, AnswerImpactReview.paper_id == paper_id))
    if record is None or record.status != "revision_requested":
        raise DomainError("请先对该记录请求修订，再发起修订任务", 409, "revision_not_requested")
    current = current_impact(db, answer, paper_id)
    if current is None:
        raise DomainError("该文档在答案绑定的版本上未发生变化", 409, "impact_resolved")
    if record.impact_sha256 != current["impact_sha256"]:
        raise DomainError("文档或答案已变化，请重新查看后再发起修订", 409, "impact_changed")

    key = revision_key(record.id, record.impact_sha256)
    if record.revision_run_id and record.revision_impact_sha256 == record.impact_sha256:
        existing = db.get(QuestionRun, record.revision_run_id)
        if existing and existing.idempotency_key == key:
            return existing

    # Build a snapshot over the versions the reviewer saw as current. Every
    # manifest entry is re-pointed to the active ready version of its paper.
    from app.core.schemas import RunCreate
    from app.jobs.services import create_run, create_snapshot

    version_ids = []
    for item in snapshot.manifest:
        active = db.scalar(select(PaperVersion.id).where(
            PaperVersion.paper_id == item["paper_id"], PaperVersion.is_active.is_(True),
            PaperVersion.status == "ready").order_by(PaperVersion.created_at.desc()).limit(1))
        version_ids.append(active or item["paper_version_id"])
    new_snapshot = create_snapshot(db, snapshot.corpus_id, version_ids, run.owner_id,
                                   settings, run.mode, key=key + ":snapshot")
    question = (run.question + "\n\n请根据该文档的新版本修订答案。"
                + (f" 复核意见：{record.note}" if record.note else ""))
    revision = create_run(db, RunCreate(snapshot_id=new_snapshot.id, question=question,
                                        mode=run.mode), key, run.owner_id, settings)
    record.revision_run_id = revision.id
    record.revision_initiator_id = user_id
    record.revision_impact_sha256 = record.impact_sha256
    record.revision_snapshot_id = new_snapshot.id
    record.revision_created_at = now()
    db.flush()
    return revision
