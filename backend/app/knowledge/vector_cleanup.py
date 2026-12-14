"""Recover Milvus collections whose ingestion transaction did not publish."""
import hashlib
import json
from datetime import timedelta

from sqlalchemy import select

from app.core.errors import InterruptedRun, ProviderError
from app.core.models import IndexRevision, PendingVectorCollection, now


def _milvus_target(settings):
    location = (settings.milvus_uri.rstrip("/"), settings.milvus_db_name or "default")
    return hashlib.sha256(json.dumps(location).encode()).hexdigest()


def track_collection(sessions, db, settings, index):
    # Independent commit survives publication rollback. The journal has no FK to
    # the uncommitted index. Publication and cleanup lock the same journal row.
    with sessions.begin() as journal_db:
        journal_db.add(PendingVectorCollection(
            index_revision_id=index.id,
            collection=index.vector_collection,
            target_sha256=_milvus_target(settings),
            cleanup_after=now() + timedelta(seconds=max(3600, settings.max_ingest_seconds)
                                           + settings.milvus_timeout_seconds),
        ))
    entry = db.get(PendingVectorCollection, index.id, with_for_update=True)
    if entry is None:
        raise InterruptedRun()
    return entry


def cleanup_vector_collections(sessions, settings, store=None, *, limit=20):
    """Preview when no store is supplied. Return failed deletions for later retry."""
    model = PendingVectorCollection
    eligible = (model.target_sha256 == _milvus_target(settings), model.cleanup_after <= now())
    with sessions() as db:
        entries = list(db.execute(select(model.index_revision_id, model.collection).where(*eligible)
                                  .order_by(model.cleanup_after, model.index_revision_id).limit(limit)))
    result = {"candidates": [collection for _, collection in entries], "dropped": [], "skipped": [], "failed": []}
    if store is None:
        return result
    for index_id, collection in entries:
        try:
            with sessions.begin() as db:
                entry = db.scalar(select(model).where(model.index_revision_id == index_id, *eligible)
                                  .with_for_update(skip_locked=True))
                if entry is None:
                    result["skipped"].append(collection)
                    continue
                is_referenced = db.scalar(select(IndexRevision.id).where(
                    IndexRevision.vector_collection == entry.collection).limit(1)) is not None
                if not is_referenced:
                    store.drop_collection(entry.collection)
                db.delete(entry)
            result["skipped" if is_referenced else "dropped"].append(collection)
        except ProviderError as exc:
            result["failed"].append({"collection": collection, "error": str(exc)})
    return result
