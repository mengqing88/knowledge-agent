import argparse
import logging
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

from langgraph.checkpoint.postgres import PostgresSaver
from sqlalchemy import select

from app.agents.workflow import Workflow, initial_state
from app.core.config import get_settings
from app.core.db import Session
from app.core.errors import BudgetExhausted, DomainError, InterruptedRun, ProviderError
from app.core.models import IngestionTiming, Paper, PaperVersion, QuestionRun, RunEvent, now, uid
from app.core.security import redact
from app.integrations.providers import ModelProvider
from app.jobs.services import check_attempt, claim_job, emit, heartbeat, resume_input, transition_task
from app.knowledge.ingestion import ingest_version, ingestion_queue_seconds

log = logging.getLogger("paperqa.worker")

# What each exhausted budget means to the person reading the failed run.
BUDGET_MESSAGES = {
    "ingestion_time": "文档入库达到运行时间上限",
    "time": "问答达到运行时间上限，已停止；已获得的原文不会发布",
    "model_calls": "已达到单次问答的模型调用次数上限",
    "request_input_tokens": "单次请求输入超过 token 上限",
    "tokens": "已达到单次问答的 token 预算上限",
    "cost": "已达到单次问答的费用上限",
    "retrieval_rounds": "已达到检索轮次上限",
}


def budget_message(exc):
    return BUDGET_MESSAGES.get(getattr(exc, "category", ""), "已达成本次任务的预算上限")


class JobGuard:
    """Cancellation and lease probe called from parsing, chunking and retrieval loops.

    The deadline check is free on every call. The database status probe is
    throttled to ``probe_seconds`` because parsing calls the guard for every line
    and chunking for every block; ``immediate=True`` re-checks right away and is
    used before publishing, before external calls and after pure compute phases.
    Publication also re-verifies the row under a lock, so a slow probe cannot
    publish a cancelled or superseded version.
    """

    def __init__(self, sessions, kind, object_id, attempt, probe_seconds):
        self.sessions = sessions
        self.kind = kind
        self.object_id = object_id
        self.attempt = attempt
        self.probe_seconds = probe_seconds
        self.deadline = None
        self.probes = 0
        self._next_probe = 0.0

    def __call__(self, immediate=False):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise BudgetExhausted("time" if self.kind == "run" else "ingestion_time")
        now = time.monotonic()
        if not immediate and self.probe_seconds and now < self._next_probe:
            return
        self._next_probe = now + self.probe_seconds
        self.probes += 1
        with self.sessions() as db:
            if self.kind == "run":
                check_attempt(db, self.object_id, self.attempt)
            else:
                version = db.get(PaperVersion, self.object_id)
                paper = db.get(Paper, version.paper_id) if version else None
                if (not version or version.attempt != self.attempt or
                        version.status not in ("parsing", "indexing") or not paper or paper.deleted):
                    raise InterruptedRun()

    def immediate(self):
        """Probe now, ignoring the throttle; used before publishing and external calls."""
        return self(immediate=True)


def defer_stage(db, run, error, settings):
    """Give the worker slot back during a long cooldown without replaying the entire job."""
    if (not isinstance(error, ProviderError) or not error.retryable
            or error.code not in {"provider_http_429", "circuit_open"}
            or run.attempt >= settings.max_job_attempts or not run.config.get("provider_max_retries")):
        return False
    checkpoint = resume_input(run)
    if not checkpoint:
        return False
    delay = max(1., getattr(error, "retry_after_seconds", run.config.get(
        "circuit_cooldown_seconds", settings.circuit_cooldown_seconds)))
    first = db.scalar(select(RunEvent.created_at).where(RunEvent.run_id == run.id,
                      RunEvent.kind == "started").order_by(RunEvent.seq).limit(1))
    if not first or (now() - first.replace(tzinfo=timezone.utc)).total_seconds() + delay >= run.config["max_run_seconds"]:
        return False
    transition_task(run, "queued", expected_attempt=run.attempt)
    run.lease_until = now() + timedelta(seconds=delay)
    emit(db, run.id, run.attempt, "stage_deferred", {"node": checkpoint[0], "code": error.code,
         "seconds": round(delay, 3), "message": "保留已完成步骤，等待模型服务恢复"})
    return True


def process_job(sessions, settings, provider, job, checkpointer=None):
    kind, object_id, attempt = job
    started_at = datetime.now(timezone.utc)
    started = time.monotonic()
    stopped = threading.Event()

    def keep_alive():
        while not stopped.wait(10):
            try:
                heartbeat(sessions, settings, job)
            except Exception:
                log.warning("任务租约续期失败；发布仍受 attempt 校验保护")

    keeper = threading.Thread(target=keep_alive, daemon=True)
    keeper.start()
    guard = JobGuard(sessions, kind, object_id, attempt, settings.guard_probe_seconds)

    def observe(payload):
        if kind == "run":
            with sessions.begin() as db:
                check_attempt(db, object_id, attempt, lock=True)
                emit(db, object_id, attempt, "provider_http", payload)

    try:
        with sessions() as db:
            seconds = (check_attempt(db, object_id, attempt).config["max_run_seconds"]
                       if kind == "run" else settings.max_ingest_seconds)
        deadline = time.monotonic() + seconds
        guard.deadline = deadline
        context = (provider.execution(deadline, guard, observe)
                   if hasattr(provider, "execution") else nullcontext())
        with context:
            guard()
            if kind == "ingest":
                ingest_version(sessions, settings, provider, object_id, attempt, guard)
            else:
                with sessions() as db:
                    state = initial_state(check_attempt(db, object_id, attempt))
                Workflow(sessions, settings, provider, object_id, attempt).execute(state, checkpointer)
    except InterruptedRun:
        # Cancellation/lease loss is already visible in persistent state.
        pass
    except Exception as exc:
        message = (str(exc) if isinstance(exc, (DomainError, ProviderError))
                   else budget_message(exc) if isinstance(exc, BudgetExhausted)
                   else "内部执行错误，请检查服务器日志")
        message = redact(message, settings)
        if not isinstance(exc, (DomainError, ProviderError)):
            # Avoid including provider request/credential data in logs.
            log.error("执行失败：%s", type(exc).__name__)
        with sessions.begin() as db:
            model = QuestionRun if kind == "run" else PaperVersion
            obj = db.scalar(select(model).where(model.id == object_id).with_for_update())
            active = (obj and obj.attempt == attempt and
                      (obj.status == "running" and not obj.cancel_requested if kind == "run" else
                       obj.status in ("parsing", "indexing")))
            if active:
                if kind == "run" and defer_stage(db, obj, exc, settings):
                    return
                transition_task(obj, "failed", expected_attempt=attempt)
                obj.error, obj.lease_until = message, None
                if kind == "run":
                    emit(db, obj.id, attempt, "failed", {"message": message,
                         "code": getattr(exc, "code", type(exc).__name__), "request_id": obj.id})
                else:
                    # Record the failed attempt so a retry does not erase the fact
                    # that this attempt ran (and how long the queue wait was).
                    existing = db.scalar(select(IngestionTiming).where(
                        IngestionTiming.paper_version_id == obj.id, IngestionTiming.attempt == attempt))
                    if existing is None:
                        corpus_id = db.scalar(select(Paper.corpus_id).where(Paper.id == obj.paper_id))
                        if corpus_id:
                            db.add(IngestionTiming(
                                id=uid(), paper_version_id=obj.id, corpus_id=corpus_id, attempt=attempt,
                                status="failed", queue_seconds=ingestion_queue_seconds(obj, started_at),
                                total_seconds=round(time.monotonic() - started, 3)))
    finally:
        stopped.set()
        keeper.join(timeout=2)
        if kind == "run" and settings.langfuse_enabled:
            from app.integrations.langfuse_trace import enqueue
            enqueue(sessions, settings, object_id, attempt)


def main():
    parser = argparse.ArgumentParser(description="Database-backed paper QA worker")
    parser.add_argument("--once", action="store_true", help="Process one queued job, then exit")
    parser.add_argument("--no-checkpoints", action="store_true", help="Diagnostics only; business state remains durable")
    args = parser.parse_args()
    settings = get_settings()
    if not settings.database_url.startswith("postgresql") and not args.no_checkpoints:
        raise SystemExit("正式 worker 需要 PostgreSQL；SQLite 仅能使用 --no-checkpoints 做本地演示")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    dsn = settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    cm = nullcontext(None) if args.no_checkpoints else PostgresSaver.from_conn_string(dsn)
    with cm as saver:
        if saver:
            saver.setup()
        log.info("Worker ready. Lease recovery starts a new attempt; old results cannot publish.")
        while True:
            job = claim_job(Session, settings)
            if job:
                process_job(Session, settings, ModelProvider(settings), job, saver)
            else:
                from app.knowledge.evolution import idle_inspection
                if not idle_inspection(Session) and not args.once:
                    time.sleep(1)
            if args.once:
                return


if __name__ == "__main__":
    main()
