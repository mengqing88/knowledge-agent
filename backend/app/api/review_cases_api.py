"""Personal, evidence-backed regression cases derived from answer feedback."""
from time import monotonic
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header
from pydantic import Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agents.governance import digest, usage_summary
from app.agents.model_routing import resolve_route
from app.core.access import check_snapshot_access, lock_snapshot_publication
from app.core.auth import CurrentUser
from app.core.config import get_settings
from app.core.db import get_db
from app.core.errors import DomainError
from app.core.models import (
    AnswerRevision,
    Chunk,
    EvidenceSpan,
    QuestionRun,
    RetrievalRecord,
    ReviewAssistCall,
    ReviewCase,
    ReviewCaseDecision,
    ReviewRecord,
    RunEvent,
    Snapshot,
    SourceBlock,
    User,
)
from app.core.personal_models import decrypt_personal_chat, personal_model_for_run
from app.core.schemas import StrictModel
from app.integrations.providers import ModelProvider
from app.jobs.capacity import lock_workload
from app.jobs.review_batches import submit_retest
from app.jobs.services import answer_content_hash, owned, published_answer_data, run_statuses
from app.knowledge.evidence import allowed_parse_ids, evidence_data, validate_span

router = APIRouter(prefix="/api")
DB = Annotated[Session, Depends(get_db)]
Verdict = Literal["passed", "failed", "needs_review"]


class SourceQuote(StrictModel):
    block_id: str = Field(min_length=1, max_length=40)
    char_start: int = Field(ge=0, strict=True)
    quote: str = Field(min_length=2, max_length=1000)


class Diagnosis(StrictModel):
    stage: Literal["retrieval", "selection", "generation", "verification", "unknown"]
    reason: str = Field(min_length=1, max_length=800)
    expected: str = Field(max_length=700)
    forbidden: str = Field(max_length=700)
    source: SourceQuote | None
    trace_seqs: list[int] = Field(default_factory=list, max_length=4)


class ConfirmCase(Diagnosis):
    predecessor_id: str | None = Field(None, min_length=1, max_length=40)
    change_note: str = Field("", max_length=800)
    version: Literal[1, 2] = 1
    expected_action: Literal["answer", "abstain", "clarify"] = "answer"
    required_points: list["RequiredPoint"] = Field(default_factory=list, max_length=8)
    forbidden_conclusions: list[str] = Field(default_factory=list, max_length=8)
    search_scope: list[str] = Field(default_factory=list, max_length=100)
    search_note: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def require_complete_standard(self):
        if bool(self.predecessor_id) != bool(self.change_note.strip()):
            raise ValueError("关联旧案例时请说明规则变化")
        if not self.expected.strip() or not self.reason.strip():
            raise ValueError("请填写预期行为和判定依据")
        if self.version == 1 and (not self.source or self.expected_action != "answer" or self.required_points
                                  or self.forbidden_conclusions or self.search_scope or self.search_note):
            raise ValueError("首版标准需要一段原文")
        if self.version == 2:
            if self.expected_action == "answer" and not self.required_points:
                raise ValueError("请填写必答点及证据")
            if self.expected_action != "answer" and self.required_points:
                raise ValueError("拒答和澄清使用预期行为核对")
            if self.expected_action == "abstain" and (not self.search_scope or not self.search_note.strip()):
                raise ValueError("请确认已查找的文档版本和范围")
        if any(not item.strip() or len(item) > 700 for item in self.forbidden_conclusions):
            raise ValueError("禁止结论须为 1–700 字符")
        return self


class EvidenceGroup(StrictModel):
    alternatives: list[SourceQuote] = Field(min_length=1, max_length=6)


class RequiredPoint(StrictModel):
    text: str = Field(min_length=1, max_length=700, pattern=r"\S")
    evidence_groups: list[EvidenceGroup] = Field(min_length=1, max_length=6)


class DiagnoseCase(StrictModel):
    original_quote: str = Field(default="", max_length=1000)
    manual: bool = False


class Assessment(StrictModel):
    verdict: Verdict
    reason: str = Field(min_length=1, max_length=800)


class ConfirmAssessment(Assessment):
    answer_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def feedback_context(db, feedback_id, owner_id):
    feedback = owned(db, ReviewRecord, feedback_id, owner_id)
    answer = db.get(AnswerRevision, feedback.answer_id)
    run = owned(db, QuestionRun, answer.run_id, owner_id)
    if run.parent_run_id or run.review_case_id or feedback.category not in {"factual_error", "missing_scenario"}:
        raise DomainError("仅支持本人已发布的独立问题下的事实错误或遗漏反馈", 422)
    snapshot = db.get(Snapshot, run.snapshot_id)
    answer_payload = published_answer_data(db, answer, owner_id)
    if feedback.answer_sha256 and feedback.answer_sha256 not in {
        digest(answer_payload), answer_content_hash(answer_payload),
    }:
        raise DomainError("反馈对应的答案内容已变化", 409)
    return feedback, run, snapshot, answer_payload


def current_source(db, snapshot, owner_id):
    try:
        check_snapshot_access(db, snapshot, owner_id, current=True)
    except DomainError as exc:
        if exc.status != 409:
            raise
        return False
    return True


def require_current_source(db, snapshot, owner_id):
    if not current_source(db, snapshot, owner_id):
        raise DomainError("资料版本已变，请核对新版原文，并从新版问答反馈建立案例", 409, "review_source_changed")


def lock_current_source(db, snapshot, owner_id):
    if db.get_bind().dialect.name == "sqlite":
        lock_workload(db)
    lock_snapshot_publication(db, snapshot, owner_id)
    require_current_source(db, snapshot, owner_id)


def source_payload(db, snapshot, run, owner_id, source):
    end = source.char_start + len(source.quote)
    validate_span(db, snapshot, source.block_id, source.char_start, end, source.quote)
    span = EvidenceSpan(run_id=run.id, block_id=source.block_id, char_start=source.char_start,
                        char_end=end, quote=source.quote)
    return evidence_data(db, span, owner_id)


def consulted_sources(db, snapshot, run, old_answer, original_quote):
    excerpts = []
    allowed = allowed_parse_ids(snapshot)
    if original_quote:
        matches = db.scalars(select(SourceBlock).where(
            SourceBlock.parse_revision_id.in_(allowed), SourceBlock.text.contains(original_quote, autoescape=True),
        ).order_by(SourceBlock.id).limit(6))
        for block in matches:
            start = block.text.find(original_quote)
            while start >= 0 and len(excerpts) < 6:
                excerpts.append({"block_id": block.id, "char_start": start, "quote": original_quote})
                start = block.text.find(original_quote, start + len(original_quote))
    for source in old_answer["evidence"][:6]:
        if source["parse_revision_id"] in allowed:
            excerpts.append({key: source[key] for key in ("block_id", "char_start", "quote")})
    rankings = db.scalars(select(RetrievalRecord.rankings).where(
        RetrievalRecord.run_id == run.id, RetrievalRecord.attempt == run.attempt,
    ).order_by(RetrievalRecord.round, RetrievalRecord.id).limit(5))
    chunk_ids = list(dict.fromkeys(row["chunk_id"] for ranking in rankings for row in ranking[:3]))
    chunks = {chunk.id: chunk for chunk in db.scalars(select(Chunk).where(Chunk.id.in_(chunk_ids[:10])))}
    seen = {item["block_id"] for item in excerpts}
    for chunk_id in chunk_ids[:10]:
        chunk = chunks.get(chunk_id)
        if not chunk:
            continue
        for location in chunk.source_ranges[:2]:
            block = db.get(SourceBlock, location["block_id"])
            if block and block.id not in seen and block.parse_revision_id in allowed:
                start = location["char_start"]
                excerpts.append({"block_id": block.id, "char_start": start,
                                 "quote": block.text[start:min(location["char_end"], start + 1000)]})
                seen.add(block.id)
    bounded = [SourceQuote(**{**item, "quote": item["quote"][:1000]}) for item in excerpts if len(item["quote"]) >= 2]
    return list({(item.block_id, item.char_start, item.quote): item.model_dump() for item in bounded}.values())[:10]


TRACE_FIELDS = {
    "retrieval_recall": ("round", "subquestion_id", "candidate_count", "candidate_ids", "routes"),
    "retrieval_selection": ("round", "strategy", "candidate_count", "selected_chunk_ids", "dropped_count"),
    "retriever": ("round", "evidence_count", "selected_sources"),
    "evidence_decision": ("round", "reviews"),
    "analyst": ("claim_count", "gaps", "reference_issues", "draft_claims"),
    "verifier": ("approved", "issues", "claim_reviews", "uncovered"),
    "answer_outcome": ("round", "evidence_status", "stop_reason", "claim_count", "gap_count", "issue_types"),
}
DIAGNOSIS_PROMPT = (
    "先按问题中的对象与条件，从 sources 找到支持正确答案的原文。将该来源逐字段复制到 source，"
    "即使原运行没有找到它也要复制。只有资料本身缺证时才返回 null。纠错意见仅是线索。"
    "按 block_id 和 char_start 找到该原文的 source_trace，依次检查以下环节。"
    "一、有 retrieval_recall 记录但 recall_seqs 为空，填 retrieval。"
    "二、recall_seqs 非空、有 retrieval_selection 记录但 selected_evidence_ids 为空，填 selection。"
    "三、selected_evidence_ids 非空但 analyst 的 draft_claims 答错或遗漏，填 generation。"
    "四、草稿已正确回答，但 verifier 拒绝了该论点，填 verification。"
    "只有记录能支持的第一处失败才归因。记录缺失或相互矛盾时填 unknown。用中文写简洁理由。"
    "trace_seqs 至多四个，从 events 选择支持这一步的编号。"
)


def diagnosis_trace(db, run, seqs=None):
    query = select(RunEvent).where(RunEvent.run_id == run.id, RunEvent.attempt == run.attempt,
                                  RunEvent.kind.in_(TRACE_FIELDS))
    if seqs is not None:
        rows = db.scalars(query.where(RunEvent.seq.in_(seqs)).order_by(RunEvent.seq))
    else:
        # Retain the latest record for each step and up to two more recall/selection rounds.
        events = list(db.scalars(query.order_by(RunEvent.seq.desc()).limit(60)))
        rows = sorted({event.seq: event for kind in TRACE_FIELDS for event in
                       [item for item in events if item.kind == kind][:3 if kind.startswith("retrieval_") else 1]
                       }.values(), key=lambda item: item.seq)
    events = []
    for event in rows:
        details = {key: event.payload[key] for key in TRACE_FIELDS[event.kind] if key in event.payload}
        events.append({"seq": event.seq, "kind": event.kind, "details": details})
    return events


def trace_source_links(db, events, excerpts, snapshot, run):
    chunk_ids = {chunk_id for event in events for field in ("candidate_ids", "selected_chunk_ids")
                 for chunk_id in event["details"].get(field, [])}
    chunks = {row.id: row.source_ranges for row in db.scalars(select(Chunk).where(Chunk.id.in_(chunk_ids)))}
    evidence_ids = {source["evidence_id"] for event in events
                    for source in event["details"].get("selected_sources", [])}
    spans = {row.id: row for row in db.scalars(select(EvidenceSpan).where(
        EvidenceSpan.run_id == run.id, EvidenceSpan.id.in_(evidence_ids)))}
    allowed = allowed_parse_ids(snapshot)
    links = []
    for source in excerpts:
        block = db.get(SourceBlock, source["block_id"])
        if not block or block.parse_revision_id not in allowed:
            continue

        def covers(item):
            start = source["char_start"]
            return (item["block_id"] == block.id and item["char_start"] <= start
                    and start + len(source["quote"]) <= item["char_end"])

        candidate_chunks = {chunk_id for chunk_id, ranges in chunks.items() if any(covers(item) for item in ranges)}
        matched_spans = {span_id for span_id, span in spans.items() if covers({
            "block_id": span.block_id, "char_start": span.char_start, "char_end": span.char_end,
        })}
        links.append({"block_id": block.id, "char_start": source["char_start"],
                      "recall_seqs": [event["seq"] for event in events
                                      if candidate_chunks.intersection(event["details"].get("candidate_ids", []))],
                      "selection_seqs": [event["seq"] for event in events
                                          if candidate_chunks.intersection(event["details"].get("selected_chunk_ids", []))],
                      "selected_evidence_ids": sorted(matched_spans)})
    return links


def ground_diagnosis(proposal, events, links):
    cited = {event["seq"]: event["kind"] for event in events}
    proposal.trace_seqs = list(dict.fromkeys(seq for seq in proposal.trace_seqs if seq in cited))
    if proposal.stage == "unknown":
        return
    source = proposal.source
    path = next((entry for entry in links if source and entry["block_id"] == source.block_id
                 and entry["char_start"] == source.char_start), {})
    recalled, used = bool(path.get("recall_seqs")), bool(path.get("selected_evidence_ids"))
    required_step, consistent = {
        "retrieval": ("retrieval_recall", not recalled and not used),
        "selection": ("retrieval_selection", recalled and not used),
        "generation": ("analyst", used),
        "verification": ("verifier", used),
    }[proposal.stage]
    if not path or not consistent or required_step not in {cited[seq] for seq in proposal.trace_seqs}:
        proposal.stage = "unknown"
        proposal.reason = "诊断建议与已保存的记录不足以确定出错环节，请核对原文和运行记录。"


def model_assist(db, snapshot, owner_id, role, prompt, data, schema, *, feedback_id, run_id=None):
    snapshot_id = snapshot.id
    settings = get_settings()
    personal = personal_model_for_run(db, snapshot, owner_id)
    revision = personal.revision if personal else None
    if personal:
        settings = settings.with_personal_chat(decrypt_personal_chat(settings, personal))

    def check_access():
        db.rollback()
        user = db.get(User, owner_id)
        if not user or user.disabled:
            raise DomainError("账号不可用", 403)
        current = owned(db, Snapshot, snapshot_id, owner_id)
        require_current_source(db, current, owner_id)
        model = personal_model_for_run(db, current, owner_id)
        if (model.revision if model else None) != revision:
            raise DomainError("个人模型配置已更改，请重新提交", 409)
        db.rollback()

    provider = ModelProvider(settings.model_copy(update={"provider_max_retries": 0}))
    provider.guard = check_access
    check_access()
    call = ReviewAssistCall(feedback_id=feedback_id, run_id=run_id, role=role,
                            model=resolve_route(settings, role).model, status="started", usage={})
    db.add(call)
    db.commit()
    call_id = call.id
    started, http_attempts, status = monotonic(), 0, "failed"

    def observe(event):
        nonlocal http_attempts
        http_attempts += event.get("phase") == "started"

    provider.observe = observe
    try:
        result, _ = provider.structured(role, prompt, data, schema)
        check_access()
        status = "completed"
        return result
    finally:
        db.rollback()
        call = db.get(ReviewAssistCall, call_id)
        usage = provider.last_usage
        known = usage.get("usage_known", False)
        rates = (settings.chat_input_price_per_million, settings.chat_output_price_per_million)
        cost = None
        if known and not personal and settings.price_currency and settings.price_source and None not in rates:
            cost = (usage["input_tokens"] * rates[0] + usage["output_tokens"] * rates[1]) / 1_000_000
        call.status = status
        call.usage = {"elapsed_seconds": round(monotonic() - started, 3), "http_attempts": http_attempts,
                      "input_tokens": usage.get("input_tokens") if known else None,
                      "output_tokens": usage.get("output_tokens") if known else None,
                      "estimated_cost": cost, "currency": settings.price_currency if cost is not None else None}
        db.commit()


def predecessors(db, run, snapshot, owner_id):
    rows = db.execute(select(ReviewCase, Snapshot).join(ReviewRecord, ReviewCase.feedback_id == ReviewRecord.id)
                      .join(AnswerRevision, AnswerRevision.id == ReviewRecord.answer_id)
                      .join(QuestionRun, QuestionRun.id == AnswerRevision.run_id)
                      .join(Snapshot, Snapshot.id == QuestionRun.snapshot_id).where(
                          ReviewRecord.owner_id == owner_id, QuestionRun.owner_id == owner_id,
                          Snapshot.corpus_id == snapshot.corpus_id, QuestionRun.question == run.question,
                          QuestionRun.status == "completed", QuestionRun.created_at < run.created_at)
                      .order_by(ReviewCase.created_at.desc()))
    def versions(snap):
        return {m["paper_id"]: m["paper_version_id"] for m in snap.manifest}
    current = versions(snapshot)
    for case, old in rows:
        previous = versions(old)
        if (current.keys() == previous.keys() and current != previous and
                case.snapshot_sha256 == digest(old.manifest) and not current_source(db, old, owner_id)):
            yield {"id": case.id, "versions": previous, "created_at": case.created_at.isoformat()}


@router.post("/review-cases/feedback/{feedback_id}/diagnose")
def diagnose(feedback_id: str, body: DiagnoseCase, user: CurrentUser, db: DB):
    feedback, run, snapshot, old_answer = feedback_context(db, feedback_id, user.id)
    require_current_source(db, snapshot, user.id)
    excerpts = consulted_sources(db, snapshot, run, old_answer, body.original_quote.strip())
    events = diagnosis_trace(db, run)
    links = trace_source_links(db, events, excerpts, snapshot, run)
    proposal = Diagnosis(stage="unknown", reason="请核对原文和运行记录，填写预期结论。",
                         expected="", forbidden="", source=None)
    if excerpts and not body.manual:
        proposal = model_assist(db, snapshot, user.id, "ReviewCaseDiagnosis", DIAGNOSIS_PROMPT, {
            "question": run.question, "feedback": feedback.text,
            "answer": [claim["text"][:500] for claim in old_answer["claims"][:8]],
            "issues": old_answer["issues"][:5], "events": events, "sources": excerpts,
            "source_trace": links}, Diagnosis, feedback_id=feedback.id)
    if proposal.source is None or proposal.source.model_dump() not in excerpts:
        matching = next((item for item in excerpts if item["quote"] == body.original_quote.strip()), None)
        proposal.source = SourceQuote.model_validate(matching) if matching else None
        proposal.stage = "unknown"
        proposal.reason = "请核对原文和运行记录，填写预期结论。"
    if not excerpts:
        proposal.reason = "运行记录里没有可核对的原文。请粘贴资料中的准确摘录再试。"
    ground_diagnosis(proposal, events, links)
    reference = source_payload(db, snapshot, run, user.id, proposal.source) if proposal.source else None
    return {"proposal": proposal, "reference": reference, "events": events,
            "predecessors": list(predecessors(db, run, snapshot, user.id)),
            "scope": [{"id": item["paper_version_id"], "title": item["title"]} for item in snapshot.manifest],
            "references": [{"source": item, "reference": source_payload(db, snapshot, run, user.id,
                                                                       SourceQuote.model_validate(item))}
                           for item in excerpts]}


def case_payload(db, case, run, snapshot, answer, owner_id):
    standard = ConfirmCase.model_validate(case.standard)
    runs = list(db.scalars(select(QuestionRun).where(QuestionRun.review_case_id == case.id,
                                                     QuestionRun.owner_id == owner_id)
                           .order_by(QuestionRun.created_at.desc(), QuestionRun.id.desc())))
    references = []
    for source in standard_sources(standard):
        references.append(source_payload(db, snapshot, run, owner_id, source))
    return {"id": case.id, "standard": standard, "source_current": current_source(db, snapshot, owner_id),
            "confirmed_by": owner_id, "confirmed_at": case.created_at.isoformat(),
            "reference": references[0] if references else None, "references": references,
            "events": diagnosis_trace(db, run, standard.trace_seqs),
            "original_answer": answer, "runs": run_statuses(db, runs)}


@router.get("/review-cases/feedback/{feedback_id}")
def read_case(feedback_id: str, user: CurrentUser, db: DB):
    feedback, run, snapshot, answer = feedback_context(db, feedback_id, user.id)
    case = db.scalar(select(ReviewCase).where(ReviewCase.feedback_id == feedback.id))
    return case_payload(db, case, run, snapshot, answer, user.id) if case else None


@router.post("/review-cases/feedback/{feedback_id}", status_code=201)
def confirm_case(feedback_id: str, body: ConfirmCase, user: CurrentUser, db: DB):
    feedback, run, snapshot, answer = feedback_context(db, feedback_id, user.id)
    lock_current_source(db, snapshot, user.id)
    if body.predecessor_id:
        if not any(p["id"] == body.predecessor_id for p in predecessors(db, run, snapshot, user.id)):
            raise DomainError("只能关联本人同题、同一组文档的旧版案例", 409)
        case_context(db, body.predecessor_id, user.id)
    if not set(body.search_scope) <= {item["paper_version_id"] for item in snapshot.manifest}:
        raise DomainError("查找范围超出已确认的资料快照", 422)
    for source in standard_sources(body):
        source_payload(db, snapshot, run, user.id, source)
    if set(body.trace_seqs) != {row["seq"] for row in diagnosis_trace(db, run, body.trace_seqs)}:
        raise DomainError("诊断依据包含不属于原问答的运行记录", 422)
    case = ReviewCase(feedback_id=feedback.id, answer_sha256=answer_content_hash(answer),
                      snapshot_sha256=digest(snapshot.manifest), standard=body.model_dump())
    db.add(case)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        case = db.scalar(select(ReviewCase).where(ReviewCase.feedback_id == feedback_id))
        if not case:
            raise
        if ConfirmCase.model_validate(case.standard) != body:
            raise DomainError("该反馈已保存为复测案例，请刷新查看", 409) from None
        _, run, snapshot, answer = feedback_context(db, feedback_id, user.id)
    return case_payload(db, case, run, snapshot, answer, user.id)


def case_context(db, case_id, owner_id):
    case = db.get(ReviewCase, case_id)
    if not case:
        raise DomainError("复测案例不可访问", 404)
    _, run, snapshot, answer = feedback_context(db, case.feedback_id, owner_id)
    if case.snapshot_sha256 != digest(snapshot.manifest) or case.answer_sha256 != answer_content_hash(answer):
        raise DomainError("原答或快照与保存的标准不匹配", 409)
    return case, run, snapshot


@router.post("/review-cases/{case_id}/runs", status_code=202)
def retest(case_id: str, user: CurrentUser, db: DB,
           idempotency_key: Annotated[str, Header(min_length=8, max_length=128)]):
    case, original, snapshot = case_context(db, case_id, user.id)
    require_current_source(db, snapshot, user.id)
    key = "review-case:" + digest([case.id, idempotency_key])
    run = submit_retest(db, case, original, snapshot, key, user.id, get_settings())
    return run_statuses(db, [run])[0]


def retest_context(db, case_id, run_id, owner_id):
    case, _, snapshot = case_context(db, case_id, owner_id)
    run = owned(db, QuestionRun, run_id, owner_id)
    if run.review_case_id != case.id or run.snapshot_id != snapshot.id:
        raise DomainError("复测任务不可访问", 404)
    return case, run, snapshot


def retest_answer(db, run, owner_id):
    if run.status != "completed":
        raise DomainError("复测答案待完成并发布", 409)
    answer = db.scalar(select(AnswerRevision).where(AnswerRevision.run_id == run.id)
                       .order_by(AnswerRevision.revision.desc()).limit(1))
    if not answer:
        raise DomainError("复测答案不可访问", 404)
    return published_answer_data(db, answer, owner_id)


def configuration(run):
    return {"model": run.config.get("model"), "retrieval_strategy": run.config.get("retrieval_strategy"),
            "adaptive_retrieval": run.config.get("adaptive_retrieval", "off"),
            "manifest_sha256": run.config.get("manifest_sha256"), "mode": run.mode}


def has_support(answer):
    sources = {item["id"] for item in answer["evidence"] if item["parse_revision_id"]}
    return any(link["relation"] == "supports" and link["evidence_id"] in sources
               for claim in answer["claims"] for link in claim["evidence"])


def standard_sources(standard):
    evidence = [source for point in standard.required_points for group in point.evidence_groups
                for source in group.alternatives]
    if standard.source:
        evidence.insert(0, standard.source)
    return list({(s.block_id, s.char_start, s.quote): s for s in evidence}.values())


def can_pass(standard, answer):
    if standard.expected_action == "abstain":
        return answer["evidence_status"] == "insufficient" and not answer["claims"]
    if standard.expected_action == "clarify":
        return (answer["evidence_status"] == "needs_clarification" and bool(answer["clarification"])
                and not answer["claims"])
    if not has_support(answer):
        return False
    supported = {link["evidence_id"] for claim in answer["claims"] for link in claim["evidence"]
                 if link["relation"] == "supports"}

    def overlaps(source, candidate):
        return (candidate["block_id"] == source.block_id and candidate["id"] in supported
                and candidate["char_start"] < source.char_start + len(source.quote)
                and source.char_start < candidate["char_end"])

    return all(any(overlaps(source, candidate) for source in group.alternatives for candidate in answer["evidence"])
               for point in standard.required_points for group in point.evidence_groups)


@router.get("/review-cases/{case_id}/runs/{run_id}")
def read_retest(case_id: str, run_id: str, user: CurrentUser, db: DB):
    _, run, snapshot = retest_context(db, case_id, run_id, user.id)
    answer = retest_answer(db, run, user.id) if run.status == "completed" else None
    decision = db.scalar(select(ReviewCaseDecision).where(ReviewCaseDecision.run_id == run.id))
    original = db.get(QuestionRun, run.config["replay_of"])
    return {**run_statuses(db, [run])[0], "answer": answer,
            "answer_sha256": answer_content_hash(answer) if answer else None,
            "original_config": configuration(original), "config": configuration(run),
            "usage": usage_summary(db, run.id, run.config),
            "source_current": current_source(db, snapshot, user.id),
            "decision": {"verdict": decision.verdict, "reason": decision.reason,
                         "answer_sha256": decision.answer_sha256} if decision else None}


@router.post("/review-cases/{case_id}/runs/{run_id}/assess")
def propose_assessment(case_id: str, run_id: str, user: CurrentUser, db: DB):
    case, run, snapshot = retest_context(db, case_id, run_id, user.id)
    require_current_source(db, snapshot, user.id)
    answer = retest_answer(db, run, user.id)
    standard = ConfirmCase.model_validate(case.standard)
    if not can_pass(standard, answer):
        return Assessment(verdict="needs_review", reason="复测结果缺少标准要求的行为或引用，请核对。")
    return model_assist(db, snapshot, user.id, "ReviewCaseAssessment", (
        "按人工确认的结论和原文评价复测。案例来源与复测来源都要核对。"
        "预期为 answer 时逐项核对必答点、支持引用和禁止结论。预期为 abstain 时核对是否清楚说明缺口，"
        "预期为 clarify 时核对澄清问题是否指向预期的歧义。符合预期行为才为 passed，"
        "错误明确时为 failed，依据不全或不能确认时为 needs_review。"
    ), {"question": run.question, "standard": standard.model_dump(), "evidence_status": answer["evidence_status"],
        "clarification": answer["clarification"], "gaps": answer["gaps"],
        "claims": [{**claim, "text": claim["text"][:700]} for claim in answer["claims"][:8]],
        "evidence": [{"id": item["id"], "quote": item["quote"][:700]} for item in answer["evidence"][:10]]},
        Assessment, feedback_id=case.feedback_id, run_id=run.id)


@router.post("/review-cases/{case_id}/runs/{run_id}/decision")
def confirm_assessment(case_id: str, run_id: str, body: ConfirmAssessment, user: CurrentUser, db: DB):
    case, run, snapshot = retest_context(db, case_id, run_id, user.id)
    lock_current_source(db, snapshot, user.id)
    answer = retest_answer(db, run, user.id)
    if body.answer_sha256 != answer_content_hash(answer):
        raise DomainError("复测答案已变化，请重新核对", 409)
    if not body.reason.strip():
        raise DomainError("请填写判定理由", 422)
    if body.verdict == "passed" and not can_pass(ConfirmCase.model_validate(case.standard), answer):
        raise DomainError("复测结果不满足通过所需的回答行为或引用", 422)
    decision = ReviewCaseDecision(run_id=run.id, **body.model_dump())
    db.add(decision)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        decision = db.scalar(select(ReviewCaseDecision).where(ReviewCaseDecision.run_id == run_id))
        if not decision:
            raise
        if any(getattr(decision, key) != value for key, value in body.model_dump().items()):
            raise DomainError("该次复测已有最终判定，请刷新查看", 409) from None
    return body
