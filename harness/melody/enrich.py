"""Ingest enrichment: fill an empty field from another field before indexing.

A strategy can carry rules such as {"field": "brand", "from": "title", "method": "known_values"}.
The local measure and the strategy's Elasticsearch index both use the enriched documents, so the
change is measured the same way it would ship.

Methods:
- known_values: a value already used in that field somewhere in the catalog (for example a brand
  another product lists) that appears as whole words in the source field.
- llm: the LLM reads the source text once and names the value. Results are cached in the
  workspace, so measuring never calls the model. Run a preview first to fill the cache.
- llm_terms: the LLM reads each document once and writes the everyday words a searcher would use
  for its subject that the text does not (lay terms, common and brand names, broader topics), into
  a new field. Give that field a weight so search reads it. Cached the same way.
"""

from __future__ import annotations

import hashlib
import json
import re

from melody.example import load_example
from melody.text import plain_text

METHODS = ("known_values", "llm", "llm_terms")
LLM_METHODS = ("llm", "llm_terms")
TERMS_BATCH = 20
TERMS_SYSTEM = """You help a search engine. For each numbered document, list up to 10 words or short phrases a
non-expert might type to find it that the document does not already use: everyday names for its subject, lay
terms for its technical terms, common or brand names, and the broader topic. Separate them with commas.
Reply with one line per document and nothing else: n terms"""
LLM_BATCH = 50
EXTRACT_SYSTEM = """You fill one missing field for search documents. For each numbered text, name the {field} the text states, using the words in the text.
Reply with one line per text and nothing else: n value
Write n - when the text does not state a {field}. Never guess from what the product looks like."""

_CACHE: dict[str, list[dict]] = {}


def rules(strategy: dict) -> list[dict]:
    out = []
    for rule in strategy.get("enrich") or []:
        if isinstance(rule, dict) and rule.get("field") and rule.get("from") and rule.get("method") in METHODS:
            out.append({"field": str(rule["field"]), "from": str(rule["from"]), "method": str(rule["method"])})
    return out


def _llm_cache() -> dict:
    from melody.store import load

    return load().get("enrichment_cache") or {}


def enrichment_key(strategy: dict) -> str:
    from melody.example import active_dataset

    chosen = rules(strategy)
    if not chosen:
        return f"plain:{active_dataset()}"
    cache = _llm_cache() if any(r["method"] in LLM_METHODS for r in chosen) else {}
    sizes = {f: sum(1 for x in v.values() if x) for f, v in cache.items()}  # filled answers, so a retry that fills more changes the key
    return hashlib.sha1(json.dumps([active_dataset(), chosen, sizes], sort_keys=True).encode()).hexdigest()[:12]


def known_values(field: str, products: list[dict]) -> list[str]:
    values = {plain_text(p.get(field, "")) for p in products}
    # Longest first, so "Black Diamond" wins over "Black".
    return sorted((v for v in values if v and v.lower() != "none" and len(v) > 1), key=lambda v: (-len(v), v))


def _known_value_in(text: str, values: list[str]) -> str:
    lowered = f" {re.sub(r'[^a-z0-9]+', ' ', text.lower())} "
    for value in values:
        needle = f" {re.sub(r'[^a-z0-9]+', ' ', value.lower()).strip()} "
        if needle.strip() and needle in lowered:
            return value
    return ""


def apply(products: list[dict], rule_list: list[dict]) -> list[dict]:
    """A copy of the documents with each rule applied. A field that already has a value keeps it."""
    out = [dict(p) for p in products]
    cache = _llm_cache()
    for rule in rule_list:
        field, source = rule["field"], rule["from"]
        if rule["method"] == "known_values":
            values = known_values(field, products)
            for doc in out:
                if not plain_text(doc.get(field, "")) or plain_text(doc.get(field, "")).lower() == "none":
                    found = _known_value_in(str(doc.get(source, "")), values)
                    if found:
                        doc[field] = found
        else:
            saved = cache.get(field) or {}
            for doc in out:
                if not plain_text(doc.get(field, "")) or plain_text(doc.get(field, "")).lower() == "none":
                    found = saved.get(str(doc["id"]), "")
                    if found:
                        doc[field] = found
    return out


def enriched_products(strategy: dict) -> list[dict]:
    """The documents a strategy searches. Without rules this is the catalog itself."""
    chosen = rules(strategy)
    products = load_example()["products"]
    if not chosen:
        return products
    key = enrichment_key(strategy)
    if key not in _CACHE:
        if len(_CACHE) > 12:
            _CACHE.pop(next(iter(_CACHE)))
        _CACHE[key] = apply(products, chosen)
    return _CACHE[key]


def coverage(field: str, products: list[dict]) -> int:
    return sum(1 for p in products if plain_text(p.get(field, "")) and plain_text(p.get(field, "")).lower() != "none")


async def fill_llm_cache(field: str, source: str) -> dict:
    """Ask the LLM for the field on every document that lacks it and is not cached yet. Costs one call per 50 documents."""
    from melody.agent import run_judge_call
    from melody.store import load, save

    products = load_example()["products"]
    data = load()
    cache = data.setdefault("enrichment_cache", {}).setdefault(field, {})
    todo = [p for p in products if not coverage(field, [p]) and str(p["id"]) not in cache]
    calls = 0
    for start in range(0, len(todo), LLM_BATCH):
        batch = todo[start:start + LLM_BATCH]
        body = "\n".join(f"{n} {plain_text(p.get(source, ''), 300)}" for n, p in enumerate(batch, start=1))
        _, text = await run_judge_call(EXTRACT_SYSTEM.format(field=field), body, max_tokens=20 * len(batch) + 200)
        calls += 1
        answers = {}
        for line in (text or "").splitlines():
            match = re.match(r"\s*(\d+)\s+(.+?)\s*$", line)
            if match:
                answers[int(match.group(1))] = match.group(2).strip()
        for n, product in enumerate(batch, start=1):
            value = answers.get(n, "-")
            # Keep only values the text really contains, so the model cannot invent a brand.
            ok = value != "-" and value.lower() in str(product.get(source, "")).lower()
            cache[str(product["id"])] = value if ok else ""
    if calls:
        data = load()
        data.setdefault("enrichment_cache", {})[field] = cache
        save(data)
    return {"calls": calls, "checked": len(todo)}


TERMS_PARALLEL = 6  # LLM calls in flight at once while writing terms.


async def fill_terms_cache(field: str, source: str) -> dict:
    """Ask the LLM for everyday search terms for every document that has none yet. One call per 20 documents,
    six at a time. A document whose answer is missing is not cached, so the next preview tries it again."""
    import asyncio

    from melody.agent import run_judge_call
    from melody.store import get_document_schema, load, save

    products = load_example()["products"]
    title = get_document_schema().get("title") or "title"
    data = load()
    cache = dict((data.get("enrichment_cache") or {}).get(field) or {})
    todo = [p for p in products if not cache.get(str(p["id"]))]
    batches = [todo[i:i + TERMS_BATCH] for i in range(0, len(todo), TERMS_BATCH)]
    gate = asyncio.Semaphore(TERMS_PARALLEL)

    async def one(batch: list[dict]) -> dict[str, str]:
        body = "\n".join(f"{n} {plain_text(p.get(title, ''), 160)}. {plain_text(p.get(source, ''), 400) if source != title else ''}"
                         for n, p in enumerate(batch, start=1))
        async with gate:
            try:
                _, text = await run_judge_call(TERMS_SYSTEM, body, max_tokens=60 * len(batch) + 200, think=False)
            except Exception:
                return {}
        answers = {}
        for line in (text or "").splitlines():
            match = re.match(r"\s*(\d+)[.):]?\s+(.+?)\s*$", line)
            if match:
                answers[int(match.group(1))] = match.group(2).strip()
        return {str(p["id"]): answers[n][:300] for n, p in enumerate(batch, start=1) if answers.get(n)}

    for found in await asyncio.gather(*(one(b) for b in batches)):
        cache.update(found)
    if batches:
        data = load()
        data.setdefault("enrichment_cache", {})[field] = cache
        save(data)
    return {"calls": len(batches), "checked": len(todo), "filled": sum(1 for p in todo if cache.get(str(p["id"])))}
