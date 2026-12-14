"""Conservative, inspectable policy for the verified workflow."""
import re

from app.agents.question_scope import can_search_selected_document

COMPLEX = re.compile(
    r"与|和|及|或|各|分别|[，,、；;：:\n。]|比较|对比|差异|不同|冲突|矛盾|例外|除外|"
    r"若|如果|当|同时|其中|是否|超过|不少于|至少|至多|之前|之后|旧版|新版|它|上述|该|"
    r"\b(?:if|when|both|versus|vs|except|before|after|unless)\b", re.I)
FACT = re.compile(r"(?P<object>[\w \-]{3,48}?)(?:是|为)?(?:多少(?:天|日|小时|分钟|秒|年)?|几天|几日)[?？]?$")


def suggest_path(question, document_count, has_context):
    text = question.strip()
    match = FACT.fullmatch(text)
    if document_count != 1:
        reason = "资料范围不唯一"
    elif has_context:
        reason = "需要解析历史或记忆"
    elif COMPLEX.search(text) or not can_search_selected_document(text):
        reason = "存在并列对象、条件、比较或指代"
    elif not match or len(match["object"].strip()) < 3:
        reason = "无法确认是明确的单项数值问题"
    else:
        return {"suggestion": "fast", "reason": "单份资料，明确对象，只问一个数值"}
    return {"suggestion": "full", "reason": reason}


def fast_risk(question, reviews, sources):
    if any(r["status"] != "ready" for r in reviews):
        return "证据缺失、存在歧义或冲突"
    # Distinct quantities for the same literal subject warrant full analysis,
    # even when the model labels just one of them ready.
    subject = re.sub(r"\s+|的", "", FACT.fullmatch(question.strip())["object"]).casefold()
    values = set()
    anchors = set()
    for source in sources:
        for clause in re.split(r"[。；;\n]", source["quote"]):
            compact = re.sub(r"\s+|的", "", clause).casefold()
            if subject in compact:
                numbers = re.findall(r"\d+(?:\.\d+)?(?:天|日|小时|分钟|秒|年|%)?", compact.split(subject, 1)[1])
                if numbers:
                    anchors.add(source["id"])
                    values.update(numbers)
    if not anchors.intersection(reviews[0]["evidence_ids"]):
        return "没有找到与所问对象直接对应的数值"
    if len(values) > 1:
        return "同一对象出现多个数值"
    if len(reviews[0]["evidence_ids"]) != 1:
        return "需要合并多条证据"
    return None


def fast_claim_supported(state):
    claims = state["approved_claims"]
    ready = state["evidence_readiness"]["reviews"][0]["evidence_ids"]
    return (len(claims) == 1 and bool(re.search(r"\d", claims[0]["text"])) and
            {link["evidence_id"] for link in claims[0]["evidence"] if link["relation"] == "supports"} == set(ready))


def gap_queries(state, coverage, queries):
    """Do not broadcast unscoped verifier suggestions to already answered questions."""
    missing = {item["subquestion_id"] for item in coverage}
    missing.update(r["subquestion_id"] for r in state.get("evidence_readiness", {}).get("reviews", [])
                   if r["status"] != "ready")
    subs = state["plan"]["subquestions"]
    if not missing and len(subs) == 1 and state["draft"]["gaps"]:
        missing.add(subs[0]["id"])
    targets = [s for s in subs if s["id"] in missing]
    seen = set(state["executed_queries"])
    pending = []
    for sub in targets:
        # A verifier returns free text without IDs. With several gaps, use
        # individual target texts rather than guessing the query-to-ID mapping.
        options = queries if len(targets) == 1 and queries else [sub["target"]]
        for query in options:
            key = query.strip().lower()
            if key and key not in seen:
                pending.append((sub["id"], query.strip()))
                seen.add(key)
    return pending[:3]


def evidence_points(plan, reviews):
    targets = {s["id"]: s["target"] for s in plan["subquestions"]}
    return [{"subquestion_id": r["subquestion_id"], "target": targets[r["subquestion_id"]],
             "status": r["status"], "supported_ids": r["evidence_ids"] if r["status"] in {"ready", "partial"} else [],
             "missing": r["reason"] if r["status"] != "ready" else None} for r in reviews]
