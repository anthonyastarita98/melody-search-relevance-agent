"""Infer query categories from the documents: what would people search for in this collection?

The LLM reads a sample of documents, the use case, and the most frequent searches from your query logs (if
any). It proposes categories by query shape or intent, each with realistic searches. Logged searches are used
word for word when they fit. Then the judge grades each search's top results, and only searches with a relevant
document are kept. New categories are added next to the ones you have; nothing is removed.
"""

from __future__ import annotations

import json
import random
import re

SAMPLE_DOCS = 40
MAX_CATEGORIES = 7
PER_CATEGORY = 5

INFER_SYSTEM = """You design a test set for a search engine. From the use case, a sample of the collection's
documents, and real logged searches (if given), propose {max_categories} or fewer query categories that people
would really search with. Group by query shape or intent, for example: one-word topics, names of specific
things (a product, a game, a drug, a person), how-to questions, yes/no questions, comparisons, error messages,
misspelled names, long natural-language descriptions. Prefer categories that will behave differently in search.

For each category give {per_category} searches a real user would type, in their own words and spelling, that this
collection can answer: each must be about a subject that appears in the sample documents. Vary them. Do not copy
document titles. When logged searches fit a category, use them word for word first.

Answer with JSON only: {{"categories": [{{"name": "...", "why": "one short sentence", "queries": ["...", ...]}}]}}"""


def _sample(products: list[dict], schema: dict, n: int) -> list[dict]:
    rng = random.Random(len(products))
    chosen = rng.sample(products, min(n, len(products)))
    title = schema.get("title") or "title"
    others = [f for f in schema.get("text") or [] if f != title]
    out = []
    for p in chosen:
        row = {"title": str(p.get(title) or "")[:160]}
        for f in others[:2]:
            text = re.sub(r"\s+", " ", str(p.get(f) or ""))[:220]
            if text and text.lower() != "none":
                row[f] = text
        out.append(row)
    return out


def _parse(text: str) -> list[dict]:
    match = re.search(r"\{.*\}", text or "", re.S)
    if not match:
        return []
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return []
    out = []
    for c in data.get("categories") or []:
        name = " ".join(str(c.get("name") or "").split())[:48]
        queries = [" ".join(str(q).split()) for q in c.get("queries") or [] if str(q).strip()]
        if name and queries:
            out.append({"name": name, "why": str(c.get("why") or "")[:200], "queries": list(dict.fromkeys(queries))[:PER_CATEGORY + 2]})
    return out[:MAX_CATEGORIES]


async def infer_categories(progress=None) -> dict:
    """Propose, check, and add categories. Returns what was added, what was left out, and the cost note."""
    from melody.agent import run_judge_call
    from melody.example import load_example
    from melody.imports import read_query_logs
    from melody.judge import check_new_queries
    from melody.store import get_document_schema, list_categories, load, save_categories

    def say(text: str, done: int = 0, total: int = 0) -> None:
        if progress:
            progress(text, done, total)

    schema = get_document_schema()
    use_case = {k: v for k, v in (load().get("use_case") or {}).items() if k not in ("metric", "grade_scheme") and v}
    logged = [q for q, _ in read_query_logs()["queries"][:60]]
    existing = list_categories()
    have = {q.casefold() for c in existing for q in c.get("queries") or []}
    body = json.dumps({
        "use_case": use_case or "not given",
        "sample_documents": _sample(load_example()["products"], schema, SAMPLE_DOCS),
        "logged_searches": logged or "none",
        "categories_already_in_the_test": [c["name"] for c in existing],
    }, ensure_ascii=False)
    say("Reading a sample of the documents and proposing categories.")
    _, text = await run_judge_call(INFER_SYSTEM.format(max_categories=MAX_CATEGORIES, per_category=PER_CATEGORY), body, max_tokens=2500)
    proposed = _parse(text)
    if not proposed:
        raise ValueError("The model did not return categories. Try again.")
    added, dropped = [], []
    rows = [dict(c, queries=list(c.get("queries") or [])) for c in existing]
    for n, category in enumerate(proposed, start=1):
        fresh = [q for q in category["queries"] if q.casefold() not in have]
        if not fresh:
            continue
        say(f"Checking that the collection answers the searches in {category['name']} ({n} of {len(proposed)}).", n - 1, len(proposed))
        check = await check_new_queries(fresh, category["name"])
        dropped += check["dropped"]
        if not check["kept"]:
            continue
        row = next((r for r in rows if r["name"].casefold() == category["name"].casefold()), None)
        if row is None:
            row = {"name": category["name"], "queries": [], "change": category["why"]}
            rows.append(row)
        row["queries"] += check["kept"]
        have.update(q.casefold() for q in check["kept"])
        added.append({"name": category["name"], "why": category["why"], "queries": check["kept"]})
    if added:
        save_categories(rows)
    say("Done.", len(proposed), len(proposed))
    kept = sum(len(a["queries"]) for a in added)
    note = (f"Added {kept} searches in {len(added)} categories inferred from the documents"
            + (f" and {len(logged)} logged searches" if logged else "") + ". "
            + (f"Left out {len(dropped)} the collection could not answer: {', '.join(repr(q) for q in dropped[:5])}{'…' if len(dropped) > 5 else ''}. " if dropped else "")
            + "Each kept search has at least one document the judge graded relevant. Edit or add your own below.")
    return {"added": added, "dropped": dropped, "used_logs": bool(logged), "summary": note}
