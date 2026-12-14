"""Read-only replay of paired dispatch outcomes; promotion changes routing only."""
from collections import Counter, defaultdict

from sqlalchemy import inspect, select
from sqlalchemy.orm import load_only

from app.agents.governance import code_identity, digest, provider_identity
from app.core.models import AnswerApprovalRecord, AnswerRevision, QuestionRun, RoutingDecision, Snapshot
from app.knowledge.evolution import manifest


def replay(db, cid, docs, settings):
    identity = provider_identity(settings)
    code = code_identity()
    scope = digest([manifest(docs), identity, settings.retrieval_strategy, code, "fast-to-full-v1"])
    last = None
    if inspect(db.connection()).has_table("routing_decisions"):
        last = db.scalar(select(RoutingDecision).where(RoutingDecision.corpus_id == cid,
            RoutingDecision.scope == scope).order_by(RoutingDecision.created_at.desc(), RoutingDecision.id.desc()))
    pairs, reasons = defaultdict(dict), Counter()
    current = {(d["id"], d["parse"]) for d in docs}
    rows = db.execute(select(QuestionRun, Snapshot, AnswerRevision.evidence_status, AnswerApprovalRecord.decision)
        .options(load_only(QuestionRun.id, QuestionRun.owner_id, QuestionRun.question, QuestionRun.status,
                           QuestionRun.config), load_only(Snapshot.manifest))
        .join(Snapshot, Snapshot.id == QuestionRun.snapshot_id)
        .outerjoin(AnswerRevision, AnswerRevision.run_id == QuestionRun.id)
        .outerjoin(AnswerApprovalRecord, AnswerApprovalRecord.answer_id == AnswerRevision.id)
        .where(Snapshot.corpus_id == cid, QuestionRun.review_case_id.is_(None),
               QuestionRun.status.in_(["completed", "rejected", "failed"]))
        .order_by(QuestionRun.created_at.desc(), QuestionRun.id.desc()).limit(200))
    for run, snap, evidence, decision in rows:
        cfg = run.config
        origin = cfg.get("impact_origin") or {}
        if (origin.get("kind") != "dispatch" or origin.get("route") not in ("fast", "full")
                or cfg.get("personal_model_revision") or cfg.get("model") != settings.model
                or cfg.get("provider_identity") != identity or cfg.get("application_files") != code
                or cfg.get("retrieval_strategy") != settings.retrieval_strategy
                or {(m["paper_version_id"], m["parse_revision_id"]) for m in snap.manifest} != current):
            continue
        # Only the dispatch path and its derived signature may differ within a pair.
        key = digest([run.owner_id, run.question, snap.manifest, {k: v for k, v in cfg.items()
                      if k not in {"adaptive_retrieval", "manifest_sha256", "impact_origin"}}])
        outcome = ("failed" if run.status == "failed" else "rejected" if decision == "reject" else
                   "supported" if decision == "accept" and evidence == "supported" else "insufficient")
        pairs[key].setdefault(origin["route"], (outcome, run.id))
    wins = losses = matched = base = candidate = 0
    for pair in pairs.values():
        if "fast" in pair and pair["fast"][0] != "supported":
            reasons[pair["fast"][0]] += 1
        if len(pair) == 2:
            matched += 1
            fast, full = (pair[route][0] == "supported" for route in ("fast", "full"))
            base += fast
            candidate += full
            wins += full and not fast
            losses += fast and not full
    eligible = wins > 0 and not losses
    enabled = bool(last and last.action == "activate")
    return dict(scope=scope, fingerprint=digest([scope, pairs, last.id if last else None]), matched=matched,
                wins=wins, losses=losses, base=base, candidate=candidate, reasons=dict(reasons),
                eligible=eligible, enabled=enabled, active=enabled and eligible,
                note=last.note if last else "", strategy="优先完整核验",
                recommendation="可提交审核" if eligible else "观察到回退，暂停策略" if losses else "还需同题对照记录")
