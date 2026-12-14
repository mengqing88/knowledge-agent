import asyncio
import base64
import codecs
import hashlib
import json
import logging
import mimetypes
import os
import re
import shutil
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from fastapi import Depends, FastAPI, File, Form, Header, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session as DBSession

from app.agents.governance import digest, usage_summary
from app.agents.progress import progress_event
from app.agents.timeline import timeline
from app.core.access import check_snapshot_access, corpus_role, lock_snapshot_publication, require_role
from app.core.auth import CurrentUser, current_user
from app.core.config import ROOT, get_settings
from app.core.db import Session, get_db
from app.core.errors import DomainError, ProviderError
from app.core.models import (
    AcceptedAnswerExperience,
    AnswerApprovalRecord,
    AnswerRevision,
    Corpus,
    EvidenceSpan,
    ExternalOperation,
    IndexRevision,
    MCPInvocation,
    Membership,
    ModelCall,
    Paper,
    PaperVersion,
    ParseRevision,
    PolicyDraft,
    QuestionRun,
    RetrievalRecord,
    ReviewRecord,
    RunEvent,
    Snapshot,
    uid,
)
from app.core.schemas import (
    AnswerApprovalCreate,
    AnswerImpactDecision,
    BoundaryConfirmation,
    CorpusCreate,
    DocumentUpdate,
    ReviewCreate,
    RunBatchCreate,
    RunCreate,
    SnapshotCreate,
)
from app.jobs.capacity import admit_job, lock_workload
from app.jobs.services import (
    TERMINAL,
    answer_content_hash,
    answer_data,
    create_run,
    create_snapshot,
    emit,
    owned,
    owned_version,
    published_answer_data,
    run_data,
    run_statuses,
    transition_task,
    version_data,
)
from app.knowledge import impact as impact_module
from app.knowledge import publications
from app.knowledge.evidence import evidence_data
from app.knowledge.ingestion import SUPPORTED_SUFFIXES
from app.knowledge.retrieval_capacity import capacity_report, context_retrieval_enabled

settings = get_settings()
log = logging.getLogger("paperqa.api")


@asynccontextmanager
async def lifespan(_app):
    settings.storage_dir.mkdir(parents=True, exist_ok=True)
    yield


app = FastAPI(title="团队知识库", version="0.2.0", lifespan=lifespan)
DB = Annotated[DBSession, Depends(get_db)]


@app.exception_handler(DomainError)
async def domain_error(_request, exc):
    return JSONResponse({"detail": str(exc), "code": exc.code}, status_code=exc.status,
                        headers={"Retry-After": "3"} if exc.status == 429 else None)


@app.exception_handler(ProviderError)
async def provider_error(_request, exc):
    status = 503 if exc.retryable else 502
    headers = {"Retry-After": "3"} if exc.retryable else None
    return JSONResponse({"detail": str(exc), "code": exc.code}, status_code=status, headers=headers)


@app.exception_handler(RequestValidationError)
async def request_validation_error(request, exc):
    if request.url.path == "/api/auth/me/chat-model":
        # FastAPI's default validation errors include the submitted field values.
        return JSONResponse({"detail": "请检查 API 地址、密钥和模型名的格式"}, status_code=422,
                            headers={"Cache-Control": "no-store"})
    return await request_validation_exception_handler(request, exc)


@app.exception_handler(SQLAlchemyError)
async def database_error(_request, _exc):
    # Do not expose connection strings or database stack traces to the browser.
    return JSONResponse({"detail": "数据库不可用，请启动 PostgreSQL 并执行迁移",
                         "code": "database_unavailable"}, status_code=503)


@app.exception_handler(Exception)
async def internal_error(request, exc):
    # Keep stack traces in server logs and expose one stable response shape.
    log.error("未处理的 API 异常：%s %s (%s)", request.method, request.url.path, type(exc).__name__,
              exc_info=(type(exc), exc, exc.__traceback__))
    return JSONResponse({"detail": "服务内部错误，请稍后重试", "code": "internal_error"}, status_code=500)


def _bge_status():
    python = Path(settings.local_reranker_python)
    manifest = Path(settings.local_reranker_model) / "download-manifest.json"
    ready = python.is_file() and manifest.is_file()
    return {"status": "ok" if ready else "not_configured",
            "python_present": python.is_file(), "model_manifest_present": manifest.is_file()}


def _redis_status():
    if not settings.provider_quota_enabled:
        return {"status": "disabled"}
    try:
        import redis

        client = redis.Redis.from_url(settings.provider_quota_redis_url, socket_timeout=0.5,
                                      socket_connect_timeout=0.5)
        client.ping()
        client.close()
        return {"status": "ok"}
    except Exception:
        # Never echo the URL: it may carry a password.
        return {"status": "failed", "detail": "Redis 不可用"}


def _milvus_status():
    from app.knowledge.vector_store import MilvusVectorStore

    try:
        store = MilvusVectorStore(settings.model_copy(update={"milvus_timeout_seconds": 2}))
    except Exception:
        return {"status": "failed", "detail": "Milvus 客户端不可用"}
    try:
        return store.health()
    finally:
        store.close()


def _worker_status(db):
    """A queued job nobody picks up is the signal that the worker is stopped."""
    queued = db.scalar(select(func.count()).select_from(QuestionRun).where(
        QuestionRun.status == "queued")) or 0
    oldest = db.scalar(select(func.min(QuestionRun.created_at)).where(QuestionRun.status == "queued"))
    age = None
    if oldest is not None:
        created = oldest if oldest.tzinfo else oldest.replace(tzinfo=timezone.utc)
        age = max(0.0, (datetime.now(timezone.utc) - created).total_seconds())
    stale = queued > 0 and age is not None and age > 60
    return {"status": "failed" if stale else "ok", "queued": queued,
            "oldest_queued_seconds": round(age, 1) if age is not None else None,
            "detail": "有排队任务但长时间未被执行，请检查 worker" if stale else None}


@app.get("/api/health/live")
def health_live():
    """Liveness only: the process serves HTTP. No dependency is touched."""
    return {"status": "ok"}


@app.get("/api/health/ready")
def health_ready(db: DB, response: Response):
    """Readiness for a trial: every dependency, with bounded probes and no model calls."""
    checks = {"database": {"status": "ok"}, "worker": {"status": "unknown"},
              "redis": {"status": "unknown"}, "milvus": {"status": "unknown"}, "bge": _bge_status()}
    try:
        db.execute(text("SELECT 1"))
        checks["worker"] = _worker_status(db)
    except Exception:
        checks["database"] = {"status": "failed", "detail": "数据库不可用"}
    checks["redis"] = _redis_status()
    checks["milvus"] = _milvus_status() if db.bind.dialect.name == "postgresql" else {
        "status": "disabled", "detail": "SQLite 本地演示不连接 Milvus"}
    failed = [name for name, value in checks.items() if value["status"] == "failed"]
    if checks["database"]["status"] == "failed":
        status = "failed"
    elif failed or checks["bge"]["status"] != "ok":
        status = "degraded"
    else:
        status = "ok"
    if status == "failed":
        response.status_code = 503
    return {"status": status, "failed": failed, "checks": checks, "deployment": "team-local",
            "model_configured": bool(settings.chat_api_key and settings.model),
            "embedding_configured": bool(settings.embedding_api_key and settings.embedding_model)}


@app.get("/api/health")
def health(db: DB):
    try:
        db.execute(text("SELECT 1"))
        return {"status": "ok", "database": db.bind.dialect.name,
                "model_configured": bool(settings.chat_api_key and settings.model),
                "embedding_configured": bool(settings.embedding_api_key and settings.embedding_model),
                "execution": settings.task_backend, "deployment": "team-local",
                "code_repair": bool(settings.code_repository_root) and Path(settings.code_repository_root).is_dir(),
                "diagnostic_mode": db.bind.dialect.name != "postgresql"}
    except Exception:
        return JSONResponse({"status": "unavailable", "detail": "数据库不可用，请启动依赖并执行迁移"}, status_code=503)


def encode_cursor(row) -> str:
    payload = f"{row.created_at.isoformat()}|{row.id}"
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def decode_cursor(value: str):
    try:
        padded = value + "=" * (-len(value) % 4)
        created_at, identifier = base64.urlsafe_b64decode(padded).decode().split("|", 1)
        return datetime.fromisoformat(created_at), identifier
    except (ValueError, UnicodeDecodeError, TypeError):
        raise DomainError("分页游标无效，请重新加载列表", 400, "bad_cursor") from None


def page_of(query, model, db, limit: int, cursor: str | None):
    """Keyset pagination on (created_at, id) so new rows cannot shift a page.

    The body stays a plain list for compatibility; the next cursor travels in the
    ``X-Next-Cursor`` header and is absent on the last page.
    """
    if cursor:
        created_at, identifier = decode_cursor(cursor)
        query = query.where(or_(model.created_at < created_at,
                                and_(model.created_at == created_at, model.id < identifier)))
    rows = list(db.scalars(query.order_by(model.created_at.desc(), model.id.desc()).limit(limit + 1)))
    has_more = len(rows) > limit
    rows = rows[:limit]
    return rows, (encode_cursor(rows[-1]) if has_more and rows else None)

@app.get("/api/corpora")
def corpora(db: DB, user: CurrentUser):
    member_ids = select(Membership.corpus_id).where(Membership.user_id == user.id)
    return [{"id": c.id, "name": c.name, "role": corpus_role(db, c.id, user.id),
             "created_at": c.created_at.isoformat()} for c in db.scalars(select(Corpus).where(
                 or_(Corpus.owner_id == user.id, Corpus.id.in_(member_ids))).order_by(Corpus.created_at))]


@app.post("/api/corpora", status_code=201)
def add_corpus(body: CorpusCreate, user: CurrentUser, db: DB):
    if not body.name.strip():
        raise DomainError("论文集名称不能为空")
    corpus = Corpus(id=uid(), owner_id=user.id, name=body.name.strip())
    db.add(corpus)
    db.flush()
    db.add(Membership(corpus_id=corpus.id, user_id=user.id, role="admin"))
    db.commit()
    return {"id": corpus.id, "name": corpus.name, "role": "admin", "created_at": corpus.created_at.isoformat()}


@app.get("/api/corpora/{corpus_id}/papers")
def papers(corpus_id: str, user: CurrentUser, db: DB, include_history: bool = False):
    owned(db, Corpus, corpus_id, user.id)
    stmt = select(PaperVersion, Paper).join(Paper).where(Paper.corpus_id == corpus_id, Paper.deleted.is_(False))
    if publications.installed(db):
        stmt = stmt.where(~PaperVersion.id.in_(select(PolicyDraft.version_id).where(
            PolicyDraft.status != "published")))
    if not include_history:
        stmt = stmt.where(or_(PaperVersion.is_active.is_(True), PaperVersion.status != "ready"))
    return [version_data(v, p) for v, p in db.execute(stmt.order_by(PaperVersion.created_at.desc()))]


def inspect_upload(file, suffix: str, max_mb: int) -> tuple[int, str]:
    """Validate and hash the spooled file without creating a second full copy."""
    chunk_size = 1024 * 1024
    part = file.read(chunk_size)
    if not part or (suffix == ".pdf" and b"%PDF-" not in part[:1024]):
        raise DomainError("文件为空或内容与 PDF 格式不符")
    if suffix in (".docx", ".xlsx") and not part.startswith(b"PK"):
        raise DomainError(f"文件内容不是有效的 {suffix}")
    decoder = codecs.getincrementaldecoder("utf-8-sig")() if suffix not in (".pdf", ".docx", ".xlsx") else None
    has_null = False
    size = 0
    sha256 = hashlib.sha256()
    try:
        while part:
            size += len(part)
            if size > max_mb * chunk_size:
                raise DomainError(f"文件超过 {max_mb} MB 限制", 413)
            if decoder is not None:
                decoder.decode(part)
                has_null |= b"\x00" in part
            sha256.update(part)
            part = file.read(chunk_size)
        if decoder is not None:
            decoder.decode(b"", final=True)
    except UnicodeError:
        raise DomainError("文本类文件需要使用 UTF-8 编码") from None
    if has_null:
        raise DomainError("文本类文件不能包含二进制内容")
    file.seek(0)
    return size, sha256.hexdigest()


@app.post("/api/corpora/{corpus_id}/papers", status_code=202)
def upload(corpus_id: str, user: CurrentUser, db: DB, file: UploadFile = File(...), title: str = Form(""),
           paper_id: str | None = Form(None), folder: str = Form(""), tags: str = Form(""),
           draft_effective_on: str | None = Form(None),
           idempotency_key: Annotated[str | None, Header(min_length=8, max_length=128)] = None):
    require_role(db, corpus_id, user.id, "editor")
    if draft_effective_on:
        from datetime import date
        if not paper_id or not publications.installed(db):
            raise DomainError("草案需要指定现有文档并升级到 0024", 409)
        try:
            draft_effective_on = date.fromisoformat(draft_effective_on).isoformat()
        except ValueError:
            raise DomainError("请输入有效的生效日期") from None
    filename = Path((file.filename or "document.pdf").replace("\\", "/")).name[:255]
    metadata = DocumentUpdate(title=title.strip() or Path(filename).stem,
                              folder=folder, tags=[t.strip() for t in tags.split(",") if t.strip()])
    paper = db.get(Paper, paper_id) if paper_id else None
    if paper_id and (not paper or paper.corpus_id != corpus_id or paper.deleted):
        raise DomainError("指定文档不存在或不属于当前知识库", 404)
    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise DomainError("支持 PDF、DOCX、Markdown、TXT、CSV/TSV、JSON/JSONL、HTML 和 XLSX")

    def request_fingerprint(file_sha):
        parts = [corpus_id, paper_id, filename, metadata.model_dump(), file_sha]
        return digest([*parts, draft_effective_on] if draft_effective_on else parts)

    def find_replayed_upload(request_sha):
        if idempotency_key is None:
            return None
        existing = db.scalar(select(PaperVersion).where(
            PaperVersion.uploaded_by_id == user.id,
            PaperVersion.idempotency_key == idempotency_key))
        if not existing:
            return None
        existing_paper = db.get(Paper, existing.paper_id)
        if (not existing_paper or existing_paper.corpus_id != corpus_id or existing_paper.deleted or
                existing.upload_request_sha256 != request_sha):
            raise DomainError("幂等键已用于其他上传请求", 409)
        return version_data(existing, existing_paper)

    existing = db.scalar(select(PaperVersion).where(
        PaperVersion.uploaded_by_id == user.id,
        PaperVersion.idempotency_key == idempotency_key)) if idempotency_key else None
    if existing:
        _, file_sha = inspect_upload(file.file, suffix, settings.max_upload_mb)
        request_sha = request_fingerprint(file_sha)
        existing_paper = db.get(Paper, existing.paper_id)
        if (not existing_paper or existing_paper.corpus_id != corpus_id or existing_paper.deleted or
                existing.upload_request_sha256 != request_sha):
            raise DomainError("幂等键已用于其他上传请求", 409)
        return version_data(existing, existing_paper)

    lock_workload(db)
    admit_job(db, settings)
    db.rollback()
    byte_size, file_sha = inspect_upload(file.file, suffix, settings.max_upload_mb)
    corpus = db.get(Corpus, corpus_id)
    db.refresh(corpus, with_for_update=True)
    require_role(db, corpus_id, user.id, "editor")
    storage_key = f"{file_sha}{suffix}"
    request_sha = request_fingerprint(file_sha)
    replayed = find_replayed_upload(request_sha)
    if replayed:
        return replayed
    duplicate_version = db.scalar(select(PaperVersion).join(Paper).where(
        Paper.corpus_id == corpus_id, Paper.deleted.is_(False), PaperVersion.sha256 == file_sha))
    if duplicate_version:
        replayed = find_replayed_upload(request_sha)
        if replayed:
            return replayed
        if paper and duplicate_version.paper_id == paper.id:
            raise DomainError("该文档已有相同内容的版本", 409)
        raise DomainError("该知识库已有相同内容的文档；如需更新请明确指定原文档", 409)
    settings.storage_dir.mkdir(parents=True, exist_ok=True)
    path, temp = settings.storage_dir / storage_key, settings.storage_dir / f"{uid()}.upload"
    try:
        with temp.open("xb") as staged_file:
            shutil.copyfileobj(file.file, staged_file, length=1024 * 1024)
        lock_workload(db)
        admit_job(db, settings)
        require_role(db, corpus_id, user.id, "editor")
        db.refresh(corpus, with_for_update=True)
        if paper_id:
            # File reads release the initial transaction. Recheck the target
            # under its publication lock before moving bytes or queuing a version.
            paper = db.scalar(select(Paper).where(Paper.id == paper_id).with_for_update()
                              .execution_options(populate_existing=True))
            if not paper or paper.corpus_id != corpus_id or paper.deleted:
                raise DomainError("指定文档不存在或不属于当前知识库", 404)
        if draft_effective_on:
            base = impact_module._current_version(db, paper.id)
            if not base:
                raise DomainError("当前文档没有可用基准版本", 409)
            base_event = publications.observe_existing(db, base)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    if not paper:
        paper = Paper(corpus_id=corpus_id, title=metadata.title, folder=metadata.folder, tags=metadata.tags)
        db.add(paper)
        db.flush()
    version = PaperVersion(paper_id=paper.id, sha256=file_sha, storage_key=storage_key, filename=filename,
                           byte_size=byte_size, status="uploaded", is_active=False,
                           uploaded_by_id=user.id if idempotency_key else None,
                           idempotency_key=idempotency_key,
                           upload_request_sha256=request_sha if idempotency_key else None)
    db.add(version)
    try:
        if draft_effective_on:
            db.flush()
            db.add(PolicyDraft(version_id=version.id, base_id=base.id, base_event=base_event.id,
                               author_id=user.id, effective_on=draft_effective_on))
        db.commit()
    except IntegrityError:
        db.rollback()
        replayed = find_replayed_upload(request_sha)
        if replayed:
            return replayed
        duplicate_version = db.scalar(select(PaperVersion).join(Paper).where(
            Paper.corpus_id == corpus_id, Paper.deleted.is_(False), PaperVersion.sha256 == file_sha))
        if duplicate_version:
            if paper_id and duplicate_version.paper_id == paper_id:
                raise DomainError("该文档已有相同内容的版本", 409) from None
            raise DomainError("该知识库已有相同内容的文档；如需更新请明确指定原文档", 409) from None
        raise
    return version_data(version, paper)


@app.get("/api/paper-versions/{version_id}")
def version(version_id: str, user: CurrentUser, db: DB):
    return version_data(*owned_version(db, version_id, user.id))


@app.post("/api/paper-versions/{version_id}/retry", status_code=202)
def retry_version(version_id: str, user: CurrentUser, db: DB):
    version, paper = owned_version(db, version_id, user.id)
    require_role(db, paper.corpus_id, user.id, "editor")
    lock_workload(db)
    db.refresh(version, with_for_update=True)
    if paper.deleted or version.status != "failed":
        raise DomainError("仅失败的入库任务可以重试", 409)
    admit_job(db, settings)
    transition_task(version, "uploaded")
    version.error, version.lease_until = None, None
    version.queued_at = datetime.now(timezone.utc)
    db.commit()
    return version_data(version, paper)


@app.post("/api/paper-versions/{version_id}/reindex", status_code=202)
def reindex_version(version_id: str, user: CurrentUser, db: DB):
    version, paper = owned_version(db, version_id, user.id)
    require_role(db, paper.corpus_id, user.id, "editor")
    lock_workload(db)
    db.refresh(version, with_for_update=True)
    if paper.deleted or version.status != "ready":
        raise DomainError("请等待当前入库结束", 409)
    admit_job(db, settings)
    transition_task(version, "uploaded")
    version.queued_at = datetime.now(timezone.utc)
    db.commit()
    return version_data(version, paper)


@app.get("/api/paper-versions/{version_id}/file")
def pdf_file(version_id: str, request: Request, user: CurrentUser, db: DB):
    version, _ = owned_version(db, version_id, user.id)
    path = settings.storage_dir / version.storage_key
    snapshot = tempfile.SpooledTemporaryFile(max_size=1024 * 1024)
    try:
        checksum = hashlib.sha256()
        size = 0
        with path.open("rb") as source:
            while chunk := source.read(1024 * 1024):
                size += len(chunk)
                if size > version.byte_size:
                    raise DomainError("原文件与记录的版本不一致，请重新上传", 409)
                checksum.update(chunk)
                snapshot.write(chunk)
        if size != version.byte_size or checksum.hexdigest() != version.sha256:
            raise DomainError("原文件与记录的版本不一致，请重新上传", 409)
        snapshot.seek(0)
    except OSError:
        snapshot.close()
        raise DomainError("原文件不可访问或已移除", 404) from None
    except BaseException:
        snapshot.close()
        raise

    disposition = "inline" if version.filename.lower().endswith(".pdf") else "attachment"
    etag = f'"{version.sha256}"'
    headers = {"Content-Disposition": f"{disposition}; filename*=utf-8''{quote(version.filename, safe='')}",
               "Cache-Control": "no-store", "Accept-Ranges": "bytes", "ETag": etag}
    start, end, status = 0, size, 200
    range_header = request.headers.get("range", "")
    if_range = request.headers.get("if-range")
    # Multiple or malformed ranges are ignored, as HTTP permits. A single
    # satisfiable range reads only from the already verified snapshot.
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header, re.IGNORECASE) if len(range_header) <= 256 else None
    if match and (match[1] or match[2]) and (if_range is None or if_range == etag):
        if match[1]:
            start = int(match[1])
            end = min(int(match[2]) + 1, size) if match[2] else size
        else:
            start = max(0, size - int(match[2]))
        if start >= size or start >= end:
            snapshot.close()
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}", **headers})
        status = 206
        headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
    headers["Content-Length"] = str(end - start)
    snapshot.seek(start)

    def stream_snapshot():
        remaining = end - start
        while remaining:
            chunk = snapshot.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk

    class SnapshotResponse(StreamingResponse):
        async def __call__(self, scope, receive, send):
            try:
                await super().__call__(scope, receive, send)
            finally:
                snapshot.close()

    return SnapshotResponse(stream_snapshot(), status_code=status,
        media_type=mimetypes.guess_type(version.filename)[0] or "application/octet-stream", headers=headers)


@app.post("/api/corpora/{corpus_id}/snapshots", status_code=201)
def snapshot(corpus_id: str, user: CurrentUser, body: SnapshotCreate, db: DB,
             idempotency_key: Annotated[str | None, Header(min_length=8, max_length=128)] = None):
    snap = create_snapshot(db, corpus_id, body.paper_version_ids, user.id, settings, body.mode,
                           key=idempotency_key)
    return {"id": snap.id, "corpus_id": snap.corpus_id, "manifest": snap.manifest}


@app.get("/api/snapshots/{snapshot_id}")
def read_snapshot(snapshot_id: str, user: CurrentUser, db: DB):
    snap = owned(db, Snapshot, snapshot_id, user.id)
    return {"id": snap.id, "corpus_id": snap.corpus_id, "manifest": snap.manifest,
            "created_at": snap.created_at.isoformat()}


@app.post("/api/corpora/{corpus_id}/snapshot-capacity")
def snapshot_capacity_preview(corpus_id: str, body: SnapshotCreate, user: CurrentUser, db: DB):
    """Read-only preflight: how much of the retrieval budget this selection uses.

    Mirrors the hard check in `validate_snapshot_capacity`, but returns the numbers
    and the largest contributors so the page can ask the user to narrow the scope
    before a snapshot or a question is created.
    """
    require_role(db, corpus_id, user.id)
    index_ids, labels = [], {}
    for version_id in dict.fromkeys(body.paper_version_ids):
        version, paper = owned_version(db, version_id, user.id)
        if (paper.corpus_id != corpus_id or paper.deleted or version.status != "ready"
                or not version.is_active):
            raise DomainError("只能选择本知识库中已就绪且启用的文档版本", 409)
        index_id = db.scalar(select(IndexRevision.id).join(
            ParseRevision, IndexRevision.parse_revision_id == ParseRevision.id).where(
            ParseRevision.paper_version_id == version_id, IndexRevision.status == "ready",
            ParseRevision.status == "ready").order_by(IndexRevision.created_at.desc()).limit(1))
        if not index_id:
            raise DomainError("论文索引尚未就绪", 409)
        index_ids.append(index_id)
        labels[index_id] = f"{paper.title} / {version.filename}"
    if not context_retrieval_enabled(settings, body.mode):
        return {"applies": False, "mode": body.mode,
                "detail": "单轮 RAG 对照模式不走中文词法索引，不占用该容量上限",
                "allowed": True, "documents": len(index_ids)}
    report = capacity_report(db, index_ids, settings, labels)
    return {"applies": True, "mode": body.mode, **report}


@app.post("/api/question-runs", status_code=202)
def ask(body: RunCreate, user: CurrentUser, db: DB, idempotency_key: Annotated[str, Header(min_length=8, max_length=128)]):
    run = create_run(db, body, idempotency_key, user.id, settings)
    return run_data(db, run, user.id)


@app.post("/api/question-runs/batch", status_code=202)
def ask_batch(body: RunBatchCreate, user: CurrentUser, db: DB,
              idempotency_key: Annotated[str, Header(min_length=8, max_length=128)]):
    """Queue independent runs over one snapshot with per-question admission and idempotency."""
    results = []
    for index, question in enumerate(body.questions):
        key = f"{idempotency_key}#{index}"
        try:
            # create_run commits each run on its own, so successes stand even if a
            # later question is rejected. Failure paths raise before any row is added.
            run = create_run(db, RunCreate(snapshot_id=body.snapshot_id, question=question, mode=body.mode),
                             key, user.id, settings)
            results.append({"index": index, "question": question, "run": run_data(db, run, user.id)})
        except DomainError as exc:
            db.rollback()
            results.append({"index": index, "question": question, "error": {"status": exc.status,
                                                                            "code": exc.code,
                                                                            "message": str(exc)}})
    return {"snapshot_id": body.snapshot_id, "results": results}


@app.get("/api/snapshots/{snapshot_id}/question-runs/status")
def batch_status(snapshot_id: str, user: CurrentUser, db: DB, ids: Annotated[list[str], Query(min_length=1, max_length=10)]):
    owned(db, Snapshot, snapshot_id, user.id)
    runs = db.scalars(select(QuestionRun).where(QuestionRun.snapshot_id == snapshot_id,
                     QuestionRun.owner_id == user.id, QuestionRun.id.in_(ids))).all()
    return run_statuses(db, runs)


@app.get("/api/corpora/{corpus_id}/question-runs")
def history(corpus_id: str, user: CurrentUser, db: DB, response: Response,
            limit: int = Query(50, ge=1, le=100),
            cursor: Annotated[str | None, Query(max_length=200)] = None):
    owned(db, Corpus, corpus_id, user.id)
    query = select(QuestionRun).join(Snapshot).where(
        Snapshot.corpus_id == corpus_id, QuestionRun.owner_id == user.id, QuestionRun.review_case_id.is_(None))
    rows, next_cursor = page_of(query, QuestionRun, db, limit, cursor)
    if next_cursor:
        response.headers["X-Next-Cursor"] = next_cursor
    response.headers["X-Page-Size"] = str(limit)
    return [{"id": r.id, "question": r.question, "status": r.status, "created_at": r.created_at.isoformat()}
            for r in rows]


@app.get("/api/question-runs/{run_id}")
def read_run(run_id: str, user: CurrentUser, db: DB):
    run = db.get(QuestionRun, run_id)
    if not run:
        raise DomainError("对象不存在或不可访问", 404)
    if run.owner_id != user.id:
        snapshot = db.get(Snapshot, run.snapshot_id)
        try:
            require_role(db, snapshot.corpus_id, user.id, "editor")
        except DomainError:
            raise DomainError("对象不存在或不可访问", 404) from None
        if run.status != "review_pending":
            raise DomainError("对象不存在或不可访问", 404)
    else:
        owned(db, QuestionRun, run_id, user.id)
    return run_data(db, run, user.id)


@app.post("/api/question-runs/{run_id}/cancel")
def cancel(run_id: str, user: CurrentUser, db: DB):
    run = owned(db, QuestionRun, run_id, user.id)
    db.refresh(run, with_for_update=True)
    if run.status not in TERMINAL:
        run.cancel_requested = True
        transition_task(run, "cancelled")
        run.lease_until = None
        emit(db, run.id, run.attempt, "cancelled", {"message": "已取消；进行中的模型请求结束后停止后续节点"})
        db.commit()
    return run_data(db, run, user.id)


@app.get("/api/question-runs/{run_id}/events")
def events(run_id: str, request: Request, user: CurrentUser, db: DB, after_seq: int = Query(0, ge=0), stream: bool = True,
           last_event_id: Annotated[str | None, Header()] = None):
    owned(db, QuestionRun, run_id, user.id)
    if last_event_id:
        try:
            if int(last_event_id) < 0:
                raise ValueError
            after_seq = max(after_seq, int(last_event_id))
        except ValueError:
            raise DomainError("Last-Event-ID 需要为整数") from None
    def read(session, cursor):
        return [progress_event(e) for e in session.scalars(select(RunEvent).where(
                     RunEvent.run_id == run_id, RunEvent.seq > cursor).order_by(RunEvent.seq).limit(200))]
    if not stream:
        return read(db, after_seq)

    user_id = user.id
    db.rollback()  # Do not hold the request's read transaction for the lifetime of SSE.

    def read_batch(cursor):
        with Session() as session:
            if current_user(request, session).id != user_id:
                raise DomainError("请先登录", 401)
            run = owned(session, QuestionRun, run_id, user_id)
            return read(session, cursor), run.status in TERMINAL

    async def iterator():
        cursor, heartbeat_at = after_seq, time.monotonic()
        yield ": connected\nretry: 2000\n\n"
        while True:
            if await request.is_disconnected():
                return
            try:
                rows, terminal = await run_in_threadpool(read_batch, cursor)
            except DomainError:
                return
            for event in rows:
                cursor = event["seq"]
                yield f"id: {cursor}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
            if terminal and len(rows) < 200:
                return
            if time.monotonic() - heartbeat_at >= 15:
                yield "event: heartbeat\ndata: {}\n\n"
                heartbeat_at = time.monotonic()
            if len(rows) < 200:
                await asyncio.sleep(0.35)
    return StreamingResponse(iterator(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/question-runs/{run_id}/trace")
def trace(run_id: str, user: CurrentUser, db: DB):
    run = owned(db, QuestionRun, run_id, user.id)
    role = corpus_role(db, db.get(Snapshot, run.snapshot_id).corpus_id, user.id)
    if run.owner_id != user.id and role not in {"admin", "editor"}:
        raise DomainError("运行轨迹仅对发起人和审核角色开放", 404)
    if run.status != "completed":
        raise DomainError("答案通过审核后才能读取完整运行轨迹", 409, "answer_not_published")
    retrievals = [{"attempt": r.attempt, "round": r.round, "subquestion_id": r.subquestion_id,
                   "query": r.query, "rankings": r.rankings}
                  for r in db.scalars(select(RetrievalRecord).where(RetrievalRecord.run_id == run_id).order_by(
                      RetrievalRecord.created_at))]
    calls = [{"id": c.id, "attempt": c.attempt, "role": c.role, "model": c.model,
              "input_tokens": c.input_tokens if c.usage_known else None,
              "output_tokens": c.output_tokens if c.usage_known else None,
              "elapsed_seconds": c.elapsed_seconds, "status": c.status, "usage_known": c.usage_known,
              "estimated_input_tokens": c.estimated_input_tokens, "reserved_tokens": c.reserved_tokens,
              "provider_request_id": c.provider_request_id,
              "request": c.request, "response": c.response} for c in db.scalars(select(ModelCall).where(ModelCall.run_id == run_id).order_by(
                  ModelCall.created_at))]
    run = db.get(QuestionRun, run_id)
    snapshot = db.get(Snapshot, run.snapshot_id)
    nodes = [{"node": e.payload.get("node"), "seconds": e.payload.get("seconds"),
              "attempt": e.attempt, "error": e.payload.get("error")}
             for e in db.scalars(select(RunEvent).where(RunEvent.run_id == run_id,
                                 RunEvent.kind == "node_finished").order_by(RunEvent.seq))]
    provider_events = [{"attempt": e.attempt, **e.payload} for e in db.scalars(select(RunEvent).where(
        RunEvent.run_id == run_id, RunEvent.kind == "provider_http").order_by(RunEvent.seq))]
    decisions = [{
        "seq": e.seq, "attempt": e.attempt, "kind": e.kind, "created_at": e.created_at.isoformat(),
        **e.payload,
    } for e in db.scalars(select(RunEvent).where(
        RunEvent.run_id == run_id,
        RunEvent.kind.in_(("retrieval_recall", "retrieval_selection", "evidence_decision",
                           "context_selection", "local_rerank_degraded", "retriever", "evidence_gate",
                           "evidence_gate_expanded", "routing", "answer_outcome", "path_decision", "path_fallback")),
    ).order_by(RunEvent.seq))]
    return {"request_id": run.id, "retrievals": retrievals, "decisions": decisions,
            "timeline": timeline(db, run, snapshot),
            "model_calls": calls, "nodes": nodes,
            "external_tool_calls": [{"id": c.id, "server_id": c.server_id, "tool_name": c.tool_name,
                                      "arguments": c.arguments, "status": c.status, "result": c.result}
                                     for c in db.scalars(select(MCPInvocation).where(
                                         MCPInvocation.run_id == run.id, MCPInvocation.owner_id == user.id))],
            "external_operations": [{"id": op.id, "server_id": op.server_id, "tool_name": op.tool_name,
                                     "status": op.status, "digest": op.digest, "receipt": op.receipt}
                                    for op in db.scalars(select(ExternalOperation).where(
                                        ExternalOperation.run_id == run.id, ExternalOperation.owner_id == user.id))],
            "provider_events": provider_events,
            "degradations": [{"attempt": e.attempt, **e.payload} for e in db.scalars(select(RunEvent).where(
                RunEvent.run_id == run_id, RunEvent.kind == "retrieval_degraded").order_by(RunEvent.seq))],
            "execution_manifest": run.config, "accounting": usage_summary(db, run.id, run.config),
            "documents": snapshot.manifest, "status": run.status, "error": run.error,
            "followup_count": max(0, run.state.get("round", 0) - 1)}


@app.get("/api/corpora/{corpus_id}/answer-reviews")
def pending_answer_reviews(corpus_id: str, user: CurrentUser, db: DB, response: Response,
                           limit: int = Query(50, ge=1, le=100),
                           cursor: Annotated[str | None, Query(max_length=200)] = None):
    require_role(db, corpus_id, user.id, "editor")
    query = select(QuestionRun).join(Snapshot).where(
        Snapshot.corpus_id == corpus_id, QuestionRun.status == "review_pending")
    runs, next_cursor = page_of(query, QuestionRun, db, limit, cursor)
    if next_cursor:
        response.headers["X-Next-Cursor"] = next_cursor
    response.headers["X-Page-Size"] = str(limit)
    return [{"run": run_data(db, run, user.id)} for run in runs]


def _reviewable_answer(db, answer_id: str, user_id: str, *, preview=False):
    """Published answer plus the corpus that owns its snapshot, for editor checks."""
    answer = db.get(AnswerRevision, answer_id)
    if not answer:
        raise DomainError("答案不存在", 404)
    run = db.get(QuestionRun, answer.run_id)
    if not run or run.review_case_id:
        raise DomainError("复测答案不参与制度影响复核", 404)
    snapshot = db.get(Snapshot, run.snapshot_id) if run else None
    if not snapshot:
        raise DomainError("答案不存在", 404)
    require_role(db, snapshot.corpus_id, user_id, "editor")
    if run.status != "completed" and not preview:
        raise DomainError("答案尚未发布，不能发起变更操作", 409)
    return answer, snapshot.corpus_id, run


@app.get("/api/corpora/{corpus_id}/answer-impacts")
def answer_impacts(corpus_id: str, user: CurrentUser, db: DB, include_unchanged: bool = False):
    """Published answers whose bound document version changed after publication."""
    require_role(db, corpus_id, user.id, "editor")
    return impact_module.detect(db, corpus_id, include_unchanged=include_unchanged)


@app.get("/api/answers/{answer_id}/impact/{paper_id}")
def answer_impact(answer_id: str, paper_id: str, user: CurrentUser, db: DB):
    answer, _, _ = _reviewable_answer(db, answer_id, user.id, preview=True)
    return impact_module.detail(db, answer.id, paper_id)


@app.post("/api/answers/{answer_id}/impact/{paper_id}/review")
def review_answer_impact(answer_id: str, paper_id: str, body: AnswerImpactDecision,
                         user: CurrentUser, db: DB):
    answer, _, _ = _reviewable_answer(db, answer_id, user.id)
    record = impact_module.decide(db, answer, paper_id, body.decision, body.impact_sha256,
                                  body.note, user.id)
    db.commit()
    return {"id": record.id, "answer_id": record.answer_id, "paper_id": record.paper_id,
            "status": record.status, "reason": record.reason, "note": record.note,
            "reviewer_id": record.reviewer_id,
            "decided_at": record.decided_at.isoformat() if record.decided_at else None}


@app.post("/api/answers/{answer_id}/impact/{paper_id}/revision", status_code=202)
def start_impact_revision(answer_id: str, paper_id: str, user: CurrentUser, db: DB):
    """Launch a version-bound revision from a `revision_requested` review.

    Idempotent: the same reviewed state restores the same run; a newer document
    version requires a fresh review before another revision can start.
    """
    answer, _, _ = _reviewable_answer(db, answer_id, user.id)
    revision = impact_module.start_revision(db, answer, paper_id, user.id, settings)
    db.commit()
    return run_data(db, revision, user.id)


@app.post("/api/answers/{answer_id}/impact/{paper_id}/boundary", status_code=202)
def confirm_boundary(answer_id: str, paper_id: str, body: BoundaryConfirmation, user: CurrentUser, db: DB):
    answer, _, _ = _reviewable_answer(db, answer_id, user.id)
    ids = impact_module.confirm_pair(db, answer, paper_id, user.id, settings, body.impact_sha256)
    db.commit()
    return {"run_ids": ids}


@app.get("/api/answers/{answer_id}")
def read_answer(answer_id: str, user: CurrentUser, db: DB):
    answer = db.get(AnswerRevision, answer_id)
    if not answer:
        raise DomainError("答案不存在", 404)
    return published_answer_data(db, answer, user.id)


@app.get("/api/answers/{answer_id}/approval")
def answer_approval(answer_id: str, user: CurrentUser, db: DB):
    answer = db.get(AnswerRevision, answer_id)
    if not answer:
        raise DomainError("答案不存在", 404)
    run = db.get(QuestionRun, answer.run_id)
    snapshot = db.get(Snapshot, run.snapshot_id) if run else None
    if not snapshot:
        raise DomainError("答案不存在或不可访问", 404)
    require_role(db, snapshot.corpus_id, user.id, "editor")
    record = db.scalar(select(AnswerApprovalRecord).where(AnswerApprovalRecord.run_id == run.id))
    if run.status == "completed" and record and record.answer_id != answer_id:
        raise DomainError("审核记录与答案版本不匹配", 409)
    if run.status not in {"review_pending", "completed", "rejected"}:
        raise DomainError("当前答案不在审核流程中", 409, "answer_not_pending")
    return {"status": run.status, "decision": record.decision if record else None,
            "reason": record.reason if record else None, "reviewer_id": record.reviewer_id if record else None,
            "answer_sha256": record.answer_sha256 if record else answer_content_hash(answer_data(db, answer, user.id))}


@app.post("/api/answers/{answer_id}/approval")
def decide_answer(answer_id: str, body: AnswerApprovalCreate, user: CurrentUser, db: DB):
    if db.get_bind().dialect.name == "sqlite":
        lock_workload(db)
    answer = db.get(AnswerRevision, answer_id)
    if not answer:
        raise DomainError("答案不存在", 404)
    run = db.get(QuestionRun, answer.run_id)
    snapshot = db.get(Snapshot, run.snapshot_id) if run else None
    if not snapshot:
        raise DomainError("答案不存在或不可访问", 404)
    lock_snapshot_publication(db, snapshot, run.owner_id, user.id)
    require_role(db, snapshot.corpus_id, user.id, "editor")
    run = db.scalar(select(QuestionRun).where(QuestionRun.id == run.id).with_for_update()
                    .execution_options(populate_existing=True))
    current_answer = db.scalar(select(AnswerRevision).where(
        AnswerRevision.run_id == run.id, AnswerRevision.revision == answer.revision))
    if not current_answer:
        raise DomainError("答案版本不存在", 404)
    existing = db.scalar(select(AnswerApprovalRecord).where(AnswerApprovalRecord.run_id == run.id))
    reason = body.reason.strip() if body.reason and body.reason.strip() else None
    if existing:
        if (existing.answer_id, existing.reviewer_id, existing.decision, existing.reason, existing.answer_sha256) == (
                answer.id, user.id, body.decision, reason, body.answer_sha256):
            return {"status": run.status, "decision": existing.decision, "reason": existing.reason,
                    "answer_sha256": existing.answer_sha256}
        raise DomainError("该运行已存在绑定版本的最终审核", 409, "approval_exists")
    if run.status != "review_pending" or current_answer.id != answer_id:
        raise DomainError("只有当前待审核答案可以作决定", 409, "answer_not_pending")
    if body.decision == "accept":
        # A draft may have waited for review after its owner lost access or its
        # source version was replaced. Recheck at the publication boundary.
        check_snapshot_access(db, snapshot, run.owner_id, current=True)
    current_hash = answer_content_hash(answer_data(db, current_answer, user.id))
    if body.answer_sha256 != current_hash:
        raise DomainError("答案内容已变化，请重新查看后再审核", 409, "answer_content_changed")
    record = AnswerApprovalRecord(id=uid(), run_id=run.id, answer_id=answer.id,
                                  reviewer_id=user.id, decision=body.decision,
                                  answer_sha256=current_hash, reason=reason)
    if body.decision == "accept":
        if not run.review_case_id:
            db.add(AcceptedAnswerExperience(
                id=uid(), run_id=run.id, answer_id=answer.id, corpus_id=snapshot.corpus_id,
                reviewer_id=user.id, answer_sha256=current_hash, question=run.question))
        transition_task(run, "completed")
        event_kind, message = "completed", "复测已通过人工审核" if run.review_case_id else "答案已通过人工审核"
    else:
        transition_task(run, "rejected")
        event_kind, message = "rejected", "答案已拒绝并记录理由；可在原快照上新建重试"
    db.add(record)
    emit(db, run.id, run.attempt, event_kind, {"message": message, "answer_sha256": current_hash})
    db.commit()
    return {"status": run.status, "decision": record.decision, "reason": record.reason,
            "answer_sha256": record.answer_sha256}


@app.get("/api/evidence/{evidence_id}")
def read_evidence(evidence_id: str, user: CurrentUser, db: DB):
    span = db.get(EvidenceSpan, evidence_id)
    if not span:
        raise DomainError("证据不存在", 404)
    return evidence_data(db, span, user.id)


@app.post("/api/answers/{answer_id}/reviews", status_code=201)
def review(answer_id: str, user: CurrentUser, body: ReviewCreate, db: DB,
           idempotency_key: Annotated[str | None, Header(min_length=8, max_length=128)] = None):
    answer = feedback_answer(answer_id, user, db)
    if idempotency_key:
        existing = db.scalar(select(ReviewRecord).where(ReviewRecord.owner_id == user.id,
                             ReviewRecord.idempotency_key == idempotency_key))
        if existing:
            if (existing.answer_id, existing.text, existing.category) != (answer_id, body.text, body.category):
                raise DomainError("反馈幂等键已用于其他内容", 409)
            return review_data(existing)
    record = ReviewRecord(id=uid(), owner_id=user.id, answer_id=answer_id, text=body.text,
                          category=body.category, answer_sha256=digest(answer), idempotency_key=idempotency_key)
    db.add(record)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if not idempotency_key:
            raise
        return review(answer_id, user, body, db, idempotency_key)
    return review_data(record)


def review_data(record):
    return {"id": record.id, "answer_id": record.answer_id, "text": record.text, "category": record.category,
            "classification_source": "user_selected" if record.category != "unclear" else "unclassified",
            "answer_sha256": record.answer_sha256, "created_at": record.created_at.isoformat(),
            "status": "needs_clarification" if record.category == "unclear" else "recorded",
            "clarification": "具体是偏好不合适、事实错误、遗漏内容、执行失败，还是需求发生了变化？"
            if record.category == "unclear" else None,
            "message": "反馈已保存；不会自动成为事实或正式回归用例"}


@app.get("/api/answers/{answer_id}/reviews")
def list_reviews(answer_id: str, user: CurrentUser, db: DB):
    feedback_answer(answer_id, user, db)
    return [review_data(r) for r in db.scalars(select(ReviewRecord).where(
        ReviewRecord.answer_id == answer_id, ReviewRecord.owner_id == user.id).order_by(ReviewRecord.created_at))]


def feedback_answer(answer_id: str, user: CurrentUser, db: DB) -> dict:
    data = read_answer(answer_id, user, db)
    answer = db.get(AnswerRevision, answer_id)
    run = db.get(QuestionRun, answer.run_id)
    if not run or run.owner_id != user.id:
        raise DomainError("仅运行发起人可提交或读取该答案反馈", 404)
    return data


@app.get("/api/question-runs/{run_id}/recording")
def recording(run_id: str, user: CurrentUser, db: DB):
    run = owned(db, QuestionRun, run_id, user.id)
    role = corpus_role(db, db.get(Snapshot, run.snapshot_id).corpus_id, user.id)
    if run.owner_id != user.id and role not in {"admin", "editor"}:
        raise DomainError("运行记录仅对发起人和审核角色开放", 404)
    if run.status != "completed":
        raise DomainError("答案通过审核后才能读取完整运行记录", 409, "answer_not_published")
    events = [{"seq": e.seq, "attempt": e.attempt, "kind": e.kind, "payload": e.payload,
               "created_at": e.created_at.isoformat()} for e in db.scalars(select(RunEvent).where(
                   RunEvent.run_id == run_id).order_by(RunEvent.seq))]
    history = trace(run_id, user, db)
    return {"kind": "stored_recording", "external_calls": False, "run": run_data(db, run, user.id),
            "events": events, "trace": history,
            "incomplete_call_ids": [c["id"] for c in history["model_calls"] if c["status"] == "started"],
            "limitations": ["只呈现已保存记录，缺失内容不重新生成", "旧记录可能没有调用开始或完整执行清单"]}


from app.api.team_api import router as team_router  # noqa: E402

app.include_router(team_router)

from app.api.review_cases_api import router as review_cases_router  # noqa: E402

app.include_router(review_cases_router)

from app.api.review_batches_api import router as review_batches_router  # noqa: E402

app.include_router(review_batches_router)

from app.api.evolution_api import router as evolution_router  # noqa: E402

app.include_router(evolution_router)

from app.api.extensions_api import router as extensions_router  # noqa: E402

app.include_router(extensions_router)

from app.repair.api import router as code_repair_router  # noqa: E402

app.include_router(code_repair_router)

dist = ROOT / "frontend" / "dist"
if dist.exists():
    app.mount("/", StaticFiles(directory=dist, html=True), name="workbench")
