"""BM25 ranker and nDCG@10 scoring for the ecommerce sample.

Each strategy is a set of field weights (plus optional exact-match fields).
ndcg_at scores one strategy across every query; success_at reports whether the
relevant product lands in the top k. Both run on the local sample catalog.
"""

from __future__ import annotations

import math
import re
from collections import Counter

TOKEN = re.compile(r"[a-z0-9]+")
STOP = {
    "a", "an", "the", "of", "for", "to", "and", "or", "in", "on", "with",
    "without", "is", "are", "your", "you", "this", "that", "from", "by",
}



ANALYSIS_OPTIONS = ("stem", "fuzzy")  # What the local measure can apply. Anything else is not measured here.
FUZZY_MIN_LENGTH = 5  # Like fuzziness AUTO with prefix_length 1: short words never fuzz, and the first letter must match.


def _one_edit(a: str, b: str) -> bool:
    """True when a and b differ by one insert, delete, substitution, or swap of neighbours."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        return len(diff) == 1 or (len(diff) == 2 and diff[1] == diff[0] + 1 and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]])
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    i = j = edits = 0
    while i < len(short) and j < len(long_):
        if short[i] != long_[j]:
            edits += 1
            j += 1
            if edits > 1:
                return False
            continue
        i += 1
        j += 1
    return True


def fuzzy_terms(query_tokens: list[str], vocabulary: dict) -> list[str]:
    """Replace a query word the field has never seen with field words one edit away (helemt -> helmet)."""
    out = []
    for term in query_tokens:
        if term in vocabulary or len(term) < FUZZY_MIN_LENGTH:
            out.append(term)
            continue
        near = [word for word in vocabulary if word[:1] == term[:1] and _one_edit(term, word)]
        out.extend(near or [term])
    return out


def stem(term: str) -> str:
    """Light English plural folding, like Elasticsearch's minimal English stemmer: shoes -> shoe, batteries -> battery."""
    if len(term) > 4 and term.endswith("ies"):
        return term[:-3] + "y"
    if len(term) > 4 and term.endswith(("sses", "shes", "ches", "xes", "zes")):
        return term[:-2]
    if len(term) > 3 and term.endswith("s") and not term.endswith(("ss", "us", "is")):
        return term[:-1]
    return term


def tokens(text: str, options: list[str] | tuple = ()) -> list[str]:
    out = [t for t in TOKEN.findall((text or "").lower()) if t not in STOP and len(t) > 1]
    if "stem" in options:
        out = [stem(t) for t in out]
    return out


def _bm25(query_tokens: list[str], doc_tokens: list[str], avgdl: float, dfs: dict[str, int], n_docs: int) -> float:
    if not query_tokens or not doc_tokens:
        return 0.0
    counts = Counter(doc_tokens)
    dl = len(doc_tokens)
    k1, b = 1.2, 0.75
    score = 0.0
    for term in query_tokens:
        tf = counts.get(term, 0)
        if not tf:
            continue
        df = dfs.get(term, 0)
        idf = math.log(1 + (n_docs - df + 0.5) / (df + 0.5))
        denom = tf + k1 * (1 - b + b * dl / (avgdl or 1))
        score += idf * (tf * (k1 + 1)) / denom
    return score


def _index(products: list[dict], weights: dict[str, float], analysis: dict | None = None) -> tuple[dict, dict, dict]:
    # Only the fields a strategy weights are indexed. The fields come from the document schema.
    analysis = analysis or {}
    fields = [field for field, weight in weights.items() if weight]
    per_field_tokens = {field: [] for field in fields}
    for product in products:
        for field in fields:
            per_field_tokens[field].append(tokens(product.get(field, ""), analysis.get(field, ())))
    stats = {}
    for field, docs in per_field_tokens.items():
        dfs: dict[str, int] = {}
        for doc in docs:
            for term in set(doc):
                dfs[term] = dfs.get(term, 0) + 1
        lengths = [len(doc) for doc in docs]
        avgdl = sum(lengths) / len(lengths) if lengths else 1
        stats[field] = (docs, dfs, avgdl, len(products))
    return per_field_tokens, stats, {}


def _minmax(values: dict[str, float]) -> dict[str, float]:
    if not values:
        return {}
    low, high = min(values.values()), max(values.values())
    if high <= low:
        return {k: 1.0 for k in values}
    return {k: (v - low) / (high - low) for k, v in values.items()}


def _hybrid_scores(ids: list[str], scores: list[float], vector: dict[str, float], weight: float) -> list[float]:
    """Linear fusion with minmax scaling over the documents each leg returned. Same math as hybrid()."""
    weight = max(0.0, min(1.0, float(weight)))
    words = _minmax({doc: score for doc, score in zip(ids, scores) if score > 0})
    meaning = _minmax(vector)
    out = []
    for doc in ids:
        score = (1 - weight) * words.get(doc, 0.0) + weight * meaning.get(doc, 0.0)
        # A document the vector leg returned still counts as a match, even with a 0 after scaling.
        if doc in vector and score <= 0:
            score = 1e-4
        out.append(round(score, 4))
    return out


def hybrid(ranked: list[dict], vector: dict[str, float], weight: float) -> list[dict]:
    """Blend the word score with the vector leg, like Elasticsearch's linear retriever with minmax normalization:
    (1 - weight) * words + weight * meaning, each scaled to 0..1 over the documents that leg returned.
    A weight of 1 is vector search alone."""
    fused = _hybrid_scores([str(r["id"]) for r in ranked], [r["score"] for r in ranked], vector, weight)
    return [{**row, "score": score} for row, score in zip(ranked, fused)]


RRF_RANK_CONSTANT = 60


def _rrf_scores(ids: list[str], scores: list[float], vector: dict[str, float], window: int) -> list[float]:
    words = [doc for doc, score in sorted(zip(ids, scores), key=lambda pair: (-pair[1], pair[0])) if score > 0][:window]
    meaning = sorted(vector, key=lambda d: -vector[d])[:window]
    fused: dict[str, float] = {}
    for leg in (words, meaning):
        for n, doc in enumerate(leg, start=1):
            fused[doc] = fused.get(doc, 0.0) + 1.0 / (RRF_RANK_CONSTANT + n)
    return [round(fused.get(doc, 0.0), 6) for doc in ids]


def rrf(ranked: list[dict], vector: dict[str, float], window: int) -> list[dict]:
    """Reciprocal rank fusion, like Elasticsearch's rrf retriever: 1 / (60 + rank) from each leg, summed. Scores are
    ignored, only ranks count, so there is no weight to tune. Each leg contributes its top `window` documents."""
    fused = _rrf_scores([str(r["id"]) for r in ranked], [r["score"] for r in ranked], vector, window)
    return [{**row, "score": score} for row, score in zip(ranked, fused)]


# Inverted indexes, built once per indexed field: term -> (document positions, term counts), plus each document's
# BM25 length norm. A search then touches only the documents that contain one of its words.
_POSTINGS: dict[int, tuple] = {}
_LOWERED: dict[tuple, tuple] = {}
_FUZZY: dict[tuple, list[str]] = {}
K1, B = 1.2, 0.75


def _postings(docs: list[list[str]], avgdl: float):
    import numpy as np

    hit = _POSTINGS.get(id(docs))
    if hit is not None and hit[0] is docs:
        return hit[1], hit[2]
    gather: dict[str, tuple[list[int], list[int]]] = {}
    for i, doc in enumerate(docs):
        for term, tf in Counter(doc).items():
            slot = gather.get(term)
            if slot is None:
                slot = gather[term] = ([], [])
            slot[0].append(i)
            slot[1].append(tf)
    postings = {t: (np.array(ix, dtype=np.int64), np.array(tf, dtype=np.float64)) for t, (ix, tf) in gather.items()}
    lengths = np.array([len(d) for d in docs], dtype=np.float64)
    norms = K1 * (1 - B + B * lengths / (avgdl or 1))
    if len(_POSTINGS) > 96:
        _POSTINGS.clear()
    _POSTINGS[id(docs)] = (docs, postings, norms)
    return postings, norms


def _lowered(products: list[dict], field: str) -> list[str]:
    """Each document's value in one field, lowercased once."""
    key = (id(products), field)
    hit = _LOWERED.get(key)
    if hit is not None and hit[0] is products:
        return hit[1]
    values = [str(p.get(field) or "").strip().lower() for p in products]
    if len(_LOWERED) > 96:
        _LOWERED.clear()
    _LOWERED[key] = (products, values)
    return values


def _fuzzy_cached(query_tokens: list[str], dfs: dict) -> list[str]:
    key = (id(dfs), tuple(query_tokens))
    if key not in _FUZZY:
        if len(_FUZZY) > 20000:
            _FUZZY.clear()
        _FUZZY[key] = fuzzy_terms(query_tokens, dfs)
    return _FUZZY[key]


def ranked_indices(query: str, products: list[dict], weights: dict[str, float], exact_fields: list[str] | None = None, stats: dict | None = None, title_field: str = "title", analysis: dict | None = None, vector: dict[str, float] | None = None, vector_weight: float = 0.0, fusion: str = "linear", window: int = 50) -> list[tuple[int, float]]:
    """Every document as (position in products, score), best first. The same scores as scoring each document in turn,
    computed through inverted indexes."""
    import numpy as np

    exact_fields = exact_fields or []
    analysis = analysis or {}
    query_tokens = tokens(query)
    if stats is None:
        _, stats, _ = _index(products, weights, analysis)
    # Each field analyzes the query the same way it analyzed its documents, as Elasticsearch does.
    field_query = {field: tokens(query, analysis.get(field, ())) for field in weights}
    for field, options in analysis.items():
        if "fuzzy" in options and field in stats and field in field_query:
            field_query[field] = _fuzzy_cached(field_query[field], stats[field][1])
    scores = np.zeros(len(products))
    for field, weight in weights.items():
        if not weight or field not in stats:
            continue
        docs, dfs, avgdl, n_docs = stats[field]
        postings, norms = _postings(docs, avgdl)
        field_scores = np.zeros(len(products))
        for term in field_query[field]:  # a repeated query word counts again, as before
            hit = postings.get(term)
            if hit is None:
                continue
            idx, tf = hit
            df = dfs.get(term, 0)
            idf = math.log(1 + (n_docs - df + 0.5) / (df + 0.5))
            field_scores[idx] += idf * (tf * (K1 + 1)) / (tf + norms[idx])
        scores += weight * field_scores
    raw = query.lower()
    for field in exact_fields:
        for i, value in enumerate(_lowered(products, field)):
            if value and value in raw:
                scores[i] += 2.5
    if len(query_tokens) >= 2:
        for i, title in enumerate(_lowered(products, title_field)):
            if raw in title:
                scores[i] += 1.5
    values = [round(v, 4) for v in scores.tolist()]
    if vector_weight and vector is not None:
        ids = [str(p["id"]) for p in products]
        values = _rrf_scores(ids, values, vector, window) if fusion == "rrf" else _hybrid_scores(ids, values, vector, vector_weight)
    order = sorted(range(len(products)), key=lambda i: (-values[i], products[i]["id"]))
    return [(i, values[i]) for i in order]


def score_products(query: str, products: list[dict], weights: dict[str, float], exact_fields: list[str] | None = None, stats: dict | None = None, title_field: str = "title", analysis: dict | None = None, vector: dict[str, float] | None = None, vector_weight: float = 0.0, fusion: str = "linear", window: int = 50) -> list[dict]:
    ranked = []
    for rank, (i, score) in enumerate(ranked_indices(query, products, weights, exact_fields, stats, title_field, analysis, vector, vector_weight, fusion, window), start=1):
        ranked.append({**products[i], "score": score, "rank": rank})
    return ranked


def explain(query: str, product: dict, index: int, weights: dict[str, float], exact_fields: list[str] | None, stats: dict, title_field: str = "title", analysis: dict | None = None) -> dict:
    """Why one document scores what it does: points per field and per query word, then the fixed boosts. Same math as score_products."""
    analysis = analysis or {}
    k1, b = 1.2, 0.75
    fields = []
    total = 0.0
    for field, weight in weights.items():
        if not weight or field not in stats:
            continue
        docs, dfs, avgdl, n_docs = stats[field]
        q = tokens(query, analysis.get(field, ()))
        if "fuzzy" in analysis.get(field, ()):
            q = fuzzy_terms(q, dfs)
        doc = docs[index]
        counts = Counter(doc)
        terms = {}
        for term in q:
            tf = counts.get(term, 0)
            if not tf:
                continue
            df = dfs.get(term, 0)
            idf = math.log(1 + (n_docs - df + 0.5) / (df + 0.5))
            terms[term] = round(weight * idf * (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * len(doc) / (avgdl or 1))), 3)
        points = round(sum(terms.values()), 3)
        total += points
        fields.append({"field": field, "weight": weight, "points": points, "matched": terms, "searched_for": q})
    boosts = []
    raw = query.lower()
    for field in exact_fields or []:
        value = (product.get(field) or "").strip().lower()
        if value and value in raw:
            boosts.append({"boost": f"exact {field} '{product.get(field)}' is in the query", "points": 2.5})
    if len(tokens(query)) >= 2 and raw in str(product.get(title_field) or "").lower():
        boosts.append({"boost": "the whole query appears in the title", "points": 1.5})
    total += sum(x["points"] for x in boosts)
    return {"fields": fields, "boosts": boosts, "total": round(total, 3)}


BASELINE_WEIGHTS = {"title": 1.0, "brand": 0.0, "description": 1.0}
OPTIMIZED_FALLBACK = {"title": 3.0, "brand": 2.0, "description": 1.0}


def success_at(queries: list[dict], products: list[dict], weights: dict[str, float], exact_fields: list[str] | None = None, k: int = 3, title_field: str = "title", analysis: dict | None = None) -> dict:
    hits = 0
    rows = []
    _, stats, _ = _index(products, weights, analysis)
    for item in queries:
        ranked = score_products(item.get("search_query") or item["query"], products, weights, exact_fields, stats, title_field, analysis)
        relevant = set(item["relevant_ids"])
        top = ranked[:k]
        found = next((row["rank"] for row in ranked if row["id"] in relevant), None)
        ok = found is not None and found <= k
        hits += int(ok)
        rows.append({
            "query": item["query"],
            "category": item.get("category", ""),
            "in_top": ok,
            "relevant_rank": found,
            "top": [
                {
                    "rank": row["rank"],
                    "id": row["id"],
                    "title": row["title"],
                    "brand": row["brand"],
                    "relevant": row["id"] in relevant,
                }
                for row in top
            ],
        })
    return {
        "k": k,
        "hits": hits,
        "queries": len(queries),
        "rate": round(hits / len(queries), 3) if queries else 0,
        "rows": rows,
    }


DATASET_GRADE = 2  # The sample's relevant ids are binary labels: relevant, not the single best.


def _grades(item: dict) -> dict[str, int]:
    grades = {str(doc_id): int(grade) for doc_id, grade in (item.get("grades") or {}).items()}
    for doc_id in item.get("relevant_ids") or []:
        grades.setdefault(str(doc_id), DATASET_GRADE)
    return grades


def _sources(item: dict) -> dict[str, str]:
    """Who graded each document: human (dataset or you), llm (the judge), or confirmed (you checked an llm grade)."""
    sources = {str(doc_id): str(source) for doc_id, source in (item.get("sources") or {}).items()}
    for doc_id in item.get("relevant_ids") or []:
        sources.setdefault(str(doc_id), "human")
    return sources


def _relevance(grade: int) -> int:
    # Stored grades are 1, 2, and 3. The score uses 0, 1, and 2.
    return max(0, min(int(grade), 3) - 1)


def _gain(grade: int) -> float:
    return float((2 ** _relevance(grade)) - 1)


def ndcg_at(queries: list[dict], products: list[dict], weights: dict[str, float], exact_fields: list[str] | None = None, k: int = 10, title_field: str = "title", analysis: dict | None = None, ranker=None) -> dict:
    """nDCG@k. A ranker(search_query) that returns ranked rows (id, rank) skips the search, so new grades rescore without searching again."""
    scores = []
    rows = []
    totals = {"0": 0, "1": 0, "2": 0}
    points = 0.0
    available = 0.0
    stats = None if ranker else _index(products, weights, analysis)[1]
    for item in queries:
        text = item.get("search_query") or item["query"]
        ranked = ranker(text) if ranker else score_products(text, products, weights, exact_fields, stats, title_field, analysis)
        grades = _grades(item)
        counts = {"0": 0, "1": 0, "2": 0}
        sources = _sources(item)
        seen = {"human": 0, "llm": 0, "confirmed": 0, "unjudged": 0}
        dcg = 0.0
        for row in ranked[:k]:
            seen[sources.get(str(row["id"]), "unjudged")] += 1
            relevance = _relevance(grades.get(str(row["id"]), 1))
            dcg += ((2 ** relevance) - 1) / math.log2(row["rank"] + 1)
            # A 0, 1, or 2 is a judged document. An unjudged result in the top 10 is not one of them.
            if str(row["id"]) in grades:
                counts[str(relevance)] += 1
        ideal = sorted((_gain(grade) for grade in grades.values()), reverse=True)
        idcg = sum(gain / math.log2(rank + 1) for rank, gain in enumerate(ideal[:k], start=1))
        value = (dcg / idcg) if idcg else 0.0
        scores.append(value)
        points += dcg
        available += idcg
        for key in totals:
            totals[key] += counts[key]
        best = next((row["rank"] for row in ranked if grades.get(str(row["id"]), 1) >= 2), None)
        rows.append({
            "query": item["query"],
            "category": item.get("category", ""),
            "ndcg": round(value, 3),
            "ndcg_exact": value,
            "points": dcg,
            "available": idcg,
            "counts": counts,
            "sources": seen,
            "relevant_rank": best,
        })
    mean = sum(scores) / len(scores) if scores else 0.0
    return {
        "k": k,
        "metric": "ndcg",
        "ndcg": round(mean, 3),
        "points": round(points, 4),
        "available": round(available, 4),
        "counts": totals,
        "sources": {key: sum(row["sources"][key] for row in rows) for key in ("human", "llm", "confirmed", "unjudged")},
        "queries": len(queries),
        "rows": rows,
    }
