"""Validate model readiness judgements against the final, scoped evidence supplied to it."""
from app.core.errors import ProviderError, StructuredOutputError


def validate_verification_claim_ids(draft, verification):
    claim_ids = {claim["id"] for claim in draft["claims"]}
    fields = []
    if set(verification.approved_claim_ids) - claim_ids:
        fields.append({"path": ["approved_claim_ids"], "type": "unknown_claim_id"})
    reviewed_ids = [review.claim_id for review in verification.claim_reviews]
    if set(reviewed_ids) - claim_ids:
        fields.append({"path": ["claim_reviews"], "type": "unknown_claim_id"})
    if len(reviewed_ids) != len(set(reviewed_ids)):
        fields.append({"path": ["claim_reviews"], "type": "duplicate_claim_id"})
    if any(issue.claim_id is not None and issue.claim_id not in claim_ids for issue in verification.issues):
        fields.append({"path": ["issues"], "type": "unknown_claim_id"})
    if fields:
        raise StructuredOutputError("Verifier", "invalid_claim_ids", fields)


def validate_readiness(plan, sources, report, executed_queries):
    targets = {q["id"]: q["target"] for q in plan["subquestions"]}
    allowed = {s["id"] for s in sources}
    reviews = report["reviews"]
    if {r["subquestion_id"] for r in reviews} != set(targets):
        raise ProviderError("生成前证据检查必须覆盖且只覆盖全部子问题")

    by_question = {}
    for review in reviews:
        qid, status = review["subquestion_id"], review["status"]
        evidence = review["evidence_ids"]
        if len(evidence) != len(set(evidence)) or not set(evidence) <= allowed:
            raise ProviderError("生成前证据检查引用了未知或重复证据")
        if status in {"ready", "partial"} and not evidence:
            raise ProviderError("生成前证据检查未提供可回答部分的原文依据")

        previous = by_question.get(qid)
        if previous is None:
            by_question[qid] = review
            continue
        if previous["status"] != status or set(previous["evidence_ids"]) != set(evidence):
            raise ProviderError("生成前证据检查对同一子问题返回了不一致的判定或引用")
        # Keep the first explanation and merge distinct follow-up queries within the original limit.
        queries = {}
        for query in previous["followup_queries"] + review["followup_queries"]:
            queries.setdefault(query.strip().lower(), query)
        by_question[qid] = {**previous, "followup_queries": list(queries.values())[:2]}

    reviews = list(by_question.values())
    pending, gaps, blocked = [], [], []
    seen = {query.strip().lower() for query in executed_queries}
    for review in reviews:
        qid, status = review["subquestion_id"], review["status"]
        if status != "ready":
            gaps.append(f"生成前检查：子问题 {qid}（{targets[qid]}）尚不完整：{review['reason']}")
            if status in {"missing", "uncertain"}:
                blocked.append(qid)
            for query in review["followup_queries"]:
                normalized = query.strip().lower()
                if normalized not in seen and len(pending) < 3:
                    pending.append((qid, query.strip()))
                    seen.add(normalized)
    return {"reviews": reviews, "gaps": gaps, "blocked_ids": blocked, "pending_queries": pending}
