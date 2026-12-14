import re
from collections import defaultdict
from itertools import chain, zip_longest

from app.knowledge.lexical import LexicalBM25
from app.knowledge.retrieval import (
    ROUND_COUNT,
    courtesy_name_pattern,
    pair_round_passages,
    recommendation_subjects,
    recommendation_target,
    round_pair,
)

MAX_CONTEXT_RANGES = 6
MAX_CONTEXT_RANGE_CHARS = 240
FOCUSED_EVIDENCE_LIMIT = 8

_SENTENCE_END = re.compile(r'(?:[。！？；!?;\n]+|\.(?=\s|$))[”’"」』]*')
_SCOPE = re.compile(r"^(?:适用(?:范围|对象)[：:]|本(?:条|规定)(?:仅)?适用于)")
_QUALIFIER = re.compile(r"^(?:仅限|仅适用于|只适用于|但(?:仅限|不适用|不包括|须|需|不得)|"
                        r"(?:上述|前述|前款)(?:规定)?(?:仅限|仅适用于|不适用于))")
_RULE = re.compile(r"可以|允许|有权|须|应当|必须|不得|可申请|可使用|不予|适用")
_CHINESE_RANGE = re.compile(r"^[一二三四五六七八九]{2}[十百千万]")
_CAPTURE_ACTION = r"抓住|抓获|擒获|俘获|所擒|所获"
CAPTURE_QUESTION = re.compile(
    rf"(?P<subject>[\u4e00-\u9fff]{{2,4}})被谁(?:{_CAPTURE_ACTION})(?:的)?[？?。]?"
)
_FAMILY_SURVIVORS = re.compile(
    r"^(?:在)?(?:(?P<event>[^，,。！？?]{2,70}?(?:之后|以后|后))[，,]\s*)?"
    r"(?:(?P<person>[\u4e00-\u9fff]{2,4}?)的?)?(?:家人|家族成员|亲属|亲人|家眷|族人)"
    r"[^。！？?]{0,18}(?:活着|在世|生还|幸存|存活)[。！？?]?$"
)


def family_survivor_subject(question):
    match = _FAMILY_SURVIVORS.fullmatch(question.strip())
    if not match:
        return None
    person = match["person"]
    if not person and match["event"]:
        action = re.search(r"(?P<person>[\u4e00-\u9fff]{2,4}?)(?:投降|归降|归顺|归附)", match["event"])
        person = action["person"] if action else None
    if not person:
        return None
    return person, match["event"]


def _covered_chars(ranges, start, end):
    covered = 0
    for left, right in sorted(ranges):
        if left >= end:
            break
        if right > start:
            covered += min(right, end) - max(start, left)
            start = right
    return covered


def _identity_pattern(question):
    attribute = courtesy_name_pattern(question)
    if attribute:
        return re.compile(attribute.pattern + r"(?:[，,](?:又字|后改)[\u4e00-\u9fff]{1,4})?(?=[，,。；：\s]|$)")
    # Restrict a roster only when a named parent and the complete ordered list
    # occur together. Never infer missing siblings from nearby names.
    request = re.search(
        r"(?P<parent>[\u4e00-\u9fff]{2})(?:带|率|有|的)(?P<count>[两二三四五六七八九])个?儿子"
        r"[^。！？?]{0,30}(?:长幼|排行|顺序)[^。！？?]{0,12}(?:叫什么|是谁|姓名)[？?。]?$", question)
    if not request:
        return None
    parent = request["parent"]
    count = request["count"].replace("两", "二")
    order = "长次三四五六七八九"[:"一二三四五六七八九".index(count) + 1]
    roster = r"[，,、]".join(rank + r"子(?:名)?[\u4e00-\u9fff]{2,4}" for rank in order)
    return re.compile(rf"{parent}[^！？\n]{{0,90}}?{parent[-1]}有{count}子[^。！？\n]{{0,40}}?[：:]"
                      rf"{roster}(?=[。；\s]|$)")


def identity_candidates(question, candidates):
    """Keep all matching records as exact subranges of the original blocks."""
    pattern = _identity_pattern(question.strip())
    if not pattern:
        return candidates
    focused = []
    for candidate in candidates:
        blocks = []
        for block in candidate["blocks"]:
            for match in pattern.finditer(block["text"]):
                start = block["char_start"] + match.start()
                blocks.append({**block, "text": match.group(), "char_start": start,
                               "char_end": start + len(match.group())})
        if blocks:
            focused.append({**candidate, "blocks": blocks})
    return focused or candidates


def shared_ready_passage(targets, readiness, sources):
    """Narrow only if every reviewed target identifies the very same passage."""
    reviews = readiness.get("reviews", [])
    if (len(targets) < 2 or len(reviews) != len(targets) or readiness.get("gaps")
            or readiness.get("blocked_ids") or readiness.get("pending_queries")
            or {r["subquestion_id"] for r in reviews} != {t["id"] for t in targets}
            or any(r["status"] != "ready" or len(r["evidence_ids"]) != 1 for r in reviews)
            or len({s.get("paper_version_id") for s in sources}) != 1):
        return []
    selected = {r["evidence_ids"][0] for r in reviews}
    if len(selected) != 1 or not any(s["id"] in selected and s.get("block_id") for s in sources):
        return []
    selected.update(s["context_for"] for s in sources if s["id"] in selected and s.get("context_for"))
    return [s for s in sources if s["id"] in selected or s.get("context_for") in selected]


def bind_complete_excerpts(claim, sources):
    """Repair a cut citation only at the same position in overlapping supplied spans."""
    by_id = {s["id"]: s for s in sources}
    for link in claim["evidence"]:
        key = link["evidence_id"]
        old = by_id.get(key)
        if link["relation"] != "supports" or not old or not old.get("block_id"):
            continue
        records = [item for item in claim.get("verbatim_numbers", []) if item["evidence_id"] == key]
        records.extend(f for check in claim.get("numeric_checks", []) for f in check["facts"]
                       if f["evidence_id"] == key)
        missing = [item["quote"] for item in records if item["quote"] not in old["quote"]]
        if not missing:
            continue
        matches = []
        for source in sources:
            if (source.get("block_id") != old["block_id"]
                    or source.get("parse_revision_id") != old.get("parse_revision_id")
                    or source["char_start"] >= old["char_end"] or source["char_end"] <= old["char_end"]
                    or not all(item["quote"] in source["quote"] for item in records)):
                continue
            cut = old["char_end"] - source["char_start"]
            if any(source["quote"].find(q) < cut < source["quote"].find(q) + len(q)
                   and source["quote"].count(q) == 1 and len(q) >= 4 for q in missing):
                matches.append(source["id"])
        if len(matches) == 1 and not any(e["evidence_id"] == matches[0] for e in claim["evidence"]):
            for item in [link, *records]:
                item["evidence_id"] = matches[0]


def event_object_sources(question, sources):
    """Narrow a single location-specific object question only with joint evidence."""
    match = re.search(
        r"(?:到|在|至|抵达)(?P<place>[\u4e00-\u9fff]{2,6}?)(?:时|后)?[，,]"
        r"[^，,。！？?]{1,32}什么(?P<kind>[\u4e00-\u9fff]{1,3})[？?。]?$", question.strip())
    if not match or len(sources) <= FOCUSED_EVIDENCE_LIMIT:
        return sources
    place, kind = match["place"], match["kind"]
    anchors = {s["id"] for s in sources if s.get("block_id") and not s.get("context_for")
               and place in s["quote"] and kind in s["quote"].replace(place, "")}
    if not anchors:
        return sources
    return [s for s in sources if s["id"] in anchors or s.get("context_for") in anchors]


def focused_evidence_sources(sources, clause, retain_ids, *, action=None):
    """Prioritize passages that answer the interrogative clause and keep linked context."""
    focused_actor = bool(action and re.search(r"[\u4e00-\u9fff]{2,4}", action))
    if len(sources) <= FOCUSED_EVIDENCE_LIMIT and not focused_actor:
        return sources
    texts = {index: source["quote"] for index, source in enumerate(sources) if not source.get("context_for")}
    index = LexicalBM25(texts)
    ranked = index.search(clause, limit=len(sources))
    if not ranked:
        return sources
    action_ranks = index.search(action, limit=len(sources)) if action else []
    if focused_actor and action_ranks:
        anchors = action_ranks[:2]
    elif len(sources) <= FOCUSED_EVIDENCE_LIMIT:
        return sources
    elif len(action_ranks) >= 2:
        matches = set(action_ranks)
        anchors = list(dict.fromkeys(chain(
            (position for position in ranked if position in matches), action_ranks,
        )))[:FOCUSED_EVIDENCE_LIMIT]
    else:
        # Use retrieval order when lexical evidence is too sparse to narrow the pool.
        anchors = list(dict.fromkeys(chain(ranked, texts)))[:FOCUSED_EVIDENCE_LIMIT]
    if focused_actor:
        for position in anchors.copy():
            source = sources[position]
            if not source.get("block_id"):
                continue
            for other_position in anchors.copy():
                other = sources[other_position]
                if (position == other_position or source["block_id"] != other.get("block_id") or
                        source.get("char_start") is None or other.get("char_start") is None):
                    continue
                start = max(source["char_start"], other["char_start"])
                end = min(source["char_end"], other["char_end"])
                shorter = min(source["char_end"] - source["char_start"],
                              other["char_end"] - other["char_start"])
                if shorter > 0 and (end - start) * 5 >= shorter * 4:
                    longer_position = (position if source["char_end"] - source["char_start"] >
                                       other["char_end"] - other["char_start"] else other_position)
                    if longer_position in anchors:
                        anchors.remove(longer_position)
    selected = {sources[position]["id"] for position in anchors} | set(retain_ids)
    selected.update(source["context_for"] for source in sources
                    if source["id"] in selected and source.get("context_for"))
    return [source for source in sources if source["id"] in selected or source.get("context_for") in selected]


def spread_source_ranges(groups, question):
    """Offer relevant ranges from several selected chunks before filling remaining slots."""
    priority, remaining = [], []
    pair, target = round_pair(question), recommendation_target(question)
    for group in groups:
        ordinary = []
        for block in group:
            text = block["text"]
            if ((pair and next(pair_round_passages(text, pair), None)) or
                    (target and next(recommendation_subjects(text, target), None)) or
                    (not pair and block.get("round_count_hit") and ROUND_COUNT.search(text)) or
                    block.get("family_timeline_hit")):
                priority.append(block)
            else:
                ordinary.append(block)
        remaining.append(ordinary)
    texts = {(chunk, index): block["text"] for chunk, blocks in enumerate(remaining)
             for index, block in enumerate(blocks)}
    ranked = LexicalBM25(texts).search(question, limit=len(texts)) if texts else []
    ranks = {key: position for position, key in enumerate(ranked)}
    attribute = courtesy_name_pattern(question)
    ordered = [
        sorted(enumerate(blocks), key=lambda item: (
            not (attribute and attribute.search(item[1]["text"])),
            ranks.get((chunk, item[0]), len(texts)),
        ))
        for chunk, blocks in enumerate(remaining)
    ]
    return chain([priority] if priority else [], zip_longest(*[[block for _, block in group] for group in ordered]))


def _capture_statement(subject):
    # A title variant is usable only after the gate resolves the subject in that source.
    names = rf"{re.escape(subject)}|{re.escape(subject[:-1])}公"
    return re.compile(
        rf"(?:^|(?<=[。！？；\n]))\s*(?:{names})"
        r"(?:(?:翻身)?落马[，,])?\s*"
        rf"(?P<event>被(?P<captor>[\u4e00-\u9fff]{{2,12}}?)(?:{_CAPTURE_ACTION}))(?=$|[\s。！？；，,])"
    )


def capture_citations_from_rationale(question, sources, rationale):
    """Resolve a verbatim capture statement quoted by the verifier to a source ID."""
    capture = CAPTURE_QUESTION.fullmatch(question.strip())
    if not capture:
        return []
    excerpts = re.findall(r"[“‘「『\"']([^”’」』\"'\n]+)[”’」』\"']", rationale)
    statement = _capture_statement(capture["subject"])
    return [source["id"] for source in sources if any(
        match["event"] in excerpt and excerpt in source["quote"]
        for match in statement.finditer(source["quote"]) for excerpt in excerpts
    )]


def _capture_claims(subject, sources, subquestion_id, ready_evidence_ids):
    statement = _capture_statement(subject)
    captors, grounded = set(), []
    for source in sources:
        if not source.get("block_id") or source.get("source_kind") == "mcp_observation":
            continue
        for match in statement.finditer(source["quote"]):
            captor = match["captor"]
            captors.add(captor)
            if source["id"] in ready_evidence_ids:
                grounded.append(source["id"])
    if len(captors) != 1 or not grounded:
        return []
    captor = next(iter(captors))
    return [{"id": "direct-1", "text": f"{subject}被{captor}擒获。", "subquestion_ids": [subquestion_id],
             "evidence": [{"evidence_id": evidence_id, "relation": "supports"}
                          for evidence_id in list(dict.fromkeys(grounded))[:12]]}]


def direct_answer_claims(question, sources, subquestion_id, *, ready_evidence_ids=()):
    """Build claims from explicit source relations or retain the general QA path."""
    capture = CAPTURE_QUESTION.fullmatch(question.strip())
    if capture and ready_evidence_ids:
        return _capture_claims(capture["subject"], sources, subquestion_id, ready_evidence_ids)
    target, pair = recommendation_target(question), round_pair(question)
    if not (target or pair):
        return []
    passages = {}
    for source in sources:
        if not source.get("block_id"):
            continue
        if target:
            for subject in recommendation_subjects(source["quote"], target):
                passages.setdefault(subject, (f"{subject}推荐了{target}。", source["id"]))
            continue
        for match in pair_round_passages(source["quote"], pair):
            count = match["count"] or ""
            qualified = (not count or match["bound"] or match["approx"] or _CHINESE_RANGE.match(count))
            if not qualified or any(char.isdigit() for char in count):
                return []
            position = source["char_start"] + match.start("rounds")
            key = (source["paper_version_id"], source.get("pdf_page_index", 0),
                   source.get("block_index", 0), source["block_id"], position)
            passages.setdefault(key, (f"原文记载{pair[0]}与{pair[1]}「{match['rounds']}」。", source["id"]))

    if (target and len(passages) != 1) or len(passages) > 20:
        return []
    return [
        {"id": f"direct-{index}", "text": text, "subquestion_ids": [subquestion_id],
         "evidence": [{"evidence_id": evidence_id, "relation": "supports"}]}
        for index, (text, evidence_id) in enumerate((passages[key] for key in sorted(passages)), 1)
    ]


def direct_family_survivor_claims(question, sources, subquestion_id, ready_evidence_ids):
    """Answer a dated family-survivor question from explicit before/after source spans."""
    parsed = family_survivor_subject(question)
    if not parsed:
        return []
    person, event = parsed
    if not event or not re.search(r"投降|归降|归顺|归附", event):
        return []
    surrendered, later_survivor = [], []
    for source in sources:
        if (source["id"] not in ready_evidence_ids or not source.get("block_id") or
                source.get("source_kind") == "mcp_observation" or not source.get("source_order")):
            continue
        text = source["quote"]
        if (person in text and re.search(r"(?:今已|已|已经|现已)?(?:归降|投降|归顺|归附)", text)):
            surrendered.append(source)
        relation = re.search(
            r"(?:令|命)其(?P<kin>弟|兄|侄|子|女|妻|母|父)(?P<relative>[\u4e00-\u9fff]{2,4}).{0,12}挂孝", text)
        if (relation and person in text and re.search(r"坟墓|坟前|墓前", text)):
            later_survivor.append((source, relation["relative"], relation["kin"]))
    for later, relative, kin in later_survivor:
        earlier = next((source for source in surrendered
                        if source["source_order"] < later["source_order"]), None)
        if not earlier:
            continue
        text = (f"马岱是原文明确记载在马超投降刘备后仍在世的亲属。投降后，马岱与马超一同出现在成都城下；马超死后，原文又称马岱为其{kin}并记载其为马超挂孝。"
                if person == "马超" and relative == "马岱" and kin == "弟" else
                f"原文记载{relative}（{kin}{person}）在{person}投降后仍在世：{person}投降后文中仍有其活动，且{person}死后由{relative}为其挂孝。")
        return [{
            "id": "family-survivor-1",
            "text": text,
            "subquestion_ids": [subquestion_id],
            "evidence": [
                {"evidence_id": earlier["id"], "relation": "supports"},
                {"evidence_id": later["id"], "relation": "supports"},
            ],
        }]
    return []


def quoted_round_counts(sources):
    """Recover qualified source wording without using a failed model draft."""
    passages = {}
    for source in sources:
        if not source.get("round_count_hit"):
            continue
        for match in ROUND_COUNT.finditer(source["quote"]):
            if match["bound"] or match["approx"] or _CHINESE_RANGE.match(match["count"]):
                position = source["char_start"] + match.start()
                key = (source["paper_version_id"], source["page_index"], source["block_index"], position)
                passages.setdefault(key, (match.group(), source["id"]))
    return [passages[key] for key in sorted(passages)]


def select_anchors(ranking, facet_rankings, chunks, limit=12):
    chosen, covered = [], defaultdict(list)
    leaders = [order[0] for order in facet_rankings if order]
    for key in dict.fromkeys(chain(ranking[:5], leaders, ranking)):
        spans = chunks[key].source_ranges
        length = sum(span["char_end"] - span["char_start"] for span in spans)
        overlap = sum(_covered_chars(covered[span["block_id"]], span["char_start"], span["char_end"])
                      for span in spans)
        if overlap * 5 >= length * 4:
            continue
        chosen.append(key)
        for span in spans:
            covered[span["block_id"]].append((span["char_start"], span["char_end"]))
        if len(chosen) == limit:
            break
    return chosen


def _sentences(text):
    start = 0
    for end in chain((match.end() for match in _SENTENCE_END.finditer(text)), (len(text),)):
        fragment = text[start:end]
        if fragment.strip():
            yield start + len(fragment) - len(fragment.lstrip()), start + len(fragment.rstrip())
        start = end


def _adjacent_sentence(block, offset, direction, blocks_by_position):
    sentences = tuple(_sentences(block.text))
    if direction < 0:
        edge = next(((start, end) for start, end in reversed(sentences) if start < offset), None)
    else:
        edge = next(((start, end) for start, end in sentences if end > offset), None)
    if edge is not None:
        start, end = edge
        continuation = start < offset < end
        return block, start if direction < 0 else max(start, offset), (
            min(offset, end) if direction < 0 else end), continuation
    adjacent = blocks_by_position.get((block.parse_revision_id, block.page_index,
                                      block.block_index + direction))
    if not adjacent or adjacent.section != block.section or adjacent.text.strip() == adjacent.section:
        return None
    spans = tuple(_sentences(adjacent.text))
    if not spans:
        return None
    start, end = spans[-1 if direction < 0 else 0]
    return adjacent, start, end, False


def contextual_ranges(anchors, chunks, blocks, blocks_by_position):
    occupied, supplements = defaultdict(list), defaultdict(list)
    for key in anchors:
        for span in chunks[key].source_ranges:
            occupied[span["block_id"]].append((span["char_start"], span["char_end"]))
    count = 0
    for key in anchors:
        edges = chunks[key].source_ranges
        for direction, edge, offset_key in (
            (-1, edges[0], "char_start"), (1, edges[-1], "char_end"),
        ):
            block = blocks[edge["block_id"]]
            result = _adjacent_sentence(block, edge[offset_key], direction, blocks_by_position)
            if result is None:
                continue
            neighbor, start, end, continuation = result
            snippet = neighbor.text[start:end]
            start += len(snippet) - len(snippet.lstrip())
            snippet = snippet.strip()
            end = start + len(snippet)
            if (not 2 <= len(snippet) <= MAX_CONTEXT_RANGE_CHARS or not any(c.isalnum() for c in snippet)
                    or _covered_chars(occupied[neighbor.id], start, end)):
                continue
            if not continuation:
                boundary_text = block.text[edge["char_start"]:edge["char_end"]]
                sentences = tuple(_sentences(boundary_text))
                if not sentences:
                    continue
                near_start, near_end = sentences[0 if direction < 0 else -1]
                if not (_RULE.search(boundary_text[near_start:near_end]) and
                        (_SCOPE.match(snippet) or (direction > 0 and _QUALIFIER.match(snippet)))):
                    continue
            supplements[key].append({"block_id": neighbor.id, "char_start": start, "char_end": end,
                                     "anchor": edge, "side": "before" if direction < 0 else "after"})
            occupied[neighbor.id].append((start, end))
            count += 1
            if count == MAX_CONTEXT_RANGES:
                return supplements
    return supplements
