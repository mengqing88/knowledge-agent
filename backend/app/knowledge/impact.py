"""Impact of document changes on already published answers.

An answer is bound to an immutable snapshot (``Snapshot.manifest``), and every
manifest entry records the exact ``paper_version_id`` and ``sha256`` that was
retrieved. Changed and removed documents are always reviewed in that scope.
A later, separate expense supplement matching a cited rule is a candidate only.
It enters a new snapshot only after an editor explicitly requests a run.
"""
import hashlib
import re
from collections.abc import Iterable

from sqlalchemy import select

from app.agents.policy_change import (
    EXPENSES,
    analyze_change,
    boundary_questions,
    counterfactual,
    facts,
    rules,
    supplement_matches,
    topics,
    unrelated_edit,
)
from app.core.access import require_role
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
    RunEvent,
    Snapshot,
    SourceBlock,
    now,
)
from app.jobs.capacity import lock_workload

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
        Snapshot.corpus_id == corpus_id, QuestionRun.status == "completed", QuestionRun.review_case_id.is_(None),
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
    previous = {}
    if quotes:
        for pid, text in db.execute(select(SourceBlock.parse_revision_id, SourceBlock.text).where(
                SourceBlock.parse_revision_id.in_({pid for _, pid in quotes}))):
            previous.setdefault(pid, []).append(text)
    return quotes, texts_by_version, previous


SUPPLEMENT = "supplement_added"
SUPPLEMENT_HINT = "跨文档新增例外，需核对适用范围"


def _supplements(snapshot, run, answer, current, quotes, candidates):
    """Map each matching new document to the original cited manifest entry."""
    manifest = snapshot.manifest or []
    included = {item["paper_id"] for item in manifest}
    matches = {}
    for item in manifest:
        source = current.get(item["paper_id"])
        if not source or source.id != item["paper_version_id"]:
            continue
        cited = [r for q in quotes.get((answer.id, item["parse_revision_id"]), ()) for r in rules(q)]
        if not cited:
            continue
        for pid, extra in candidates.items():
            if pid in included or current[pid].created_at <= snapshot.created_at:
                continue
            if supplement_matches(run.question, cited, extra):
                matches.setdefault(pid, item)
    return matches


def _supplement_rules(current, texts):
    return {pid: parsed for pid, version in current.items() if version
            and (parsed := [r for text in texts.get(version.id, []) for r in rules(text) if r["subject"]])}


def detect(db, corpus_id: str, *, include_unchanged=False):
    """Keep ambiguous changes, decisions and active revisions in the default list."""
    papers = {p.id: p for p in db.scalars(select(Paper).where(Paper.corpus_id == corpus_id))}
    current = {pid: _current_version(db, pid) for pid, p in papers.items() if not p.deleted}
    decisions = {(d.answer_id, d.paper_id): d for d in db.scalars(
        select(AnswerImpactReview).where(AnswerImpactReview.corpus_id == corpus_id))}
    rows = published_answers(db, corpus_id)
    quotes_by_answer_and_parse, texts_by_version, previous = _citation_context(db, rows, current)
    candidates = _supplement_rules(current, texts_by_version)
    entries = []
    for run, answer in rows:
        snapshot = db.get(Snapshot, run.snapshot_id)
        extras = _supplements(snapshot, run, answer, current, quotes_by_answer_and_parse, candidates)
        targets = [(item["paper_id"], item) for item in snapshot.manifest or []]
        for target_id, item in [*targets, *extras.items()]:
            paper = papers.get(target_id)
            if paper is None:
                continue
            version = current.get(paper.id)
            if paper.id in extras:
                reason = SUPPLEMENT
            elif paper.deleted or version is None:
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
            parse_id = item.get("parse_revision_id")
            quotes = quotes_by_answer_and_parse.get((answer.id, parse_id), ())
            texts = texts_by_version.get(version.id, []) if current_sha else []
            prior = previous.get(parse_id, [])
            citation_change = (classify_citation_change(quotes, texts)
                if reason == "version_changed" else "unknown")
            unchanged = (citation_change == "document_updated" and not decision and not revision_active
                         and unrelated_edit(run.question, quotes, texts, prior))
            if unchanged and not include_unchanged:
                continue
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
                "unchanged": unchanged,
                "change_hint": SUPPLEMENT_HINT if reason == SUPPLEMENT else analyze_change(
                    quotes, texts, prior, run.question),
                "answer_published_at": run.created_at.isoformat(),
                "revision_run_id": decision_record.revision_run_id if revision_active else None,
                "revision_initiator_id": decision_record.revision_initiator_id if revision_active else None,
            })
    return entries


def _source_item(db, snapshot, run, answer, paper_id):
    for item in snapshot.manifest or []:
        if item.get("paper_id") == paper_id:
            return item
    # A direct detail/review request must pass the same matching rules as the list.
    ids = {m["paper_id"] for m in snapshot.manifest or []} | {paper_id}
    current = {pid: _current_version(db, pid) for pid in db.scalars(select(Paper.id).where(
        Paper.corpus_id == snapshot.corpus_id, Paper.id.in_(ids), Paper.deleted.is_(False)))}
    quotes, texts, _ = _citation_context(db, [(run, answer)], current)
    item = _supplements(snapshot, run, answer, current, quotes, _supplement_rules(current, texts)).get(paper_id)
    if item:
        return item
    raise DomainError("该答案未包含这份文档或未找到相关补充条款", 404)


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
    item = _source_item(db, snapshot, run, answer, paper_id)
    version = _current_version(db, paper_id)
    if paper_id != item["paper_id"]:
        reason = SUPPLEMENT
    elif paper.deleted or version is None:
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

    cited = {(q["block_id"], q["char_start"], q["char_end"]) for c in claims for q in c["quotes"]}
    spans = [s for s in spans if (s.block_id, s.char_start, s.char_end) in cited]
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
    blocks = []
    if revision:
        quotes = {_normalize_text(span.quote) for span in spans} - {""}
        matched, related, nearby = [], [], []
        limit = SECTION_LIMIT * max(1, len(cited_sections) or len(cited_pages))
        blocks = list(db.scalars(select(SourceBlock).where(
                SourceBlock.parse_revision_id == revision.id).order_by(SourceBlock.page_index, SourceBlock.block_index)))
        for block in blocks:
            normalized = _normalize_text(block.text)
            matches_quote = any(quote in normalized for quote in quotes)
            in_previous_location = (block.section in cited_sections or
                                    (not cited_sections and block.page_index in cited_pages))
            same_topic = any(topics(block.text) & topics(q) for q in quotes)
            if not (matches_quote or in_previous_location or same_topic):
                continue
            group = matched if matches_quote else related if same_topic else nearby
            if len(group) >= limit:
                continue
            group.append({
                "block_id": block.id,
                "section": block.section,
                "location": _location(block),
                "text": block.text[:QUOTE_LIMIT],
                "facts": facts(block.text[:QUOTE_LIMIT]),
                "matches_published_quote": matches_quote,
            })
        new_blocks = (matched + related + nearby)[:limit]

    review = db.scalar(select(AnswerImpactReview).where(
        AnswerImpactReview.answer_id == answer.id, AnswerImpactReview.paper_id == paper_id))
    successor = None
    change = current_impact(db, answer, paper_id)
    if not change or change["detected_version_id"] != (version.id if version and not paper.deleted else None):
        raise DomainError("资料版本已变化，请刷新", 409)
    linked = bool(review and review.revision_run_id and review.revision_impact_sha256 == change["impact_sha256"])
    if linked:
        successor = db.get(QuestionRun, review.revision_run_id)
    if successor is None and not review:
        # Legacy path: revisions created before task 50 were ordinary follow-ups.
        successor = db.scalar(select(QuestionRun).where(
            QuestionRun.parent_run_id == run.id, QuestionRun.owner_id == run.owner_id,
        ).order_by(QuestionRun.created_at.desc()).limit(1))

    hint = analyze_change([s.quote for s in spans], [b.text for b in blocks],
                          [b.text for b in old_blocks.values()], run.question)
    scope = set().union(*(topics(span.quote) for span in spans)).intersection(EXPENSES)
    wanted = topics(run.question).intersection(EXPENSES)
    if wanted:
        scope &= wanted
    roles = facts(run.question)["subjects"]
    if reason == SUPPLEMENT:
        hint = SUPPLEMENT_HINT
        blocks = [*old_blocks.values(), *blocks]
    pair = boundary_questions(blocks, scope, roles[0] if len(roles) == 1 else None) if scope else []
    for i, item_pair in enumerate(pair):
        from_source = item_pair["block_id"] in old_blocks
        item_pair["paper_id"] = item["paper_id"] if from_source else paper.id
        item_pair["title"] = item.get("title") if from_source else paper.title
        task = db.scalar(select(QuestionRun).where(QuestionRun.owner_id == run.owner_id,
            QuestionRun.idempotency_key == boundary_key(change["impact_sha256"], i)))
        if (task and task.question == item_pair["question"]
                and task.config.get("impact_origin", {}).get("digest") == change["impact_sha256"]
                and task.config["impact_origin"].get("condition_block_id") == item_pair["block_id"]):
            item_pair["result"] = comparison(db, task, None, condition=item_pair)
    return {
        "id": impact_key(answer.id, paper.id),
        "change_hint": hint, "boundary_questions": pair, "counterfactual": counterfactual(pair),
        "source_title": item.get("title"),
        "decisions": [event.payload for event in db.scalars(select(RunEvent).where(
            RunEvent.run_id == run.id, RunEvent.kind == "impact_decided").order_by(RunEvent.seq))
                      if event.payload.get("paper_id") == paper_id],
        "comparison": comparison(db, successor, claims) if linked and successor else None,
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
        "published_quotes": [{"block_id": s.block_id, "quote": s.quote, "facts": facts(s.quote),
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
        } if linked else None),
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
    item = _source_item(db, snapshot, run, answer, paper_id)
    version = _current_version(db, paper_id)
    if paper_id != item["paper_id"]:
        reason, current_sha, version_id = SUPPLEMENT, version.sha256, version.id
    elif paper.deleted or version is None:
        reason, current_sha, version_id = "document_removed", "", None
    elif version.sha256 != item.get("sha256"):
        reason, current_sha, version_id = "version_changed", version.sha256, version.id
    else:
        return None
    return {"snapshot_version_id": item["paper_version_id"],
            "snapshot_sha256": item.get("sha256") or "", "current_sha256": current_sha,
            "reason": reason, "detected_version_id": version_id,
            "impact_sha256": impact_sha256(answer.id, paper_id, item.get("sha256") or "", current_sha, reason)}


def decide(db, answer: AnswerRevision, paper_id: str, decision: str, seen_sha256: str,
           note: str | None, reviewer_id: str):
    from app.jobs.services import emit

    lock_workload(db)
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
    require_role(db, snapshot.corpus_id, reviewer_id, "editor")
    record = db.scalar(select(AnswerImpactReview).where(
        AnswerImpactReview.answer_id == answer.id, AnswerImpactReview.paper_id == paper_id))
    if record and record.impact_sha256 == seen_sha256:
        if (record.status, record.note, record.reviewer_id) == (decision, note, reviewer_id):
            return record
        raise DomainError("该版本已有复核决定，请刷新", 409, "impact_decided")
    if record is None:
        record = AnswerImpactReview(
            id=impact_key(answer.id, paper_id), corpus_id=snapshot.corpus_id, answer_id=answer.id,
            run_id=run.id, paper_id=paper_id, snapshot_version_id=current["snapshot_version_id"],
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
    emit(db, run.id, run.attempt, "impact_decided", {
        "paper_id": paper_id, "version_id": record.detected_version_id, "impact_sha256": seen_sha256,
        "decision": decision, "reviewer_id": reviewer_id, "decided_at": record.decided_at.isoformat()})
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
    lock_workload(db)
    run = db.get(QuestionRun, answer.run_id)
    snapshot = db.get(Snapshot, run.snapshot_id) if run else None
    if not snapshot:
        raise DomainError("答案不存在", 404)
    require_role(db, snapshot.corpus_id, user_id, "editor")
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
    if current["reason"] == SUPPLEMENT:
        version_ids.append(current["detected_version_id"])
    new_snapshot = create_snapshot(db, snapshot.corpus_id, version_ids, run.owner_id,
                                   settings, run.mode, key=key + ":snapshot", commit=False)
    if current["detected_version_id"] not in version_ids:
        raise DomainError("当前条款已删除或被替换，需重新复核", 409)
    revision = create_run(db, RunCreate(snapshot_id=new_snapshot.id, question=run.question,
                                        mode=run.mode), key, run.owner_id, settings, commit=False,
                          impact_origin={"answer_id": answer.id, "paper_id": paper_id,
                                         "digest": record.impact_sha256, "kind": "revision",
                                         "confirmed_by": user_id})
    record.revision_run_id = revision.id
    record.revision_initiator_id = user_id
    record.revision_impact_sha256 = record.impact_sha256
    record.revision_snapshot_id = new_snapshot.id
    record.revision_created_at = now()
    db.flush()
    return revision


def comparison(db, task, prior, *, condition=None):
    result = {"run_id": task.id, "status": task.status, "claims": [], "quotes": [], "conclusion": None}
    if task.status != "completed":
        return result
    answer = db.scalar(select(AnswerRevision).where(AnswerRevision.run_id == task.id)
                       .order_by(AnswerRevision.revision.desc()))
    if not answer:
        return result
    claims = list(db.scalars(select(AnswerClaim.text).where(AnswerClaim.answer_id == answer.id)
                             .order_by(AnswerClaim.position)))
    spans = list(db.scalars(select(EvidenceSpan).join(ClaimEvidence, ClaimEvidence.evidence_id == EvidenceSpan.id)
                            .join(AnswerClaim, AnswerClaim.id == ClaimEvidence.claim_id)
                            .where(AnswerClaim.answer_id == answer.id, ClaimEvidence.relation == "supports",
                                   EvidenceSpan.run_id == task.id)))
    result.update(claims=claims, quotes=list(dict.fromkeys(s.quote for s in spans)))
    if condition:
        result["condition_supported"] = any(
            s.block_id == condition["block_id"] and s.char_start <= condition["char_start"]
            and s.char_end >= condition["char_end"] and condition["quote"] in s.quote for s in spans
        )
    if not claims or not result["quotes"] or answer.evidence_status != "supported":
        result["conclusion"] = "依据不足"
    elif prior is not None:
        old = [_normalize_text(c["text"]) for c in prior]
        new = [_normalize_text(c) for c in claims]
        if old == new:
            result["conclusion"] = "结论一致"
        elif facts(" ".join(old))["values"] != facts(" ".join(new))["values"]:
            result["conclusion"] = "结论数值变化，待复核"
        else:
            result["conclusion"] = "表述不同，待复核"
    return result


def boundary_key(change_hash, index):
    return f"impact-pair:{change_hash}:{index}"


def confirm_pair(db, answer, paper_id, owner_id, settings, seen):
    from app.core.schemas import RunCreate
    from app.jobs.services import create_run, create_snapshot

    lock_workload(db)
    original = db.get(QuestionRun, answer.run_id)
    snapshot = db.get(Snapshot, original.snapshot_id)
    require_role(db, snapshot.corpus_id, owner_id, "editor")
    data = detail(db, answer.id, paper_id)
    pair = data["boundary_questions"]
    if data["impact_sha256"] != seen or len(pair) != 2:
        raise DomainError("版本或条件已变化，请重新核对", 409)
    if all("result" in item for item in pair):
        return [item["result"]["run_id"] for item in pair]
    versions = [_current_version(db, m["paper_id"]) for m in snapshot.manifest]
    if data["reason"] == SUPPLEMENT:
        versions.append(_current_version(db, paper_id))
    if any(v is None for v in versions):
        raise DomainError("资料不完整，请先人工核对", 409)
    snap = create_snapshot(db, snapshot.corpus_id, [v.id for v in versions], original.owner_id, settings,
                           key=boundary_key(seen, 0) + ":snapshot", commit=False)
    if data["detected_version_id"] not in {m["paper_version_id"] for m in snap.manifest}:
        raise DomainError("新版已失效", 409)
    ids = []
    for index, item in enumerate(pair):
        task = create_run(db, RunCreate(snapshot_id=snap.id, question=item["question"]),
                          boundary_key(seen, index), original.owner_id, settings, commit=False,
                          impact_origin={"kind": "boundary", "answer_id": answer.id, "paper_id": paper_id,
                                         "digest": seen, "condition_block_id": item["block_id"],
                                         "confirmed_by": owner_id})
        ids.append(task.id)
    return ids
