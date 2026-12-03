from sqlalchemy import func, select

from app.core.errors import DomainError
from app.core.models import Chunk


def context_retrieval_enabled(settings, mode):
    return settings.retrieval_strategy == "facet_context" and mode != "baseline_rag"


def snapshot_capacity_by_index(db, index_ids):
    if not index_ids:
        return {}
    rows = db.execute(select(
        Chunk.index_revision_id, func.count(Chunk.id),
        func.coalesce(func.sum(func.length(Chunk.text)), 0),
    ).where(Chunk.index_revision_id.in_(set(index_ids))).group_by(Chunk.index_revision_id))
    return {index_id: (count, characters) for index_id, count, characters in rows}


def snapshot_capacity(db, index_ids):
    by_index = snapshot_capacity_by_index(db, index_ids)
    return (sum(count for count, _ in by_index.values()),
            sum(characters for _, characters in by_index.values()))


def capacity_report(db, index_ids, settings, labels=None):
    """Capacity of a selection without raising: used by the preflight endpoint.

    Returns the same numbers the hard check uses, so the UI can explain why a
    selection will be refused before anything is enqueued.
    """
    by_index = snapshot_capacity_by_index(db, index_ids)
    chunks = sum(count for count, _ in by_index.values())
    characters = sum(size for _, size in by_index.values())
    allowed = chunks <= settings.lexical_max_chunks and characters <= settings.lexical_max_chars
    labels = labels or {}
    largest = sorted(by_index.items(), key=lambda item: max(
        item[1][0] / settings.lexical_max_chunks, item[1][1] / settings.lexical_max_chars),
        reverse=True)[:3]
    contributors = [
        {"index_revision_id": index_id,
         "label": " ".join(str(labels.get(index_id, index_id[:8])).split())[:100],
         "chunks": count, "characters": size}
        for index_id, (count, size) in largest
    ]
    return {
        "allowed": allowed,
        "chunks": chunks, "characters": characters,
        "max_chunks": settings.lexical_max_chunks, "max_characters": settings.lexical_max_chars,
        "over_chunks": max(0, chunks - settings.lexical_max_chunks),
        "over_characters": max(0, characters - settings.lexical_max_chars),
        "documents": len(by_index),
        "contributors": contributors,
    }


def validate_snapshot_capacity(db, index_ids, settings, labels=None):
    by_index = snapshot_capacity_by_index(db, index_ids)
    chunks = sum(count for count, _ in by_index.values())
    characters = sum(size for _, size in by_index.values())
    if chunks <= settings.lexical_max_chunks and characters <= settings.lexical_max_chars:
        return chunks, characters
    report = capacity_report(db, index_ids, settings, labels)
    contributors = [f"{item['label']}（{item['chunks']:,} 个片段，{item['characters']:,} 字符）"
                    for item in report["contributors"]]
    detail = f"容量占用较大的文档：{'；'.join(contributors)}。" if contributors else ""
    raise DomainError(
        f"所选资料有 {chunks:,} 个片段、{characters:,} 个字符，超过当前检索上限"
        f"（{settings.lexical_max_chunks:,} 个片段 / {settings.lexical_max_chars:,} 个字符）。"
        f"{detail}请优先取消这些文档后重试，或改用单轮 RAG 对照模式。",
        422,
        "lexical_capacity",
    )
