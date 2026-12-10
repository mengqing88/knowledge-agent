"""Short aliases for evidence ids at the model boundary (task 30).

Small local models cannot reliably echo a 32-hex id: measured on qwen3:4b, it
dropped a character (`…e4755a7ec…` -> `…e475a7ec…`) and otherwise copied the
`block_id` short name. Giving the model `S1`, `S2`, … and mapping back keeps the
internal state on real ids while making the citation a token the model can copy.

Only the *model-facing* payload is aliased; `state["sources"]`, deterministic
validation and publication keep the real ids. An id the model invents that is
not in the map is left untouched, so the existing `invalid_reference` check
still rejects it — the alias layer must not weaken that safety net.
"""
from copy import deepcopy

# Fields that carry an evidence id inside model payloads/drafts.
_ID_FIELDS = {"evidence_id"}
_ID_LIST_FIELDS = {"evidence_ids"}
_MODEL_SOURCE_FIELDS = (
    "quote", "title", "location_label", "retrieved_for_subquestion_ids",
    "source_kind", "recorded_at", "context_side", "source_order",
)


def build_aliases(sources: list) -> dict[str, str]:
    """Map each real evidence id to S1..Sn in source order."""
    return {item["id"]: f"S{index}" for index, item in enumerate(sources, 1)}


def alias_sources(sources: list, aliases: dict[str, str]) -> list:
    """Keep model-facing evidence separate from navigation and storage metadata."""
    out = []
    for item in sources:
        view = {"id": aliases[item["id"]]}
        view.update({key: item[key] for key in _MODEL_SOURCE_FIELDS if key in item})
        if item.get("context_for") in aliases:
            view["context_for"] = aliases[item["context_for"]]
        out.append(view)
    return out


def alias_evidence_ids(value, aliases: dict[str, str]):
    """Recursively replace real evidence ids with aliases (for model input)."""
    return _walk(deepcopy(value), aliases)


def restore_evidence_ids(value, aliases: dict[str, str]):
    """Recursively replace alias values in evidence-id fields with real ids.

    Works on dicts/lists produced by `model_dump()` or on the pydantic models'
    dumped form. Unknown values (an id the model invented) are left unchanged so
    downstream validation still flags them.
    """
    reverse = {alias: real for real, alias in aliases.items()}
    return _walk(deepcopy(value), reverse)


def _walk(node, mapping):
    if isinstance(node, dict):
        out = {}
        for key, item in node.items():
            if key in _ID_FIELDS and isinstance(item, str):
                out[key] = mapping.get(item, item)
            elif key in _ID_LIST_FIELDS and isinstance(item, list):
                out[key] = [mapping.get(entry, entry) if isinstance(entry, str) else entry
                            for entry in item]
            else:
                out[key] = _walk(item, mapping)
        return out
    if isinstance(node, list):
        return [_walk(item, mapping) for item in node]
    return node
