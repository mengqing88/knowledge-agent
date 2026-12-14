import hashlib
import math
import re
import unicodedata

from sqlalchemy import func, literal_column, or_, select

from app.core.errors import DomainError, ProviderError
from app.core.models import Chunk, IndexRevision, Snapshot
from app.knowledge.lexical import scoped_bm25
from app.knowledge.llama_rag import ProviderEmbedding, retrieve_revision

COURTESY_NAME_QUESTION = re.compile(
    r"(?:请问\s*)?(?P<name>[\u4e00-\u9fff]{2,8}?)(?:的)?字(?:是)?(?:什么|甚么|为何|为啥)[？?。]?"
)
_NAME_SEPARATOR = r"\s*[,，、]?\s*"
_NAME_INTRODUCTION = re.compile(
    rf"姓\s*([\u4e00-\u9fff]{{1,2}}?){_NAME_SEPARATOR}"
    rf"名\s*([\u4e00-\u9fff]{{1,2}}?){_NAME_SEPARATOR}"
    rf"字\s*([\u4e00-\u9fff]{{2,3}})(?=[，、。；\s]|$)"
    rf"(?:{_NAME_SEPARATOR}(?:后改|又字)\s*([\u4e00-\u9fff]{{2,3}})(?=[，、。；\s]|$))?"
)
_ROUND_QUESTION = re.compile(r"(?:多少|几)(?:个)?回合")
ROUND_COUNT = re.compile(
    r"(?:斗|战|交手|打)(?:了|有|至|到)?(?P<bound>不到|不满)?\s*"
    r"(?P<count>[零〇一二三四五六七八九十百千万两\d]+)(?P<approx>余|多)?\s*(?:回合|合)(?![法理适])"
)
_ROUND_PAIR_QUESTION = re.compile(
    r"(?P<first>[\u4e00-\u9fff]{2,4}?)(?:与|和|跟)(?P<second>[\u4e00-\u9fff]{2,4}?)"
    r"(?:大约|大概|约)?(?:交手|交战|战|打)(?:了|过)?(?:多少|几)(?:个)?回合[？?。]?"
)
_PAIR_ROUND_COUNT = rf"(?:{ROUND_COUNT.pattern}|(?:战|斗)不数合)"
_ENCOUNTER_ACTION = re.compile(
    r"(?:自|即|便|遂)?(?:出马|出战|纵马|上前|"
    r"(?:领|引|率)[^，。]{1,8}(?:来救|迎战|出战)|"
    r"(?:挺|提|绰|挥|舞|持)[^，。]{1,6}(?:出马|上马|迎战))"
)
_RECOMMENDATION_QUESTION = re.compile(r"谁(?:举荐|推荐|荐)(?:了)?([\u4e00-\u9fff]{2,4})[？?。]?")
_RECOMMENDATION_LIST = re.compile(
    r"(?:^|(?<=[。！？；\n]))\s*(?P<subject>[\u4e00-\u9fff]{1,4}?)"
    r"(?:又|再|遂)?(?:举荐|推荐|荐)(?:了)?[二两]人[：:](?P<people>[^。！？\r\n]+)"
)


class SearchResults(list):
    def __init__(self, values=(), degradation=None):
        super().__init__(values)
        self.degradation = degradation


def query_terms(query: str) -> list[str]:
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9_.+-]*|[\u4e00-\u9fff]{2,}", query)
    return list(dict.fromkeys(w.lower() for w in words))[:24]


def rrf(rankings: list[list[str]], k: int = 60) -> list[dict]:
    fused = {}
    for route, values in enumerate(rankings):
        seen = set()
        for rank, chunk_id in enumerate(values, 1):
            if chunk_id in seen:
                continue
            seen.add(chunk_id)
            item = fused.setdefault(chunk_id, {"chunk_id": chunk_id, "score": 0., "ranks": {}})
            item["score"] += 1 / (k + rank)
            item["ranks"][str(route)] = rank
    return sorted(fused.values(), key=lambda v: (-v["score"], v["chunk_id"]))


def _duplicate_text(text: str) -> str:
    """Normalize canonical Unicode forms and whitespace for duplicate matching."""
    return " ".join(unicodedata.normalize("NFC", text).split())


def collapse_duplicate_hits(db, hits: list[dict]) -> list[dict]:
    """Fold duplicate search hits and retain their IDs in the trace.

    Duplicates within the same index are identified after canonical Unicode
    and whitespace normalization. Different indexes keep their own provenance.
    Compatibility characters, punctuation, operators, and case are preserved because they
    can distinguish values or units. Similar wording is kept separate because
    it may express different conditions. The database rows and source files remain
    untouched; ``duplicate_chunk_ids`` lets callers audit what was folded.
    """
    if len(hits) < 2:
        return hits
    ids = [item["chunk_id"] for item in hits]
    chunks = {chunk.id: chunk for chunk in db.scalars(select(Chunk).where(Chunk.id.in_(ids)))}
    representatives: list[dict] = []
    by_exact: dict[tuple[str, str], dict] = {}
    for hit in hits:
        chunk = chunks.get(hit["chunk_id"])
        if chunk is None:
            representatives.append(hit)
            continue
        normalized = _duplicate_text(chunk.text)
        exact_key = (chunk.index_revision_id, hashlib.sha256(normalized.encode("utf-8")).hexdigest()) if normalized else None
        representative = by_exact.get(exact_key) if exact_key else None
        if representative is not None:
            representative.setdefault("duplicate_chunk_ids", []).append(chunk.id)
            continue
        item = {**hit, "duplicate_chunk_ids": []}
        representatives.append(item)
        if exact_key:
            by_exact[exact_key] = item
    return representatives


def milvus_search(db, indexes, vector, vector_store, limit=30) -> list[str]:
    """Rank Milvus hits and resolve each ID against its own PostgreSQL index."""
    if vector_store is None:
        raise ProviderError("Milvus 向量后端未配置", "vector_store_config")
    semantic_hits = []
    for index in indexes:
        # QueryBundle carries the one already-accounted query embedding, so a
        # multi-document snapshot does not issue another model call per index.
        hits = retrieve_revision(db, index, vector_store, None, "", embedding=vector, limit=limit)
        semantic_hits.extend((hit.node.node_id, hit.score) for hit in hits)
    # Milvus COSINE returns similarity: larger values are more relevant.
    return [chunk_id for chunk_id, _score in sorted(
        semantic_hits, key=lambda item: (-item[1], item[0]))][:limit]


def courtesy_name_pattern(query):
    """Match a direct courtesy-name statement for an explicit attribute query."""
    request = COURTESY_NAME_QUESTION.fullmatch(query.strip())
    if request is None:
        return None
    name = request["name"]
    introductions = [
        rf"姓\s*{name[:split]}{_NAME_SEPARATOR}名\s*{name[split:]}"
        for split in range(1, min(2, len(name) - 1) + 1)
    ]
    return re.compile(rf"(?:{'|'.join([name, *introductions])}){_NAME_SEPARATOR}字\s*[\u4e00-\u9fff]{{1,4}}")


def scoped_courtesy_names(query, texts, guard=None):
    """Use explicit name introductions in the selected snapshot for lexical recall."""
    aliases = {}
    for number, text in enumerate(texts):
        if guard and number % 64 == 0:
            guard()
        for surname, given, courtesy, later in _NAME_INTRODUCTION.findall(text):
            name = surname + given
            if name in query:
                aliases.setdefault(name, set()).update(filter(None, (courtesy, later)))
    return aliases


def alias_expansion(query, aliases):
    terms = sorted({term for names in aliases.values() for term in names if term not in query})[:6]
    # Add period vocabulary to sparse recall only in a matched historical-name context.
    if terms:
        variants = {"胡须": "髯", "胡子": "髯", "包住": "裹", "包裹": "裹",
                    "春天": "春月", "夏天": "夏月", "秋天": "秋月", "冬天": "冬月"}
        terms.extend(dict.fromkeys(v for k, v in variants.items() if k in query and v not in query))
    return " ".join([query, *terms])


def asks_round_count(query):
    return bool(_ROUND_QUESTION.search(query))


def round_pair(query):
    match = _ROUND_PAIR_QUESTION.fullmatch(query.strip())
    if match and match["first"] != match["second"]:
        return match["first"], match["second"]
    return None


def pair_round_passages(text, pair):
    """Find a round count connected to both participants in the same passage."""
    for first, second in (pair, pair[::-1]):
        for match in re.finditer(
            rf"(?:^|(?<=[。！？；，,\n]))\s*{re.escape(first)}"
            rf"(?P<action>[^。！？；，,：:\r\n与和跟]{{0,16}})[，,]?\s*"
            rf"(?:与|和|跟)(?P<opponent>{re.escape(second)}|{re.escape(second[-1])})"
            rf"(?P<rounds>{_PAIR_ROUND_COUNT})(?=$|[\s，。！？；,;])", text,
        ):
            action = match["action"].strip()
            if action and not _ENCOUNTER_ACTION.fullmatch(action):
                continue
            if match["opponent"] == second or second in text[max(0, match.start() - 120):match.start()]:
                yield match


def recommendation_target(query):
    match = _RECOMMENDATION_QUESTION.fullmatch(query.strip())
    return match[1] if match else None


def recommendation_subjects(text, target):
    """Resolve a recommendation list's subject from a name in the same excerpt."""
    for match in _RECOMMENDATION_LIST.finditer(text):
        recipients = [surname + given for surname, given, _, _ in _NAME_INTRODUCTION.findall(match["people"])]
        if len(recipients) != 2 or recipients[0] == recipients[1] or target not in recipients:
            continue
        subject = match["subject"]
        preceding = text[max(0, match.start() - 120):match.start()]
        names = {surname + given for surname, given, _, _ in _NAME_INTRODUCTION.findall(preceding)
                 if subject in (surname + given, given)}
        if len(names) == 1 and not names.intersection(recipients):
            yield names.pop()


def direct_round_hits(aliases, rows, limit, guard=None, *, pair=None):
    """Keep quantified passages that mention both named participants."""
    if pair:
        return matching_hits(rows, lambda text: next(pair_round_passages(text, pair), None), limit, guard)
    if len(aliases) != 2:
        return []
    participants = [{name, *terms} for name, terms in aliases.items()]
    return matching_hits(rows, lambda text: (
        ROUND_COUNT.search(text) and all(any(term in text for term in names) for names in participants)
    ), limit, guard)


def contrast_search(query):
    """Match modern 用…用什么 questions to parallel 以…以 clauses in the source."""
    match = re.search(
        r"(?P<actor>[\u4e00-\u9fff])(?:用|以)(?P<term>[\u4e00-\u9fff]{1,4})[，,；;]"
        r"(?:而|那)?(?:他|我|自己|本人|[\u4e00-\u9fff]{2,4})(?:自己)?(?:则)?(?:用|以)(?:什么|何物|何)[？?。]?$",
        query.strip(),
    )
    if not match:
        return None
    return match["term"], re.compile(
        rf"{match['actor']}[以用]{match['term']}[，,；;]\s*(?:吾|我|余|予|某)(?:则)?[以用][\u4e00-\u9fff]"
    )


def matching_hits(rows, matches, limit, guard=None):
    hits = []
    for number, (chunk_id, text) in enumerate(rows):
        if guard and number % 64 == 0:
            guard()
        if matches(text):
            hits.append(chunk_id)
            if len(hits) == limit:
                break
    return hits


def hybrid_search(db, snapshot: Snapshot, query: str, provider, embedding_model: str, limit=12,
                  expected_index_config: str | None = None, vector_store=None, **lexical_options) -> list[dict]:
    if type(limit) is not int or not 1 <= limit <= 30:
        raise DomainError("检索参数超出范围")
    keyword, semantic, degradation = retrieve_rankings(db, snapshot, query, provider, embedding_model,
                                                      expected_index_config, vector_store, **lexical_options)
    rankings = [keyword] if degradation else [keyword, semantic]
    fused = rrf(rankings)
    # A chunk ranked first by BM25 can lose to every result common to both
    # routes. Preserve that single lexical lead before applying the cutoff.
    if lexical_options.get("lexical_backend") == "ngram_bm25" and keyword and semantic and limit >= 4:
        lead = next(hit for hit in fused if hit["chunk_id"] == keyword[0])
        if lead not in fused[:limit]:
            lead["ranks"]["lexical_rescue"] = 1
            lead["score"] += 1 / 61
            fused.sort(key=lambda hit: (-hit["score"], hit["chunk_id"]))
    attribute = courtesy_name_pattern(query)
    target = recommendation_target(query)
    direct_ids = []
    scope = Chunk.index_revision_id.in_([item["index_revision_id"] for item in snapshot.manifest])
    guard = lexical_options.get("guard")
    route = "courtesy_name"
    if attribute is not None:
        candidates = db.execute(select(Chunk.id, Chunk.text).where(
            scope, Chunk.text.contains("字"),
        ).order_by(Chunk.id).execution_options(yield_per=64))
        direct_ids = matching_hits(candidates, attribute.search, min(3, limit), guard)
    elif target:
        candidates = db.execute(select(Chunk.id, Chunk.text).where(
            scope, Chunk.text.contains("荐"),
        ).order_by(Chunk.id).execution_options(yield_per=64))
        direct_ids = matching_hits(candidates, lambda text: next(recommendation_subjects(text, target), None),
                                   min(3, limit), guard)
        route = "recommendation"
    elif asks_round_count(query):
        introductions = db.scalars(select(Chunk.text).where(
            scope, Chunk.text.contains("姓"), Chunk.text.contains("字")).execution_options(yield_per=64))
        aliases = scoped_courtesy_names(query, introductions, guard)
        candidates = db.execute(select(Chunk.id, Chunk.text).where(
            scope, Chunk.text.contains("合")).order_by(Chunk.id).execution_options(yield_per=64))
        direct_ids = direct_round_hits(aliases, candidates, min(6, limit), guard, pair=round_pair(query))
        route = "round_count"
    elif contrast := contrast_search(query):
        term, pattern = contrast
        candidates = db.execute(select(Chunk.id, Chunk.text).where(
            scope, Chunk.text.contains(term),
        ).order_by(Chunk.id).execution_options(yield_per=64))
        direct_ids = matching_hits(candidates, pattern.search, min(3, limit), guard)
        route = "parallel_contrast"
    if direct_ids:
        score = fused[0]["score"] if fused else 0.
        direct = [{"chunk_id": key, "score": score + 1 / (60 + rank),
                   "ranks": {route: rank}} for rank, key in enumerate(direct_ids, 1)]
        reserved = set(direct_ids)
        fused = direct + [hit for hit in fused if hit["chunk_id"] not in reserved]
    fused = collapse_duplicate_hits(db, fused)
    return SearchResults(fused[:limit], degradation)


def retrieve_rankings(db, snapshot: Snapshot, query: str, provider, embedding_model: str,
                      expected_index_config: str | None = None, vector_store=None, *, lexical_backend="legacy",
                      lexical_max_chunks=5000, lexical_max_chars=2_000_000, lexical_cache=None, guard=None):
    """Shared scoped recall for offline route comparisons; production still uses equal RRF."""
    if (not isinstance(query, str) or not query.strip() or len(query) > 500 or
            not snapshot.manifest):
        raise DomainError("检索参数超出范围")
    if (lexical_backend not in ("legacy", "ngram_bm25") or
            type(lexical_max_chunks) is not int or not 1 <= lexical_max_chunks <= 20000 or
            type(lexical_max_chars) is not int or not 1 <= lexical_max_chars <= 8_000_000):
        raise DomainError("词法检索配置超出范围")
    index_ids = [member["index_revision_id"] for member in snapshot.manifest]
    indexes = list(db.scalars(select(IndexRevision).where(IndexRevision.id.in_(index_ids))))
    if len(indexes) != len(set(index_ids)) or any(i.status != "ready" for i in indexes):
        raise DomainError("快照包含不可用索引", 409)
    if {i.embedding_model for i in indexes} != {embedding_model} or len({i.embedding_dimensions for i in indexes}) != 1:
        raise ProviderError("快照向量模型或维度不兼容；请使用对应配置或重新入库建立新快照")
    if expected_index_config and any(i.config_version != expected_index_config for i in indexes):
        raise ProviderError("Embedding 服务或索引配置已改变；请重新入库并明确创建新快照")
    scope = Chunk.index_revision_id.in_(index_ids)
    terms = query_terms(query)
    if db.bind.dialect.name == "postgresql":
        if any(i.vector_backend != "milvus" or not i.vector_collection for i in indexes):
            raise ProviderError("索引尚未迁入 Milvus，请先运行 migrate-vectors", "vector_store_config")
    lexical = None
    if lexical_backend == "ngram_bm25":
        introductions = db.scalars(select(Chunk.text).where(scope, Chunk.text.contains("姓"),
                                   Chunk.text.contains("字")).execution_options(yield_per=64))
        aliases = scoped_courtesy_names(query, introductions, guard)
        lexical_query = alias_expansion(query, aliases)
        lexical = scoped_bm25(db, index_ids, lexical_query, max_chunks=lexical_max_chunks, max_chars=lexical_max_chars,
                              cache=lexical_cache, guard=guard)
    if db.bind.dialect.name == "postgresql":
        # OR terms preserves recall for method IDs and English expansions; this is native FTS, not BM25.
        tsquery = func.plainto_tsquery(literal_column("'simple'"), terms[0] if terms else query)
        for term in terms[1:]:
            tsquery = tsquery.op("||")(func.plainto_tsquery(literal_column("'simple'"), term))
        match = Chunk.search_vector.op("@@")(tsquery)
        exact = [Chunk.text.ilike(f"%{term.replace('%', '').replace('_', '')}%") for term in terms]
        keyword = lexical if lexical is not None else list(db.scalars(select(Chunk.id).where(
            scope, or_(match, *exact)).order_by(func.ts_rank_cd(Chunk.search_vector, tsquery).desc(), Chunk.id).limit(30)))
        try:
            vector = ProviderEmbedding(provider, embedding_model, indexes[0].embedding_dimensions).get_query_embedding(query)
        except ProviderError as exc:
            if not exc.retryable:
                raise
            return keyword, [], {"code": exc.code, "route": "keyword_only"}
        semantic = milvus_search(db, indexes, vector, vector_store)
    else:
        # Test-only SQLite backend. Normal application startup rejects SQLite.
        chunks = list(db.scalars(select(Chunk).where(scope)))
        if lexical is not None:
            keyword = lexical
        else:
            scores = [(c.id, sum(c.text.lower().count(t) for t in terms)) for c in chunks]
            keyword = [cid for cid, s in sorted(scores, key=lambda x: (-x[1], x[0])) if s > 0][:30]
        try:
            vector = ProviderEmbedding(provider, embedding_model, indexes[0].embedding_dimensions).get_query_embedding(query)
        except ProviderError as exc:
            if not exc.retryable:
                raise
            return keyword, [], {"code": exc.code, "route": "keyword_only"}

        def distance(c):
            a, b = c.embedding, vector
            return 1 - sum(x*y for x, y in zip(a, b)) / (math.sqrt(sum(x*x for x in a)) *
                                                       math.sqrt(sum(y*y for y in b)))
        semantic = [c.id for c in sorted(chunks, key=lambda c: (distance(c), c.id))][:30]
    return keyword, semantic, None
