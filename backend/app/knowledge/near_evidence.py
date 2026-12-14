"""Select safe, human-readable near matches when the answer lacks proof."""
import re
from collections import Counter


def _tokens(text):
    pieces = re.findall(r"[A-Za-z0-9_.+-]+|[\u4e00-\u9fff]+", text.casefold())
    result = []
    for piece in pieces:
        result.append(piece)
        if re.fullmatch(r"[\u4e00-\u9fff]+", piece):
            result.extend(piece[i:i + 2] for i in range(len(piece) - 1))
    return result


def near_evidence_candidates(question, sources, *, limit=3):
    query = Counter(_tokens(question))
    ranked = []
    for source in sources:
        counts = Counter(_tokens(source.get("quote", "")))
        overlap = sum(min(query[token], counts[token]) for token in query)
        if overlap <= 0:
            continue
        keywords = [token for token in query if counts[token] and len(token) > 1][:4]
        ranked.append((overlap, source, keywords))
    ranked.sort(key=lambda item: (-item[0], item[1].get("id", "")))
    result = []
    for overlap, source, keywords in ranked[:limit]:
        result.append({
            "evidence_id": source["id"],
            "title": source.get("title", ""),
            "quote": source.get("quote", ""),
            "score": overlap,
            "reason": "与问题共享关键词：" + "、".join(keywords) + "。该片段接近问题，但未通过本轮证据核验。",
            "missing": "需要人工确认它是否包含问题所问对象、数量单位和适用条件。",
        })
    return result
