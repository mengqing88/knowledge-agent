from datetime import timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.access import require_role
from app.core.auth import (
    CurrentUser,
    LoginThrottle,
    client_host,
    create_session,
    hash_password,
    token_hash,
    verify_password,
)
from app.core.config import Settings, get_settings
from app.core.db import get_db
from app.core.errors import DomainError
from app.core.models import (
    AnswerApprovalRecord,
    Corpus,
    LoginSession,
    Membership,
    ModelCall,
    Paper,
    PaperVersion,
    PersonalModel,
    QuestionRun,
    RunEvent,
    Snapshot,
    User,
    now,
)
from app.core.personal_models import delete_personal_model, save_personal_model
from app.core.schemas import (
    CorpusCreate,
    DocumentUpdate,
    Login,
    MemberCreate,
    MemberDisable,
    MemberPassword,
    PersonalModelUpdate,
    Register,
    RetentionCleanup,
    RoleUpdate,
    RunCreate,
)
from app.integrations.personal_endpoint import normalize_endpoint
from app.jobs.metrics import service_metrics
from app.jobs.services import TERMINAL, create_run, emit, owned, run_data, transition_task
from app.knowledge import retention as retention_module

router = APIRouter()
DB = Annotated[Session, Depends(get_db)]
throttle = LoginThrottle()


def user_data(user):
    return {"id": user.id, "username": user.username}


@router.post("/api/auth/login")
def login(body: Login, request: Request, response: Response, db: DB):
    settings = get_settings()
    host = client_host(request)
    wait = throttle.blocked_for(body.username, host)
    if wait:
        raise DomainError(f"登录失败次数过多，请 {wait} 秒后再试", 429, "login_rate_limited")
    user = db.scalar(select(User).where(User.username == body.username))
    if not user or not verify_password(body.password, user.password_hash):
        throttle.record_failure(body.username, host)
        raise DomainError("账号或密码错误", 401)
    if user.disabled:
        raise DomainError("账号已停用，请联系管理员", 401, "account_disabled")
    throttle.clear(body.username, host)
    hours = settings.session_hours
    token = create_session(db, user, hours)
    set_session_cookie(response, token, hours, settings)
    return user_data(user)


def set_session_cookie(response, token, hours, settings):
    response.set_cookie("kb_session", token, httponly=True, samesite="strict",
                        secure=settings.session_cookie_secure, max_age=hours * 3600)


@router.post("/api/auth/register", status_code=201)
def register(body: Register, response: Response, db: DB):
    if db.scalar(select(User).where(User.username == body.username)):
        raise DomainError("该账号已存在，请直接登录", 409)
    user = User(username=body.username, password_hash=hash_password(body.password))
    db.add(user)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise DomainError("该账号已存在，请直接登录", 409) from None
    settings = get_settings()
    hours = settings.session_hours
    token = create_session(db, user, hours)
    set_session_cookie(response, token, hours, settings)
    return user_data(user)


@router.get("/api/auth/me")
def me(user: CurrentUser):
    return user_data(user)


def personal_model_data(current):
    return JSONResponse({"enabled": current.enabled if current else False,
                         "base_url": current.base_url if current else "", "model": current.model if current else "",
                         "has_api_key": current is not None}, headers={"Cache-Control": "no-store"})


@router.get("/api/auth/me/chat-model")
def read_personal_model(user: CurrentUser, db: DB):
    return personal_model_data(db.get(PersonalModel, user.id))


@router.put("/api/auth/me/chat-model")
def update_personal_model(body: PersonalModelUpdate, user: CurrentUser, db: DB,
                          settings: Annotated[Settings, Depends(get_settings)]):
    model = body.model.strip()
    if not model or any(ord(char) < 32 for char in model):
        raise DomainError("请填写服务商提供的模型名", 422, "personal_model_name_invalid")
    try:
        base_url = normalize_endpoint(body.base_url)
    except ValueError as exc:
        raise DomainError(str(exc), 422, "personal_model_endpoint") from None
    if len(base_url) > 512 or (body.api_key and (body.api_key in base_url or body.api_key in model)):
        raise DomainError("请分别填写 API 地址、模型名和密钥", 422, "personal_model_invalid")
    current = save_personal_model(db, settings, user.id, base_url, model, body.api_key, body.enabled)
    return personal_model_data(current)


@router.delete("/api/auth/me/chat-model")
def remove_personal_model(user: CurrentUser, db: DB):
    delete_personal_model(db, user.id)
    return personal_model_data(None)


@router.post("/api/auth/logout")
def logout(request: Request, response: Response, db: DB):
    token = request.cookies.get("kb_session", "")
    session = db.scalar(select(LoginSession).where(LoginSession.token_hash == token_hash(token)))
    if session:
        db.delete(session)
        db.commit()
    response.delete_cookie("kb_session")
    return {"message": "已退出登录"}


@router.patch("/api/corpora/{corpus_id}")
def rename_corpus(corpus_id: str, body: CorpusCreate, db: DB, user: CurrentUser):
    require_role(db, corpus_id, user.id, "admin")
    if not body.name.strip():
        raise DomainError("知识库名称不能为空")
    corpus = db.get(Corpus, corpus_id)
    corpus.name = body.name.strip()
    db.commit()
    return {"id": corpus.id, "name": corpus.name}


@router.get("/api/corpora/{corpus_id}/members")
def members(corpus_id: str, db: DB, user: CurrentUser):
    require_role(db, corpus_id, user.id, "admin")
    corpus = db.get(Corpus, corpus_id)
    return [{"id": u.id, "username": u.username, "role": m.role, "is_owner": u.id == corpus.owner_id}
            for m, u in db.execute(select(Membership, User).join(User).where(Membership.corpus_id == corpus_id))]


@router.post("/api/corpora/{corpus_id}/members", status_code=201)
def add_member(corpus_id: str, body: MemberCreate, db: DB, user: CurrentUser):
    require_role(db, corpus_id, user.id, "admin")
    member = db.scalar(select(User).where(User.username == body.username))
    if member and db.scalar(select(Membership).where(
            Membership.corpus_id == corpus_id, Membership.user_id == member.id)):
        raise DomainError("该账号已是本知识库成员", 409)
    if not member:
        if not body.password:
            raise DomainError("新账号需要设置至少 8 位密码")
        member = User(username=body.username, password_hash=hash_password(body.password))
        db.add(member)
        db.flush()
    elif body.password:
        raise DomainError("已有账号请留空密码；共享知识库不会重置其密码")
    db.add(Membership(corpus_id=corpus_id, user_id=member.id, role=body.role))
    db.commit()
    return {**user_data(member), "role": body.role}


def editable_member(db, corpus_id, user_id):
    if db.get(Corpus, corpus_id).owner_id == user_id:
        raise DomainError("不能移除或降级知识库创建者", 409)
    membership = db.scalar(select(Membership).where(
        Membership.corpus_id == corpus_id, Membership.user_id == user_id))
    if not membership:
        raise DomainError("成员不存在", 404)
    return membership


@router.patch("/api/corpora/{corpus_id}/members/{user_id}")
def change_role(corpus_id: str, user_id: str, body: RoleUpdate, db: DB, user: CurrentUser):
    require_role(db, corpus_id, user.id, "admin")
    editable_member(db, corpus_id, user_id).role = body.role
    db.commit()
    return {"message": "角色已更新"}


@router.delete("/api/corpora/{corpus_id}/members/{user_id}")
def remove_member(corpus_id: str, user_id: str, db: DB, user: CurrentUser):
    require_role(db, corpus_id, user.id, "admin")
    db.delete(editable_member(db, corpus_id, user_id))
    for run in db.scalars(select(QuestionRun).join(Snapshot).where(
            Snapshot.corpus_id == corpus_id, QuestionRun.owner_id == user_id,
            QuestionRun.status.in_(["queued", "running"])).with_for_update()):
        run.cancel_requested = True
        transition_task(run, "cancelled")
        run.lease_until = None
        emit(db, run.id, run.attempt, "cancelled", {"message": "知识库访问权限已被撤销"})
    db.commit()
    return {"message": "成员已移除"}


@router.patch("/api/documents/{paper_id}")
def edit_document(paper_id: str, body: DocumentUpdate, db: DB, user: CurrentUser):
    paper = db.get(Paper, paper_id)
    if not paper or paper.deleted:
        raise DomainError("文档不存在", 404)
    require_role(db, paper.corpus_id, user.id, "editor")
    if not body.title:
        raise DomainError("标题不能为空")
    paper.title, paper.folder, paper.tags = body.title, body.folder, body.tags
    db.commit()
    return {"id": paper.id, **body.model_dump()}


@router.delete("/api/documents/{paper_id}")
def delete_document(paper_id: str, db: DB, user: CurrentUser):
    paper = db.scalar(select(Paper).where(Paper.id == paper_id).with_for_update())
    if not paper or paper.deleted:
        raise DomainError("文档不存在", 404)
    require_role(db, paper.corpus_id, user.id, "editor")
    paper.deleted = True
    from app.core.models import PolicyAudit
    from app.knowledge.publications import installed
    if installed(db):
        from app.knowledge.policy_cache import queue_invalidation
        queue_invalidation(db, paper, "delete:"+paper.id)
        db.add(PolicyAudit(corpus_id=paper.corpus_id))
    for version in db.scalars(select(PaperVersion).where(
            PaperVersion.paper_id == paper_id,
            PaperVersion.status.in_(("uploaded", "parsing", "indexing")),
    ).with_for_update()):
        transition_task(version, "cancelled")
        version.error = "文档已移出知识库，入库任务已停止"
        version.lease_until = None
    db.commit()
    return {"message": "文档已移出知识库，停止新检索；历史引用仍保留"}


@router.post("/api/question-runs/{run_id}/replay", status_code=202)
def replay(run_id: str, db: DB, user: CurrentUser,
           idempotency_key: Annotated[str, Header(min_length=8, max_length=128)]):
    previous = owned(db, QuestionRun, run_id, user.id)
    if previous.review_case_id:
        raise DomainError("请从个人复测案例或批次重新发起", 409, "use_review_case_retest")
    if previous.owner_id != user.id:
        raise DomainError("只有问题发起人可以重试", 403)
    if previous.status not in TERMINAL:
        raise DomainError("请等待当前任务结束", 409)
    question = previous.question
    if previous.status == "rejected":
        decision = db.scalar(select(AnswerApprovalRecord).where(AnswerApprovalRecord.run_id == previous.id))
        if decision and decision.reason:
            question += "\n\n请根据人工审核意见修订答案。审核意见：" + decision.reason
    run = create_run(db, RunCreate(snapshot_id=previous.snapshot_id, question=question,
                                   mode=previous.mode, parent_run_id=previous.parent_run_id),
                     idempotency_key, user.id, get_settings(), replay_of=run_id)
    return run_data(db, run, user.id)


def member_in_corpus(db, corpus_id, user_id):
    membership = db.scalar(select(Membership).where(
        Membership.corpus_id == corpus_id, Membership.user_id == user_id))
    if not membership:
        raise DomainError("该账号不是本知识库成员", 404)
    return membership


@router.post("/api/corpora/{corpus_id}/members/{user_id}/disable")
def set_member_disabled(corpus_id: str, user_id: str, body: MemberDisable, user: CurrentUser, db: DB):
    """Account-level disable. Sessions are revoked; historical records are kept."""
    require_role(db, corpus_id, user.id, "admin")
    target = db.get(User, user_id)
    if not target:
        raise DomainError("账号不存在", 404)
    corpus = db.get(Corpus, corpus_id)
    if target.id == corpus.owner_id:
        raise DomainError("不能停用知识库创建者，请先转移归属", 409, "owner_protected")
    if body.disabled and not body.confirm_all_corpora:
        raise DomainError("停用是账号级操作，该账号在所有知识库都会失去访问；请确认后重试",
                          409, "confirm_required")
    member_in_corpus(db, corpus_id, user_id)
    target.disabled = body.disabled
    if body.disabled:
        db.execute(delete(LoginSession).where(LoginSession.user_id == target.id))
    db.commit()
    return {"id": target.id, "username": target.username, "disabled": target.disabled,
            "sessions_revoked": bool(body.disabled)}


@router.post("/api/corpora/{corpus_id}/members/{user_id}/password")
def reset_member_password(corpus_id: str, user_id: str, body: MemberPassword, user: CurrentUser, db: DB):
    """Admin sets a new password; every existing session of that account is revoked."""
    require_role(db, corpus_id, user.id, "admin")
    member_in_corpus(db, corpus_id, user_id)
    target = db.get(User, user_id)
    if not target:
        raise DomainError("账号不存在", 404)
    target.password_hash = hash_password(body.password)
    db.execute(delete(LoginSession).where(LoginSession.user_id == target.id))
    db.commit()
    return {"id": target.id, "username": target.username, "sessions_revoked": True}


TERMINAL_RUN_STATES = ("completed", "failed", "cancelled", "rejected")


@router.get("/api/corpora/{corpus_id}/retention-preview")
def retention_preview(corpus_id: str, user: CurrentUser, db: DB, days: int = Query(90, ge=1, le=3650)):
    """Read-only: what a cleanup run would touch. Nothing is deleted here.

    Account-level artefacts (expired login sessions) are not corpus scoped and are
    deliberately left out until there is a platform administrator role.
    """
    require_role(db, corpus_id, user.id, "admin")
    cutoff = now() - timedelta(days=days)
    corpus_runs = select(QuestionRun.id).join(Snapshot).where(Snapshot.corpus_id == corpus_id)
    old_runs = select(QuestionRun.id).where(
        QuestionRun.id.in_(corpus_runs), QuestionRun.status.in_(TERMINAL_RUN_STATES),
        QuestionRun.created_at < cutoff)
    old_run_ids = list(db.scalars(old_runs))
    run_count = len(old_run_ids)
    event_count = db.scalar(select(func.count()).select_from(RunEvent).where(
        RunEvent.run_id.in_(old_run_ids))) if old_run_ids else 0
    call_count = db.scalar(select(func.count()).select_from(ModelCall).where(
        ModelCall.run_id.in_(old_run_ids))) if old_run_ids else 0
    oldest_run = db.scalar(select(func.min(QuestionRun.created_at)).where(
        QuestionRun.id.in_(old_run_ids))) if old_run_ids else None
    superseded = db.execute(select(func.count(PaperVersion.id), func.coalesce(func.sum(PaperVersion.byte_size), 0)).join(
        Paper).where(Paper.corpus_id == corpus_id, PaperVersion.is_active.is_(False),
                     PaperVersion.status == "ready", PaperVersion.created_at < cutoff)).one()
    oldest_version = db.scalar(select(func.min(PaperVersion.created_at)).join(Paper).where(
        Paper.corpus_id == corpus_id, PaperVersion.is_active.is_(False),
        PaperVersion.status == "ready"))
    return {
        "days": days, "cutoff": cutoff.isoformat(), "read_only": True,
        "categories": {
            "question_runs": {"count": run_count,
                              "oldest": oldest_run.isoformat() if oldest_run else None},
            "run_events": {"count": event_count},
            "model_calls": {"count": call_count},
            "superseded_versions": {"count": superseded[0], "bytes": int(superseded[1]),
                                    "oldest": oldest_version.isoformat() if oldest_version else None},
        },
        "out_of_scope": ["过期的登录会话（账号级，需平台管理员）", "Milvus 中无索引引用的集合",
                         "tmp 下的重排运行目录"],
        "note": "本接口只统计，不删除任何记录；删除入口需要单独确认与备份。",
    }


@router.post("/api/corpora/{corpus_id}/retention-cleanup")
def retention_cleanup(corpus_id: str, body: RetentionCleanup, user: CurrentUser, db: DB):
    """Delete only diagnostic rows of old terminal runs, after writing a backup.

    Runs, answers, evidence, snapshots and document versions stay untouched so a
    historical answer can still be re-checked. The caller must type the confirm
    phrase; the backup path and SHA-256 are returned for the audit trail.
    """
    require_role(db, corpus_id, user.id, "admin")
    try:
        result = retention_module.cleanup_diagnostics(
            db, corpus_id, body.days, body.categories, user.id)
    except ValueError as exc:
        raise DomainError(str(exc)) from exc
    db.commit()
    return result


@router.get("/api/corpora/{corpus_id}/service-metrics")
def corpus_service_metrics(corpus_id: str, user: CurrentUser, db: DB, days: int = Query(7, ge=1, le=90),
                           purpose: Literal["business", "revision", "retest"] = "business"):
    """Fixed-window service metrics. Every figure names its source and coverage.

    Admin only: these counts describe other members' runs as well as the caller's.
    """
    require_role(db, corpus_id, user.id, "admin")
    return service_metrics(db, corpus_id, now() - timedelta(days=days), purpose, user.id)
