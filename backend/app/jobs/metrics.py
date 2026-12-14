"""Service-level metrics computed from persisted events, with explicit coverage.

Nothing here is sampled or estimated: every number states where it came from and
how many records lacked the field. A metric with no source is reported as null
instead of zero, so a missing timer never looks like a fast run.
"""
import math

from sqlalchemy import func, select

from app.core.models import AnswerRevision, IngestionTiming, ModelCall, QuestionRun, RunEvent, Snapshot

TERMINAL = ("completed", "failed", "cancelled", "rejected")
NODE_COMPLETED = "node_finished"
DEGRADATIONS = ("retrieval_degraded", "local_rerank_degraded")
# ModelCall.status values that count as a successful call. "completed" is the
# model default and the value finish_call writes on success; "started" (a call
# that never finished) is not on this list, so it counts as a failure.
MODEL_SUCCESS = ("completed", "ok", "cached", "replayed")


def percentile(values, fraction):
    """Nearest-rank percentile; returns None for an empty sample."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[rank - 1]


def corpus_run_ids(corpus_id, purpose="business", owner_id=None):
    query = select(QuestionRun.id).join(Snapshot).where(Snapshot.corpus_id == corpus_id)
    if purpose == "retest":
        return query.where(QuestionRun.review_case_id.is_not(None), QuestionRun.owner_id == owner_id)
    query = query.where(QuestionRun.review_case_id.is_(None))
    if purpose == "revision":
        return query.where(QuestionRun.config["impact_origin"]["kind"].as_string().in_(("revision", "boundary")))
    return query


def run_metrics(db, corpus_id, cutoff, purpose="business", owner_id=None):
    scope = corpus_run_ids(corpus_id, purpose, owner_id)
    rows = db.execute(select(QuestionRun.status, func.count()).where(
        QuestionRun.id.in_(scope), QuestionRun.created_at >= cutoff).group_by(QuestionRun.status))
    by_status = {status: count for status, count in rows}
    total = sum(by_status.values())
    finished = sum(count for status, count in by_status.items() if status in TERMINAL)
    failed = sum(by_status.get(status, 0) for status in ("failed", "rejected", "cancelled"))

    durations = [seconds for (seconds,) in db.execute(
        select(RunEvent.payload["seconds"]).where(
            RunEvent.kind == NODE_COMPLETED, RunEvent.run_id.in_(scope),
            RunEvent.created_at >= cutoff)) if isinstance(seconds, (int, float))]
    with_answer = db.scalar(select(func.count()).select_from(AnswerRevision).where(
        AnswerRevision.run_id.in_(scope), AnswerRevision.created_at >= cutoff)) or 0
    return {
        "total": total, "by_status": by_status, "finished": finished,
        "failure_rate": round(failed / total, 4) if total else None,
        "node_seconds": {"p50": percentile(durations, .5), "p95": percentile(durations, .95),
                         "samples": len(durations),
                         "coverage": f"{len(durations)} 个节点完成事件，运行总数 {finished} 个终态"},
        "answers": {"count": with_answer,
                    "coverage": f"{with_answer} 份答案 / {finished} 个终态运行"},
    }


def model_metrics(db, corpus_id, cutoff, purpose="business", owner_id=None):
    # Model calls belong to a run, which belongs to a snapshot, which belongs to
    # one corpus. Scope by that chain so another corpus's calls never leak in.
    rows = db.execute(select(ModelCall.status, func.count()).where(
        ModelCall.run_id.in_(corpus_run_ids(corpus_id, purpose, owner_id)), ModelCall.created_at >= cutoff,
    ).group_by(ModelCall.status))
    by_status = {status: count for status, count in rows}
    total = sum(by_status.values())
    failures = sum(count for status, count in by_status.items() if status not in MODEL_SUCCESS)
    return {"total": total, "by_status": by_status,
            "failure_rate": round(failures / total, 4) if total else None,
            "source": "model_calls.status"}


def degradation_metrics(db, corpus_id, cutoff, purpose="business", owner_id=None):
    code = RunEvent.payload["code"].as_string().label("event_code")
    rows = db.execute(select(code, func.count()).where(
        RunEvent.kind.in_(DEGRADATIONS), RunEvent.run_id.in_(corpus_run_ids(corpus_id, purpose, owner_id)),
        RunEvent.created_at >= cutoff).group_by("event_code"))
    by_code = {(code or "unknown"): count for code, count in rows}
    return {"total": sum(by_code.values()), "by_code": by_code,
            "source": "run_events(retrieval_degraded, local_rerank_degraded)"}


def queue_metrics(db, corpus_id, purpose="business", owner_id=None):
    # Queue depth is per corpus: another corpus's backlog must not show here.
    scope = corpus_run_ids(corpus_id, purpose, owner_id)
    queued = db.scalar(select(func.count()).select_from(QuestionRun).where(
        QuestionRun.id.in_(scope), QuestionRun.status == "queued")) or 0
    running = db.scalar(select(func.count()).select_from(QuestionRun).where(
        QuestionRun.id.in_(scope), QuestionRun.status.in_(("running", "testing")))) or 0
    oldest = db.scalar(select(func.min(QuestionRun.created_at)).where(
        QuestionRun.id.in_(scope), QuestionRun.status == "queued"))
    return {"queued": queued, "running": running,
            "oldest_queued": oldest.isoformat() if oldest else None,
            "source": "question_runs.status"}


def ingestion_metrics(db, corpus_id, cutoff):
    """Per-phase ingestion timings for this corpus, scoped by run chain."""
    rows = db.execute(select(
        IngestionTiming.status, IngestionTiming.queue_seconds, IngestionTiming.parse_seconds,
        IngestionTiming.chunk_seconds, IngestionTiming.index_seconds, IngestionTiming.total_seconds,
    ).where(IngestionTiming.corpus_id == corpus_id, IngestionTiming.created_at >= cutoff)).all()
    by_status = {}
    samples = {"queue": [], "parse": [], "chunk": [], "index": [], "total": []}
    for status, *values in rows:
        by_status[status] = by_status.get(status, 0) + 1
        for key, value in zip(("queue", "parse", "chunk", "index", "total"), values):
            if isinstance(value, (int, float)):
                samples[key].append(value)
    phases = {key: {"p50": percentile(values, .5), "p95": percentile(values, .95), "samples": len(values)}
              for key, values in samples.items()}
    count = len(rows)
    return {"count": count, "by_status": by_status, "phases": phases,
            "coverage": (f"{count} 次入库尝试记录" if count
                         else "尚无入库耗时记录；旧版本没有持久化耗时"),
            "source": "ingestion_timings"}


def service_metrics(db, corpus_id, cutoff, purpose="business", owner_id=None):
    scope = corpus_run_ids(corpus_id, purpose, owner_id)
    anomalies = db.scalars(select(QuestionRun).where(QuestionRun.id.in_(scope), QuestionRun.created_at >= cutoff,
                           QuestionRun.status.in_(("failed", "cancelled", "rejected")))
                           .order_by(QuestionRun.created_at.desc(), QuestionRun.id).limit(50))
    return {
        "purpose": purpose,
        "anomalies": [{"id": item.id, "status": item.status, "attempt": item.attempt,
                       "question": item.question if item.owner_id == owner_id else None}
                      for item in anomalies],
        "corpus_id": corpus_id,
        "cutoff": cutoff.isoformat(),
        "runs": run_metrics(db, corpus_id, cutoff, purpose, owner_id),
        "models": model_metrics(db, corpus_id, cutoff, purpose, owner_id),
        "degradations": degradation_metrics(db, corpus_id, cutoff, purpose, owner_id),
        "queue": queue_metrics(db, corpus_id, purpose, owner_id),
        # A failed attempt has no phase timings; the row still counts so the panel
        # can show "attempted but failed" instead of hiding it.
        "ingestion": ingestion_metrics(db, corpus_id, cutoff),
    }
