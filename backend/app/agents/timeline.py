"""Read-only projection for completed runs; do not expose drafts or model requests."""
from sqlalchemy import select

from app.core.models import EvidenceSpan, RunEvent, SourceBlock

LABELS = {"planner": "规划", "retrieval_recall": "召回", "retrieval_selection": "筛选", "retriever": "原文定位",
          "evidence_gate": "证据检查", "analyst": "生成", "verifier": "核验", "routing": "路径选择",
          "answer_outcome": "发布检查", "review_pending": "等待审核", "completed": "发布"}


def timeline(db, run, snapshot):
    allowed = {item["parse_revision_id"] for item in snapshot.manifest}
    quotes = {span.id: {"id": span.id, "quote": span.quote[:300], "block_id": span.block_id}
              for span in db.scalars(select(EvidenceSpan).join(SourceBlock).where(
                  EvidenceSpan.run_id == run.id, SourceBlock.parse_revision_id.in_(allowed)))}
    events = db.scalars(select(RunEvent).where(RunEvent.run_id == run.id, RunEvent.kind.in_(
        [*LABELS, "node_started", "node_finished"])).order_by(RunEvent.seq))
    rows, last, waiting = [], {}, {}
    for e in events:
        data, kind = e.payload, e.kind
        if kind == "node_started":
            last.pop(e.attempt, None)
            continue
        if kind == "node_finished":
            row = last.pop(e.attempt, None)
            if row:
                row["seconds"] = data.get("seconds")
            continue
        label = LABELS[kind]
        ids, note, seconds = [], None, None
        if kind == "planner":
            note = " / ".join(q["target"] for q in data.get("plan", {}).get("subquestions", []))
        elif kind == "retrieval_recall":
            seconds = data.get("seconds")
            note = f'{data.get("candidate_count", "未采集")} 个候选'
        elif kind == "retrieval_selection":
            seconds = data.get("selection_seconds")
            note = f'{data.get("strategy", "")} · 入选 {data.get("selected_count", "未采集")} 段'
        elif kind == "retriever":
            ids = [s["evidence_id"] for s in data.get("selected_sources", [])]
            note = "检索节点合计，含召回和筛选"
        elif kind in ("evidence_gate", "verifier"):
            reviews = data.get("reviews", data.get("claim_reviews", []))
            ids = [key for r in reviews for key in r.get("evidence_ids", [])]
            note = " / ".join(r.get("reason") or r.get("rationale", "") for r in reviews)
        elif kind == "analyst":
            ids = [s["evidence_id"] for c in data.get("draft_claims", []) for s in c.get("evidence", [])]
            note = f'{data.get("claim_count", "未采集")} 条候选论点'
        elif kind == "answer_outcome":
            note = data.get("evidence_status")
        elif kind == "review_pending":
            waiting[e.attempt] = e.created_at
        elif kind == "completed" and e.attempt in waiting:
            label = "人工审核通过"
            seconds = round((e.created_at-waiting[e.attempt]).total_seconds(), 3)
        if data.get("next") == "retriever":
            label += " → 补查"
            note = " / ".join(data.get("queries", []))
        row = {"seq": e.seq, "attempt": e.attempt, "label": label, "seconds": seconds,
               "note": note, "stop": data.get("stop_reason"),
               "sources": [quotes[key] for key in dict.fromkeys(ids) if key in quotes]}
        rows.append(row)
        last[e.attempt] = row
    return rows
