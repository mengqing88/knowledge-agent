"""Bounded three-route recall and BGE/facet selection on the current snapshot."""
import hashlib
import math
import re
import time

from sqlalchemy import select
from sqlalchemy.orm import load_only

from app.core.errors import DomainError, ProviderError
from app.core.models import Chunk, IndexRevision, SourceBlock
from app.knowledge.context_selection import (
    WideCandidates,
    query_facets,
    source_successors,
    with_facet_context,
)
from app.knowledge.evidence_context import contextual_ranges, family_survivor_subject, select_anchors
from app.knowledge.llama_rag import ProviderEmbedding
from app.knowledge.local_reranker import rerank_local, validate_local_model
from app.knowledge.query_rewrite import rewrite_queries
from app.knowledge.retrieval import (
    SearchResults,
    alias_expansion,
    asks_round_count,
    collapse_duplicate_hits,
    contrast_search,
    courtesy_name_pattern,
    direct_round_hits,
    matching_hits,
    milvus_search,
    recommendation_subjects,
    recommendation_target,
    round_pair,
    scoped_courtesy_names,
)
from app.knowledge.retrieval_capacity import snapshot_capacity

# A local CPU rerank costs roughly 0.4–0.7 s per candidate pair. Keeping the
# candidate list inside both a fixed cap and the remaining time budget is what
# stops a 5 MiB question from timing out after the candidates are already found.
DEFAULT_MAX_CANDIDATES = 24
DEFAULT_SECONDS_PER_PAIR = 3.5

# An identifier such as ``OBSERVATION-OMEGA-961`` is a literal handle: when it
# points at a handful of chunks, those chunks must survive fusion and reranking.
IDENTIFIER = re.compile(r"[A-Za-z0-9]{3,}(?:[-_/.][A-Za-z0-9]{2,})+")
IDENTIFIER_MAX_HITS = 3
IDENTIFIER_RESERVED = 2

def family_timeline_hits(ranker, chunks, query):
    """Reserve distinct lexical leads for kinship, fate, and a later appearance."""
    parsed = family_survivor_subject(query)
    if not parsed:
        return []
    person, event = parsed
    name = re.escape(person)
    facets = [
        ("父亲 父子 其子 长子 次子 兄弟 从弟 叔父 侄",
         rf"(?:长子|次子|其子|侄|从弟|堂弟){name}|{name}[^。！？]{{0,45}}(?:父亲|兄弟|堂弟|从弟)"),
        ("父亲 兄弟 父子 其子 遇害 身亡 射死 被杀",
         r"(?:父子|其子|亲兄|亲弟)[^！？]{0,45}(?:遇害|身亡|射死|被杀|斩首|杀死)"),
        ("家人 妻 幼子 至亲 遇害", rf"{name}的?(?:妻|幼子|子女|家眷|家人)"),
        ("其弟 并弟 兄子 叔父 从弟 堂弟", rf"{name}(?:并|及|与|和|的|之)?(?:其|堂|族|从)?(?:兄|弟|侄)"),
    ]
    if event:
        if re.search(r"投降|归降|归顺|归附", event):
            facets.append((event + " 归降 归顺 投降", r"(?:今|已)(?:已经|已)?(?:归降|投降|归顺|归附)|受降"))
            facets.append((f"{person}坟墓 其弟 亲属 挂孝 身后", rf"{name}[^。！？]{{0,24}}(?:坟|墓)|(?:令|命)其弟.{name}"))
        else:
            facets.append((event + " 后来 随后", name))
    leads = []
    for terms, pattern in facets:
        _, candidates = ranker.rankings(f"{person} {terms}", [], limit=20)
        relevant = re.compile(pattern).search
        hit = next((key for key in candidates if relevant(chunks[key].text)), None)
        if hit is not None:
            leads.append(hit)
    return list(dict.fromkeys(leads))


def identifier_hits(order, chunks, query):
    """Return the candidate IDs whose text literally contains a rare query identifier.

    Rare means it appears in at most ``IDENTIFIER_MAX_HITS`` candidates, so this
    only fires for handles like error codes or section numbers, not for words.
    """
    tokens = {token.lower() for token in IDENTIFIER.findall(query or "") if len(token) >= 6}
    if not tokens:
        return []
    matches = [key for key in order
               if any(token in (chunks[key].text or "").lower() for token in tokens)]
    if not matches or len(matches) > IDENTIFIER_MAX_HITS:
        return []
    return matches


def reserve_identifier_hits(order, chunks, query):
    """Move rare identifier hits to the front so fusion or reranking cannot drop them."""
    hits = identifier_hits(order, chunks, query)
    if not hits:
        return order, {}
    reserved = hits[:IDENTIFIER_RESERVED]
    remaining = [key for key in order if key not in set(reserved)]
    return reserved + remaining, {"code": "identifier_reserved", "tokens": len(hits),
                                  "reserved": reserved}


def contracted_candidates(combined, config, deadline, query_count=1):
    """Trim the fused candidate list to what the local reranker can finish in time.

    The reranker scores every question (the full sentence plus up to two facets)
    against the same candidate set, so the real cost is ``query_count`` pairs per
    candidate. The budget is divided by that count; ignoring it made a compound
    question cost 2-3x the estimate and overrun the deadline.

    Returns ``(kept_ids, detail)``; ``detail`` is empty when nothing was trimmed.
    Order is preserved, so the highest fused ranks survive.
    """
    cap = int(config.get("local_reranker_max_candidates") or DEFAULT_MAX_CANDIDATES)
    per_pair = float(config.get("local_reranker_seconds_per_pair") or DEFAULT_SECONDS_PER_PAIR)
    run_remaining = max(0.0, deadline - time.monotonic())
    remaining = min(run_remaining, config.get("local_reranker_timeout_seconds", math.inf))
    questions = max(1, int(query_count))
    affordable = max(1, int(remaining / (per_pair * questions)))
    limit = max(1, min(cap, affordable, len(combined)))
    if limit >= len(combined):
        return list(combined), {}
    return list(combined[:limit]), {
        "code": "candidate_contraction", "found": len(combined), "kept": limit,
        "cap": cap, "affordable": affordable, "remaining_seconds": round(remaining, 1),
        "seconds_per_pair": per_pair, "query_count": questions,
        "pair_count": limit * questions,
        "reason": "candidate_cap" if limit == cap else "time_budget",
    }


def expanded_rankings(ranker, query, dense, corpus_id, config, alias_query=None, query_variants=()):
    queries = [query]
    extras = []
    if config.get("query_rewrite_enabled"):
        rewritten, _ = rewrite_queries(query, [{"id": "retrieval", "queries": []}], corpus_id,
            config.get("query_term_rules", []), config.get("query_max_per_subquestion", 5))
        queries = rewritten[0]["queries"] or queries
        # Planner wording is a lexical hint. Keep the original dense query,
        # candidate cap and number of reranker questions.
        extras = [item for item in dict.fromkeys(query_variants) if item not in queries and item != alias_query][:2]
        queries = list(dict.fromkeys([query, *([alias_query] if alias_query else []),
                                      *queries, *extras]))[:config.get("query_max_per_subquestion", 5)]
    lexical_routes = [ranker.rankings(text, [], limit=100)[0] for text in queries]
    routes = {}
    for name in ("full", "window"):
        # Round-robin gives each expression slots without expanding the fixed
        # candidate/model budget. All dense scores still use the original query.
        routes[name] = list(dict.fromkeys(
            route[name][i] for i in range(100) for route in lexical_routes if i < len(route[name])))[:100]
    routes["dense"] = dense[:100]
    combined = list(dict.fromkeys(
        routes[name][i] for i in range(100) for name in routes if i < len(routes[name])))
    # The original question can use different wording from the source. Retain
    # one full-text lead per planner variant through the original-query rerank.
    routes["planner_variant"] = list(dict.fromkeys(
        route["full"][0] for text, route in zip(queries, lexical_routes, strict=True)
        if text in extras and route["full"]
    ))
    return routes, combined, queries


def select_context_candidates(candidates, seen_chunks=(), limit=12):
    """On a gap retry, reserve room for passages that the gate hasn't seen."""
    seen = set(seen_chunks)
    return sorted(candidates, key=lambda item: (item["chunk_id"] in seen,
                                                -item["score"], item["chunk_id"]))[:limit]


def scoped_context(db, snapshot, embedding_model, expected_index_config, config, cache, guard):
    if not snapshot.manifest:
        raise DomainError("快照为空", 409)
    members = {m["index_revision_id"]: m for m in snapshot.manifest}
    indexes = list(db.scalars(select(IndexRevision).where(IndexRevision.id.in_(members))))
    if len(indexes) != len(members) or any(i.status != "ready" for i in indexes):
        raise DomainError("快照包含不可用索引", 409)
    if any(i.parse_revision_id != members[i.id]["parse_revision_id"] for i in indexes):
        raise DomainError("快照解析版本不一致", 409)
    if {i.embedding_model for i in indexes} != {embedding_model} or len({i.embedding_dimensions for i in indexes}) != 1:
        raise ProviderError("快照向量模型或维度不兼容；请重新入库建立新快照")
    if expected_index_config and any(i.config_version != expected_index_config for i in indexes):
        raise ProviderError("Embedding 服务或索引配置已改变；请重新入库并明确创建新快照")
    if db.bind.dialect.name == "postgresql" and any(
            i.vector_backend != "milvus" or not i.vector_collection for i in indexes):
        raise ProviderError("索引尚未迁入 Milvus，请先运行 migrate-vectors", "vector_store_config")
    max_chunks, max_chars = config["lexical_max_chunks"], config["lexical_max_chars"]
    conditional = config.get("facet_neighbor_mode") == "conditional"
    key = ("facet_context", db.get_bind(), snapshot.corpus_id, snapshot.owner_id,
           tuple(sorted((i, m["paper_version_id"], m["parse_revision_id"]) for i, m in members.items())),
           embedding_model, expected_index_config, config.get("provider_identity"), max_chunks, max_chars, conditional)
    guard()
    value = cache.get(key)
    if value is None:
        count, characters = snapshot_capacity(db, members)
        if count > max_chunks or characters > max_chars:
            raise ProviderError("中文词法检索超过本次快照容量上限；请缩小范围或使用 legacy 配置",
                                "lexical_capacity")
        chunks = {}
        rows = db.scalars(select(Chunk).options(load_only(
            Chunk.id, Chunk.index_revision_id, Chunk.text, Chunk.source_ranges)).where(
            Chunk.index_revision_id.in_(members)).order_by(Chunk.id).execution_options(yield_per=64))
        for number, chunk in enumerate(rows, 1):
            if number % 64 == 1:
                guard()
            chunks[chunk.id] = chunk
        block_ids = {r["block_id"] for c in chunks.values() for r in c.source_ranges}
        blocks = {}
        # Keep SQL parameter batches bounded for SQLite as well as PostgreSQL.
        keys = sorted(block_ids)
        for start in range(0, len(keys), 500):
            guard()
            blocks.update((b.id, b) for b in db.scalars(select(SourceBlock).where(
                SourceBlock.id.in_(keys[start:start+500]))))
        try:
            successors = source_successors(chunks, blocks, {i.id: i.parse_revision_id for i in indexes})
        except (ValueError, KeyError, TypeError) as exc:
            raise DomainError("片段来源不属于当前快照或来源顺序无效", 409) from exc
        ranker = WideCandidates({key: chunk.text for key, chunk in chunks.items()}, guard=guard)
        context_blocks = blocks if conditional else {}
        positions = {(block.parse_revision_id, block.page_index, block.block_index): block
                     for block in context_blocks.values()}
        value = chunks, context_blocks, positions, successors, ranker
        cache[key] = value
    guard()
    return indexes, value


def context_search(db, snapshot, query, provider, embedding_model, expected_index_config, vector_store,
                   config, cache, *, guard, deadline, observe=None, query_variants=()):
    if not isinstance(query, str) or not query.strip() or len(query) > 4000:
        raise DomainError("检索表达需要为 1–4000 字符")
    # Fail before any paid embedding when the local model/snapshot cannot run.
    guard()
    validate_local_model(config)
    indexes, (chunks, blocks, positions, successors, ranker) = scoped_context(
        db, snapshot, embedding_model, expected_index_config, config, cache, guard)
    if not chunks:
        return SearchResults()
    degradation, dense = None, []
    try:
        vector = ProviderEmbedding(provider, embedding_model, indexes[0].embedding_dimensions,
                                   guard).get_query_embedding(query)
    except ProviderError as exc:
        if not exc.retryable:
            raise
        degradation = {"code": exc.code, "route": "keyword_only"}
    else:
        if db.bind.dialect.name == "postgresql":
            dense = milvus_search(db, indexes, vector, vector_store, limit=100)
        else:
            # Deterministic test/demo path. Production vectors are never read from SQL.
            rows = db.execute(select(Chunk.id, Chunk.embedding).where(Chunk.id.in_(chunks)))
            norm = math.sqrt(sum(v*v for v in vector))
            similarities = []
            for key, embedding in rows:
                value = sum(a*b for a, b in zip(embedding, vector)) / (
                    math.sqrt(sum(v*v for v in embedding)) * norm)
                similarities.append((key, value))
            dense = [key for key, _ in sorted(similarities, key=lambda row: (-row[1], row[0]))[:100]]
    guard()
    if not set(dense) <= set(chunks):
        raise DomainError("向量候选超出当前快照", 403)
    attribute = courtesy_name_pattern(query)
    target = recommendation_target(query)
    rounds = asks_round_count(query)
    aliases = {}
    if not attribute and (rounds or config.get("query_rewrite_enabled")):
        aliases = scoped_courtesy_names(query, (chunk.text for chunk in chunks.values()), guard)
    direct = []
    rows = ((key, chunk.text) for key, chunk in chunks.items())
    if attribute:
        direct = matching_hits(rows, attribute.search, 3, guard)
    elif target:
        direct = matching_hits(rows, lambda text: next(recommendation_subjects(text, target), None), 3, guard)
    elif rounds:
        direct = direct_round_hits(aliases, rows, 6, guard, pair=round_pair(query))
    elif contrast := contrast_search(query):
        _, pattern = contrast
        direct = matching_hits(rows, pattern.search, 3, guard)
    alias_query = alias_expansion(query, aliases)
    routes, combined, lexical_queries = expanded_rankings(
        ranker, query, dense, snapshot.corpus_id, config, alias_query, query_variants)
    timeline = family_timeline_hits(ranker, chunks, query)
    if timeline:
        routes["family_timeline"] = timeline
        direct = [*timeline, *direct]
    variant_leads = routes.get("planner_variant", [])
    combined = list(dict.fromkeys([*direct, *combined[:1], *variant_leads, *combined]))
    if observe:
        observe("lexical_expansion", {"query_count": len(lexical_queries), "lexical_queries": lexical_queries,
                "candidate_count": len(combined), "embedding_query_count": 1,
                "lexical_only": not (aliases and alias_query in lexical_queries)})
    if not combined:
        return SearchResults(degradation=degradation)
    combined, reservation = reserve_identifier_hits(combined, chunks, query)
    if reservation:
        # Rare literal identifiers win a slot before fusion caps and reranking.
        if observe:
            observe("identifier_reserved", {"stage": "fused", **reservation})
    # Each question (full sentence plus facets) reranks the same candidates, so the
    # time budget must be spread across all of them, not just per candidate.
    questions = [query, *query_facets(query)]
    combined, contraction = contracted_candidates(combined, config, deadline, len(questions))
    if contraction:
        # Recorded like other degradations: the answer still needs evidence checks
        # and human review, it is only reranked over fewer candidates.
        degradation = degradation or contraction
        if observe:
            observe("local_rerank_degraded", {"stage": "candidates", **contraction})
    candidates = [{"id": key, "text": chunks[key].text} for key in combined]
    rerank_questions = [alias_query if alias_query in lexical_queries else query, *questions[1:]]
    requests = [{"id": str(i), "question": text, "candidates": candidates}
                for i, text in enumerate(rerank_questions)]
    try:
        orders = rerank_local(requests, config, guard=guard, deadline=deadline, observe=observe)
    except ProviderError as exc:
        if exc.code != "local_reranker_failed":
            raise
        guard()
        degradation = {"code": exc.code, "route": "fused_recall"}
        if observe:
            observe("local_rerank_degraded", {"stage": "inference", **degradation})
        orders = [combined]
    kept_candidates = set(combined)
    orders[0] = list(dict.fromkeys([
        *orders[0][:1], *(key for key in variant_leads if key in kept_candidates), *orders[0],
    ]))
    # The literal identifier chunk is what the question is about; keep it ahead of
    # the reranker's order so selecting the top anchors cannot drop it.
    orders[0], post_reservation = reserve_identifier_hits(orders[0], chunks, query)
    reserved = {key for key in direct if key in kept_candidates}
    orders[0] = list(dict.fromkeys([*(key for key in direct if key in reserved), *orders[0]]))
    if post_reservation and observe:
        observe("identifier_reserved", {"stage": "reranked", **post_reservation})
    mode = config.get("facet_neighbor_mode", "whole")
    if mode == "conditional":
        selected = select_anchors(orders[0], orders[1:], chunks)
    else:
        selected = with_facet_context(orders[0], orders[1:], successors, chunks)
    folded = collapse_duplicate_hits(db, [{"chunk_id": key, "score": 1/(60+rank),
        "ranks": {"context": rank, **({"round_count": rank} if rounds and key in reserved else {}),
                  **({"family_timeline": rank} if key in timeline else {})}}
        for rank, key in enumerate(selected, 1)])
    supplements = (contextual_ranges([hit["chunk_id"] for hit in folded], chunks, blocks, positions)
                   if mode == "conditional" else {})
    for hit in folded:
        if hit["chunk_id"] in supplements:
            hit["context_ranges"] = supplements[hit["chunk_id"]]
    if observe:
        observe("context_selection", {"strategy": "facet_context", "query_sha256": hashlib.sha256(query.encode()).hexdigest(),
                "candidate_count": len(combined), "routes": routes, "selected_chunk_ids": [h["chunk_id"] for h in folded],
                "facet_count": len(orders)-1, "selected_count": len(folded), "final_limit": 12,
                "neighbor_mode": mode, "context_range_count": sum(map(len, supplements.values()))})
    return SearchResults(folded, degradation)
