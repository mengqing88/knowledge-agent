import hashlib
from datetime import timedelta, timezone

from sqlalchemy import case, func, select, update
from sqlalchemy.exc import IntegrityError

from app.agents.governance import digest, freeze_execution
from app.agents.memory import freeze_memory_context
from app.core.access import check_snapshot_access, corpus_role, require_role
from app.core.errors import DomainError, InterruptedRun
from app.core.models import (
    AnswerApprovalRecord,
    AnswerClaim,
    AnswerRevision,
    ClaimEvidence,
    Corpus,
    EvidenceSpan,
    IndexRevision,
    ModelCall,
    Paper,
    PaperVersion,
    ParseRevision,
    PolicyDraft,
    QuestionRun,
    RunEvent,
    Snapshot,
    now,
    uid,
)
from app.core.personal_models import check_personal_model, personal_chat_route, personal_model_for_run
from app.jobs.capacity import admit_job, lock_workload, running_jobs
from app.knowledge.evidence import evidence_data
from app.knowledge.retrieval_capacity import context_retrieval_enabled, validate_snapshot_capacity

TERMINAL = {"completed", "failed", "cancelled", "review_pending", "rejected"}
PROCESSING_END_EVENTS = ("completed", "failed", "cancelled", "review_pending")
RAW_HISTORY_QUESTION_LIMIT = 4

TASK_STATUS_TRANSITIONS = {
    "question_run": {
        "queued": {"running", "cancelled"},
        "running": {"queued", "completed", "failed", "cancelled", "review_pending"},
        "review_pending": {"completed", "rejected"},
        "failed": set(),
        "cancelled": set(),
        "completed": set(),
        "rejected": set(),
    },
    "paper_version": {
        "uploaded": {"parsing", "cancelled"},
        "parsing": {"indexing", "ready", "failed", "cancelled"},
        "indexing": {"ready", "failed", "cancelled"},
        "ready": {"uploaded"},
        "failed": {"uploaded"},
        "cancelled": set(),
    },
}


def task_kind(task) -> str:
    """Return the state machine used by a durable task row."""
    if isinstance(task, QuestionRun):
        return "question_run"
    if isinstance(task, PaperVersion):
        return "paper_version"
    raise TypeError(f"不支持的任务类型：{type(task).__name__}")


def transition_task(task, target: str, *, expected_attempt: int | None = None) -> bool:
    """Apply one legal durable-task transition and reject stale workers."""
    if expected_attempt is not None and task.attempt != expected_attempt:
        raise InterruptedRun()
    current = task.status
    if current == target:
        return False
    allowed = TASK_STATUS_TRANSITIONS[task_kind(task)].get(current, set())
    if target not in allowed:
        raise DomainError(f"任务状态不能从 {current} 转为 {target}", 409, "invalid_task_transition")
    task.status = target
    return True


def owned(db, model, object_id: str, owner_id: str):
    obj = db.get(model, object_id)
    if not obj:
        raise DomainError("对象不存在或不可访问", 404)
    if model is Corpus:
        require_role(db, obj.id, owner_id)
    elif model is Snapshot:
        check_snapshot_access(db, obj, owner_id)
    elif model is QuestionRun:
        if obj.owner_id != owner_id:
            raise DomainError("对象不存在或不可访问", 404)
        check_snapshot_access(db, db.get(Snapshot, obj.snapshot_id), owner_id)
    else:
        if obj.owner_id != owner_id:
            raise DomainError("对象不存在或不可访问", 404)
    return obj


def owned_version(db, version_id: str, owner_id: str):
    version = db.get(PaperVersion, version_id)
    paper = db.get(Paper, version.paper_id) if version else None
    if not paper:
        raise DomainError("文档版本不存在或不可访问", 404)
    require_role(db, paper.corpus_id, owner_id)
    if not version.is_active:
        from app.knowledge.publications import installed
        if installed(db) and db.scalar(select(PolicyDraft.id).where(
                PolicyDraft.version_id == version.id, PolicyDraft.status != "published")):
            require_role(db, paper.corpus_id, owner_id, "editor")
    return version, paper


def version_data(version, paper):
    return {"id": version.id, "paper_id": paper.id, "title": paper.title, "filename": version.filename,
            "sha256": version.sha256, "status": version.status, "error": version.error,
            "page_count": version.page_count, "warnings": version.warnings,
            "created_at": version.created_at.isoformat(), "byte_size": version.byte_size,
            "folder": paper.folder, "tags": paper.tags, "is_active": version.is_active,
            "format": version.filename.rsplit(".", 1)[-1].lower(),
            "file_url": f"/api/paper-versions/{version.id}/file"}


def create_snapshot(db, corpus_id, version_ids, owner_id, settings=None, mode="full_agent", *, key=None, commit=True):
    owned(db, Corpus, corpus_id, owner_id)
    version_ids = list(dict.fromkeys(version_ids))
    request_sha256 = digest([corpus_id, mode, sorted(version_ids)]) if key is not None else None

    def existing_snapshot():
        existing = db.scalar(select(Snapshot).where(Snapshot.owner_id == owner_id,
                                                   Snapshot.idempotency_key == key))
        if existing and existing.request_sha256 != request_sha256:
            raise DomainError("幂等键已用于其他快照请求", 409)
        return existing

    if key is not None:
        existing = existing_snapshot()
        if existing:
            return existing

    manifest, capacity_labels = [], {}
    for version_id in version_ids:
        version, paper = owned_version(db, version_id, owner_id)
        if (paper.corpus_id != corpus_id or paper.deleted or
                version.status != "ready" or not version.is_active):
            raise DomainError("只能选择本知识库中已就绪且启用的文档版本", 409)
        row = db.execute(select(IndexRevision, ParseRevision).join(
            ParseRevision, IndexRevision.parse_revision_id == ParseRevision.id).where(
            ParseRevision.paper_version_id == version_id, IndexRevision.status == "ready",
            ParseRevision.status == "ready").order_by(IndexRevision.created_at.desc()).limit(1)).first()
        if not row:
            raise DomainError("论文索引尚未就绪", 409)
        index, parse = row
        if db.bind.dialect.name == "postgresql" and (
                index.vector_backend != "milvus" or not index.vector_collection):
            raise DomainError("文档索引尚未迁入 Milvus，请先运行 migrate-vectors", 409)
        manifest.append({"paper_id": paper.id, "title": paper.title, "paper_version_id": version.id,
                         "sha256": version.sha256, "parse_revision_id": parse.id,
                         "index_revision_id": index.id, "embedding_model": index.embedding_model,
                         "embedding_dimensions": index.embedding_dimensions,
                         "vector_backend": index.vector_backend,
                         "vector_collection": index.vector_collection})
        capacity_labels[index.id] = f"{paper.title} / {version.filename}"
    if settings and context_retrieval_enabled(settings, mode):
        validate_snapshot_capacity(db, [item["index_revision_id"] for item in manifest], settings, capacity_labels)
    snapshot = Snapshot(id=uid(), corpus_id=corpus_id, owner_id=owner_id, manifest=manifest,
                        idempotency_key=key, request_sha256=request_sha256)
    db.add(snapshot)
    try:
        db.flush()
        if commit:
            db.commit()
    except IntegrityError:
        if not commit:
            raise
        db.rollback()
        if key is not None:
            owned(db, Corpus, corpus_id, owner_id)
            existing = existing_snapshot()
            if existing:
                return existing
        raise
    return snapshot


def emit(db, run_id: str, attempt: int, kind: str, payload: dict):
    # Locking the run serializes the per-run sequence across API and worker processes.
    db.scalar(select(QuestionRun.id).where(QuestionRun.id == run_id).with_for_update())
    seq = (db.scalar(select(func.max(RunEvent.seq)).where(RunEvent.run_id == run_id)) or 0) + 1
    event = RunEvent(run_id=run_id, seq=seq, attempt=attempt, kind=kind, payload=payload)
    db.add(event)
    db.flush()
    return event


def create_run(db, request, key: str, owner_id: str, settings, replay_of=None, *, review_case_id=None,
               commit=True, impact_origin=None):
    snapshot = owned(db, Snapshot, request.snapshot_id, owner_id)
    lock_workload(db)
    check_snapshot_access(db, snapshot, owner_id, current=True)
    existing = db.scalar(select(QuestionRun).where(
        QuestionRun.owner_id == owner_id, QuestionRun.idempotency_key == key))
    def validate_existing(existing):
        same = (existing.snapshot_id == request.snapshot_id and existing.question == request.question and
                existing.parent_run_id == request.parent_run_id and existing.mode == request.mode and
                existing.review_case_id == review_case_id and
                existing.config.get("impact_origin") == impact_origin and
                existing.config.get("replay_of") == replay_of)
        if not same:
            raise DomainError("幂等键已用于其他请求", 409)
        return existing

    if existing:
        return validate_existing(existing)
    if context_retrieval_enabled(settings, request.mode):
        labels = {item["index_revision_id"]: item["title"] for item in snapshot.manifest}
        validate_snapshot_capacity(db, [item["index_revision_id"] for item in snapshot.manifest], settings, labels)
    admit_job(db, settings, owner_id, background=bool(review_case_id))
    if request.parent_run_id:
        parent = owned(db, QuestionRun, request.parent_run_id, owner_id)
        if parent.snapshot_id != snapshot.id:
            raise DomainError("追问默认沿用原快照；更新材料请开始新问题", 409)
        if parent.status not in TERMINAL or parent.status in {"review_pending", "rejected"}:
            raise DomainError("请等待上一问结束", 409)
    for member in snapshot.manifest:
        owned_version(db, member["paper_version_id"], owner_id)
    context, questions_to_compress, conversation_summary = [], [], ""
    parent_id = request.parent_run_id
    if parent_id:
        first_parent = owned(db, QuestionRun, parent_id, owner_id)
        parent_state = first_parent.state or {}
        plan = parent_state.get("plan", {})
        summary_from_state = parent_state.get("conversation_summary")
        if parent_state.get("history_compaction_applied"):
            conversation_summary = summary_from_state or ""
        else:
            conversation_summary = (summary_from_state or plan.get("conversation_summary") or
                                    first_parent.config.get("conversation_summary", ""))
            questions_to_compress.extend(first_parent.config.get("questions_to_compress", []))
    for _ in range(RAW_HISTORY_QUESTION_LIMIT + 1):
        if not parent_id:
            break
        parent = owned(db, QuestionRun, parent_id, owner_id)
        if parent.snapshot_id != snapshot.id:
            raise DomainError("追问上下文不属于当前快照", 403)
        context.append(parent.question)
        parent_id = parent.parent_run_id
    context.reverse()
    if len(context) > RAW_HISTORY_QUESTION_LIMIT:
        questions_to_compress.extend(context[:-RAW_HISTORY_QUESTION_LIMIT])
        context = context[-RAW_HISTORY_QUESTION_LIMIT:]
    questions_to_compress = list(dict.fromkeys(questions_to_compress))
    if request.mode == "baseline_rag":
        conversation_summary, questions_to_compress = "", []
    personal = personal_model_for_run(db, snapshot, owner_id)
    run_settings = settings.with_personal_chat(personal_chat_route(personal)) if personal else settings
    memory_context = []
    if review_case_id or impact_origin:
        run_settings = run_settings.model_copy(update={"workflow_mcp_enabled": False, "project_logs_mcp_enabled": False})
    else:
        memory_context = freeze_memory_context(db, owner_id, snapshot.corpus_id, request.question,
                                               digest(snapshot.manifest))
    if impact_origin:
        run_settings = run_settings.model_copy(update={"answer_review_required": True})
    run = QuestionRun(id=uid(), owner_id=owner_id, snapshot_id=snapshot.id,
                      question=request.question, parent_run_id=request.parent_run_id, mode=request.mode,
                      idempotency_key=key, status="queued", review_case_id=review_case_id,
                      config=freeze_execution(run_settings, snapshot, request.question, context,
                          memory_context, replay_of=replay_of,
                          conversation_summary=conversation_summary,
                          questions_to_compress=questions_to_compress,
                          personal_model_revision=personal.revision if personal else None))
    if impact_origin:
        run.config["impact_origin"] = impact_origin
        run.config["manifest_sha256"] = digest({k: v for k, v in run.config.items() if k != "manifest_sha256"})
    try:
        db.add(run)
        db.flush()
        emit(db, run.id, 0, "queued", {"message": "问题已进入持久任务队列"})
        if commit:
            db.commit()
    except IntegrityError:
        if not commit:
            raise
        db.rollback()
        # Only a committed winner with this key can resolve an idempotency race.
        existing = db.scalar(select(QuestionRun).where(
            QuestionRun.owner_id == owner_id, QuestionRun.idempotency_key == key))
        if not existing:
            raise
        snapshot = owned(db, Snapshot, request.snapshot_id, owner_id)
        check_snapshot_access(db, snapshot, owner_id, current=True)
        return validate_existing(existing)
    return run


def check_attempt(db, run_id: str, attempt: int, lock=False):
    stmt = select(QuestionRun).where(QuestionRun.id == run_id).execution_options(populate_existing=True)
    if lock:
        stmt = stmt.with_for_update()
    run = db.scalar(stmt)
    if not run or run.attempt != attempt or run.status != "running" or run.cancel_requested:
        raise InterruptedRun()
    check_snapshot_access(db, db.get(Snapshot, run.snapshot_id), run.owner_id, current=True)
    check_personal_model(db, run)
    return run


RESUMABLE_NODES = frozenset({"evidence_gate", "analyst", "verifier"})


def stage_input(run, node, state):
    """Store only the input to a read-only stage. Never restore a publication decision."""
    marker = {"node": node, "manifest": run.config.get("manifest_sha256"), "owner": run.owner_id}
    return {**state, "_checkpoint": {"node": node, "digest": digest([marker, state])}}


def resume_input(run):
    state = dict(run.state or {})
    marker = state.pop("_checkpoint", {})
    if not isinstance(marker, dict) or not isinstance(marker.get("node"), str):
        return None
    node = marker.get("node")
    if (node not in RESUMABLE_NODES or state.get("run_id") != run.id
            or state.get("snapshot_id") != run.snapshot_id or state.get("question") != run.question
            or state.get("mode") != run.mode or not state.get("plan")
            or node == "verifier" and not state.get("draft")
            or marker != stage_input(run, node, state)["_checkpoint"]):
        return None
    return node, state


def claim_job(session_factory, settings):
    from app.jobs.review_batches import dispatch_review_batch
    from app.knowledge.policy_cache import drain

    drain(session_factory, settings)
    dispatch_review_batch(session_factory, settings)
    with session_factory.begin() as db:
        lock_workload(db)
        # Expired attempts are bounded too; heartbeat must not turn crashes into infinite billing.
        for model, statuses in ((QuestionRun, ["running"]), (PaperVersion, ["parsing", "indexing"])):
            for exhausted in db.scalars(select(model).where(
                    model.status.in_(statuses), model.lease_until < now(),
                    model.attempt >= settings.max_job_attempts).with_for_update()):
                transition_task(exhausted, "failed")
                exhausted.error, exhausted.lease_until = "租约恢复次数已达上限，请检查后台进程后重新发起", None
                if model is QuestionRun:
                    emit(db, exhausted.id, exhausted.attempt, "failed", {
                        "message": exhausted.error, "code": "recovery_limit"})
        db.flush()
        if running_jobs(db) >= settings.max_running_jobs:
            return None
        # Aged retests compete by original enqueue time. Recoveries still go first.
        cutoff = now() - timedelta(seconds=settings.review_priority_seconds)
        deferred = (QuestionRun.review_case_id.is_not(None) & (QuestionRun.created_at > cutoff))
        run = db.scalar(select(QuestionRun).where(
            QuestionRun.cancel_requested.is_(False),
            (((QuestionRun.status == "queued") & (QuestionRun.lease_until.is_(None) |
              (QuestionRun.lease_until <= now()))) | ((QuestionRun.status == "running") &
              (QuestionRun.lease_until < now()))),
        ).order_by(case((QuestionRun.status == "running", 0), else_=1),
                   case((deferred, 1), else_=0), QuestionRun.created_at, QuestionRun.id)
            .with_for_update(skip_locked=True).limit(1)
            .execution_options(populate_existing=True))
        version = db.scalar(select(PaperVersion).where(
            (PaperVersion.status == "uploaded") | (PaperVersion.status.in_(["parsing", "indexing"]) &
                                                   (PaperVersion.lease_until < now())),
        ).join(Paper).where(Paper.deleted.is_(False)).order_by(
            case((PaperVersion.status.in_(["parsing", "indexing"]), 0), else_=1),
            PaperVersion.created_at).with_for_update(of=PaperVersion, skip_locked=True).limit(1)
            .execution_options(populate_existing=True))

        def priority(item):
            recovering = (item.status == "running" if isinstance(item, QuestionRun) else
                          item.status in {"parsing", "indexing"})
            fresh_review = (isinstance(item, QuestionRun) and item.review_case_id and
                            item.created_at.replace(tzinfo=timezone.utc) > cutoff)
            return 0 if recovering else 2 if fresh_review else 1, item.created_at

        job = min((item for item in (run, version) if item is not None), key=priority, default=None)
        if isinstance(job, QuestionRun):
            run = job
            resume = resume_input(run) if run.attempt else None
            transition_task(run, "running", expected_attempt=run.attempt)
            run.attempt += 1
            run.lease_until = now() + timedelta(seconds=settings.worker_lease_seconds)
            if not resume:
                run.state = {}
            emit(db, run.id, run.attempt, "started", {
                "message": "开始处理" if run.attempt == 1 else
                           "从已保存的阶段继续执行" if resume else "没有可用的恢复点，从头执行",
                "attempt": run.attempt,
            })
            return "run", run.id, run.attempt
        if isinstance(job, PaperVersion):
            version = job
            if version.status in {"parsing", "indexing"}:
                version.queued_at = version.lease_until
            transition_task(version, "parsing", expected_attempt=version.attempt)
            version.attempt += 1
            version.lease_until = now() + timedelta(seconds=settings.worker_lease_seconds)
            return "ingest", version.id, version.attempt
    return None


def heartbeat(session_factory, settings, job):
    kind, object_id, attempt = job
    model = QuestionRun if kind == "run" else PaperVersion
    active = ((QuestionRun.status == "running", QuestionRun.cancel_requested.is_(False)) if kind == "run" else
              (PaperVersion.status.in_(["parsing", "indexing"]),))
    with session_factory.begin() as db:
        db.execute(update(model).where(model.id == object_id, model.attempt == attempt).values(
            lease_until=now() + timedelta(seconds=settings.worker_lease_seconds)).where(*active))


def answer_data(db, answer: AnswerRevision, owner_id: str):
    run = db.get(QuestionRun, answer.run_id)
    snapshot = db.get(Snapshot, run.snapshot_id) if run else None
    if not run or not snapshot:
        raise DomainError("答案不存在或不可访问", 404)
    check_snapshot_access(db, snapshot, owner_id)
    claims = []
    evidence = {}
    for claim in db.scalars(select(AnswerClaim).where(AnswerClaim.answer_id == answer.id).order_by(AnswerClaim.position)):
        links = []
        for link in db.scalars(select(ClaimEvidence).where(ClaimEvidence.claim_id == claim.id)):
            span = db.get(EvidenceSpan, link.evidence_id)
            evidence[span.id] = evidence_data(db, span, owner_id)
            links.append({"evidence_id": span.id, "relation": link.relation})
        claims.append({"id": claim.id, "text": claim.text, "conditions": claim.conditions,
                       "semantic_verified": claim.semantic_verified, "evidence": links})
    return {"id": answer.id, "run_id": answer.run_id, "revision": answer.revision,
            "evidence_status": answer.evidence_status, "claims": claims, "evidence": list(evidence.values()),
            "gaps": answer.gaps, "issues": answer.issues, "stop_reason": answer.stop_reason,
            "clarification": answer.clarification, "usage": answer.usage,
            "reference_evidence": answer.reference_evidence or [],
            "memory_suggestions": answer.memory_suggestions or []}


def published_answer_data(db, answer: AnswerRevision, viewer_id: str):
    run = db.get(QuestionRun, answer.run_id)
    if not run or run.status != "completed" or (run.review_case_id and run.owner_id != viewer_id):
        raise DomainError("答案尚未通过人工审核", 404, "answer_not_published")
    data = answer_data(db, answer, viewer_id)
    if run.config.get("answer_review_required"):
        approval = db.scalar(select(AnswerApprovalRecord).where(AnswerApprovalRecord.run_id == run.id))
        if (not approval or approval.answer_id != answer.id or approval.decision != "accept" or
                (approval.answer_sha256 != answer_content_hash(data) and approval.answer_sha256 != digest(data))):
            raise DomainError("答案版本与审核记录不匹配，请重新审核", 409, "answer_approval_mismatch")
    return data


def answer_content_hash(data):
    """Hash displayed content with stable ordering for evidence sets.

    Claim order remains meaningful. Link and source order can vary with the SQL
    query plan, so canonicalize those sets without changing the displayed payload.
    """
    return digest({**data, "claims": [{**claim, "evidence": sorted(
        claim["evidence"], key=lambda link: (link["evidence_id"], link["relation"]))} for claim in data["claims"]],
        "evidence": sorted(data["evidence"], key=lambda source: source["id"])})


def run_statuses(db, runs):
    finished_ids = [run.id for run in runs if run.status in TERMINAL]
    finished_at = {}
    if finished_ids:
        finished_at = dict(db.execute(select(RunEvent.run_id, func.min(RunEvent.created_at)).where(
            RunEvent.run_id.in_(finished_ids), RunEvent.kind.in_(PROCESSING_END_EVENTS)
        ).group_by(RunEvent.run_id)).all())
    statuses = []
    for run in runs:
        end = finished_at.get(run.id)
        elapsed = None
        if end is not None:
            start = run.created_at
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
            elapsed = round(max(0, (end - start).total_seconds()), 3)
        statuses.append({"id": run.id, "status": run.status, "error": run.error, "elapsed_seconds": elapsed})
    return statuses


def retry_metrics(db, run_id):
    """Return counters only. Keep requests, prompts and quota identifiers out of the UI."""
    events = db.execute(select(RunEvent.kind, RunEvent.payload, RunEvent.created_at).where(
        RunEvent.run_id == run_id,
        RunEvent.kind.in_(("provider_http", "started", "stage_deferred", "stage_resumed"))
    ).order_by(RunEvent.seq))
    throttled = resumed = deferred = feedback_errors = 0
    waited, queued_at, minimum_cap = 0., None, None
    for kind, payload, timestamp in events:
        if kind == "stage_deferred":
            queued_at = timestamp
            deferred += 1
        elif kind == "started" and queued_at:
            waited += max(0., (timestamp - queued_at).total_seconds())
            queued_at = None
        elif kind == "stage_resumed":
            resumed += 1
        elif kind == "provider_http":
            throttled += payload.get("http_status") == 429
            feedback_errors += payload.get("phase") == "quota_feedback_failed"
            if payload.get("phase") == "started":
                waited += payload.get("waited_seconds", 0.)
            if cap := payload.get("inflight_limit"):
                minimum_cap = min(minimum_cap or cap, cap)
    retries = db.execute(select(ModelCall.status, ModelCall.usage_known, ModelCall.input_tokens,
                                ModelCall.output_tokens).where(ModelCall.run_id == run_id,
        ModelCall.request["retry_of_call_id"].as_string().is_not(None))).all()
    successes = sum(call.status == "completed" for call in retries)
    return {"http_429": throttled, "retries": len(retries), "successful_retries": successes,
            "retry_success_rate": round(successes / len(retries), 4) if retries else None,
            "waited_seconds": round(waited, 3), "stage_resumes": resumed, "stage_deferrals": deferred,
            "minimum_inflight_limit": minimum_cap, "feedback_errors": feedback_errors,
            "known_retry_tokens": sum(c.input_tokens + c.output_tokens for c in retries if c.usage_known),
            "unknown_retry_usage": sum(not c.usage_known for c in retries)}


def run_data(db, run, viewer_id: str | None = None):
    answer = db.scalar(select(AnswerRevision).where(AnswerRevision.run_id == run.id).order_by(
        AnswerRevision.revision.desc()).limit(1))
    snapshot = db.get(Snapshot, run.snapshot_id)
    viewer_id = viewer_id or run.owner_id
    role = corpus_role(db, snapshot.corpus_id, viewer_id)
    can_review = role in {"admin", "editor"}
    visible_answer = answer if (run.status == "completed" or
                                (run.status == "review_pending" and can_review)) else None
    review = (db.scalar(select(AnswerApprovalRecord).where(AnswerApprovalRecord.run_id == run.id))
              if run.status == "rejected" else None)
    visible_state = run.status == "completed" or (run.status == "review_pending" and can_review)
    answer_payload = None
    if visible_answer:
        answer_payload = (published_answer_data(db, visible_answer, viewer_id)
                          if run.status == "completed" else answer_data(db, visible_answer, viewer_id))
    # Retrieval degradations are surfaced so the page can distinguish a stopped or
    # narrowed search from a genuinely missing source.
    degradations = [{"kind": event.kind, "round": event.payload.get("round"),
                     "code": event.payload.get("code"), "stage": event.payload.get("stage"),
                     "message": event.payload.get("message")}
                    for event in db.scalars(select(RunEvent).where(
                        RunEvent.run_id == run.id,
                        RunEvent.kind.in_(("retrieval_degraded", "local_rerank_degraded")),
                    ).order_by(RunEvent.seq).limit(5))]
    return {**run_statuses(db, [run])[0], "request_id": run.id, "question": run.question, "snapshot_id": run.snapshot_id,
            "is_owner": viewer_id == run.owner_id,
            "retry_metrics": retry_metrics(db, run.id) if viewer_id == run.owner_id and run.status in TERMINAL else None,
            "is_retest": run.review_case_id is not None,
            "corpus_id": snapshot.corpus_id, "parent_run_id": run.parent_run_id,
            "mode": run.mode, "attempt": run.attempt,
            "evidence_status": answer.evidence_status if answer else None,
            "evidence_stop_reason": answer.stop_reason if answer else run.state.get("stop_reason"),
            "config": run.config, "state": run.state if visible_state else {},
            "created_at": run.created_at.isoformat(),
            "answer": answer_payload,
            "answer_sha256": answer_content_hash(answer_payload) if answer_payload is not None else None,
            "degradations": degradations,
            "answer_review": ({"decision": review.decision, "reason": review.reason}
                              if review and viewer_id == run.owner_id else None)}


def source_hash_key(content: bytes, suffix=".pdf") -> tuple[str, str]:
    sha = hashlib.sha256(content).hexdigest()
    return sha, f"{sha}{suffix}"
