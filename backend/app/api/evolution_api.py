"""Editor workbench. Only explicit admin decisions may change the live policy."""
from datetime import date, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.adaptive_retrieval import suggest_path
from app.agents.dispatch_learning import replay
from app.agents.governance import digest
from app.agents.policy_constraints import CITIES, check
from app.agents.policy_lab import ROLES, extract, query
from app.core.access import require_role
from app.core.auth import CurrentUser
from app.core.config import get_settings
from app.core.db import get_db
from app.core.errors import DomainError
from app.core.models import (
    AnswerRevision,
    IndexRevision,
    Paper,
    PaperVersion,
    PolicyAudit,
    PolicyDraft,
    PolicyPublication,
    QuestionRun,
    RoutingDecision,
    Snapshot,
    now,
)
from app.core.schemas import RunCreate, StrictModel
from app.jobs.capacity import lock_workload, pending_jobs
from app.jobs.services import create_run, create_snapshot
from app.knowledge.evolution import documents, history, manifest, overview, preview, run_inspection
from app.knowledge.impact import _current_version
from app.knowledge.policy_cache import intent, lookup
from app.knowledge.publications import latest, parse_for, switch, today, utc

router = APIRouter(prefix="/api/corpora/{corpus_id}/evolution")
DB = Annotated[Session, Depends(get_db)]


class Historical(StrictModel):
    day: date
    known_at: datetime
    question: str = Field(min_length=2, max_length=1000)


class Decision(StrictModel):
    note: str = Field(min_length=3, max_length=1000)


class Release(Decision):
    fingerprint: str = Field(min_length=64, max_length=64)
    action: Literal["publish", "reject"]


class Resolution(Decision):
    issue: str
    clause_id: str


class Route(StrictModel):
    question: str = Field(min_length=2, max_length=1000)
    calls: int = Field(default=8, ge=1, le=20)
    execute: bool = False
    plan_id: str | None = None
    compare: Literal["fast", "full"] | None = None


class StrategyChange(Decision):
    fingerprint: str
    action: Literal["activate", "rollback"]


def guard(db, corpus_id, user, note=None, *, admin=False):
    lock_workload(db)
    require_role(db, corpus_id, user.id, "admin" if admin else "editor")
    if note is not None and len(note.strip()) < 3:
        raise DomainError("请填写至少三个字的操作理由")


def lock_papers(db, corpus_id):
    return {p.id: p for p in db.scalars(select(Paper).where(Paper.corpus_id == corpus_id,
            Paper.deleted.is_(False)).order_by(Paper.id).with_for_update().execution_options(populate_existing=True))}


@router.get("")
def workspace(corpus_id: str, user: CurrentUser, db: DB):
    role = require_role(db, corpus_id, user.id, "editor")
    return dict(**overview(db, corpus_id), admin=role == "admin")


@router.post("/history")
def historical_query(corpus_id: str, body: Historical, user: CurrentUser, db: DB):
    require_role(db, corpus_id, user.id, "editor")
    if body.known_at.tzinfo is None or utc(body.known_at) > now():
        raise DomainError("获知时间需携带时区且不能晚于当前时间")
    return history(db, corpus_id, body.day.isoformat(), utc(body.known_at), body.question)


def proposal_context(db, corpus_id, draft_id):
    papers = lock_papers(db, corpus_id)
    draft = db.get(PolicyDraft, draft_id)
    version = db.get(PaperVersion, draft.version_id) if draft else None
    if not version or version.paper_id not in papers:
        raise DomainError("草案不存在", 404)
    return draft, version, papers[version.paper_id]


def ensure_base(db, paper, draft):
    current, event = _current_version(db, paper.id), latest(db, paper.id)
    if not current or current.id != draft.base_id or not event or event.id != draft.base_event:
        raise DomainError("基准版本已变化，请重新提交草案", 409)


def indexed(db, version):
    parse = parse_for(db, version.id)
    if version.status != "ready" or not parse or not db.scalar(select(IndexRevision.id).where(
            IndexRevision.parse_revision_id == parse, IndexRevision.status == "ready")):
        raise DomainError("目标版本尚未就绪", 409)


@router.post("/drafts/{draft_id}/preview")
def simulate(corpus_id: str, draft_id: str, user: CurrentUser, db: DB):
    guard(db, corpus_id, user)
    draft, version, paper = proposal_context(db, corpus_id, draft_id)
    if draft.status not in ("draft", "review"):
        raise DomainError("草案已有最终决定", 409)
    ensure_base(db, paper, draft)
    indexed(db, version)
    report = preview(db, corpus_id, version, draft)
    draft.status, draft.fingerprint, draft.report = "review", report["fingerprint"], report
    db.commit()
    return report


@router.post("/drafts/{draft_id}/decide")
def decide(corpus_id: str, draft_id: str, body: Release, user: CurrentUser, db: DB):
    guard(db, corpus_id, user, body.note, admin=True)
    draft, version, paper = proposal_context(db, corpus_id, draft_id)
    signature = digest([user.id, draft.id, body.model_dump()])
    if draft.decision.get("signature") == signature:
        return draft.decision
    if draft.status != "review" or draft.fingerprint != body.fingerprint:
        raise DomainError("请先查看最新预演报告", 409)
    if body.action == "publish":
        if draft.effective_on > today():
            raise DomainError("尚未到生效日期，不能提前切换线上版本", 409)
        ensure_base(db, paper, draft)
        indexed(db, version)
        fresh = preview(db, corpus_id, version, draft)
        if fresh["fingerprint"] != draft.fingerprint:
            raise DomainError("文档或历史答复已变化，请重新预演", 409)
        if fresh["ci"]["status"] == "blocked":
            raise DomainError("存在同一条件下无法同时满足的费用上下限，请修订后重新提交", 409)
        switch(db, paper, version, draft.base_id, draft.effective_on, "publish", user.id, body.note, signature)
        draft.status = "published"
    else:
        draft.status = "rejected"
    draft.decision = dict(signature=signature, status=draft.status, by=user.id, note=body.note, at=now().isoformat())
    db.commit()
    return draft.decision


@router.post("/events/{event_id}/rollback")
def rollback(corpus_id: str, event_id: str, body: Decision, user: CurrentUser, db: DB):
    guard(db, corpus_id, user, body.note, admin=True)
    papers = lock_papers(db, corpus_id)
    event = db.get(PolicyPublication, event_id)
    if not event or event.paper_id not in papers:
        raise DomainError("发布记录不存在", 404)
    key = digest(["rollback", event_id, user.id, body.note])
    prior = db.scalar(select(PolicyPublication).where(PolicyPublication.request_key == key))
    if prior:
        return {"id": prior.id}
    current = _current_version(db, event.paper_id)
    if (not current or current.id != event.version_id or latest(db, event.paper_id).id != event.id
            or event.action not in ("publish", "upload") or not event.previous_id):
        raise DomainError("只能回滚最近一次仍生效且有前版的发布", 409)
    previous = db.get(PaperVersion, event.previous_id)
    indexed(db, previous)
    result = switch(db, papers[event.paper_id], previous, current.id, today(), "rollback", user.id, body.note, key)
    db.commit()
    return {"id": result.id}


@router.post("/inspect")
def inspect_now(corpus_id: str, user: CurrentUser, db: DB):
    require_role(db, corpus_id, user.id, "editor")
    task = PolicyAudit(corpus_id=corpus_id)
    db.add(task)
    run_inspection(db, task)
    db.commit()
    return {"id": task.id, "report": task.report}


@router.post("/audits/{audit_id}/resolve")
def resolve(corpus_id: str, audit_id: str, body: Resolution, user: CurrentUser, db: DB):
    guard(db, corpus_id, user, body.note, admin=True)
    lock_papers(db, corpus_id)
    task = db.get(PolicyAudit, audit_id)
    if not task or task.corpus_id != corpus_id:
        raise DomainError("巡检记录不存在", 404)
    current_audit = db.scalar(select(PolicyAudit.id).where(PolicyAudit.corpus_id == corpus_id,
                              PolicyAudit.status == "completed").order_by(PolicyAudit.created_at.desc()).limit(1))
    if (current_audit != audit_id or task.report.get("manifest") != manifest(documents(db, corpus_id))
            or task.report.get("day") != today()):
        raise DomainError("裁决依据已失效，请重新巡检", 409)
    finding = next((f for f in task.report["findings"] if f["id"] == body.issue), None)
    if not finding or finding["kind"] != "conflict" or body.clause_id not in finding["eligible"]:
        raise DomainError("请选择该争议中仍适用的证据", 409)
    record = dict(by=user.id, clause_id=body.clause_id, note=body.note)
    prior = task.decisions.get(body.issue)
    if prior:
        if any(prior[k] != v for k, v in record.items()):
            raise DomainError("已有裁决，请刷新", 409)
        return prior
    record["at"] = now().isoformat()
    task.decisions = {**task.decisions, body.issue: record}
    db.commit()
    return record


@router.get("/strategy")
def strategy(corpus_id: str, user: CurrentUser, db: DB):
    require_role(db, corpus_id, user.id, "editor")
    return replay(db, corpus_id, documents(db, corpus_id), get_settings())


@router.post("/strategy")
def decide_strategy(corpus_id: str, body: StrategyChange, user: CurrentUser, db: DB):
    guard(db, corpus_id, user, body.note, admin=True)
    lock_papers(db, corpus_id)
    report = replay(db, corpus_id, documents(db, corpus_id), get_settings())
    if (body.fingerprint != report["fingerprint"] or
            (body.action == "activate" and (not report["eligible"] or report["enabled"])) or
            (body.action == "rollback" and not report["enabled"])):
        raise DomainError("策略状态已变化、对照不足或存在退步，请重新评估", 409)
    db.add(RoutingDecision(corpus_id=corpus_id, scope=report["scope"], actor_id=user.id,
                           action=body.action, note=body.note, report=report))
    db.commit()
    return {"action": body.action}


def clarification(question, ci):
    semantic = intent(question)
    if not semantic:
        return None
    topic, role = semantic
    rules = [r for r in ci["rules"] if r["topic"] == topic]
    if not role and any(r["role"] for r in rules):
        return dict(prompt="请选择适用的人员身份", choices=[
            dict(label=r, question=f"{r}的{topic}费用上限是多少元？") for r in ROLES])
    places = {r["city"] for r in rules if r["city"] and r["role"] in ("", role)}
    if places:
        return dict(prompt="请确认出差地区，其他地区可直接修改问题", choices=[
            dict(label=c, question=f"{role}在{c}出差的{topic}费用上限是多少元？") for c in CITIES if c in places])
    return None


@router.post("/route")
def route(corpus_id: str, body: Route, user: CurrentUser, db: DB):
    """Compare a zero-call local path with bounded Agent execution, never silently spend."""
    guard(db, corpus_id, user)
    settings = get_settings()
    docs = documents(db, corpus_id)
    if not docs or len(docs) > 100:
        raise DomainError("当前调度需要 1–100 份可用资料", 409)
    question = body.question.strip()
    if len(question) < 2:
        raise DomainError("请输入要核对的问题")
    day = today()
    local = query(extract(docs), question, day)
    ci = check(docs, day, {"findings": [], "stale_quotes": []})
    followup = clarification(question, ci)
    if followup:
        local = dict(status="clarify", message=followup["prompt"], evidence=[])
    elif (any(city in question for city in CITIES) or ci["witnesses"] or ci["truncated"] or ci["unparsed"]
          or any(r["topic"] in question and (r["city"] or r["period"] != "未指定" or
                 r["measure"] != "费用" or r["bound"] != "max") for r in ci["rules"])):
        local = dict(status="verify", message="需要核对地区、条件或冲突条款，请使用完整核验", evidence=[])
    risk = local["status"] in ("conflict", "clarify", "verify")
    strategy = replay(db, corpus_id, docs, settings)
    cached = None if body.compare or risk else lookup(db, settings, corpus_id, user.id, question, docs, local, ci)
    calls = min(settings.max_model_calls, body.calls)
    fast = (suggest_path(question, len(docs), False)["suggestion"] == "fast"
            and settings.evidence_gate_enabled and settings.max_retrieval_rounds > 1)
    prior = db.execute(select(QuestionRun.status, AnswerRevision.evidence_status).select_from(QuestionRun)
        .join(Snapshot, Snapshot.id == QuestionRun.snapshot_id)
        .outerjoin(AnswerRevision, AnswerRevision.run_id == QuestionRun.id)
        .where(Snapshot.corpus_id == corpus_id, QuestionRun.owner_id == user.id, QuestionRun.question == question,
               QuestionRun.status.in_(("completed", "failed", "rejected")))
        .order_by(QuestionRun.created_at.desc()).limit(10)).all()
    poor = any(status != "completed" or evidence != "supported" for status, evidence in prior)
    route = "fast" if fast and not risk and not poor and not strategy["active"] else "full"
    if body.compare == "fast" and (risk or not fast):
        raise DomainError("当前问题不满足快速路径的条件")
    if body.compare:
        route = body.compare
    busy = pending_jobs(db) >= max(1, settings.max_pending_jobs * 3 // 4)
    if busy or calls < (3 if route == "fast" else 5):
        route = "local"
    if followup:
        route = "clarify"
    elif cached:
        route = "cache"
    token = digest([manifest(docs), question, user.id, calls, route, day, body.compare, strategy["active"]])
    result = dict(route=route, plan_id=token, calls=calls if route != "local" else 0, local=local,
                  history=len(prior), prior_issue=poor, busy=busy, risk=risk, cost_limit=settings.max_run_cost)
    result.update(clarification=followup, cached=cached, strategy_active=strategy["active"])
    if route in ("clarify", "cache"):
        result["calls"] = 0
    if not body.execute:
        return result
    if body.plan_id != token or route not in ("fast", "full"):
        raise DomainError("调度条件已变化或预算不足，请重新评估", 409)
    policy = settings.model_copy(update={"max_model_calls": calls,
                                         "adaptive_retrieval": "active" if route == "fast" else "off"})
    snapshot = create_snapshot(db, corpus_id, [d["id"] for d in docs], user.id, policy,
                               key="lab-snapshot:"+token, commit=False)
    run = create_run(db, RunCreate(snapshot_id=snapshot.id, question=question), "lab-run:"+token, user.id, policy,
                     impact_origin={"kind": "dispatch", "plan": token, "route": route}, commit=False)
    db.commit()
    return {**result, "run_id": run.id, "status": run.status}
