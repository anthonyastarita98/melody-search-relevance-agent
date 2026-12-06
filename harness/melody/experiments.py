"""Experiments: try several values of one setting on unsaved copies of a strategy, score each, and report which is
best. Nothing is saved unless asked; with save_best, the winner becomes a new strategy (a fork) and is measured.

Every setting a user might reasonably choose differently can be swept: the vector weight, which fields are
embedded, kNN k, fusion, the embedding model, a field's weight, stemming or fuzzy matching on a field, LLM query
rewriting, and an exact-match boost. The local measure scores every variant the same way, so the comparison is fair,
except that variants that bring new documents into the top 10 leave them unjudged (they count as not relevant).
"""

from __future__ import annotations

import copy

PARAMETERS = {
    "vector_weight": "share of the score from vector search (0 words only, 1 vector only)",
    "vector_fields": "which fields are embedded for the vector leg",
    "vector_k": "how many documents the vector leg returns",
    "vector_fusion": "how the word and vector legs are combined (linear or rrf)",
    "vector_model": "the embedding model",
    "field_weight": "one field's weight (give field)",
    "stem": "stemming on one field, off or on (give field)",
    "fuzzy": "typo-forgiving matching on one field, off or on (give field)",
    "exact": "an exact-match boost on one field, off or on (give field)",
    "llm_rewrite": "LLM query rewriting, off or on",
}


def default_values(parameter: str, base: dict, field: str = "") -> list:
    from melody import vectors
    from melody.store import get_document_schema

    schema = get_document_schema()
    title = schema.get("title") or "title"
    others = [f for f in schema.get("text") or [] if f != title]
    if parameter == "vector_weight":
        return [0, 0.2, 0.3, 0.4, 0.5, 0.7, 1.0]
    if parameter == "vector_fields":
        options = [[title]] + ([others] if others else []) + [[title] + others]
        return [o for i, o in enumerate(options) if o not in options[:i]]
    if parameter == "vector_k":
        return [20, 50, 100, 200]
    if parameter == "vector_fusion":
        return ["linear", "rrf"]
    if parameter == "vector_model":
        return vectors.models()
    if parameter == "field_weight":
        return [0, 0.5, 1, 2, 3, 5]
    return [False, True]


def _apply(variant: dict, parameter: str, value, field: str) -> None:
    from melody.tools import _analysis

    if parameter in ("vector_weight", "vector_fields", "vector_k", "vector_fusion", "vector_model"):
        variant[parameter] = value
    elif parameter == "field_weight":
        variant["field_weights"] = {**(variant.get("field_weights") or {}), field: float(value)}
    elif parameter in ("stem", "fuzzy"):
        analysis = {f: list(o) for f, o in _analysis(variant).items()}
        options = set(analysis.get(field, []))
        (options.add if value else options.discard)(parameter)
        analysis[field] = sorted(options)
        variant["analysis"] = {f: o for f, o in analysis.items() if o}
    elif parameter == "exact":
        exact = [f for f in variant.get("exact_fields") or [] if f != field]
        variant["exact_fields"] = exact + ([field] if value else [])
    elif parameter == "llm_rewrite":
        variant["llm_rewrite"] = bool(value)


def _current(base: dict, parameter: str, field: str):
    from melody.tools import _analysis, vector_settings, uses_rewrite, vector_weight

    if parameter == "vector_weight":
        return vector_weight(base)
    if parameter.startswith("vector_"):
        return vector_settings(base)[parameter.removeprefix("vector_")]
    if parameter == "field_weight":
        return float((base.get("field_weights") or {}).get(field, 0) or 0)
    if parameter in ("stem", "fuzzy"):
        return parameter in _analysis(base).get(field, [])
    if parameter == "exact":
        return field in (base.get("exact_fields") or [])
    return uses_rewrite(base)


def _label(parameter: str, value, field: str) -> str:
    if parameter == "vector_fields":
        return " + ".join(value)
    if isinstance(value, bool):
        return "on" if value else "off"
    return str(value)


async def run_experiment(strategy: dict, parameter: str, values: list | None = None, field: str = "", fixed: dict | None = None, judge: str = "") -> dict:
    """Score each value of one setting on an unsaved copy of the strategy. fixed applies to every variant first
    (for example {"vector_weight": 0.3} to sweep k on a strategy that has no vector leg yet)."""
    from melody.example import load_example
    from melody.rank import ndcg_at
    from melody.store import get_document_schema, list_categories
    from melody.tools import ToolError, _analysis, _category_summary, _queries_through_api, _ranker, _ranking, strategy_label, strategy_products, vector_weight

    if parameter not in PARAMETERS:
        raise ToolError(f"Experiments can sweep: {', '.join(PARAMETERS)}.")
    if parameter in ("field_weight", "stem", "fuzzy", "exact"):
        known = set(get_document_schema()["text"]) | {r.get("field") for r in strategy.get("enrich") or []}
        if field not in known:
            raise ToolError(f"Give the field to vary, one of: {', '.join(sorted(known))}.")
    base = copy.deepcopy(strategy)
    for key, value in (fixed or {}).items():
        base[key] = value
    if parameter.startswith("vector_") and parameter != "vector_weight" and not vector_weight(base):
        raise ToolError("This strategy has no vector leg. Give fixed vector_weight (for example 0.3) to sweep this setting with one.")
    values = values if values else default_values(parameter, base, field)
    if parameter == "llm_rewrite" and any(values):
        from melody.rewrite import fill

        await fill([q for c in list_categories() for q in c.get("queries") or []])
    current = _current(base, parameter, field)
    categories = list_categories()
    judged_note = ""
    if judge:
        from melody.judge import _estimate_now, judge_variants

        variants = []
        for value in values:
            variant = copy.deepcopy(base)
            _apply(variant, parameter, value, field)
            variants.append(variant)
        if judge == "estimate":
            est = _estimate_now(variants)
            return {"parameter": parameter, "estimate": est, "summary": f"Judging every variant's unjudged top-10 results first would grade {est.get('documents', 0)} documents, about ${est.get('usd', 0):.2f}. Nothing was run."}
        done = await judge_variants(variants)
        judged_note = f"The judge first graded {done['graded']} unjudged top-10 results across the variants (${done['usd']:.2f}), so the comparison is fair. "
    rows = []
    for value in values:
        variant = copy.deepcopy(base)
        _apply(variant, parameter, value, field)
        weights, exact, title = _ranking(variant)
        items = _queries_through_api(strategy["id"], variant)
        report = ndcg_at(items, strategy_products(variant), weights, exact, k=10,
                         title_field=title, analysis=_analysis(variant), ranker=_ranker(variant))
        per_query = {r["query"]: r["ndcg_exact"] for r in report["rows"]}
        searched = {i["query"]: i.get("search_query") or i["query"] for i in items}
        unjudged = sum((r.get("sources") or {}).get("unjudged", 0) for r in report["rows"])
        rows.append({"value": value, "label": _label(parameter, value, field), "ndcg": round(report["ndcg"], 3), "unjudged": unjudged,
                     "top10": 10 * len(report["rows"]), "current": value == current,
                     "categories": {c["category"]: c["ndcg"] for c in _category_summary(report, categories)}, "_variant": variant,
                     "_per_query": per_query, "_searched": searched})
    best = max(rows, key=lambda r: r["ndcg"])
    baseline = next((r for r in rows if r["current"]), None)
    note_parts = [f"{PARAMETERS[parameter].capitalize()}{' on ' + field if field else ''} on {strategy_label(strategy)}: "
                  + ", ".join(f"{r['label']} {r['ndcg']}{' (current)' if r['current'] else ''}" for r in rows) + "."]
    note_parts.append(f"Best: {best['label']} at {best['ndcg']}" + (f", against {baseline['ndcg']} now." if baseline and baseline is not best else "."))
    if baseline and baseline is not best:
        moves = sorted(((best["categories"].get(c, 0) - baseline["categories"].get(c, 0), c) for c in best["categories"]), reverse=True)
        gain, loss = moves[0], moves[-1]
        note_parts.append(f"Biggest gain {gain[1]} {gain[0]:+.3f}; biggest loss {loss[1]} {loss[0]:+.3f}.")
        from melody.tools import routed

        diffs = sorted(((best["_per_query"].get(q, 0) - v, q) for q, v in baseline["_per_query"].items()), key=lambda d: d[0])
        def example(delta: float, query: str) -> dict:
            text = routed(best["_searched"].get(query, query))[1]
            return {"query": query, "before": round(baseline["_per_query"].get(query, 0), 3), "after": round(best["_per_query"].get(query, 0), 3),
                    "searched_as": text if text != query else ""}
        result_examples = {"lost_most": [example(d, q) for d, q in diffs[:3] if d < 0], "gained_most": [example(d, q) for d, q in reversed(diffs[-3:]) if d > 0]}
        examples_note = result_examples
        share = lambda r: r["unjudged"] / r["top10"] if r["top10"] else 0
        if share(best) - share(baseline) > 0.1:
            note_parts.append(f"Careful: the best variant has {best['unjudged']} unjudged top-10 results against {baseline['unjudged']}; they count as not relevant, so judge it before trusting the order.")
        elif share(baseline) - share(best) > 0.1:
            note_parts.append(f"The current setting has more unjudged results ({baseline['unjudged']} against {best['unjudged']}), which may understate it.")
    examples = locals().get("examples_note") or {}
    return {"parameter": parameter, "field": field, "rows": rows, "best": best, "current": baseline, "examples": examples,
            "summary": judged_note + " ".join(note_parts)}


def public(result: dict) -> dict:
    """The experiment without the variant settings, for the chat and the page."""
    strip = lambda r: {k: v for k, v in r.items() if not k.startswith("_")}
    return {**result, "rows": [strip(r) for r in result["rows"]], "best": strip(result["best"]),
            "current": strip(result["current"]) if result.get("current") else None}
