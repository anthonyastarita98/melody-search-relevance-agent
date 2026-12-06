"""LLM query rewriting: before search, an LLM adds the words a relevant document would likely use.

This is the world-knowledge layer that word matching and a small embedding model lack: a brand name to its
generic name (Splenda to sucralose, artificial sweetener), a lay term to the technical one, an abbreviation to
its expansion. The searcher's own words always stay; the LLM only adds terms.

One general instruction runs on every search, never a list built from the test queries. In production this is
one LLM call per new search with a cache in front. Here the expansions are cached in the workspace, so measuring
never calls the model; filling the cache costs about $0.001 per 25 searches.
"""

from __future__ import annotations

import re

REWRITE_BATCH = 25
MAX_ADDED_WORDS = 8

REWRITE_SYSTEM = """You help a search engine find documents. The collection: {collection}.
For each numbered search, list up to {max_words} extra words that a relevant document would likely use but the
search does not: the generic or scientific name for a brand or common name, the technical term for a lay term,
the full form of an abbreviation, a close synonym, or the broader category. For a phrase or a title, add the
technical term for what it describes (blood sugar spikes after meals: postprandial glycemia). Read misspellings as meant.
Do not repeat the search's own words. Do not add words about a different item. If nothing useful can be added, write -.
Answer with one line per search: the number, a space, then the words separated by spaces. Nothing else."""


# Rewrites made under another instruction are not reused: changing the instruction rewrites every search again.
VERSION = __import__("hashlib").sha1(REWRITE_SYSTEM.encode()).hexdigest()[:10]


def _cache() -> dict:
    from melody.store import load

    stored = load().get("rewrite_cache") or {}
    if stored.get("version") != VERSION:
        return {}
    return stored.get("entries") or {}


def expansion(query: str) -> str | None:
    """The cached added words for a search ("" when the LLM added nothing), or None when it was never rewritten."""
    return _cache().get(query)


def rewritten(query: str) -> str:
    """The search text with the LLM's added words, or the query as typed when it has no cached rewrite."""
    extra = expansion(query)
    return f"{query} {extra}".strip() if extra else query


def cache_key() -> str:
    """Changes when the cache grows or the instruction changes, so rankings that read it are recomputed."""
    return f"{VERSION}:{len(_cache())}"


def _collection() -> str:
    from melody.store import get_document_schema, load

    raw = load().get("use_case") or {}
    # The first answer of the use case says what the collection is. The judge never sees it; this step may.
    use_case = next(iter(raw.values()), "") if isinstance(raw, dict) else str(raw)
    schema = get_document_schema()
    fields = ", ".join(schema.get("text") or [])
    text = use_case.strip()[:300] if use_case.strip() else f"documents with the fields {fields}"
    return text


async def fill(queries: list[str]) -> dict:
    """Rewrite every search not cached yet. Returns how many calls were made and how many searches got words."""
    import os

    from melody.agent import run_judge_call
    from melody.store import load, save

    cached = _cache()
    todo = [q for q in dict.fromkeys(queries) if q and q not in cached]
    if os.environ.get("MELODY_NO_REWRITE"):
        todo = []
    results: dict[str, str] = {}
    calls = 0
    system = REWRITE_SYSTEM.format(collection=_collection(), max_words=MAX_ADDED_WORDS)
    for start in range(0, len(todo), REWRITE_BATCH):
        batch = todo[start:start + REWRITE_BATCH]
        body = "\n".join(f"{n} {q}" for n, q in enumerate(batch, start=1))
        _, text = await run_judge_call(system, body, max_tokens=30 * len(batch) + 200, think=False)
        calls += 1
        answers = {}
        for line in (text or "").splitlines():
            match = re.match(r"\s*(\d+)[.):]?\s+(.+?)\s*$", line)
            if match:
                answers[int(match.group(1))] = match.group(2).strip()
        for n, query in enumerate(batch, start=1):
            words = answers.get(n, "-")
            if words.strip() in ("-", ""):
                results[query] = ""
                continue
            own = {w.lower() for w in re.findall(r"[a-z0-9]+", query.lower())}
            kept = [w for w in re.findall(r"[A-Za-z0-9][A-Za-z0-9'-]*", words) if w.lower() not in own]
            results[query] = " ".join(kept[:MAX_ADDED_WORDS])
    if results:
        data = load()
        stored = data.get("rewrite_cache") or {}
        entries = (stored.get("entries") or {}) if stored.get("version") == VERSION else {}
        entries.update(results)
        data["rewrite_cache"] = {"version": VERSION, "entries": entries}
        save(data)
    return {"calls": calls, "rewritten": len(todo), "with_words": sum(1 for v in results.values() if v)}
