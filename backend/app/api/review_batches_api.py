"""Personal case discovery, durable batches and paired retest comparisons."""
from collections import Counter
from datetime import timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Header, Query, Response
from pydantic import Field, field_validator
from sqlalchemy import select

from app.agents.governance import digest, usage_summary
from app.api.review_cases_api import DB, case_context, configuration, current_source
from app.core.auth import CurrentUser
from app.core.config import get_settings
from app.core.errors import DomainError
from app.core.models import (
    AnswerRevision,
    Corpus,
    Membership,
    QuestionRun,
    ReviewAssistCall,
    ReviewBatch,
    ReviewBatchAttempt,
    ReviewCase,
    ReviewCaseDecision,
    ReviewRecord,
    RunEvent,
    Snapshot,
)
from app.core.schemas import StrictModel
from app.jobs.capacity import lock_workload
from app.jobs.services import owned, run_statuses

router = APIRouter(prefix="/api")
IdempotencyKey = Annotated[str, Header(min_length=8, max_length=128)]
GROUPS = ("fixed", "regressed", "still_failed", "still_passed", "needs_review", "technical_failure")


class BatchRequest(StrictModel):
    case_ids: list[str] = Field(min_length=2, max_length=10)
    comparison: bool = False

    @field_validator("case_ids")
    @classmethod
    def unique_ids(cls, value):
        if len(set(value)) != len(value) or any(not item or len(item) > 40 for item in value):
            raise ValueError("请选择 2–10 条不同的案例")
        return value


def owned_cases(owner_id):
    return (select(ReviewCase).join(ReviewRecord, ReviewRecord.id == ReviewCase.feedback_id)
            .join(AnswerRevision, AnswerRevision.id == ReviewRecord.answer_id)
            .join(QuestionRun, QuestionRun.id == AnswerRevision.run_id)
            .join(Snapshot, Snapshot.id == QuestionRun.snapshot_id)
            .join(Corpus, Corpus.id == Snapshot.corpus_id)
            .where(ReviewRecord.owner_id == owner_id, QuestionRun.owner_id == owner_id,
                                (Corpus.owner_id == owner_id) | select(Membership.id).where(
                                    Membership.corpus_id == Corpus.id, Membership.user_id == owner_id).exists()))


def case_row(db, case, original, snapshot, owner_id):
    latest = db.scalar(select(QuestionRun).where(QuestionRun.review_case_id == case.id).order_by(
        QuestionRun.created_at.desc(), QuestionRun.id.desc()).limit(1))
    decision = db.scalar(select(ReviewCaseDecision).where(
        ReviewCaseDecision.run_id == latest.id)) if latest else None
    return {"id": case.id, "feedback_id": case.feedback_id, "question": original.question,
            "original_run_id": original.id, "corpus_id": snapshot.corpus_id,
            "corpus_name": db.get(Corpus, snapshot.corpus_id).name, "snapshot_id": snapshot.id,
            "source_current": current_source(db, snapshot, owner_id),
            "verdict": decision.verdict if decision else None, "last_status": latest.status if latest else None,
            "expected_action": case.standard.get("expected_action", "answer")}


@router.get("/review-cases")
def list_cases(user: CurrentUser, db: DB, response: Response, corpus_id: str | None = None,
               source: Literal["current", "stale"] | None = None,
               verdict: Literal["passed", "failed", "needs_review", "unreviewed"] | None = None,
               limit: int = Query(25, ge=1, le=50), cursor: str | None = Query(None, max_length=200)):
    from app.api.main import encode_cursor, page_of

    query = owned_cases(user.id)
    if corpus_id:
        query = query.where(Snapshot.corpus_id == corpus_id)
    result = []
    previous = ""
    while True:
        cases, following = page_of(query, ReviewCase, db, 50, cursor)
        for case in cases:
            try:
                _, original, snapshot = case_context(db, case.id, user.id)
                row = case_row(db, case, original, snapshot, user.id)
            except DomainError:
                continue
            if source and row["source_current"] != (source == "current"):
                continue
            if verdict and (row["verdict"] or "unreviewed") != verdict:
                continue
            if len(result) == limit:
                response.headers["X-Next-Cursor"] = previous
                return result
            previous = encode_cursor(case)
            result.append(row)
        if not following:
            return result
        cursor = following


def batch_preview(db, body, owner_id):
    settings = get_settings()
    rows, manifest = [], []
    for case_id in body.case_ids:
        try:
            case, original, snapshot = case_context(db, case_id, owner_id)
        except DomainError as exc:
            if exc.status != 404:
                raise
            rows.append({"id": case_id, "status": "unavailable"})
            continue
        row = case_row(db, case, original, snapshot, owner_id)
        rows.append({**row, "status": "ready" if row["source_current"] else "stale"})
        if not row["source_current"]:
            continue
        modes = ("baseline_rag", "full_agent") if body.comparison else (original.mode,)
        if body.comparison and len(manifest) % 4 == 2:
            modes = tuple(reversed(modes))
        manifest.extend({"case_id": case.id, "snapshot_sha256": case.snapshot_sha256,
                         "standard_sha256": digest(case.standard), "mode": mode} for mode in modes)
    return {"items": rows, "runnable": sum(item["status"] == "ready" for item in rows),
            "run_count": len(manifest), "max_chat_calls_per_attempt": settings.max_model_calls,
            "max_worker_attempts": settings.max_job_attempts,
            "max_chat_calls": len(manifest) * settings.max_model_calls * settings.max_job_attempts}, manifest


@router.post("/review-batches/preview")
def preview(body: BatchRequest, user: CurrentUser, db: DB):
    return batch_preview(db, body, user.id)[0]


@router.post("/review-batches", status_code=202)
def new_batch(body: BatchRequest, user: CurrentUser, db: DB, idempotency_key: IdempotencyKey):
    lock_workload(db)
    request_hash = digest(body.model_dump())
    existing = db.scalar(select(ReviewBatch).where(ReviewBatch.owner_id == user.id,
                                                  ReviewBatch.idempotency_key == idempotency_key))
    if existing:
        if existing.request_sha256 != request_hash:
            raise DomainError("幂等键已用于其他批次", 409)
        return {"id": existing.id}
    report, manifest = batch_preview(db, body, user.id)
    if report["runnable"] < 2:
        raise DomainError("至少需要两条资料仍有效且可访问的案例", 409)
    existing_wait = db.scalar(select(ReviewBatchAttempt.id).join(ReviewBatch).where(
        ReviewBatch.owner_id == user.id, ReviewBatchAttempt.status == "waiting").limit(1))
    if existing_wait:
        raise DomainError("已有批次等待入队，请等待或查看进度", 429)
    batch = ReviewBatch(owner_id=user.id, idempotency_key=idempotency_key, request_sha256=request_hash,
                        manifest=manifest, comparison=body.comparison)
    db.add(batch)
    db.flush()
    db.add_all(ReviewBatchAttempt(batch_id=batch.id, position=index, number=1, status="waiting")
               for index in range(len(manifest)))
    db.commit()
    return {"id": batch.id}


@router.get("/review-batches")
def list_batches(user: CurrentUser, db: DB, response: Response,
                 limit: int = Query(25, ge=1, le=50), cursor: str | None = Query(None, max_length=200)):
    from app.api.main import page_of

    batches, following = page_of(select(ReviewBatch).where(ReviewBatch.owner_id == user.id),
                                 ReviewBatch, db, limit, cursor)
    if following:
        response.headers["X-Next-Cursor"] = following
    return [{"id": batch.id, "created_at": batch.created_at.isoformat(), "comparison": batch.comparison,
             "run_count": len(batch.manifest)} for batch in batches]


def read_attempts(db, batch):
    return list(db.scalars(select(ReviewBatchAttempt).where(ReviewBatchAttempt.batch_id == batch.id).order_by(
        ReviewBatchAttempt.position, ReviewBatchAttempt.number)))


def elapsed(start, end):
    return round(max(0., (end.replace(tzinfo=end.tzinfo or timezone.utc) -
                         start.replace(tzinfo=start.tzinfo or timezone.utc)).total_seconds()), 3)


def attempt_payload(db, attempt, run):
    payload = {"number": attempt.number, "status": attempt.status, "error": attempt.error, "run_id": None,
               "usage": None, "queue_seconds": None, "batch_wait_seconds": None,
               "elapsed_seconds": None, "worker_attempts": None, "http_retries": None, "config": None}
    if run:
        events = list(db.scalars(select(RunEvent).where(RunEvent.run_id == run.id,
                                                       RunEvent.kind.in_(("started", "provider_http"))).order_by(RunEvent.seq)))
        started = next((item.created_at for item in events if item.kind == "started"), None)
        payload.update(run_statuses(db, [run])[0], run_id=run.id, usage=usage_summary(db, run.id, run.config),
                       queue_seconds=elapsed(run.created_at, started) if started else None,
                       batch_wait_seconds=elapsed(attempt.created_at, run.created_at), worker_attempts=run.attempt,
                       http_retries=sum(event.payload.get("phase") == "retry" for event in events),
                       config=configuration(run))
    return payload


def assistant_ledger(db, feedback_id, run_ids, setup_before):
    scope = ReviewAssistCall.run_id.in_(run_ids)
    if setup_before is not None:
        scope |= ReviewAssistCall.run_id.is_(None) & (ReviewAssistCall.created_at <= setup_before)
    calls = db.scalars(select(ReviewAssistCall).where(ReviewAssistCall.feedback_id == feedback_id, scope)
                       .order_by(ReviewAssistCall.created_at))
    return [{"id": call.id, "scope": "case_setup" if not call.run_id else "run", "run_id": call.run_id,
             "role": call.role, "model": call.model, "status": call.status, **call.usage} for call in calls]


def totals(attempts, assistants):
    usages = [a["usage"] for a in attempts if a["usage"] is not None]
    count = sum(row["model_calls"] + row["embedding_calls"] for row in usages)
    priced = [row for row in usages if row["model_calls"] + row["embedding_calls"]]

    def priced_total(rows):
        currencies = {row.get("currency") for row in rows}
        if len(currencies) != 1 or None in currencies or any(row.get("estimated_cost") is None for row in rows):
            return None, None
        return round(sum(row["estimated_cost"] for row in rows), 8), next(iter(currencies))

    run_cost, run_currency = priced_total(priced)
    assist_cost, assist_currency = priced_total(assistants)
    return {"model_calls": sum(row["model_calls"] for row in usages),
            "embedding_calls": sum(row["embedding_calls"] for row in usages),
            "known_input_tokens": sum(row["known_input_tokens"] for row in usages),
            "known_output_tokens": sum(row["known_output_tokens"] for row in usages),
            "unknown_usage_calls": sum(row["unknown_usage_calls"] for row in usages),
            "run_calls_total": count, "run_cost": run_cost, "run_currency": run_currency,
            "assistant_calls": len(assistants),
            "assistant_unknown_usage": sum(row.get("input_tokens") is None for row in assistants),
            "assistant_input_tokens": sum(row.get("input_tokens") or 0 for row in assistants),
            "assistant_output_tokens": sum(row.get("output_tokens") or 0 for row in assistants),
            "assistant_cost": assist_cost, "assistant_currency": assist_currency,
            "http_retries": sum(a["http_retries"] or 0 for a in attempts)}


def classify(pair):
    statuses = {row["status"] for row in pair}
    if statuses & {"failed", "cancelled", "rejected", "stale", "unavailable"}:
        return "technical_failure"
    baseline, candidate = sorted(pair, key=lambda row: row["mode"])
    a, b = baseline.get("verdict"), candidate.get("verdict")
    if (a not in {"passed", "failed"} or b not in {"passed", "failed"}
            or not baseline["basis"] or baseline["basis"] != candidate["basis"]):
        return "needs_review"
    return {("failed", "passed"): "fixed", ("passed", "failed"): "regressed",
            ("failed", "failed"): "still_failed", ("passed", "passed"): "still_passed"}[(a, b)]


@router.get("/review-batches/{batch_id}")
def get_batch(batch_id: str, user: CurrentUser, db: DB):
    batch = owned(db, ReviewBatch, batch_id, user.id)
    attempts = read_attempts(db, batch)
    entries, run_ledger, assist_ledger, seen_feedback = [], [], [], set()
    for position, item in enumerate(batch.manifest):
        related = [attempt for attempt in attempts if attempt.position == position]
        entry = {**item, "position": position, "status": "unavailable", "attempts": [],
                 "verdict": None, "basis": None, "question": None, "usage": None}
        try:
            case, original, snapshot = case_context(db, item["case_id"], user.id)
        except DomainError:
            entries.append(entry)
            continue
        runs = [db.get(QuestionRun, attempt.run_id) if attempt.run_id else None for attempt in related]
        records = [attempt_payload(db, attempt, run) for attempt, run in zip(related, runs, strict=True)]
        last, run = records[-1], runs[-1]
        status = last["status"]
        decision = db.scalar(select(ReviewCaseDecision).where(ReviewCaseDecision.run_id == run.id)) if run else None
        if not decision and status not in {"unavailable", "cancelled", "rejected"} and not current_source(db, snapshot, user.id):
            status = "stale"
        ledger = assistant_ledger(db, case.feedback_id, [row.id for row in runs if row],
                                  batch.created_at if case.feedback_id not in seen_feedback else None)
        seen_feedback.add(case.feedback_id)
        run_ledger.extend(records)
        assist_ledger.extend(ledger)
        entry.update(status=status, attempts=records, verdict=decision.verdict if decision else None,
                     basis=run.config.get("manifest_sha256") if run else None, question=original.question,
                     usage=totals(records, ledger), assistant_ledger=ledger)
        entries.append(entry)
    pairs = []
    if batch.comparison:
        for index in range(0, len(entries), 2):
            pair = entries[index:index + 2]
            left, right = pair
            pairs.append({"case_id": pair[0]["case_id"], "positions": [row["position"] for row in pair],
                          "group": classify(pair), "configuration_changed": bool(
                              left["basis"] and right["basis"] and left["basis"] != right["basis"])})
    counts = Counter(row["group"] for row in pairs)
    return {"id": batch.id, "comparison": batch.comparison, "entries": entries, "pairs": pairs,
            "assigned_cases": len({item["case_id"] for item in batch.manifest}),
            "comparison_counts": {group: counts[group] for group in GROUPS} if batch.comparison else {},
            "usage": totals(run_ledger, assist_ledger)}


@router.post("/review-batches/{batch_id}/retry-failed", status_code=202)
def retry_failed(batch_id: str, user: CurrentUser, db: DB, idempotency_key: IdempotencyKey):
    lock_workload(db)
    batch = owned(db, ReviewBatch, batch_id, user.id)
    attempts = read_attempts(db, batch)
    if any(row.retry_key == idempotency_key for row in attempts):
        return {"id": batch.id}
    for position, last in {row.position: row for row in attempts}.items():
        run = db.get(QuestionRun, last.run_id) if last.run_id else None
        if (run.status if run else last.status) != "failed":
            continue
        try:
            _, _, snapshot = case_context(db, batch.manifest[position]["case_id"], user.id)
        except DomainError:
            continue
        if not current_source(db, snapshot, user.id):
            continue
        db.add(ReviewBatchAttempt(batch_id=batch.id, position=position, number=last.number + 1,
                                  status="waiting", retry_key=idempotency_key))
    db.commit()
    return {"id": batch.id}
