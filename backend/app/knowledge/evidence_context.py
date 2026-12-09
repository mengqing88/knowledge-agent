import re
from collections import defaultdict
from itertools import chain

from app.knowledge.lexical import LexicalBM25

MAX_CONTEXT_RANGES = 6
MAX_CONTEXT_RANGE_CHARS = 240


FOCUSED_EVIDENCE_LIMIT = 8
_SINGLE_QUESTION = re.compile(r"谁|什么|多少|几|哪|是否|能否|何人|何时|何处|何地|[?？]$")


def single_question_clause(question):
    """Return a trailing question only when it has one simple comma-delimited setup."""
    clauses = re.split(r"[，,]", question)
    if len(clauses) != 2 or not _SINGLE_QUESTION.search(clauses[-1]):
        return None
    return clauses[-1].strip()


def focused_evidence_sources(sources, clause, retained_ids=()):
    """Select relevant gate evidence and preserve ready citations on follow-up rounds."""
    if len(sources) <= FOCUSED_EVIDENCE_LIMIT:
        return sources
    primary = {index: source["quote"] for index, source in enumerate(sources)
               if not source.get("context_for")}
    ranked = LexicalBM25(primary).search(clause, limit=FOCUSED_EVIDENCE_LIMIT)
    if not ranked:
        return sources
    selected = {sources[index]["id"] for index in ranked} | set(retained_ids)
    selected.update(source["context_for"] for source in sources
                    if source["id"] in selected and source.get("context_for"))
    return [source for source in sources
            if source["id"] in selected or source.get("context_for") in selected]

_SENTENCE_END = re.compile(r'(?:[。！？；!?;\n]+|\.(?=\s|$))[”’"」』]*')
_SCOPE = re.compile(r"^(?:适用(?:范围|对象)[：:]|本(?:条|规定)(?:仅)?适用于)")
_QUALIFIER = re.compile(r"^(?:仅限|仅适用于|只适用于|但(?:仅限|不适用|不包括|须|需|不得)|"
                        r"(?:上述|前述|前款)(?:规定)?(?:仅限|仅适用于|不适用于))")
_RULE = re.compile(r"可以|允许|有权|须|应当|必须|不得|可申请|可使用|不予|适用")


def _covered_chars(ranges, start, end):
    covered = 0
    for left, right in sorted(ranges):
        if left >= end:
            break
        if right > start:
            covered += min(right, end) - max(start, left)
            start = right
    return covered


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
