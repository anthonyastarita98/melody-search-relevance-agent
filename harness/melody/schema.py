"""The document schema: which fields identify, title, search, and facet a document.

Melody works on any document shape through this schema. It is inferred from the
documents on first use, saved in the workspace, and mirrored into the index
mapping's _meta when a cluster is connected. Edits go through the chat `schema` tool.
"""

from __future__ import annotations

from collections import Counter

FACET_MAX_VALUES = 50
FACET_REPEAT_RATIO = 0.75
TITLE_NAMES = ("title", "name", "headline")
ID_NAMES = ("id", "sku", "_id", "doc_id")


def infer_schema(documents: list[dict]) -> dict:
    """Guess the schema from documents. Every string field is searchable. Short sets of values become facets."""
    if not documents:
        return {"id": "id", "title": "title", "text": [], "facets": []}
    keys: Counter = Counter()
    for doc in documents:
        for key, value in doc.items():
            if isinstance(value, str):
                keys[key] += 1
    strings = [key for key, _ in keys.most_common()]
    identifier = next((name for name in ID_NAMES if name in strings), None) or next(
        (key for key in documents[0] if key not in strings), next(iter(documents[0]), "id")
    )
    title = next((name for name in TITLE_NAMES if name in strings), None)
    if title is None:
        title = next((key for key in strings if key != identifier), strings[0] if strings else identifier)
    text = [key for key in strings if key != identifier]
    facets = []
    for key in text:
        filled = [str(doc.get(key, "")).strip() for doc in documents if str(doc.get(key, "")).strip()]
        values = set(filled)
        # A facet repeats its values: few distinct values, and most documents share one of them.
        repeats = filled and len(values) <= FACET_REPEAT_RATIO * len(filled)
        if 2 <= len(values) <= FACET_MAX_VALUES and repeats and key != title:
            facets.append(key)
    return {"id": identifier, "title": title, "text": text, "facets": facets}


def normalize_schema(raw: dict | None, fallback: dict) -> dict:
    """Clean a saved or edited schema. Unknown fields are dropped. Missing parts come from the fallback."""
    raw = raw or {}
    text = [str(f) for f in raw.get("text") or fallback["text"]]
    facets = [str(f) for f in raw.get("facets") or fallback["facets"] if str(f) in text]
    title = str(raw.get("title") or fallback["title"])
    if title not in text:
        text = [title] + text
    return {
        "id": str(raw.get("id") or fallback["id"]),
        "title": title,
        "text": text,
        "facets": facets,
    }


def rebuild_needed(old: dict, new: dict) -> bool:
    """A search index must be rebuilt when its fields, title, or facet fields change. Weights do not need a rebuild."""
    return (
        old.get("id") != new.get("id")
        or old.get("title") != new.get("title")
        or set(old.get("text") or []) != set(new.get("text") or [])
        or set(old.get("facets") or []) != set(new.get("facets") or [])
    )


def describe_change(old: dict, new: dict) -> list[str]:
    lines = []
    if old.get("title") != new.get("title"):
        lines.append(f"Title field: {old.get('title')} to {new.get('title')}.")
    added = [f for f in new.get("text") or [] if f not in (old.get("text") or [])]
    removed = [f for f in old.get("text") or [] if f not in (new.get("text") or [])]
    if added:
        lines.append(f"Searchable fields added: {', '.join(added)}.")
    if removed:
        lines.append(f"Searchable fields removed: {', '.join(removed)}.")
    old_facets, new_facets = set(old.get("facets") or []), set(new.get("facets") or [])
    if old_facets != new_facets:
        lines.append(f"Facets: {', '.join(sorted(new_facets)) or 'none'} (was {', '.join(sorted(old_facets)) or 'none'}).")
    if old.get("id") != new.get("id"):
        lines.append(f"Id field: {old.get('id')} to {new.get('id')}.")
    return lines or ["No change."]


def mapping_properties(schema: dict) -> dict:
    """The index mapping for a schema. Facet fields also get a keyword copy so filters match exactly."""
    properties = {}
    for field in schema["text"]:
        spec = {"type": "text", "analyzer": "product_text"}
        if field in schema["facets"]:
            spec["fields"] = {"raw": {"type": "keyword"}}
        properties[field] = spec
    return properties


def schema_meta(schema: dict) -> dict:
    return {"melody_schema": schema}
