"""Dispatch durable, owner-scoped regression assignments into the existing run queue."""
from sqlalchemy import select

from app.agents.governance import digest
from app.core.errors import DomainError
from app.core.models import ReviewBatch, ReviewBatchAttempt, User
from app.core.schemas import RunCreate
from app.jobs.capacity import lock_workload
from app.jobs.services import create_run


def submit_retest(db, case, original, snapshot, key, owner_id, settings, mode=None, *, commit=True):
    return create_run(db, RunCreate(snapshot_id=snapshot.id, question=original.question, mode=mode or original.mode),
                      key, owner_id, settings, replay_of=original.id, review_case_id=case.id, commit=commit)


def dispatch_review_batch(sessions, settings):
    from app.api.review_cases_api import case_context, require_current_source

    waiting = select(ReviewBatchAttempt).where(ReviewBatchAttempt.status == "waiting").join(ReviewBatch).order_by(
        ReviewBatch.created_at, ReviewBatch.id, ReviewBatchAttempt.position, ReviewBatchAttempt.number).limit(20)
    with sessions.begin() as db:
        if db.scalar(waiting.with_only_columns(ReviewBatchAttempt.id).limit(1)) is None:
            return
        lock_workload(db)
        for attempt in db.scalars(waiting):
            batch = db.get(ReviewBatch, attempt.batch_id)
            item = batch.manifest[attempt.position]
            try:
                with db.begin_nested():
                    user = db.get(User, batch.owner_id)
                    if not user or user.disabled:
                        raise DomainError("账号不可用", 403)
                    case, original, snapshot = case_context(db, item["case_id"], user.id)
                    require_current_source(db, snapshot, user.id)
                    if case.snapshot_sha256 != item["snapshot_sha256"] or digest(case.standard) != item["standard_sha256"]:
                        raise DomainError("案例标准或快照已变化", 409, "review_source_changed")
                    key = "review-batch:" + digest([batch.id, attempt.position, attempt.number])
                    run = submit_retest(db, case, original, snapshot, key, user.id, settings, item["mode"], commit=False)
                    attempt.run_id, attempt.status = run.id, "submitted"
            except DomainError as exc:
                if exc.code == "queue_full":
                    return
                if exc.code == "user_queue_full":
                    continue
                attempt.status = "stale" if exc.code == "review_source_changed" else (
                    "unavailable" if exc.status in (403, 404) else "failed")
                attempt.error = str(exc)
                continue
            return
