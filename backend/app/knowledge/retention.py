"""Conservative retention cleanup: diagnostic rows of old terminal runs only.

The preview endpoint reports four categories. This module deliberately cleans
only the two append-only diagnostic ones. Question runs, published answers,
evidence spans, snapshots and document versions are never touched, because they
are needed to replay or re-check a historical answer.
"""
import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import delete, inspect, select

from app.core.config import get_settings
from app.core.models import ModelCall, QuestionRun, RunEvent, Snapshot, now

TERMINAL_RUN_STATES = ("completed", "failed", "cancelled", "rejected")
CLEANABLE = ("run_events", "model_calls")
MODELS = {"run_events": RunEvent, "model_calls": ModelCall}


def terminal_run_ids(db, corpus_id: str, days: int) -> list[str]:
    cutoff = now() - timedelta(days=days)
    corpus_runs = select(QuestionRun.id).join(Snapshot).where(Snapshot.corpus_id == corpus_id)
    return list(db.scalars(select(QuestionRun.id).where(
        QuestionRun.id.in_(corpus_runs),
        QuestionRun.status.in_(TERMINAL_RUN_STATES),
        QuestionRun.created_at < cutoff,
    )))


def _serialize(value):
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _rows(db, model, run_ids: list[str]) -> list[dict]:
    if not run_ids:
        return []
    return [{column.key: _serialize(getattr(row, column.key))
             for column in inspect(row).mapper.column_attrs}
            for row in db.scalars(select(model).where(model.run_id.in_(run_ids))).all()]


def cleanup_diagnostics(db, corpus_id: str, days: int, categories: list[str], actor_id: str) -> dict:
    """Back up first, then delete only the selected diagnostic rows.

    Caller owns the transaction and commits. The backup and the audit line are
    files on disk, so a failed commit leaves them harmless but explainable.
    """
    unknown = [name for name in categories if name not in CLEANABLE]
    if unknown:
        raise ValueError(f"不支持的清理类别：{', '.join(unknown)}")
    run_ids = terminal_run_ids(db, corpus_id, days)
    selected = [name for name in CLEANABLE if name in categories]
    rows = {name: _rows(db, MODELS[name], run_ids) for name in selected}
    counts = {name: len(rows[name]) for name in selected}
    cutoff = now() - timedelta(days=days)
    payload = {
        "kind": "retention-diagnostics-backup",
        "corpus_id": corpus_id, "actor_id": actor_id, "days": days,
        "cutoff": cutoff.isoformat(), "terminal_run_ids": run_ids,
        "categories": selected, "counts": counts, "rows": rows,
    }
    body = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    target_dir = Path(get_settings().retention_backup_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    digest = hashlib.sha256(body.encode()).hexdigest()
    backup = target_dir / f"retention-{corpus_id}-{stamp}-{digest[:12]}.json"
    backup.write_text(body, encoding="utf-8")

    for name in selected:
        db.execute(delete(MODELS[name]).where(MODELS[name].run_id.in_(run_ids)))
    db.flush()

    audit = target_dir / "retention-audit.jsonl"
    with audit.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({
            "at": now().isoformat(), "actor_id": actor_id, "corpus_id": corpus_id,
            "days": days, "categories": selected, "counts": counts,
            "terminal_runs": len(run_ids), "backup": backup.name, "sha256": digest,
        }, ensure_ascii=False, sort_keys=True) + "\n")
    return {
        "days": days, "cutoff": cutoff.isoformat(), "terminal_runs": len(run_ids),
        "deleted": counts, "backup": str(backup), "sha256": digest,
        "kept": ["question_runs", "answer_revisions", "evidence_spans",
                 "snapshots", "paper_versions", "superseded_versions"],
    }
