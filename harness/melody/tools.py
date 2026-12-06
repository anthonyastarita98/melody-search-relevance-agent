"""The one tool registry. The chat model, the MCP server, and the UI all call these.

Each tool returns a dict with a short `summary`. The chat shows that summary as the
activity line, so the user always sees what happened without a wall of JSON.
Long material (tables, judgments, file contents) stays in the result for the model
or the Performance page, not in the chat transcript.
"""

from __future__ import annotations

from collections import Counter
import json
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from melody.cluster import (
    _may_call_cluster,
    cluster_stats,
    configured,
    index_mapping,
    install_ingest_pipeline,
    read_mapping,
    read_settings,
    search,
    search_body,
    setup_strategy_index,
    strategy_index_name,
    strategy_pipeline_name,
)
from melody.example import load_example
from melody.lanes import LANES, classify_query
from melody.rank import _index, ndcg_at, score_products
from melody.schema import describe_change, normalize_schema, rebuild_needed
from melody.store import (
    strategy_label,
    SLOTS,
    add_category,
    add_run,
    answer_question,
    client_files,
    delete_category,
    delete_strategy,
    documentation_sections,
    expand_query,
    strategy_expander,
    facet_fields,
    get_use_case,
    import_strategy_library,
    judgment_map,
    library_checkout,
    list_artifacts,
    list_categories,
    list_runs,
    load,
    open_questions,
    publish_all_strategies,
    publish_strategy_library,
    refresh_strategy_library,
    save_artifact,
    save_categories,
    save_doc_section,
    get_document_schema,
    save_document_schema,
    set_strategy_stale,
    save_judgment,
    save_strategy,
    save_strategy_ingest,
    save_use_case,
    spend_today,
    strategies,
    strategy_by_id,
    strategy_ingest,
    strategy_readme,
    write_performance_csv,
    write_strategy_folder,
)
from melody.text import plain_text

Handler = Callable[[dict], Awaitable[dict]]


class ToolError(ValueError):
    """A problem the user can fix. The message goes to the chat as-is."""


# ---------------------------------------------------------------- helpers

def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _match(name: str, label: str = "search strategy") -> dict:
    """Find one strategy by number (#3 or 3), name, or id. Refuses to guess when several match."""
    needle = (name or "").strip().casefold()
    if not needle:
        raise ToolError(f"Name the {label}. Saved strategies: {', '.join(strategy_label(s) for s in strategies())}.")
    rows = strategies()
    labelled = re.match(r"#(\d+)\s+\S", needle)
    if labelled:
        # A full label such as "#3 Stemming analyzer on title": the number decides.
        needle = labelled.group(1)
    if re.fullmatch(r"#?\d+", needle):
        number = int(needle.lstrip("#"))
        found = [r for r in rows if r.get("number") == number]
        if not found:
            raise ToolError(f"No {label} numbered #{number}. Saved strategies: {', '.join(strategy_label(r) for r in rows)}.")
        return found[0]
    exact = [r for r in rows if r["name"].casefold() == needle or r["id"].casefold() == needle]
    partial = [r for r in rows if needle in r["name"].casefold() or needle in r["id"].casefold()]
    chosen = exact or partial
    if not chosen:
        raise ToolError(f"No {label} named {name}. Saved strategies: {', '.join(strategy_label(r) for r in rows)}.")
    if len(chosen) > 1:
        raise ToolError(f"{name} matches more than one {label}: {', '.join(strategy_label(r) for r in chosen)}.")
    return chosen[0]


_RANK_CACHE: dict[str, dict] = {}
_BY_ID: dict[int, dict] = {}
RANK_CACHE_STRATEGIES = 24  # Rankings for this many strategy settings stay in memory.


def _fingerprint(strategy: dict) -> str:
    """Everything that changes a ranking. Grades are not part of it, so grading never reruns a search."""
    weights, exact, title = _ranking(strategy)
    return json.dumps({
        "weights": weights, "exact": sorted(exact), "title": title, "analysis": _analysis(strategy),
        "catalog": catalog_version(strategy), "vector": vector_settings(strategy) if vector_weight(strategy) else 0,
        "rewrite": __import__("melody.rewrite", fromlist=["cache_key"]).cache_key() if uses_rewrite(strategy) else "",
    }, sort_keys=True, default=str)


def describe_strategy(strategy: dict) -> str:
    """What a strategy does, in plain words, from its full settings (not from how it was made)."""
    schema = get_document_schema()
    known = set(schema["text"]) | {r.get("field") for r in strategy.get("enrich") or []}
    weights = {f: float(w) for f, w in (strategy.get("field_weights") or {}).items() if isinstance(w, (int, float)) and w}
    searched = [f for f in weights if f in known]
    missing = [f for f in weights if f not in known]
    parts = []
    if searched:
        same = len({weights[f] for f in searched}) == 1
        listed = searched[0] if len(searched) == 1 else ", ".join(searched[:-1]) + " and " + searched[-1]
        parts.append("Searches " + listed + (" equally" if same and len(searched) > 1 else " (" + ", ".join(f"{f} counts {weights[f]:g}x" for f in searched) + ")") + ".")
    if missing:
        parts.append(f"Weights {', '.join(missing)}, which this dataset does not have, so those weights do nothing.")
    analysis = _analysis(strategy)
    stemmed = [f for f, o in analysis.items() if "stem" in o]
    fuzzy = [f for f, o in analysis.items() if "fuzzy" in o]
    if stemmed:
        parts.append(f"Matches plurals and singulars in {', '.join(stemmed)}.")
    if fuzzy:
        parts.append(f"Forgives one-letter typos in {', '.join(fuzzy)} for words of 5 or more letters.")
    exact = strategy.get("exact_fields") or []
    if exact:
        parts.append(f"Boosts a document when its whole {', '.join(exact)} value is in the search.")
    code = (strategy.get("client_expand") or "").strip()
    if code and code not in ('return text or ""', "return text"):
        parts.append(strategy.get("client_note") or "Client code changes the search text before it is sent; the Architecture tab shows how.")
    if uses_rewrite(strategy):
        parts.append("An LLM adds the words relevant documents would likely use to each search.")
    if vector_weight(strategy):
        v = vector_settings(strategy)
        blend = "fused by rank (RRF)" if v["fusion"] == "rrf" else f"at {round(v['weight'] * 100)}% of the score"
        parts.append(f"Blends in vector search (meaning, not words) {blend}, embedding {' + '.join(v['fields'])} with {v['model']}, top {v['k']} by meaning.")
    for rule in strategy.get("enrich") or []:
        if rule.get("method") == "llm_terms":
            parts.append(f"Adds LLM-written everyday search terms to each document ({rule.get('field')}).")
        else:
            parts.append(f"Fills an empty {rule.get('field')} from {rule.get('from')} before indexing.")
    return " ".join(parts)


def vector_weight(strategy: dict) -> float:
    """How much the vector leg counts in this strategy's score, 0 to 1. 0 is words only, 1 is vector search alone."""
    try:
        return max(0.0, min(1.0, float(strategy.get("vector_weight") or 0)))
    except (TypeError, ValueError):
        return 0.0


def uses_rewrite(strategy: dict) -> bool:
    """True when an LLM adds likely document words to each search before it runs."""
    return bool(strategy.get("llm_rewrite"))


def _with_rewrite(strategy: dict, query: str, text: str) -> str:
    """The search text after LLM rewriting: the client code's text plus the words the LLM added to the searcher's query."""
    if not uses_rewrite(strategy):
        return text
    from melody.rewrite import expansion

    extra = expansion(query)
    return f"{text} {extra}".strip() if extra else text


VECTOR_DEFAULTS = {"k": 50, "fusion": "linear"}


def vector_settings(strategy: dict) -> dict:
    """Every choice the vector leg makes for a strategy, with the defaults filled in. Each one is the user's to set:
    the fields embedded, the model, how many documents the leg returns (k), how the legs are fused, and the weight."""
    from melody import vectors

    schema = get_document_schema()
    title = schema.get("title") or "title"
    default_fields = [title] + [f for f in schema.get("text") or [] if f != title]
    known = set(schema.get("text") or []) | {r.get("field") for r in strategy.get("enrich") or []}
    fields = [f for f in strategy.get("vector_fields") or [] if f in known] or default_fields
    fusion = strategy.get("vector_fusion") if strategy.get("vector_fusion") in ("linear", "rrf") else VECTOR_DEFAULTS["fusion"]
    try:
        k = max(5, min(200, int(strategy.get("vector_k") or VECTOR_DEFAULTS["k"])))
    except (TypeError, ValueError):
        k = VECTOR_DEFAULTS["k"]
    model = strategy.get("vector_model") or vectors.MODEL_NAME
    return {"weight": vector_weight(strategy), "fields": fields, "k": k, "fusion": fusion, "model": model,
            "defaults_used": [name for name, key in (("fields", "vector_fields"), ("k", "vector_k"), ("fusion", "vector_fusion"), ("model", "vector_model")) if not strategy.get(key)]}


def _vector_leg(strategy: dict, text: str) -> dict[str, float] | None:
    weight = vector_weight(strategy)
    if not weight:
        return None
    from melody import vectors

    if not vectors.available():
        return None
    v = vector_settings(strategy)
    return vectors.nearest(text, strategy_products(strategy), get_document_schema(), v["k"], v["fields"], v["model"])


def ranked_ids(strategy: dict, text: str, key: str | None = None) -> list[tuple[str, float]]:
    """The whole ranking for one search text under one strategy, as (id, score). Cached by the strategy's settings."""
    key = key or _fingerprint(strategy)
    bucket = _RANK_CACHE.get(key)
    if bucket is None:
        if len(_RANK_CACHE) >= RANK_CACHE_STRATEGIES:
            _RANK_CACHE.pop(next(iter(_RANK_CACHE)))
        weights, exact, title = _ranking(strategy)
        products = strategy_products(strategy)
        bucket = {"stats": _index(products, weights, _analysis(strategy))[1], "rankings": {}}
        _RANK_CACHE[key] = bucket
    rankings = bucket["rankings"]
    if text not in rankings:
        weights, exact, title = _ranking(strategy)
        from melody.rank import ranked_indices

        products = strategy_products(strategy)
        vset = vector_settings(strategy) if vector_weight(strategy) else {"fusion": "linear", "k": 50}
        order = ranked_indices(text, products, weights, exact, bucket["stats"], title, _analysis(strategy),
                               vector=_vector_leg(strategy, text), vector_weight=vector_weight(strategy),
                               fusion=vset["fusion"], window=vset["k"])
        rankings[text] = [(str(products[i]["id"]), score) for i, score in order]
        bucket["products"] = None
    return rankings[text]


def ranked_rows(strategy: dict, text: str, limit: int | None = None) -> list[dict]:
    """Ranked documents with their fields, score, and rank, rebuilt from the cached ranking."""
    products = strategy_products(strategy)
    by_id = _BY_ID.get(id(products))
    if by_id is None:
        _BY_ID.clear()
        by_id = _BY_ID[id(products)] = {str(p["id"]): p for p in products}
    rows = []
    for rank, (doc, score) in enumerate(ranked_ids(strategy, text)[:limit] if limit else ranked_ids(strategy, text), start=1):
        rows.append({**by_id[doc], "score": score, "rank": rank})
    return rows


ROUTE_MARK = "\x00route\x00"  # A search text routed by client code: ROUTE_MARK + strategy id + ROUTE_MARK + text.


def routed(text: str) -> tuple[str, str]:
    """(strategy id, text) for a routed search text, or ("", text)."""
    if text.startswith(ROUTE_MARK):
        sid, _, rest = text[len(ROUTE_MARK):].partition(ROUTE_MARK)
        return sid, rest
    return "", text


def _ranker(strategy: dict):
    """For nDCG: only ids and ranks, which is all the score reads. A routed query is ranked by the strategy it was routed to."""
    key = _fingerprint(strategy)  # once per strategy, not once per query
    keys: dict[str, str] = {}
    pending = {"prefetch": bool(vector_weight(strategy))}

    def rank(text: str) -> list[dict]:
        if pending["prefetch"]:
            # Embed every judged search for this strategy in one batch before the first one is ranked.
            pending["prefetch"] = False
            from melody import vectors

            if vectors.available():
                texts = [routed(i.get("search_query") or i["query"])[1] for i in _queries_through_api(strategy["id"], strategy)]
                vectors.prefetch(texts + [routed(text)[1]], vector_settings(strategy)["model"])
        sid, plain = routed(text)
        target, target_key = strategy, key
        if sid and sid != strategy["id"]:
            target = strategy_by_id(sid)
            target_key = keys.setdefault(sid, _fingerprint(target))
        return [{"id": doc, "rank": n} for n, (doc, _score) in enumerate(ranked_ids(target, plain, target_key), start=1)]

    return rank


def _route_target(name: str) -> str:
    """A strategy id from what client code names: "#2", "2", an id, or a name. Empty when it names nothing."""
    if not name:
        return ""
    try:
        return _match(name.lstrip("#") if name.startswith("#") and name[1:].isdigit() else name)["id"]
    except ToolError:
        return ""


def strategy_products(strategy: dict) -> list[dict]:
    """The documents one strategy searches. Enrichment, when a strategy has it, fills fields before indexing."""
    from melody.enrich import enriched_products

    return enriched_products(strategy)


def catalog_version(strategy: dict) -> str:
    from melody.enrich import enrichment_key

    return enrichment_key(strategy)


def _queries_for(categories: list[dict] | None = None) -> list[dict]:
    relevant = {item["query"]: item.get("relevant_ids") or [] for item in load_example()["queries"]}
    # Some datasets ship graded labels (grade 2 or 3). They count as human grades; your own grades win.
    shipped = {item["query"]: item.get("grades") or {} for item in load_example()["queries"]}
    saved = judgment_map()
    # Your own judgment list files (strategy library judgments/ or the judgment list checkout) count as human grades.
    from melody.imports import read_judgments

    yours = read_judgments()["grades"]
    rows = []
    for category in categories if categories is not None else list_categories():
        for query in category.get("queries") or []:
            extra = saved.get(query) or {}
            ids = [str(item) for item in relevant.get(query, [])]
            for doc_id in extra.get("relevant_ids") or []:
                if str(doc_id) not in ids:
                    ids.append(str(doc_id))
            grades = {str(k): int(v) for k, v in shipped.get(query, {}).items()}
            sources = {str(k): "human" for k in shipped.get(query, {})}
            extra_sources = {str(k): str(v) for k, v in (extra.get("sources") or {}).items()}
            extra_grades = {str(k): int(v) for k, v in (extra.get("grades") or {}).items()}
            # Order of precedence: dataset labels, then the LLM judge, then your files, then grades you gave in Melody.
            for doc, grade in extra_grades.items():
                if extra_sources.get(doc, "llm") == "llm":
                    grades[doc], sources[doc] = grade, "llm"
            for doc, grade in (yours.get(query) or {}).items():
                grades[doc], sources[doc] = int(grade), "human"
            for doc, grade in extra_grades.items():
                if extra_sources.get(doc, "llm") != "llm":
                    grades[doc], sources[doc] = grade, extra_sources[doc]
            rows.append({"query": query, "category": category["name"], "relevant_ids": ids, "grades": grades, "sources": sources})
    return rows


def _queries_through_api(strategy_id: str, strategy: dict | None = None) -> list[dict]:
    """The judged queries as this strategy sends them. strategy overrides the saved settings (an experiment's variant)."""
    expand = strategy_expander(strategy_id)  # look the expander up once, not once per query
    saved = strategy or (strategy_by_id(strategy_id) if any(s["id"] == strategy_id for s in strategies()) else None)
    if expand is None:
        # No strategy library file: run the client code saved on the strategy, so it still counts in the score.
        from melody.store import saved_expander

        try:
            expand = saved_expander((saved or {}).get("client_expand") or "")
        except Exception:
            expand = None
    rows = []
    for item in _queries_for():
        row = dict(item)
        expanded, route = item["query"], ""
        if expand is not None:
            try:
                from melody.store import split_route

                expanded, route = split_route(expand(item["query"]), item["query"])
            except Exception:
                expanded, route = item["query"], ""
        target = _route_target(route) if route else ""
        # Rewriting belongs to the strategy that runs the search: a search routed elsewhere follows that strategy.
        owner = strategy_by_id(target) if target and target != strategy_id else saved
        if owner is not None:
            expanded = _with_rewrite(owner, item["query"], expanded)
        if target and target != strategy_id:
            row["search_query"] = ROUTE_MARK + target + ROUTE_MARK + expanded
            row["routed_to"] = target
        elif expanded != item["query"]:
            row["search_query"] = expanded
        rows.append(row)
    return rows


def _category_summary(report: dict, categories: list[dict]) -> list[dict]:
    buckets: dict[str, dict] = {
        c["name"]: {"queries": 0, "ndcg": 0.0, "points": 0.0, "available": 0.0, "sources": {"human": 0, "llm": 0, "confirmed": 0, "unjudged": 0}}
        for c in categories
    }
    for row in report["rows"]:
        bucket = buckets.setdefault(row.get("category") or "unlabeled", {"queries": 0, "ndcg": 0.0, "points": 0.0, "available": 0.0, "sources": {"human": 0, "llm": 0, "confirmed": 0, "unjudged": 0}})
        bucket["queries"] += 1
        bucket["ndcg"] += row["ndcg_exact"]
        bucket["points"] += row["points"]
        bucket["available"] += row["available"]
        for key, value in (row.get("sources") or {}).items():
            bucket["sources"][key] = bucket["sources"].get(key, 0) + value
    summary = []
    for name, bucket in buckets.items():
        count = bucket["queries"]
        summary.append({
            "category": name,
            "ndcg": round(bucket["ndcg"] / count, 3) if count else 0,
            "queries": count,
            "points": round(bucket["points"], 2),
            "available": round(bucket["available"], 2),
            "sources": bucket["sources"],
        })
    summary.sort(key=lambda item: (item["ndcg"], item["points"] / item["available"] if item["available"] else 0), reverse=True)
    return summary


def _display(row: dict, title: str = "title", facets: tuple = ()) -> dict:
    return {
        "id": row.get("id"),
        "rank": row.get("rank"),
        "score": row.get("score"),
        "title": plain_text(row.get(title, ""), 160),
        "facets": {field: plain_text(row.get(field, "")) or "none" for field in facets},
    }


def _client_code_effect(before: dict, after: dict) -> dict:
    """How many judged queries reach search with different words after the new client code. Zero means it cannot move the score."""
    from melody.rank import tokens
    from melody.store import run_route

    queries = [q for c in list_categories() for q in c.get("queries") or []]
    changed = []
    routes: dict[str, int] = {}
    for query in queries:
        try:
            # Compare with the searcher's own words, not the previous code: what matters is whether this code changes anything.
            new, route = run_route(after.get("client_expand") or "", query)
        except Exception as exc:
            return {"changed": None, "summary": f"The client code failed on '{query}': {exc}."}
        if route:
            target = _route_target(route)
            label = strategy_label(strategy_by_id(target)) if target else f"unknown strategy '{route}'"
            routes[label] = routes.get(label, 0) + 1
        if tokens(query) != tokens(new) or route:
            changed.append({"query": query, "sent": new, "route": route})
    if not changed:
        note = f"It changes the search words of none of the {len(queries)} judged queries, so it cannot move the score. The search already lowercases text and drops common stopwords."
    else:
        note = f"It changes {len(changed)} of {len(queries)} judged queries, for example '{changed[0]['query']}' becomes '{changed[0]['sent']}'."
    if routes:
        note += " Routes: " + ", ".join(f"{n} queries to {label}" for label, n in routes.items()) + "."
    return {"changed": len(changed), "queries": len(queries), "examples": changed[:3], "routes": routes, "summary": note}


def _strategy_changes(before: dict | None, after: dict) -> list[str]:
    """What the measured score can see changing between two strategies: weights, exact fields, analyzers, client code."""
    if before is None:
        return []
    out = []
    bw, aw = before.get("field_weights") or {}, after.get("field_weights") or {}
    for field in sorted(set(bw) | set(aw)):
        if float(bw.get(field, 0) or 0) != float(aw.get(field, 0) or 0):
            out.append(f"{field} weight {bw.get(field, 0)} to {aw.get(field, 0)}")
    be, ae = set(before.get("exact_fields") or []), set(after.get("exact_fields") or [])
    if be != ae:
        out.append(f"exact-match fields {', '.join(sorted(be)) or 'none'} to {', '.join(sorted(ae)) or 'none'}")
    ba, aa = _analysis(before), _analysis(after)
    if ba != aa:
        out.append("analyzer " + (", ".join(f"{f}: {'+'.join(o)}" for f, o in aa.items()) or "none") + f" (was {', '.join(f'{f}: {chr(43).join(o)}' for f, o in ba.items()) or 'none'})")
    from melody.enrich import rules as enrich_rules

    if enrich_rules(before) != enrich_rules(after):
        out.append("enrichment " + (", ".join(f"{r['field']} from {r['from']} by {r['method'].replace('_', ' ')}" for r in enrich_rules(after)) or "none"))
    if vector_weight(before) != vector_weight(after):
        out.append(f"vector search weight {vector_weight(before)} to {vector_weight(after)} (hybrid: words and meaning blended)")
    if vector_weight(after):
        vb, va = vector_settings(before), vector_settings(after)
        for key, label in (("fields", "vector fields"), ("k", "vector k"), ("fusion", "fusion"), ("model", "embedding model")):
            if vector_weight(before) and vb[key] != va[key]:
                out.append(f"{label} {vb[key]} to {va[key]}")
    if uses_rewrite(before) != uses_rewrite(after):
        out.append("LLM query rewriting " + ("on" if uses_rewrite(after) else "off"))
    plain = {"", 'return text or ""', "return text"}
    if (before.get("client_expand") or "").strip() not in plain or (after.get("client_expand") or "").strip() not in plain:
        if (before.get("client_expand") or "").strip() != (after.get("client_expand") or "").strip():
            out.append("client code changed")
    return out


def _analysis(strategy: dict) -> dict[str, list[str]]:
    """Per-field analyzer options the local measure applies, for example {"title": ["stem"]}. Unknown options are dropped."""
    from melody.rank import ANALYSIS_OPTIONS

    out = {}
    for field, options in (strategy.get("analysis") or {}).items():
        kept = [o for o in (options or []) if o in ANALYSIS_OPTIONS]
        if kept:
            out[str(field)] = kept
    return out


def _ranking(strategy: dict) -> tuple[dict, list, str]:
    """Weights, exact-match fields, and title field for one strategy. The title and default facets come from the document schema."""
    schema = get_document_schema()
    exact = strategy.get("exact_fields")
    if exact is None:
        exact = schema["facets"]
    return strategy["field_weights"], exact, schema["title"]


# ---------------------------------------------------------------- measurement

_PERF_CACHE: dict = {"key": None, "rows": None, "at": 0.0}
PERF_CACHE_SECONDS = 30.0
# Above this share of unjudged results in the top 10, unjudged results count as not relevant and the score is not reliable.
JUDGING_WARN_SHARE = 0.25


def judging_gap(sources: dict) -> dict:
    """How many top-10 results have no grade, and the warning to show when that is too many."""
    judged_total = sum(int(v) for v in (sources or {}).values())
    unjudged = int((sources or {}).get("unjudged", 0))
    share = round(unjudged / judged_total, 3) if judged_total else 0.0
    warning = ""
    if share >= JUDGING_WARN_SHARE:
        warning = (f"{unjudged} of {judged_total} results in the top 10 have no grade, so they count as not relevant "
                   f"and pull the score down. Run the LLM judge to grade them before trusting this score.")
    return {"unjudged": unjudged, "results": judged_total, "unjudged_share": share, "warning": warning}


def performance_rows() -> list[dict]:
    """The Performance table. Cached until the workspace file changes, so reloads and chat context are instant."""
    import copy
    import time

    from melody.store import workspace_file

    path = workspace_file()
    try:
        key = (str(path), path.stat().st_mtime_ns)
    except OSError:
        key = (str(path), 0)
    fresh = time.monotonic() - _PERF_CACHE["at"] < PERF_CACHE_SECONDS
    if _PERF_CACHE["key"] == key and _PERF_CACHE["rows"] is not None and fresh:
        return copy.deepcopy(_PERF_CACHE["rows"])
    rows = _performance_rows()
    _PERF_CACHE.update(key=key, rows=copy.deepcopy(rows), at=time.monotonic())
    return rows


def _performance_rows() -> list[dict]:
    products = load_example()["products"]
    categories = list_categories()
    rows = []
    for strategy in strategies():
        weights, exact, title = _ranking(strategy)
        report = ndcg_at(_queries_through_api(strategy["id"]), products, weights, exact, k=10, title_field=title, analysis=_analysis(strategy), ranker=_ranker(strategy))
        rows.append({
            "id": strategy["id"],
            "stale": bool(strategy.get("stale")),
            "number": strategy.get("number"),
            "label": strategy_label(strategy),
            "name": strategy["name"],
            "summary": strategy.get("summary", ""),
            "what_it_does": describe_strategy(strategy),
            "ndcg": report["ndcg"],
            "points": round(report["points"], 2),
            "available": round(report["available"], 2),
            "counts": report["counts"],
            "sources": report["sources"],
            **judging_gap(report["sources"]),
            "queries": report["queries"],
            "categories": _category_summary(report, categories),
        })
    rows.sort(key=lambda row: (-float(row["ndcg"]), row["name"].casefold()))
    for index, row in enumerate(rows):
        row["overall_best"] = index == 0
    return rows


def performance_csv(strategy_id: str) -> tuple[str, str]:
    """One row per judged query for one strategy: its score, where the first relevant result sits, and the top 10 with grades."""
    import csv
    import io

    from melody.rank import _grades, _sources

    strategy = _match(strategy_id)
    products = load_example()["products"]
    weights, exact, title = _ranking(strategy)
    queries = _queries_through_api(strategy["id"])
    report = ndcg_at(queries, products, weights, exact, k=10, title_field=title, analysis=_analysis(strategy), ranker=_ranker(strategy))
    by_query = {q["query"]: q for q in queries}
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["strategy", "category", "query", "ndcg_at_10", "first_relevant_rank", "grade_3", "grade_2", "grade_1", "unjudged",
                     *[f"rank_{n}" for n in range(1, 11)]])
    for row in report["rows"]:
        item = by_query.get(row["query"]) or {}
        grades, sources = _grades(item), _sources(item)
        sid, text = routed(item.get("search_query") or row["query"])
        top = ranked_rows(strategy_by_id(sid) if sid else strategy, text, 10)
        cells = []
        for hit in top:
            doc = str(hit["id"])
            grade = grades.get(doc)
            mark = f"{grade} ({sources.get(doc, 'human')})" if grade is not None else "unjudged"
            cells.append(f"{plain_text(hit.get(title, ''), 120)} [{doc}] grade {mark}")
        counts = {g: sum(1 for hit in top if grades.get(str(hit["id"])) == g) for g in (3, 2, 1)}
        unjudged = sum(1 for hit in top if str(hit["id"]) not in grades)
        writer.writerow([strategy_label(strategy), row["category"], row["query"], row["ndcg"], row["relevant_rank"] or "",
                         counts[3], counts[2], counts[1], unjudged, *cells])
    name = re.sub(r"[^a-z0-9]+", "-", strategy_label(strategy).lower()).strip("-") or "strategy"
    return out.getvalue(), f"melody-performance-{name}.csv"


def measure_strategy(strategy: dict) -> dict:
    products = load_example()["products"]
    queries = _queries_through_api(strategy["id"])
    started = time.perf_counter()
    weights, exact, title = _ranking(strategy)
    report = ndcg_at(queries, products, weights, exact, k=10, title_field=title, analysis=_analysis(strategy), ranker=_ranker(strategy))
    latency_ms = round((time.perf_counter() - started) * 1000, 1)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    performance_file = write_performance_csv(strategy, report, run_id)
    set_strategy_stale(strategy["id"], False)
    return add_run({
        "id": run_id,
        "performance_file": performance_file,
        "strategy_id": strategy["id"],
        "strategy_name": strategy["name"],
        "created": _now(),
        "ndcg": report["ndcg"],
        "queries": report["queries"],
        "sources": report["sources"],
        "by_category": _category_summary(report, list_categories()),
        "latency_ms": latency_ms,
        "note": "",
    })


# ---------------------------------------------------------------- tool implementations

async def t_get_use_case(args: dict) -> dict:
    use_case = get_use_case()
    return {"use_case": use_case, "summary": "Read the saved use case."}


async def t_save_use_case(args: dict) -> dict:
    fields = args.get("fields") or {}
    if not isinstance(fields, dict) or not fields:
        raise ToolError("Give the use-case fields to change.")
    saved = save_use_case({**get_use_case(), **fields})
    return {"use_case": saved, "summary": "Saved the use case."}


async def t_list_categories(args: dict) -> dict:
    saved = list_categories()
    known = {lane["name"]: lane["change"] for lane in LANES}
    for item in saved:
        item.setdefault("change", known.get(item["name"], ""))
    return {"categories": saved, "summary": f"{len(saved)} query categories."}


async def _check_new_queries(queries: list[str], category: str) -> dict:
    if not queries:
        return {"kept": [], "dropped": [], "no_match": []}
    from melody.judge import check_new_queries

    return await check_new_queries(queries, category)


def _dropped_note(check: dict) -> str:
    names = ", ".join(f"'{q}'" for q in check["dropped"][:6])
    return names + ("…" if len(check["dropped"]) > 6 else "")


async def t_update_categories(args: dict) -> dict:
    action = args.get("action") or ""
    if action == "infer":
        from melody.infer import infer_categories

        try:
            return await infer_categories()
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
    if action == "audit":
        from melody.judge import audit_queries

        scope = (args.get("name") or "").strip()
        result = await audit_queries(scope)
        if result["dropped"]:
            gone = set(result["dropped"])
            rows = [dict(c, queries=[q for q in c.get("queries") or [] if q not in gone]) for c in list_categories()]
            save_categories([r for r in rows if r["queries"]])
        checked = len(result["kept"]) + len(result["dropped"])
        note = f"Checked {checked} queries{' in ' + scope if scope else ''}: the judge read each one's labeled documents and best candidates."
        note += f" Removed {len(result['dropped'])} the collection cannot answer: {_dropped_note(result)}." if result["dropped"] else " Every query has a relevant document."
        return {"summary": note, "removed": result["dropped"], "kept": len(result["kept"])}
    if action == "move":
        name = (args.get("name") or "").strip()
        wanted = [str(q).strip() for q in (args.get("queries") or []) if str(q).strip()]
        if not name or not wanted:
            raise ToolError("Name the category and the existing queries to move into it.")
        rows = [dict(c, queries=list(c.get("queries") or [])) for c in list_categories()]
        known = {q.casefold(): q for c in rows for q in c["queries"]}
        moving = [known[q.casefold()] for q in wanted if q.casefold() in known]
        missing = [q for q in wanted if q.casefold() not in known]
        if not moving:
            raise ToolError("None of those queries exist. Use the exact query texts from the category list.")
        for row in rows:
            row["queries"] = [q for q in row["queries"] if q not in moving]
        target = next((r for r in rows if r["name"].casefold() == name.casefold()), None)
        if target is None:
            target = {"name": name, "queries": [], "change": args.get("change") or ""}
            rows.append(target)
        target["queries"] += moving
        emptied = [r["name"] for r in rows if not r["queries"] and r is not target]
        rows = [r for r in rows if r["queries"] or r is target]
        save_categories(rows)
        note = f"Moved {len(moving)} queries into {target['name']} ({len(target['queries'])} now)."
        if emptied:
            note += f" Removed {', '.join(emptied)}, which became empty."
        if missing:
            note += f" Not found: {', '.join(missing[:5])}."
        return {"summary": note, "moved": moving, "missing": missing}
    if action == "add":
        name = (args.get("name") or "").strip()
        if not name:
            raise ToolError("Name the category to add.")
        queries = args.get("queries") or []
        if isinstance(queries, str):
            queries = [q.strip() for q in queries.split(";") if q.strip()]
        known = {q.casefold() for c in list_categories() for q in c.get("queries") or []}
        fresh = [q for q in queries if q.casefold() not in known]
        if not fresh:
            raise ToolError("Those searches are already in a category. Use move to put them in this one.")
        check = await _check_new_queries(fresh, name)
        if not check["kept"]:
            raise ToolError(f"Added nothing: none of {len(fresh)} proposed searches has a relevant document in the collection ({_dropped_note(check)}). Pick searches the documents can answer; search the documents first.")
        add_category(name, check["kept"], args.get("change") or "")
        note = f"Added category {name} with {len(check['kept'])} searches. The judge graded their top results, and each has at least one relevant document."
        if check["dropped"]:
            note += f" Left out {len(check['dropped'])} with no relevant document: {_dropped_note(check)}."
        return {"summary": note, "kept": check["kept"], "dropped": check["dropped"]}
    if action == "delete":
        name = (args.get("name") or "").strip()
        if not name:
            raise ToolError("Name the category to delete.")
        delete_category(name)
        return {"summary": f"Deleted category {name}."}
    if action == "replace":
        rows = args.get("categories") or []
        if not isinstance(rows, list) or not rows:
            raise ToolError("Give the full list of categories.")
        before = {q for c in list_categories() for q in c.get("queries") or []}
        proposed = [str(q) for r in rows for q in (r.get("queries") or []) if str(q) not in before]
        check = await _check_new_queries(proposed, "") if proposed else {"kept": [], "dropped": [], "no_match": []}
        if check["dropped"]:
            rows = [dict(r, queries=[q for q in r.get("queries") or [] if q not in check["dropped"]]) for r in rows]
            rows = [r for r in rows if r["queries"]]
        save_categories(rows)
        after = {q for c in list_categories() for q in c.get("queries") or []}
        dropped, added = sorted(before - after), sorted(after - before)
        note = f"Saved {len(rows)} categories with {len(after)} queries. Grades follow the query text, so every kept query keeps its grades."
        if dropped:
            note += f" Left out {len(dropped)} queries: {', '.join(dropped[:5])}{'…' if len(dropped) > 5 else ''}."
        if added:
            note += f" {len(added)} new queries were graded by the judge, and each has a relevant document."
        if check["dropped"]:
            note += f" Did not add {len(check['dropped'])} new queries with no relevant document: {_dropped_note(check)}."
        return {"summary": note, "dropped": dropped, "added": added, "rejected": check["dropped"]}
    raise ToolError("Use action add, delete, or replace.")


async def t_list_strategies(args: dict) -> dict:
    rows = [{"id": s["id"], "number": s.get("number"), "label": strategy_label(s), "name": s["name"], "index": s.get("index") or "", "summary": s.get("summary") or ""} for s in strategies()]
    return {"strategies": rows, "summary": f"{len(rows)} saved strategies."}


async def t_experiment(args: dict) -> dict:
    from melody.experiments import _label, public, run_experiment

    base = _match(args.get("name") or args.get("strategy_id") or "")
    parameter = args.get("parameter") or ""
    judge = {True: "run", "true": "run", "run": "run", "estimate": "estimate"}.get(args.get("judge"), "")
    result = await run_experiment(base, parameter, args.get("values") or None, (args.get("field") or "").strip(), args.get("fixed") or None, judge)
    if "estimate" in result:
        return result
    out = public(result)
    from melody.store import load, save

    data = load()
    data["experiments"] = ([{"at": _now(), "strategy": strategy_label(base), **{k: out[k] for k in ("parameter", "field", "summary")},
                             "rows": [{k: r[k] for k in ("label", "ndcg", "unjudged", "current")} for r in out["rows"]],
                             "examples": out.get("examples") or {}}]
                           + (data.get("experiments") or []))[:10]
    save(data)
    from melody.agent import auto_accept_suggestions

    if not args.get("save_best") and not result["best"].get("current"):
        out["next"] = ("Auto-accept is on: save the winner (run this experiment again with save_best) if its lead holds, and explain why."
                       if auto_accept_suggestions() else
                       "Put the winner to the user with suggest_change: the suggestion is to save it as a new strategy (accept_message asks to rerun this experiment with save_best), the experiment option narrows the values or judges the winner first, and why names the biggest loss and the unjudged difference.")
    if args.get("save_best") in (True, "true", "yes", 1):
        best = result["best"]
        if best.get("current"):
            out["summary"] += " The current setting is already the best, so nothing was saved."
            return out
        fork = {k: v for k, v in best["_variant"].items() if k not in ("number", "index", "stale", "created")}
        fork["id"] = "strategy-" + datetime.now(timezone.utc).strftime("%H%M%S%f")[:12]
        change = f"{parameter.replace('_', ' ')}{' on ' + result['field'] if result['field'] else ''} {_label(parameter, best['value'], result['field'])}"
        fork["name"] = (args.get("new_name") or f"{change[:1].upper() + change[1:]} (from #{base.get('number')})").strip()[:48]
        fork["summary"] = f"A copy of {strategy_label(base)}: {change}, the best value in an experiment."
        fork["created"] = _now()
        saved = save_strategy(fork)
        run = measure_strategy(saved)
        out["saved"] = {"id": saved["id"], "label": strategy_label(saved), "ndcg": run["ndcg"]}
        out["summary"] += f" Saved the winner as {strategy_label(saved)} and measured it at {run['ndcg']}."
    return out


async def t_read_strategy(args: dict) -> dict:
    if not (args.get("name") or args.get("strategy_id")):
        return await t_list_strategies(args)
    row = _match(args.get("name") or args.get("strategy_id") or "")
    files = client_files(row["id"])
    return {
        "id": row["id"],
        "name": row["name"],
        "index": row.get("index") or "",
        "description": row.get("summary") or "",
        "field_weights": row.get("field_weights") or {},
        "exact_fields": row.get("exact_fields") or [],
        "ingest": strategy_ingest(row)["mode"],
        "readme": strategy_readme(row["id"]),
        "files": files,
        "summary": f"Read {row['name']}: title {row.get('field_weights', {}).get('title', '?')}, brand {row.get('field_weights', {}).get('brand', '?')}, description {row.get('field_weights', {}).get('description', '?')}.",
    }


def _lane_movement(before: dict | None, after: dict, intended: list[str] | None = None) -> dict:
    """Category by category change against the previous overall best. The intended lanes come first, then the gains and losses."""
    if before is None:
        return {"compared_with": "", "intended": [], "gains": [], "losses": []}
    old = {c["category"]: c["ndcg"] for c in before["categories"]}
    moves = [
        {"category": c["category"], "before": old.get(c["category"], 0), "after": c["ndcg"], "delta": round(c["ndcg"] - old.get(c["category"], 0), 3)}
        for c in after["categories"]
        if c["queries"]
    ]
    wanted = {name.casefold() for name in (intended or [])}
    targeted = [m for m in moves if m["category"].casefold() in wanted]
    gains = sorted((m for m in moves if m["delta"] > 0), key=lambda m: -m["delta"])[:3]
    losses = sorted((m for m in moves if m["delta"] < 0), key=lambda m: m["delta"])[:3]
    return {"compared_with": before["name"], "intended": targeted, "gains": gains, "losses": losses}


async def t_create_strategy(args: dict) -> dict:
    from melody.agent import optimize

    note = (args.get("note") or "").strip()
    intake = dict(get_use_case())
    if note:
        intake["note"] = note
    ranking = performance_rows()
    previous = ranking[0] if ranking else None
    payload = await optimize(intake, load_example())
    strategy_id = "strategy-" + datetime.now(timezone.utc).strftime("%H%M%S")
    name = " ".join(str(payload.get("name") or "").split())[:48].strip(" .:-") or f"Strategy {strategy_id[-6:]}"
    strategy = save_strategy({
        "id": strategy_id,
        "name": name,
        "summary": payload.get("summary") or "",
        "field_weights": payload["field_weights"],
        "exact_fields": payload.get("exact_fields") or [],
        "elasticsearch_query": payload.get("elasticsearch_query") or {},
        "client_expand": payload.get("client_expand") or "",
        "analysis": {f: o for f, o in _analysis({"analysis": payload.get("analysis") or {}}).items() if f in get_document_schema()["text"]},
        "mapping_notes": payload.get("mapping_notes") or "",
        "lanes": payload.get("lanes") or [],
        "tradeoff": payload.get("tradeoff") or "",
        "created": _now(),
    })
    run = measure_strategy(strategy)
    after = next(r for r in performance_rows() if r["id"] == strategy["id"])
    changes = _strategy_changes(strategy_by_id(previous["id"]) if previous else None, strategy)
    intended = [lane.get("name") for lane in (payload.get("lanes") or []) if isinstance(lane, dict) and lane.get("name")]
    movement = _lane_movement(previous, after, intended)
    if previous is None:
        tail = ""
    else:
        top_gain = movement["gains"][0] if movement["gains"] else None
        top_loss = movement["losses"][0] if movement["losses"] else None
        tail = " Biggest gain: " + (f"{top_gain['category']} {top_gain['delta']:+.3f}." if top_gain else "none.")
        tail += " Biggest loss: " + (f"{top_loss['category']} {top_loss['delta']:+.3f}." if top_loss else "none.")
    return {
        "strategy": {"id": strategy["id"], "number": strategy.get("number"), "label": strategy_label(strategy), "name": strategy["name"], "summary": strategy["summary"], "field_weights": strategy["field_weights"]},
        "ndcg": run["ndcg"],
        "ndcg_before": previous["ndcg"] if previous else None,
        "intended_lanes": [lane.get("name") for lane in (payload.get("lanes") or []) if isinstance(lane, dict)],
        "tradeoff": payload.get("tradeoff") or "",
        "movement": movement,
        "judging_warning": after["warning"],
        "unjudged_share": after["unjudged_share"],
        "measured_changes": changes,
        "client_code_effect": ({"location": __import__("melody.store", fromlist=["client_code_location"]).client_code_location(strategy["id"])}
                               if (strategy.get("client_expand") or "").strip() not in ("", 'return text or ""', "return text") else None),
        "not_measured": strategy.get("mapping_notes") or "",
        "summary": f"Created {strategy_label(strategy)} at {run['ndcg']} nDCG@10" + (f", against {previous['ndcg']} for {previous['label']}." if previous else ".") + tail
        + f" What it changes, as measured: {'; '.join(changes) if changes else 'nothing that the score can see, so the score matches its starting point'}."
        + (" " + after["warning"] if after["warning"] else ""),
    }


def _copy_name(row: dict, args: dict) -> str:
    """A plain name for an unnamed copy: the original's number plus what changes."""
    change = ""
    if args.get("vector_weight") not in (None, ""):
        change = f"vector search {round(float(args['vector_weight']) * 100)}%"
    elif args.get("vector_fields"):
        change = f"vectors on {' + '.join(args['vector_fields'])}"
    elif args.get("vector_k"):
        change = f"vector k {args['vector_k']}"
    elif args.get("vector_fusion"):
        change = f"{args['vector_fusion']} fusion"
    elif args.get("vector_model"):
        change = f"model {args['vector_model']}"
    elif args.get("llm_rewrite") not in (None, ""):
        change = "LLM rewriting" if args.get("llm_rewrite") not in (False, "false", "no", 0) else "no LLM rewriting"
    elif args.get("fuzzy_field"):
        change = f"typos forgiven in {args['fuzzy_field']}"
    elif args.get("stem_field"):
        change = f"plurals matched in {args['stem_field']}"
    elif args.get("exact_field"):
        change = f"exact {args['exact_field']} boost"
    elif args.get("enrich_field"):
        change = f"{args['enrich_field']} added"
    elif args.get("field"):
        change = f"{args['field']} weight {float(args.get('weight') or 0):g}"
    elif args.get("client_expand"):
        change = "new client code"
    return f"{change[:1].upper() + change[1:]} (from #{row.get('number')})" if change else f"Copy of #{row.get('number')}"


async def t_edit_strategy(args: dict) -> dict:
    row = _match(args.get("name") or args.get("strategy_id") or "")
    updated = dict(row)
    as_new = args.get("as_new") in (True, "true", "yes", 1)
    if as_new:
        # An experiment on a copy: the original strategy keeps its settings and score.
        updated = {k: v for k, v in row.items() if k not in ("number", "index", "stale", "created")}
        updated["id"] = "strategy-" + datetime.now(timezone.utc).strftime("%H%M%S%f")[:12]
        updated["name"] = (args.get("new_name") or _copy_name(row, args)).strip()[:48]
        updated["summary"] = f"A copy of {strategy_label(row)} with one change."
        updated["created"] = _now()
    field = args.get("field") or ""
    if field:
        searchable = list(get_document_schema()["text"]) + [r.get("field") for r in (updated.get("enrich") or []) if r.get("method") == "llm_terms"]
        if field not in searchable:
            raise ToolError(f"Field weights are {', '.join(searchable)}.")
        if args.get("weight") in (None, ""):
            raise ToolError("Give the weight for that field.")
        weights = dict(updated.get("field_weights") or {})
        weights[field] = float(args["weight"])
        updated["field_weights"] = weights
        updated["stale"] = True  # a weight change needs a fresh measure, and the index keeps its old numbers
    client_effect = None
    if args.get("client_note"):
        updated["client_note"] = " ".join(str(args["client_note"]).split())[:240]
    if args.get("client_expand"):
        updated["client_expand"] = args["client_expand"]
        updated["stale"] = True
        client_effect = _client_code_effect(row, updated)
        client_effect["location"] = ""  # filled in after save, when the strategy id is final
    fuzzy_field = (args.get("fuzzy_field") or "").strip()
    if fuzzy_field:
        if fuzzy_field not in get_document_schema()["text"]:
            raise ToolError(f"Fuzzy matching works on searchable fields: {', '.join(get_document_schema()['text'])}.")
        analysis = {f: list(o) for f, o in _analysis(updated).items()}
        options = set(analysis.get(fuzzy_field, []))
        if args.get("fuzzy") in (False, "false", "no", 0):
            options.discard("fuzzy")
        else:
            options.add("fuzzy")
        analysis[fuzzy_field] = sorted(options)
        updated["analysis"] = {f: o for f, o in analysis.items() if o}
        updated["stale"] = True
    stem_field = (args.get("stem_field") or "").strip()
    if stem_field:
        if stem_field not in get_document_schema()["text"]:
            raise ToolError(f"Stemming works on searchable fields: {', '.join(get_document_schema()['text'])}.")
        analysis = {f: list(o) for f, o in _analysis(updated).items()}
        options = set(analysis.get(stem_field, []))
        if args.get("stem") in (False, "false", "no", 0):
            options.discard("stem")
        else:
            options.add("stem")
        analysis[stem_field] = sorted(options)
        updated["analysis"] = {f: o for f, o in analysis.items() if o}
        updated["stale"] = True
    exact_field = (args.get("exact_field") or "").strip()
    if exact_field:
        if exact_field not in get_document_schema()["text"]:
            raise ToolError(f"Exact match works on searchable fields: {', '.join(get_document_schema()['text'])}.")
        exact = list(updated.get("exact_fields") or [])
        if args.get("exact") in (False, "false", "no", 0):
            exact = [f for f in exact if f != exact_field]
        elif exact_field not in exact:
            exact.append(exact_field)
        updated["exact_fields"] = exact
        updated["stale"] = True
    enrich_field = (args.get("enrich_field") or "").strip()
    if enrich_field:
        from melody.enrich import METHODS

        rules = [r for r in (updated.get("enrich") or []) if r.get("field") != enrich_field]
        if args.get("enrich") not in (False, "false", "no", 0):
            source = (args.get("enrich_from") or "").strip()
            method = (args.get("enrich_method") or "known_values").strip()
            if source not in get_document_schema()["text"] or method not in METHODS:
                raise ToolError(f"Enrichment needs enrich_from (one of {', '.join(get_document_schema()['text'])}) and enrich_method ({', '.join(METHODS)}).")
            if method == "llm_terms":
                from melody.enrich import _llm_cache

                if not (_llm_cache().get(enrich_field) or {}):
                    raise ToolError(f"Preview the llm_terms enrichment for {enrich_field} with run_llm true first, so the terms exist.")
                weights = dict(updated.get("field_weights") or {})
                if not weights.get(enrich_field):
                    weights[enrich_field] = float(args.get("weight") or 1.0) if not field else weights.get(enrich_field, 1.0)
                    updated["field_weights"] = weights
            rules.append({"field": enrich_field, "from": source, "method": method})
        updated["enrich"] = rules
        updated["stale"] = True
    vector_set = args.get("vector_weight") not in (None, "")
    rewrite_note = ""
    if vector_set:
        from melody import vectors

        if not vectors.available():
            raise ToolError("Vector search can't be measured on this machine: " + vectors.unavailable_reason())
        updated["vector_weight"] = max(0.0, min(1.0, float(args["vector_weight"])))
        updated["stale"] = True
    vector_extra = {key: args.get(key) for key in ("vector_fields", "vector_k", "vector_fusion", "vector_model") if args.get(key) not in (None, "", [])}
    if vector_extra:
        from melody import vectors

        schema_fields = set(get_document_schema()["text"]) | {r.get("field") for r in updated.get("enrich") or []}
        if "vector_fields" in vector_extra:
            fields = [f for f in vector_extra["vector_fields"] if f in schema_fields]
            if not fields:
                raise ToolError(f"Vector fields come from: {', '.join(sorted(schema_fields))}.")
            updated["vector_fields"] = fields
        if "vector_k" in vector_extra:
            updated["vector_k"] = max(5, min(200, int(vector_extra["vector_k"])))
        if "vector_fusion" in vector_extra:
            if vector_extra["vector_fusion"] not in ("linear", "rrf"):
                raise ToolError("Fusion is linear (weighted, minmax) or rrf (by rank, no weight).")
            updated["vector_fusion"] = vector_extra["vector_fusion"]
        if "vector_model" in vector_extra:
            if vector_extra["vector_model"] not in vectors.models():
                raise ToolError(f"Embedding models on this machine: {', '.join(vectors.models())}.")
            updated["vector_model"] = vector_extra["vector_model"]
        updated["stale"] = True
        vector_set = vector_set or True
    rewrite_set = args.get("llm_rewrite") not in (None, "")
    if rewrite_set:
        updated["llm_rewrite"] = args.get("llm_rewrite") not in (False, "false", "no", 0)
        updated["stale"] = True
        if updated["llm_rewrite"]:
            from melody.rewrite import fill

            filled = await fill([q for c in list_categories() for q in c.get("queries") or []])
            rewrite_note = (f" The LLM rewrote {filled['rewritten']} new searches in {filled['calls']} calls; {filled['with_words']} got added words."
                            if filled["calls"] else " Every judged search was already rewritten, so no LLM call was needed.")
    renamed = ""
    if args.get("new_name") and not as_new:
        renamed = " ".join(str(args["new_name"]).split())[:48]
        updated["name"] = renamed
    if not field and not args.get("client_expand") and not stem_field and not exact_field and not fuzzy_field and not renamed and not enrich_field and not vector_set and not rewrite_set:
        raise ToolError("Name a field weight, client code, a field to stem or fuzz, an exact-match field, a vector weight, LLM rewriting, or a new name.")
    saved = save_strategy(updated)
    changes = _strategy_changes(row, saved)
    if client_effect is not None:
        from melody.store import client_code_location

        client_effect["location"] = client_code_location(saved["id"])
    if as_new:
        saved["summary"] = f"A copy of {strategy_label(row)}: {'; '.join(changes) or 'no change'}."
        saved = save_strategy(saved)
    return {
        "id": saved["id"],
        "name": saved["name"],
        "field_weights": saved.get("field_weights") or {},
        "analysis": _analysis(saved),
        "reindexed": False,
        "measured_changes": changes,
        "client_code_effect": client_effect,
        "copied_from": strategy_label(row) if as_new else "",
        "summary": (f"Created {strategy_label(saved)} as a copy of {strategy_label(row)}" if as_new else f"Updated {strategy_label(saved)}")
        + f": {'; '.join(changes) or 'no change'}. Measuring now uses the new settings, no rebuild needed."
        + (f" {client_effect['summary']}" if client_effect else "") + rewrite_note
        + (" Vector results the judge has not graded count as not relevant until the judge runs, so check the unjudged share after measuring." if vector_set and updated.get("vector_weight") else "")
        + (" The Elasticsearch index keeps its old analyzer until it is rebuilt." if _may_call_cluster() and _analysis(row) != _analysis(saved) else ""),
    }


async def t_delete_strategy(args: dict) -> dict:
    row = _match(args.get("name") or args.get("strategy_id") or "")
    if len(strategies()) <= 1:
        raise ToolError("The last strategy stays. Create another before deleting this one.")
    delete_strategy(row["id"])
    return {"summary": f"Deleted {row['name']} and its index."}


async def t_setup_index(args: dict) -> dict:
    row = _match(args.get("name") or args.get("strategy_id") or "")
    rebuild = args.get("rebuild") in (True, "true", "yes", 1)
    if not _may_call_cluster():
        return {"summary": f"No cluster is connected, so {row['name']} has no index to build."}
    from melody.tasks import begin, finish, fail, update

    label = row["name"]
    verb = "Reindexing" if rebuild else "Setting up the index for"
    task_id = begin("setup_index", f"{verb} {label}.")

    def run() -> None:
        try:
            def progress(done: int, total: int) -> None:
                update(task_id, done=done, total=total, message=f"{verb} {label}: {done} of {total} documents.")

            report = setup_index_sync(row["id"], rebuild, progress)
            finish(task_id, f"{report['index']} is ready with {report.get('documents', 0)} documents.")
        except Exception as exc:
            fail(task_id, str(exc))

    threading.Thread(target=run, daemon=True).start()
    return {"task_id": task_id, "index": row.get("index") or "", "summary": f"{verb} {label}. Progress is in the chat."}


def setup_index_sync(strategy_id: str, rebuild: bool = False, on_progress=None) -> dict:
    row = strategy_by_id(strategy_id)
    index = row.get("index") or strategy_index_name(row["id"])
    ingest = strategy_ingest(row)
    pipeline = ""
    attach = False
    if ingest["mode"] == "own":
        pipeline = ingest["pipeline"]
    elif ingest["mode"] == "pipeline":
        pipeline = ingest["pipeline"] or strategy_pipeline_name(row["id"])
        attach = True
        install_ingest_pipeline(pipeline, ingest["processors"], row.get("name") or row["id"])
    from melody.store import strategy_index_inputs

    inputs = strategy_index_inputs(row)
    report = setup_strategy_index(index, inputs["products"], rebuild=rebuild, pipeline=pipeline, on_progress=on_progress, attach_pipeline=attach, analysis=_analysis(row),
                                  extra_fields=inputs["extra_fields"], vectors=inputs["vectors"])
    if row.get("index") != index:
        updated = dict(row)
        updated["index"] = index
        save_strategy(updated)
    report["strategy_id"] = row["id"]
    return report


async def t_ingest(args: dict) -> dict:
    row = _match(args.get("name") or args.get("strategy_id") or "")
    action = args.get("action") or "read"
    if action == "read":
        return {"id": row["id"], **strategy_ingest(row), "summary": f"{row['name']} ingest is {strategy_ingest(row)['mode']}."}
    if action == "save":
        processors = args.get("processors") or []
        saved = save_strategy_ingest(row["id"], args.get("mode") or "plain", args.get("pipeline") or "", processors if isinstance(processors, list) else [])
        return {"id": row["id"], **saved, "reindexed": False, "summary": f"Set {row['name']} ingest to {saved['mode']}. Nothing was reindexed."}
    if action == "install":
        ingest = strategy_ingest(row)
        if ingest["mode"] != "pipeline":
            raise ToolError("This strategy is not using a Melody pipeline, so there is nothing to install.")
        report = install_ingest_pipeline(ingest["pipeline"], ingest["processors"], row.get("name") or row["id"])
        return {**report, "summary": f"Installed the pipeline for {row['name']}."}
    raise ToolError("Use action read, save, or install.")


async def t_measure(args: dict) -> dict:
    row = _match(args.get("name") or args.get("strategy_id") or "")
    run = measure_strategy(row)
    gap = judging_gap(run["sources"])
    summary = f"{row['name']}: {run['ndcg']} nDCG@10 over {run['queries']} queries."
    return {"run": run, **gap, "summary": (summary + " " + gap["warning"]).strip()}


async def t_performance(args: dict) -> dict:
    from melody.store import spend_today as spend

    rows = performance_rows()
    best = rows[0] if rows else None
    if args.get("history"):
        chosen = _match(args["history"])
        runs = sorted((r for r in load().get("runs") or [] if r.get("strategy_id") == chosen["id"]), key=lambda r: str(r.get("created")))
        points = [{"when": r.get("created"), "ndcg": r.get("ndcg"), "queries": r.get("queries")} for r in runs]
        if not points:
            return {"strategy": strategy_label(chosen), "runs": [], "summary": f"{strategy_label(chosen)} has not been measured yet."}
        first, last = points[0], points[-1]
        return {
            "strategy": strategy_label(chosen), "runs": points[-20:],
            "summary": f"{strategy_label(chosen)} was measured {len(points)} times, from {first['ndcg']} on {first['when']} to {last['ndcg']} on {last['when']}. Grades added since then also move the score.",
        }
    if args.get("left") and args.get("right"):
        # Category-by-category difference, computed here so the reply never does the arithmetic.
        left, right = _match(args["left"]), _match(args["right"])
        lrow = next(r for r in rows if r["id"] == left["id"])
        rrow = next(r for r in rows if r["id"] == right["id"])
        moves = _lane_movement(lrow, rrow)
        old = {c["category"]: c["ndcg"] for c in lrow["categories"]}
        all_moves = sorted(
            ({"category": c["category"], "from": old.get(c["category"], 0), "to": c["ndcg"], "delta": round(c["ndcg"] - old.get(c["category"], 0), 3)} for c in rrow["categories"] if c["queries"]),
            key=lambda m: -m["delta"],
        )
        better = [m for m in all_moves if m["delta"] > 0]
        worse = [m for m in all_moves if m["delta"] < 0]
        line = lambda m: f"{m['category']} {m['from']} to {m['to']} ({m['delta']:+.3f})"
        return {
            "from": lrow["label"], "to": rrow["label"],
            "overall": {"from": lrow["ndcg"], "to": rrow["ndcg"], "delta": round(rrow["ndcg"] - lrow["ndcg"], 3)},
            "categories": all_moves,
            "measured_changes": _strategy_changes(left, right),
            "summary": f"From {lrow['label']} to {rrow['label']}: overall {lrow['ndcg']} to {rrow['ndcg']}. "
            + f"Better in {len(better)} categories" + (f", most in {line(better[0])}" if better else "")
            + f". Worse in {len(worse)}" + (f", most in {line(worse[-1])}" if worse else "") + ".",
        }
    return {
        "overall_best": best["id"] if best else "",
        "strategies": rows,
        "spend": spend(),
        "open_questions": len(open_questions()),
        "summary": f"Overall best: {best['name']} at {best['ndcg']} nDCG@10." if best else "No strategies yet.",
    }


def _facet_filters(args: dict) -> dict[str, set[str]]:
    """Facet filters from a tool call: a filters map of field to values, or the older brands list with one field."""
    facets = facet_fields()
    out: dict[str, set[str]] = {}
    for field, values in (args.get("filters") or {}).items():
        chosen = {str(v) for v in values or [] if v}
        if field in facets and chosen:
            out[field] = chosen
    brands = {str(v) for v in args.get("brands") or [] if v}
    if brands and not out:
        field = args.get("field")
        key = field if field in facets else (facets[0] if facets else "")
        if key:
            out[key] = brands
    return out


def _client_search(strategy: dict, query: str) -> tuple[dict, str, str]:
    """Run the strategy's client code on one query, as search would: (strategy to rank with, text, a note for the user)."""
    from melody.store import saved_expander, split_route

    expand = strategy_expander(strategy["id"])
    try:
        if expand is None:
            expand = saved_expander(strategy.get("client_expand") or "")
    except Exception:
        expand = None
    if expand is None:
        text = _with_rewrite(strategy, query, query)
        return strategy, text, (f"The LLM rewrite searched '{text}'." if text != query else "")
    try:
        text, route = split_route(expand(query), query)
    except Exception as exc:
        return strategy, query, f"Client code failed, so the query was searched as typed ({exc})."
    coded = text
    target = strategy
    if route:
        sid = _route_target(route)
        if sid and sid != strategy["id"]:
            target = strategy_by_id(sid)
    text = _with_rewrite(target, query, text)  # the routed strategy's rewriting, not the router's
    parts = []
    if coded != query:
        parts.append(f"changed the search to '{coded}'")
    if target is not strategy:
        parts.append(f"with {strategy_label(target)}'s settings")
    note = ("Client code " + " ".join(parts) + ".") if parts else ""
    if text != coded:
        note = (note + " " if note else "") + f"The LLM rewrite searched '{text}'."
    return target, text, note


def _matching(query: str, strategy: dict, title: str, filters: dict[str, set[str]]) -> list[dict]:
    """What a search engine returns: documents that match the query (score above 0), then filtered by facets.
    Scores use every document, like a post-filter, and ranks are renumbered after filtering. Client code runs first."""
    target, text, _note = _client_search(strategy, query)
    ranked = ranked_rows(target, text)
    kept = [row for row in ranked if row["score"] > 0 and all(plain_text(row.get(f, "")) in values for f, values in filters.items())]
    for rank, row in enumerate(kept, start=1):
        row["rank"] = rank
    return kept


def _filtered_products(brands: list[str] | None, field: str | None) -> list[dict]:
    products = load_example()["products"]
    chosen = {str(value) for value in (brands or []) if value}
    if not chosen:
        return products
    facets = facet_fields()
    key = field if field in facets else (facets[0] if facets else "")
    return [p for p in products if plain_text(p.get(key, "")) in chosen]


def search_steps(strategy: dict, query: str) -> dict:
    """Each step a search goes through for one strategy: client code, routing, LLM rewriting. The same path the measure uses."""
    from melody.store import saved_expander, split_route

    expand = strategy_expander(strategy["id"])
    try:
        if expand is None:
            expand = saved_expander(strategy.get("client_expand") or "")
    except Exception:
        expand = None
    coded, route, error = query, "", ""
    if expand is not None:
        try:
            coded, route = split_route(expand(query), query)
        except Exception as exc:
            error = str(exc)
    target = strategy
    if route:
        sid = _route_target(route)
        if sid and sid != strategy["id"]:
            target = strategy_by_id(sid)
    final = _with_rewrite(target, query, coded)
    added = final[len(coded):].strip() if final != coded else ""
    has_code = (strategy.get("client_expand") or "").strip() not in ("", 'return text or ""', "return text")
    return {"typed": query, "has_client_code": has_code, "client_note": strategy.get("client_note") or "", "after_client_code": coded,
            "client_error": error, "routed_to": strategy_label(target) if target is not strategy else "",
            "llm_rewrite": uses_rewrite(target), "rewrite_added": added, "rewrite_cached": uses_rewrite(target) and __import__("melody.rewrite", fromlist=["expansion"]).expansion(query) is not None,
            "final_text": final, "target": target}


def render_query(query: str, strategy_id: str | None = None) -> dict:
    """The retrieval body one strategy sends for a query, plus the parts the Architecture flowchart draws."""
    row = _match(strategy_id) if strategy_id else (strategies()[0] if strategies() else None)
    if row is None:
        raise ToolError("No strategy is saved.")
    schema = get_document_schema()
    steps = search_steps(row, query)
    ranked_by = steps.pop("target")  # routing sends the search to another strategy's query body
    weights, exact, title = _ranking(ranked_by)
    facet = schema["facets"][0] if schema["facets"] else ""
    from melody.cluster import index_mapping
    from melody.enrich import rules as enrich_rules

    extra = [r["field"] for r in enrich_rules(row) if r["field"] not in schema["text"]]
    planned = index_mapping(analysis=_analysis(row), extra_fields=extra, vector_dims=384 if vector_weight(row) else 0)
    vset = vector_settings(ranked_by)
    return {
        "strategy_id": row["id"],
        "steps": steps,
        "what_it_does": describe_strategy(row),
        "vector_weight": vector_weight(ranked_by),
        "enrich": enrich_rules(row),
        "planned_mapping": planned,
        "cluster": _may_call_cluster(),
        "vector": vset if vector_weight(ranked_by) else None,
        "query": search_body(steps["final_text"], weights, None, facet, title, [f for f, o in _analysis(ranked_by).items() if "fuzzy" in o], vector_weight=vector_weight(ranked_by),
                             vector_k=vset["k"], fusion=vset["fusion"]),
        "lane": classify_query(query),
        "index": row.get("index") or strategy_index_name(row["id"]),
        "weights": weights,
        "exact_fields": exact,
        "title_field": title,
        "id_field": schema["id"],
        "text_fields": schema["text"],
        "facets": schema["facets"],
        "client_expand": steps["has_client_code"],
        "client_code": (row.get("client_expand") or "").strip() if steps["has_client_code"] else "",
        "analysis": _analysis(ranked_by),
        "stale": bool(row.get("stale")),
    }


COMPARE_TOP = 50


def _move(row: dict, before_pos: dict, after_pos: dict, title: str, facets: tuple) -> dict:
    """One hit with how its rank changed from the left strategy to the right. Positive delta means it moved up."""
    doc = str(row["id"])
    before, after = before_pos.get(doc), after_pos.get(doc)
    delta = None
    if before and after:
        delta = before - after
        if delta > 0:
            label, kind = f"▲ {delta}", "up"
        elif delta < 0:
            label, kind = f"▼ {-delta}", "down"
        else:
            label, kind = "unchanged", "same"
    elif after:
        label, kind = "NEW", "new"
    elif before:
        label, kind = "dropped out", "dropped"
    else:
        label, kind = "", "none"
    return {**_display(row, title, facets), "change": {"from": before, "to": after, "delta": delta, "label": label, "kind": kind}}


async def t_compare(args: dict) -> dict:
    query = (args.get("query") or "").strip()
    if not query:
        raise ToolError("Give a query to compare.")
    left = _match(args.get("left") or "baseline")
    right = _match(args.get("right") or "")
    schema = get_document_schema()
    title, facets = schema["title"], tuple(schema["facets"])
    filters = _facet_filters(args)
    left_ranked = _matching(query, left, title, filters)
    right_ranked = _matching(query, right, title, filters)
    # Facet counts come from the documents that match the query in either strategy, before any facet is applied.
    unfiltered = {str(r["id"]): r for r in _matching(query, left, title, {}) + _matching(query, right, title, {})}
    before_pos = {str(row["id"]): row["rank"] for row in left_ranked[:COMPARE_TOP]}
    after_pos = {str(row["id"]): row["rank"] for row in right_ranked[:COMPARE_TOP]}
    by_id = {str(row["id"]): row for row in load_example()["products"]}

    both = [doc for doc in before_pos if doc in after_pos]
    movers = sorted(((before_pos[d] - after_pos[d], d) for d in both), reverse=True)
    biggest_up = next(({"title": plain_text(by_id[d].get(title, ""), 160), "delta": delta} for delta, d in movers if delta > 0), None)
    biggest_down = next(({"title": plain_text(by_id[d].get(title, ""), 160), "delta": delta} for delta, d in reversed(movers) if delta < 0), None)
    new_count = sum(1 for d in after_pos if d not in before_pos)
    dropped_count = sum(1 for d in before_pos if d not in after_pos)

    direction = f"From {strategy_label(left)} to {strategy_label(right)}: "
    if biggest_up or biggest_down:
        parts = []
        if biggest_up:
            parts.append(f"Biggest rise: '{biggest_up['title']}' up {biggest_up['delta']}.")
        if biggest_down:
            parts.append(f"Biggest drop: '{biggest_down['title']}' down {-biggest_down['delta']}.")
        summary = direction + " ".join(parts)
    else:
        summary = f"No document in the top {COMPARE_TOP} changed rank for '{query}'."
    summary += f" {new_count} new in the top {COMPARE_TOP}, {dropped_count} dropped out."
    if not left_ranked and not right_ranked:
        summary = f"No document matches '{query}'" + (" with these filters." if filters else ".")

    groups = []
    for field in facets:
        counts = Counter(plain_text(r.get(field, "")) for r in unfiltered.values() if plain_text(r.get(field, "")) not in ("", "none"))
        values = [{"value": v, "count": c} for v, c in counts.most_common(15)]
        for chosen in sorted(filters.get(field, set())):
            if chosen not in counts:
                values.append({"value": chosen, "count": 0})
        catalog = load_example()["products"]
        filled = sum(1 for p in catalog if plain_text(p.get(field, "")) not in ("", "none"))
        groups.append({"field": field, "label": field.replace("_", " ").capitalize(), "facets": values, "filled": filled, "documents": len(catalog)})
    from melody.rank import _grades

    known = next((q for q in _queries_for() if q["query"].casefold() == query.casefold()), None)
    grades = _grades(known) if known else {}
    judged = known is not None
    def graded(hits: list[dict]) -> list[dict]:
        for hit in hits:
            hit["grade"] = grades.get(str(hit.get("id")))
        return hits

    return {
        "query": query,
        "judged_query": judged,
        "few_matches": _few_matches_note(query, max(len(left_ranked), len(right_ranked)), title),
        "matches": {"left": len(left_ranked), "right": len(right_ranked)},
        "facet_groups": groups,
        "left": {"id": left["id"], "name": strategy_label(left), "client_note": _client_search(left, query)[2], "hits": _why_matched(left, query, graded([_move(r, before_pos, after_pos, title, facets) for r in left_ranked[:10]]))},
        "right": {"id": right["id"], "name": strategy_label(right), "client_note": _client_search(right, query)[2], "hits": _why_matched(right, query, graded([_move(r, before_pos, after_pos, title, facets) for r in right_ranked[:10]]))},
        "facet_fields": list(facets),
        "title_field": title,
        "movement": {"top": COMPARE_TOP, "biggest_up": biggest_up, "biggest_down": biggest_down, "new": new_count, "dropped": dropped_count},
        "summary": summary,
    }


RECENT_COMPARES = 5  # Comparisons kept for Melody's context, newest first.


def remember_compare(result: dict) -> None:
    """Keep a compact copy of a Compare screen so Melody can answer questions about it ("why did #7 rank that first?")."""
    from melody.store import load, save

    def side(s: dict) -> dict:
        hits = []
        for h in s.get("hits") or []:
            why = "; ".join(
                (w["words"][0] if w["field"] in ("boost", "meaning") else f"{w['field']}: {', '.join(w['words'][:5])} ({w['points']})")
                for w in h.get("why") or [])
            hits.append({"rank": h.get("rank"), "id": h.get("id"), "title": plain_text(h.get("title", ""), 90), "grade": h.get("grade"),
                         "score": h.get("score"), "matched": why, "move": (h.get("change") or {}).get("label") or ""})
        return {"strategy": s.get("name"), "searched_as": s.get("client_note") or "", "hits": hits}

    record = {"at": _now(), "query": result.get("query"), "judged_query": result.get("judged_query"),
              "matches": result.get("matches"), "left": side(result.get("left") or {}), "right": side(result.get("right") or {})}
    data = load()
    data["recent_compares"] = ([record] + [r for r in data.get("recent_compares") or []
                                           if (r.get("query"), r["left"]["strategy"], r["right"]["strategy"]) != (record["query"], record["left"]["strategy"], record["right"]["strategy"])])[:RECENT_COMPARES]
    save(data)


def _why_matched(strategy: dict, query: str, hits: list[dict]) -> list[dict]:
    """Add each hit's full fields and the words that matched in each field, with their points."""
    from melody.rank import explain

    strategy, query, _note = _client_search(strategy, query)

    weights, exact, title = _ranking(strategy)
    key = _fingerprint(strategy)
    ranked_ids(strategy, query, key)
    stats = _RANK_CACHE[key]["stats"]
    products = strategy_products(strategy)
    position = {str(p["id"]): i for i, p in enumerate(products)}
    meaning = _vector_leg(strategy, query) or {}
    for hit in hits:
        doc = str(hit.get("id"))
        if doc not in position:
            continue
        product = products[position[doc]]
        hit["fields"] = {k: plain_text(v, 1500) for k, v in product.items() if isinstance(v, str) and k != "id" and plain_text(v)}
        detail = explain(query, product, position[doc], weights, exact, stats, title, _analysis(strategy))
        hit["why"] = [
            {"field": f["field"], "points": f["points"], "words": sorted(f["matched"], key=lambda w: -f["matched"][w])}
            for f in detail["fields"] if f["points"]
        ] + [{"field": "boost", "points": b["points"], "words": [b["boost"]]} for b in detail["boosts"]]
        if doc in meaning:
            hit["why"].append({"field": "meaning", "points": round(meaning[doc], 3), "words": [f"vector search found it by meaning (similarity {meaning[doc]:.2f})"]})
    return hits


def _few_matches_note(query: str, matched: int, title_field: str) -> str:
    """When few documents match, say why: often other forms of the word (tested, testing) are in the documents but not matched."""
    if matched >= 10:
        return ""
    from melody.rank import tokens

    words = [w for w in tokens(query) if len(w) >= 4]
    catalog = load_example()["products"]
    text_of = lambda p: " ".join(plain_text(v) for v in p.values() if isinstance(v, str)).lower()
    forms: Counter = Counter()
    docs = 0
    for product in catalog:
        found = set()
        for token in re.findall(r"[a-z0-9]+", text_of(product)):
            if any(token.startswith(w) and token != w and token not in (w + "s", w + "es") for w in words):
                found.add(token)
        if found:
            docs += 1
            forms.update(found)
    note = f"Only {matched} of {len(catalog)} documents match '{query}'."
    if docs:
        sample = ", ".join(f"'{f}'" for f, _ in forms.most_common(3))
        note += f" {docs} more contain other forms such as {sample}. Stemming here folds plurals only, so those do not match."
    return note


async def t_results(args: dict) -> dict:
    """The top results for one query under one strategy. Defaults to the overall best strategy."""
    query = (args.get("query") or "").strip()
    if not query:
        raise ToolError("Give a query to search for.")
    if args.get("strategy"):
        row = _match(args["strategy"])
    else:
        best = performance_rows()
        if not best:
            raise ToolError("No strategy is saved.")
        row = _match(best[0]["id"])
    schema = get_document_schema()
    title, facets = schema["title"], tuple(schema["facets"])
    if args.get("all_strategies"):
        return _query_everywhere(query)
    ranked = _matching(query, row, title, _facet_filters(args))
    searched_as = _client_search(row, query)[2]
    limit = max(1, min(int(args.get("limit") or 10), 25))
    from melody.rank import _grades, _sources

    known = next((q for q in _queries_for() if q["query"].casefold() == query.casefold()), None)
    grades, sources = (_grades(known), _sources(known)) if known else ({}, {})
    top = []
    for r in ranked[:limit]:
        hit = _display(r, title, facets)
        doc = str(r["id"])
        hit["grade"] = grades.get(doc)
        hit["graded_by"] = sources.get(doc, "unjudged") if doc in grades else "unjudged"
        top.append(hit)
    relevant = {doc for doc, grade in grades.items() if grade >= 2}
    ranks = {str(r["id"]): r["rank"] for r in ranked}
    relevant_ranks = sorted(ranks[d] for d in relevant if d in ranks)
    missing = len([d for d in relevant if d not in ranks])
    if not top:
        summary = f"No results for '{query}' under {strategy_label(row)}."
    else:
        summary = f"Top {len(top)} for '{query}' under {strategy_label(row)}. Rank 1 is {top[0]['title']}."
    if searched_as:
        summary += " " + searched_as
    if vector_weight(row):
        summary += f" Vector search counts {vector_weight(row)} of the score."
    # The relevant documents search misses show the words the collection uses for this subject.
    by_id = {str(p["id"]): p for p in load_example()["products"]}
    shown = {str(r["id"]) for r in ranked[:limit]}
    missed = sorted((d for d in relevant if d not in shown and d in by_id), key=lambda d: ranks.get(d, 10 ** 6))
    relevant_missed = [{"id": d, "rank": ranks.get(d), "grade": grades[d], "title": plain_text(by_id[d].get(title, ""), 140)} for d in missed[:6]]
    if known:
        summary += (f" Relevant documents rank at {', '.join(map(str, relevant_ranks[:5]))}." if relevant_ranks else " No relevant document is in the results.")
        if missing:
            summary += f" {missing} relevant documents do not match the query at all."
        if relevant_missed:
            summary += (f" {len(relevant)} documents are graded relevant, so the collection does answer this query; the ones search misses are listed."
                        " Their titles show the words the collection uses for it.")
    else:
        summary += " This query is not in the judgment list, so the results have no grades."
    return {"query": query, "strategy": strategy_label(row), "searched_as": searched_as, "results": top, "judged_query": bool(known), "relevant_ranks": relevant_ranks,
            "relevant_not_matched": missing, "relevant_missed": relevant_missed, "summary": summary}


def _query_everywhere(query: str) -> dict:
    """One query under every strategy: its category, nDCG@10, where the first relevant document ranks, and what ranks first."""
    known = next((q for q in _queries_for() if q["query"].casefold() == query.casefold()), None)
    if known is None:
        raise ToolError(f"'{query}' is not in the judgment list. Add it to a category to score it.")
    categories = [c["name"] for c in list_categories() if known["query"] in (c.get("queries") or [])]
    rows = []
    for strategy in strategies():
        expanded = next((q for q in _queries_through_api(strategy["id"]) if q["query"] == known["query"]), known)
        weights, exact, title = _ranking(strategy)
        report = ndcg_at([expanded], [], weights, exact, k=10, title_field=title, ranker=_ranker(strategy))
        top = ranked_rows(strategy, expanded.get("search_query") or known["query"], 1)
        rows.append({
            "strategy": strategy_label(strategy), "ndcg": report["rows"][0]["ndcg"],
            "first_relevant_rank": report["rows"][0]["relevant_rank"],
            "rank_1": plain_text(top[0].get(title, ""), 90) if top else "",
        })
    rows.sort(key=lambda r: -r["ndcg"])
    best, worst = rows[0], rows[-1]
    return {
        "query": known["query"], "categories": categories, "strategies": rows,
        "summary": f"'{known['query']}' is in {', '.join(categories)}. Best: {best['strategy']} at {best['ndcg']}; worst: {worst['strategy']} at {worst['ndcg']}.",
    }


async def t_enrich_preview(args: dict) -> dict:
    """Preview filling an empty field from another field: how many documents gain a value, with examples. Changes nothing."""
    from melody.enrich import METHODS, LLM_BATCH, TERMS_BATCH, apply, coverage, fill_llm_cache, fill_terms_cache

    schema = get_document_schema()
    field, source = (args.get("field") or "").strip(), (args.get("from") or "").strip()
    method = (args.get("method") or "known_values").strip()
    if method == "llm_terms":
        field = field or "search_terms"
        if source not in schema["text"]:
            raise ToolError(f"Pick the source from: {', '.join(schema['text'])}.")
        from melody.enrich import _llm_cache

        cached = _llm_cache().get(field) or {}
        catalog = load_example()["products"]
        todo = [p for p in catalog if not cached.get(str(p["id"]))]
        if todo and not args.get("run_llm"):
            calls = -(-len(todo) // TERMS_BATCH)
            return {"needs_llm": True, "documents": len(todo), "calls": calls,
                    "summary": f"The LLM would read {len(todo)} documents in {calls} calls, about ${0.004 * calls:.2f}, once. Run the preview with run_llm true to do it. Nothing changes until a strategy uses it."}
        note = ""
        if todo:
            ran = await fill_terms_cache(field, source)
            note = f" The LLM read {ran['checked']} documents in {ran['calls']} calls; the terms are cached."
        enriched = apply(catalog, [{"field": field, "from": source, "method": method}])
        examples = [{"id": d["id"], "title": plain_text(d.get(schema["title"], ""), 90), "terms": d.get(field, "")} for d in enriched if d.get(field)][:5]
        return {"field": field, "from": source, "method": method, "filled_after": coverage(field, enriched), "documents": len(catalog), "examples": examples,
                "summary": f"{field} would hold everyday search terms on {coverage(field, enriched)} of {len(catalog)} documents.{note} To use it, add it to a copy of a strategy as llm_terms enrichment; it gets a weight there."}
    if field not in schema["text"] or source not in schema["text"]:
        raise ToolError(f"Pick a field and a source from: {', '.join(schema['text'])}.")
    if method not in METHODS:
        raise ToolError(f"The method is one of: {', '.join(METHODS)}.")
    catalog = load_example()["products"]
    missing = [p for p in catalog if not coverage(field, [p])]
    llm_note = ""
    if method == "llm":
        from melody.enrich import _llm_cache

        cached = _llm_cache().get(field) or {}
        todo = [p for p in missing if str(p["id"]) not in cached]
        if todo and not args.get("run_llm"):
            calls = -(-len(todo) // LLM_BATCH)
            return {"needs_llm": True, "documents": len(todo), "calls": calls,
                    "summary": f"The LLM would read {len(todo)} documents in {calls} calls (a few cents at most). Run the preview with run_llm true to do it. Nothing changes until a strategy uses it."}
        if todo:
            ran = await fill_llm_cache(field, source)
            llm_note = f" The LLM read {ran['checked']} documents in {ran['calls']} calls; the answers are cached."
    enriched = apply(catalog, [{"field": field, "from": source, "method": method}])
    before, after = coverage(field, catalog), coverage(field, enriched)
    examples = [
        {"id": new["id"], "from": plain_text(old.get(source, ""), 90), "value": new.get(field)}
        for old, new in zip(catalog, enriched) if not coverage(field, [old]) and coverage(field, [new])
    ][:5]
    return {
        "field": field, "from": source, "method": method,
        "filled_before": before, "filled_after": after, "documents": len(catalog), "examples": examples,
        "summary": f"{field} would be filled on {after} of {len(catalog)} documents, up from {before}, by {method.replace('_', ' ')} from {source}.{llm_note} Nothing changes until a strategy uses it.",
    }


async def t_explain_score(args: dict) -> dict:
    """Why one document ranks where it does under one strategy, next to the document ranked first."""
    from melody.rank import explain

    query = (args.get("query") or "").strip()
    if not query:
        raise ToolError("Give the query.")
    row = _match(args["strategy"]) if args.get("strategy") else _match(performance_rows()[0]["id"])
    weights, exact, title = _ranking(row)
    key = _fingerprint(row)
    order = ranked_ids(row, query, key)
    products = strategy_products(row)
    position = {str(p["id"]): i for i, p in enumerate(products)}
    doc = str(args.get("document_id") or "").strip()
    if not doc and args.get("rank"):
        doc = order[max(0, int(args["rank"]) - 1)][0]
    if not doc:
        raise ToolError("Give a document id or a rank.")
    if doc not in position:
        raise ToolError(f"No document {doc} in the collection.")
    stats = _RANK_CACHE[key]["stats"]
    ranks = {d: n for n, (d, _s) in enumerate(order, start=1)}

    def one(document: str) -> dict:
        product = products[position[document]]
        detail = explain(query, product, position[document], weights, exact, stats, title, _analysis(row))
        return {"id": document, "rank": ranks.get(document), "title": plain_text(product.get(title, ""), 120), **detail}

    target = one(doc)
    first = one(order[0][0]) if order and order[0][0] != doc else None
    parts = [f"{f['field']} {f['points']}" for f in target["fields"] if f["points"]]
    summary = f"'{target['title'][:60]}' ranks {target['rank']} with {target['total']} points: " + (", ".join(parts) or "no field matched")
    summary += "".join(f", plus {b['points']} because {b['boost']}" for b in target["boosts"]) + "."
    if first:
        summary += f" Rank 1 has {first['total']} points."
    return {"query": query, "strategy": strategy_label(row), "document": target, "rank_1": first, "summary": summary}


async def t_find_documents(args: dict) -> dict:
    """Search the catalog text directly, without ranking: which documents contain these words. Answers 'is there a ... in the collection'."""
    from melody.rank import stem, tokens

    words = (args.get("words") or "").strip()
    if not words:
        raise ToolError("Give the words to look for.")
    schema = get_document_schema()
    field = (args.get("field") or "").strip()
    if field and field not in schema["text"]:
        raise ToolError(f"Searchable fields are {', '.join(schema['text'])}.")
    fields = [field] if field else schema["text"]
    # Plurals fold both ways, so "mangoes" finds "mango".
    wanted = {stem(t) for t in tokens(words)}
    catalog = load_example()["products"]
    found, inside = [], []
    for product in catalog:
        have = set()
        for f in fields:
            have |= {stem(t) for t in tokens(str(product.get(f, "")))}
        if wanted and wanted <= have:
            found.append(product)
        elif wanted and all(any(w in h for h in have) for w in wanted):
            inside.append(product)  # inside a longer word: worm in tapeworm, sugar in sugars-free
    limit = max(1, min(int(args.get("limit") or 8), 25))
    where = f"the {field} field" if field else "any searchable field"
    summary = f"{len(found)} of {len(catalog)} documents contain every word of '{words}' in {where}."
    # A word count says nothing about documents that use other words for the same thing (Splenda and sucralose,
    # heart attack and myocardial infarction). The closest documents by meaning show what a vector leg would find.
    closest = []
    from melody import vectors

    if vectors.available():
        by_id = {str(p["id"]): p for p in catalog}
        near = vectors.nearest(words, catalog, schema, 5)
        closest = [{"id": d, "title": plain_text(by_id[d].get(schema["title"], ""), 140), "similarity": round(c, 2)} for d, c in near.items()]
    if inside:
        summary += f" {len(inside)} more contain it inside a longer word, for example {plain_text(inside[0].get(schema['title'], ''), 80)}."
    if not found:
        summary += (" No word match does not mean the collection lacks the subject: documents may use other words for it."
                    " Look for the generic, scientific, or broader terms, and read the closest documents by meaning (not graded) before saying the collection cannot answer it.")
    return {
        "words": words,
        "field": field or "any",
        "count": len(found),
        "documents_total": len(catalog),
        "documents": [{"id": p["id"], "title": plain_text(p.get(schema["title"], ""), 140)} for p in found[:limit]],
        "inside_longer_words": [{"id": p["id"], "title": plain_text(p.get(schema["title"], ""), 140)} for p in inside[:limit]],
        "closest_by_meaning": closest,
        "summary": summary,
    }


PLAYBOOK = Path(__file__).resolve().parent.parent / "knowledge" / "playbook.md"


def playbook_sections() -> list[tuple[str, str]]:
    """(heading, text) for every ## and ### section of the playbook."""
    text = PLAYBOOK.read_text() if PLAYBOOK.exists() else ""
    out, heading, lines = [], "", []
    for line in text.splitlines():
        if line.startswith("## ") or line.startswith("### "):
            if heading:
                out.append((heading, "\n".join(lines).strip()))
            heading, lines = line.lstrip("# ").strip(), [line]
        elif heading:
            lines.append(line)
    if heading:
        out.append((heading, "\n".join(lines).strip()))
    return out


async def t_playbook(args: dict) -> dict:
    """Read the search relevancy playbook: the techniques for each failure, and how to tell a fixable query from an impossible one."""
    topic = (args.get("topic") or "").strip().lower()
    sections = playbook_sections()
    if not sections:
        raise ToolError("The playbook is missing.")
    if not topic:
        index = [h for h, _ in sections if not h[:1].isdigit() or "." not in h.split(" ")[0]]
        picked = [t for h, t in sections if h.startswith(("2.", "3.", "13."))]
        return {"sections": index, "text": "\n\n".join(picked)[:9000],
                "summary": "The playbook's decision parts: is a query impossible, symptom to technique, and choosing a fix. Ask for a section by number or word for details."}
    number = topic.lstrip("§").split()[0]
    chosen = [(h, t) for h, t in sections if h.split(" ")[0].rstrip(".") == number.rstrip(".")]
    if not chosen:
        words = [w for w in topic.split() if len(w) > 2]
        def score(h: str, t: str) -> int:
            # A word in the heading counts far more than mentions in the body; broad overview sections lose.
            return sum(20 * (w in h.lower()) + t.lower().count(w) for w in words) - (15 if h[:2] in ("1.", "2.", "3.") else 0)

        ranked = sorted(((score(h, t), h, t) for h, t in sections), reverse=True)
        chosen = [(h, t) for sc, h, t in ranked if sc > 0][:3]
    if not chosen:
        raise ToolError(f"No playbook section matches '{topic}'. Sections: " + "; ".join(h for h, _ in sections if h.split(' ')[0].count('.') <= 1))
    # A top-level section brings its subsections.
    if len(chosen) == 1 and "." not in chosen[0][0].split(" ")[0].rstrip("."):
        lead = chosen[0][0].split(" ")[0].rstrip(".") + "."
        chosen += [(h, t) for h, t in sections if h.startswith(lead) and (h, t) not in chosen]
    return {"sections": [h for h, _ in chosen], "text": "\n\n".join(t for _, t in chosen)[:9000],
            "summary": "Playbook: " + "; ".join(h for h, _ in chosen) + "."}


async def t_schema(args: dict) -> dict:
    """Show the document schema, or propose a change. A change is applied only when confirm is true, after the user agrees."""
    current = get_document_schema()
    wants_change = any(args.get(key) not in (None, "", []) for key in ("title", "id", "text", "facets"))
    if not wants_change:
        catalog = load_example()["products"]
        coverage = {f: sum(1 for p in catalog if plain_text(p.get(f, "")) not in ("", "none")) for f in current["text"]}
        facet_note = "; ".join(f"{f} is filled on {coverage[f]} of {len(catalog)} documents" for f in current["facets"])
        return {
            "schema": current,
            "filled": coverage,
            "documents": len(catalog),
            "summary": f"Title: {current['title']}. Searchable: {', '.join(current['text'])}. Facets: {', '.join(current['facets']) or 'none'}." + (f" {facet_note}." if facet_note else ""),
        }
    known = set()
    for product in load_example()["products"]:
        known.update(product.keys())
    proposed = normalize_schema({
        "id": args.get("id") or current["id"],
        "title": args.get("title") or current["title"],
        "text": args.get("text") or current["text"],
        "facets": args.get("facets") if args.get("facets") is not None else current["facets"],
    }, current)
    unknown = [f for f in proposed["text"] + proposed["facets"] + [proposed["title"], proposed["id"]] if f not in known]
    if unknown:
        raise ToolError(f"These fields are not in the documents: {', '.join(sorted(set(unknown)))}. Documents have: {', '.join(sorted(known))}.")
    changes = describe_change(current, proposed)
    rebuild = rebuild_needed(current, proposed)
    if not args.get("confirm"):
        note = " Strategies would be marked stale until their index is rebuilt." if rebuild else " No index rebuild is needed."
        return {"proposed": proposed, "changes": changes, "rebuild": rebuild, "applied": False,
                "summary": "Proposed, not applied. " + " ".join(changes) + note}
    saved = save_document_schema(proposed)
    from melody.cluster import write_schema_meta

    cluster = await write_schema_meta(saved["new"])
    note = "Strategies are marked stale until their index is rebuilt." if saved["rebuild"] else "No index rebuild is needed."
    return {"schema": saved["new"], "changes": saved["changes"], "rebuild": saved["rebuild"], "applied": True,
            "cluster": cluster, "summary": "Applied. " + " ".join(saved["changes"]) + " " + note}


async def t_lane_failures(args: dict) -> dict:
    """The worst queries in one category, with what ranked first. This is the evidence for a 'why' answer."""
    category = (args.get("category") or "").strip()
    names = [c["name"] for c in list_categories()]
    match = next((n for n in names if n.casefold() == category.casefold()), None)
    if match is None:
        raise ToolError(f"No category named {category}. Categories: {', '.join(names)}.")
    ranking = performance_rows()
    chosen = _match(args["strategy"]) if args.get("strategy") else strategy_by_id(ranking[0]["id"])
    weights, exact, title = _ranking(chosen)
    products = load_example()["products"]
    by_id = {str(p["id"]): p for p in products}
    report = ndcg_at(_queries_through_api(chosen["id"]), products, weights, exact, k=10, title_field=title, analysis=_analysis(chosen), ranker=_ranker(chosen))
    category_row = next((c for c in next(r for r in ranking if r["id"] == chosen["id"])["categories"] if c["category"] == match), {})
    in_category = [r for r in report["rows"] if r["category"] == match]
    # A query with no relevant document scores 0 for every strategy. It is not evidence of a search problem.
    no_match = [r["query"] for r in in_category if not r["available"]]
    rows = sorted((r for r in in_category if r["available"]), key=lambda r: r["ndcg"])[:3]
    queries = {q["query"]: q for q in _queries_for([{"name": match, "queries": [r["query"] for r in rows]}])}
    worst = []
    for item in rows:
        judged = queries.get(item["query"], {})
        top = ranked_rows(chosen, item["query"], 3)
        worst.append({
            "query": item["query"],
            "ndcg": item["ndcg"],
            "first_relevant_rank": item["relevant_rank"],
            "top_results": [
                {
                    "title": plain_text(by_id[str(r["id"])].get("title", ""), 120),
                    "grade": (judged.get("grades") or {}).get(str(r["id"])),
                    "source": (judged.get("sources") or {}).get(str(r["id"]), "dataset" if str(r["id"]) in judged.get("relevant_ids", []) else "unjudged"),
                }
                for r in top
            ],
        })
    return {
        "category": match,
        "strategy": chosen["name"],
        "category_ndcg": category_row.get("ndcg"),
        "worst_queries": worst,
        "queries_with_no_relevant_document": no_match,
        "summary": f"{len(worst)} worst queries in {match} for {strategy_label(chosen)}, skipping {len(no_match)} with no relevant document in the collection.",
    }


async def t_explain_query(args: dict) -> dict:
    query = (args.get("query") or "").strip()
    lane = classify_query(query)
    row = _match(args["strategy"]) if args.get("strategy") else (strategies()[0] if strategies() else None)
    if row is None:
        raise ToolError("No strategy is saved.")
    return {
        "query": query,
        "lane": lane,
        "retrieval": search_body(query, row["field_weights"]),
        "strategy": row["name"],
        "summary": f"'{query}' falls in {lane.get('category') or 'no named lane'} for {row['name']}.",
    }


async def t_strategy_library(args: dict) -> dict:
    action = args.get("action") or ""
    if action == "pull":
        refresh_strategy_library()
        report = import_strategy_library()
        return {**report, "summary": f"Pulled {len(report.get('imported', []))} strategies from the library."}
    if action == "publish":
        if library_checkout() is None:
            raise ToolError("Connect the strategy library in Artifacts first.")
        sid = args.get("name") or args.get("strategy_id") or ""
        if sid:
            row = _match(sid)
            write_strategy_folder(row)
            publish_strategy_library(f"Record the search strategy {row['name']} in the library.")
            return {"strategies": [row["id"]], "summary": f"Committed {row['name']} to the library."}
        report = publish_all_strategies()
        return {**report, "summary": f"Committed {len(report.get('strategies', []))} strategies to the library."}
    raise ToolError("Use action pull or publish.")


async def t_judgments(args: dict) -> dict:
    action = args.get("action") or "gaps"
    if action == "grade":
        query = (args.get("query") or "").strip()
        doc = str(args.get("document_id") or "").strip()
        try:
            grade = int(args.get("grade") or 0)
        except (TypeError, ValueError) as exc:
            raise ToolError("A grade is 1, 2, or 3.") from exc
        from melody.judge import record_human_grade

        if grade not in (1, 2, 3):
            raise ToolError("A grade is 1, 2, or 3.")
        result = record_human_grade(query, doc, grade)
        summary = f"Saved grade {grade} for {doc} on '{query}'."
        if result["conflict"]:
            summary += f" It disagrees: {result['conflict']}."
        if result["clarify_question"]:
            summary += f" There is now a question asking how the {result['category']} rubric should treat this."
        return {"saved": result, "summary": summary}
    rows = _queries_for()
    gaps = [item["query"] for item in rows if not item["grades"] and not item["relevant_ids"]]
    llm = sum(1 for item in rows for source in item["sources"].values() if source == "llm")
    return {
        "ungraded_queries": len(gaps),
        "first_ungraded": gaps[:12],
        "llm_judged": llm,
        "summary": f"{len(gaps)} queries have no grade yet. {llm} documents are graded by the judge.",
    }


async def t_list_questions(args: dict) -> dict:
    rows = open_questions()
    return {"questions": rows, "summary": f"{len(rows)} open questions." if rows else "No open questions."}


async def t_answer_question(args: dict) -> dict:
    from melody.judge import DEFAULT_RUBRIC, apply_answer, use_default_rubric

    default_for = (args.get("default_rubric") or "").strip()
    if default_for:
        # Accept the default rubric for one category, or for every category with open rubric questions.
        names = sorted({q.get("category", "") for q in open_questions() if q.get("kind") == "rubric"}) if default_for.casefold() == "all" else [default_for]
        if not names:
            return {"summary": "No category is waiting on rubric questions."}
        notes = [use_default_rubric(name) for name in names if name]
        return {"categories": names, "rubric": DEFAULT_RUBRIC, "summary": f"Using the default rubric for {len(names)} categories. The judge can grade them on its next run.", "notes": notes}
    qid = (args.get("question_id") or "").strip()
    answer = (args.get("answer") or "").strip()
    if not qid or not answer:
        raise ToolError("Give the question id and your answer, or a category (or all) for the default rubric.")

    row = answer_question(qid, answer)
    note = apply_answer(row)
    return {"question": row, "summary": note}


async def t_documentation(args: dict) -> dict:
    action = args.get("action") or "read"
    if action == "read":
        return {"sections": documentation_sections(), "summary": f"{len(documentation_sections())} documentation sections."}
    if action == "update":
        save_doc_section(args.get("title") or "", args.get("body") or "")
        return {"summary": f"Updated the documentation section {args.get('title')}."}
    raise ToolError("Use action read or update.")


async def t_cluster_status(args: dict) -> dict:
    if not configured():
        return {"connected": False, "summary": "No cluster is connected."}
    stats = await cluster_stats()
    mapping = await read_mapping() if args.get("include_mapping") else None
    return {"connected": True, "stats": stats, "mapping": mapping, "summary": "Read the cluster."}


async def t_artifacts(args: dict) -> dict:
    action = args.get("action") or "list"
    if action == "list":
        return {"artifacts": list_artifacts(), "summary": "Listed the artifact pointers."}
    if action == "imports":
        from melody.imports import add_judged_queries_to_categories, summary

        added = add_judged_queries_to_categories()
        info = summary()
        note = (f"Your judgment lists: {info['grades']} grades for {info['judged_queries']} queries in {len(info['judgment_files'])} files. "
                f"Your query logs: {info['logged_queries']} distinct searches in {len(info['log_files'])} files.")
        if added:
            note += f" Added {len(added)} judged queries to categories so they are scored."
        if info["problems"]:
            note += " Problems: " + " ".join(info["problems"][:4])
        if not info["judgment_files"] and not info["log_files"]:
            note = "No judgment list or query log files yet. Put them in the strategy library's judgments/ and query-logs/ folders, or save their checkouts under Artifacts."
        return {**info, "added_queries": added, "summary": note}
    slot = args.get("slot") or ""
    if slot not in SLOTS:
        raise ToolError(f"Slots are {', '.join(SLOTS)}.")
    save_artifact(slot, args.get("value") or "")
    return {"summary": f"Saved the {slot} pointer."}


async def t_ship(args: dict) -> dict:
    action = args.get("action") or ""
    slot = args.get("slot") or "strategy_library"
    if action == "test":
        result = _run_tests(slot)
        return {**result, "summary": "Local tests passed." if result["ok"] else "Local tests failed. See the output."}
    if action == "pr":
        if slot != "strategy_library":
            raise ToolError("search-api, search-ui, the judgment list, and the query logs are read-only. Melody only commits to the strategy library.")
        result = _open_pr(slot)
        return {**result, "summary": f"Opened a PR from branch {result['branch']}."}
    raise ToolError("Use action pr or test.")


# ---------------------------------------------------------------- shipping helpers

def _checkout(slot: str) -> Path:
    value = (list_artifacts().get(slot) or {}).get("value", "").strip()
    if not value:
        raise ToolError(f"Connect {slot} in Artifacts before opening a PR or running tests.")
    path = Path(value).expanduser()
    if not path.exists():
        raise ToolError(f"{slot} is set to {value}, which does not exist. Save a local checkout path.")
    return path if path.is_dir() else path.parent


def _run_tests(slot: str) -> dict:
    path = _checkout(slot)
    result = subprocess.run(["python3", "-m", "pytest", "-q"], cwd=path, capture_output=True, text=True, timeout=120, check=False)
    return {"ok": result.returncode in (0, 5), "code": result.returncode, "path": str(path), "output": ((result.stdout or "") + (result.stderr or ""))[-2000:]}


def _open_pr(slot: str) -> dict:
    path = _checkout(slot)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    branch = f"melody/{slot}-{stamp}"
    target = path / "melody"
    target.mkdir(parents=True, exist_ok=True)
    if slot == "search_api":
        filename = target / "index-mapping.json"
        filename.write_text(json.dumps(index_mapping(), indent=2))
        title = "Add the Melody index mapping"
    else:
        ranked = performance_rows()
        chosen = strategy_by_id(ranked[0]["id"] if ranked else strategies()[0]["id"])
        folder = write_strategy_folder(chosen)
        if folder is None:
            raise ToolError("Connect the strategy library in Artifacts before opening a PR.")
        filename = folder / "search" / "api.py"
        title = f"Record the overall best strategy {chosen['name']}"
    commands = [
        ["git", "checkout", "-b", branch],
        ["git", "add", str(filename.relative_to(path))],
        ["git", "commit", "-m", title],
        ["git", "push", "-u", "origin", branch],
        ["gh", "pr", "create", "--title", title, "--body", "Opened by Melody. Review the diff before merging."],
    ]
    for command in commands:
        result = subprocess.run(command, cwd=path, capture_output=True, text=True, timeout=60, check=False)
        if result.returncode != 0:
            raise ToolError(f"{' '.join(command)} failed: {(result.stderr or result.stdout)[-300:]}")
    return {"ok": True, "branch": branch, "path": str(path)}


# ---------------------------------------------------------------- judge (delegated)

async def t_judge_run(args: dict) -> dict:
    from melody.judge import _estimate_now, start_judge

    if args.get("estimate") in (True, "true", "yes", 1):
        chosen = [_match(args["strategy"])] if args.get("strategy") else None
        est = _estimate_now(chosen)
        who = strategy_label(chosen[0]) if chosen else "every strategy"
        if not est.get("documents"):
            return {**est, "summary": f"Nothing to judge for {who}: every top-10 result already has a grade."}
        return {**est, "summary": f"Judging {who} would grade {est['documents']} documents in {est['calls']} calls, about ${est['usd']:.2f} with {est['model']}" + (" (from billed cost per document)." if est.get("measured") else " (estimated from token prices).")}
    return start_judge(args.get("strategy") or None)


# ---------------------------------------------------------------- the registry

def _schema(properties: dict | None = None, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": properties or {}, "required": required or []}


_S = {"type": "string"}
_NAME = {"type": "string", "description": "Strategy name or id."}


TOOLS: dict[str, dict[str, Any]] = {
    "get_use_case": {
        "description": "Read the saved use case: company, primary user, non-negotiables, documents, intent profiles.",
        "schema": _schema(),
        "run": t_get_use_case,
    },
    "save_use_case": {
        "description": "Change one or more use-case fields. Pass only the fields you are changing.",
        "schema": _schema({"fields": {"type": "object", "description": "Field name to new text."}}, ["fields"]),
        "run": t_save_use_case,
    },
    "list_categories": {
        "description": "List query-shape categories (lanes) and the example searches in each.",
        "schema": _schema(),
        "run": t_list_categories,
    },
    "update_categories": {
        "description": "Edit query categories. infer: read a sample of the documents, the use case, the current categories, and the user's query logs; propose 10 to 12 categories by query shape (single words, misspellings, acronyms, people, places, organizations, lists, questions, and more), move existing queries into the narrower ones (they keep their labels), add new searches the judge finds a relevant document for, and remove nothing (a few cents). Use it when the user starts a test set or asks what people would search for. move: put existing judged queries into a category (created if new), taking them out of their old one. This is how to split a broad category. add: a new category with new searches; the judge grades each one's top results first, and a search with no relevant document is left out. delete | replace (new queries in a replace are checked the same way). audit: the judge checks that every query (or one named category) has a relevant document, reading the dataset's labeled documents too, and removes the ones the collection cannot answer. It costs about $0.0001 per document read.",
        "schema": _schema({
            "action": {"type": "string", "enum": ["infer", "move", "add", "delete", "replace", "audit"]},
            "name": {"type": "string", "description": "The category to add, delete, or move queries into."},
            "queries": {"type": "array", "items": _S, "description": "For move: existing query texts, exactly as listed. For add: new searches."},
            "change": _S,
            "categories": {"type": "array", "items": {"type": "object"}, "description": "For replace: the full list."},
        }, ["action"]),
        "run": t_update_categories,
    },
    "experiment": {
        "description": "Try several values of one setting on unsaved copies of a strategy and score each with the local measure: vector_weight, vector_fields, vector_k, vector_fusion, vector_model, field_weight, stem, fuzzy, exact (these four need field), or llm_rewrite. Leave values empty for a sensible sweep. fixed applies settings to every variant first (for example {\"vector_weight\": 0.3} to sweep vector_k on a strategy without vectors). save_best makes the winner a new strategy (a fork) and measures it. Free except LLM rewriting (about $0.001 per 25 searches, once). Use it whenever the right value is the user's or the data's call.",
        "schema": _schema({
            "name": _NAME,
            "parameter": {"type": "string", "enum": ["vector_weight", "vector_fields", "vector_k", "vector_fusion", "vector_model", "field_weight", "stem", "fuzzy", "exact", "llm_rewrite"]},
            "values": {"type": "array", "items": {}, "description": "Values to try. For vector_fields, each value is a list of fields."},
            "field": {"type": "string", "description": "The field for field_weight, stem, fuzzy, or exact."},
            "fixed": {"type": "object", "description": "Settings applied to every variant before the sweep."},
            "save_best": {"type": "boolean", "description": "Save the best variant as a new strategy and measure it."},
            "judge": {"type": "string", "enum": ["estimate", "run"], "description": "estimate: the cost of grading every variant's unjudged top-10 results, running nothing. run: grade them first, so no variant wins only because others have unjudged results. Costs money; give the estimate first."},
            "new_name": {"type": "string", "description": "A plain name for the saved winner."},
        }, ["name", "parameter"]),
        "run": t_experiment,
    },
    "read_strategy": {
        "description": "Read one strategy: summary, field weights, vector settings, ingest mode, README, and its API files. With no name, list every saved strategy.",
        "schema": _schema({"name": _NAME}),
        "run": t_read_strategy,
    },
    "create_strategy": {
        "description": "Write a new strategy from the saved use case and measure it. Only when the user asks to create or build one. Does not edit an existing strategy.",
        "schema": _schema({"note": {"type": "string", "description": "What the user asked for, in their words."}}),
        "run": t_create_strategy,
    },
    "edit_strategy": {
        "description": "Rename a strategy, or change one field weight, the client expand code, stemming or fuzzy matching on one field, an exact-match boost, enrichment, the vector search weight (hybrid search), or LLM query rewriting. All of these are measured locally. Does not rebuild the index or pull.",
        "schema": _schema({
            "name": _NAME,
            "field": _S,
            "weight": {"type": "number"},
            "client_expand": _S,
            "client_note": {"type": "string", "description": "With client_expand: one plain sentence saying what the code does to a search, for someone who does not read code, for example 'Removes question words like \"is\" and \"good for you\" from yes/no questions.'"},
            "stem_field": {"type": "string", "description": "A searchable field to turn stemming on for."},
            "stem": {"type": "boolean", "description": "False turns stemming off for stem_field."},
            "fuzzy_field": {"type": "string", "description": "A searchable field to turn fuzzy matching on for: a query word of 5 or more letters that the field never contains matches field words one edit away."},
            "fuzzy": {"type": "boolean", "description": "False turns fuzzy matching off for fuzzy_field."},
            "enrich_field": {"type": "string", "description": "A field to fill when a document leaves it empty. Preview it first."},
            "enrich_from": {"type": "string", "description": "The field to read the value from, for example title."},
            "enrich_method": {"type": "string", "enum": ["known_values", "llm", "llm_terms"], "description": "llm_terms writes everyday search terms per document into a new field (for example search_terms) and weights it 1, or weight if given."},
            "enrich": {"type": "boolean", "description": "False removes the enrichment for enrich_field."},
            "exact_field": {"type": "string", "description": "A field to add an exact-match boost on."},
            "exact": {"type": "boolean", "description": "False removes the exact-match boost from exact_field."},
            "vector_weight": {"type": "number", "description": "0 to 1. Adds a vector (dense embedding) leg and blends it with the word score: 0 is words only, 1 is vector search alone. The best value depends on the data; run an experiment rather than guessing."},
            "vector_fields": {"type": "array", "items": _S, "description": "Fields joined and embedded for the vector leg, in order. Default: the title, then the other searchable fields. A small model reads about the first 250 words, so put the field that carries the subject first."},
            "vector_k": {"type": "integer", "description": "How many documents the vector leg returns per search (kNN k; num_candidates is twice that). Default 50."},
            "vector_fusion": {"type": "string", "enum": ["linear", "rrf"], "description": "linear: weighted blend of minmax-scaled scores (uses vector_weight). rrf: reciprocal rank fusion, by rank only, no weight to tune. Default linear."},
            "vector_model": {"type": "string", "description": "Embedding model, from the ones on this machine. Default msmarco-MiniLM-L-12-v3 (trained for search)."},
            "llm_rewrite": {"type": "boolean", "description": "True: before each search, an LLM adds the words a relevant document would likely use (a brand to its generic name, a lay term to the medical one, an abbreviation spelled out). The searcher's words stay. Costs about $0.001 per 25 new searches, once. False turns it off."},
            "as_new": {"type": "boolean", "description": "Make the change on a new copy and leave the named strategy as it is. Use it for experiments."},
            "new_name": {"type": "string", "description": "A new name, 2 to 6 plain words saying what the strategy does, for someone who does not know search jargon, for example 'Typos forgiven in titles' or 'Question words removed'. Never 'variant', 'copy', or 'template'. With as_new it names the copy; alone it renames the strategy."},
        }, ["name"]),
        "run": t_edit_strategy,
    },
    "delete_strategy": {
        "description": "Delete a strategy, its folder in the library, and its index. Only when the user asks for deletion by name.",
        "schema": _schema({"name": _NAME}, ["name"]),
        "run": t_delete_strategy,
    },
    "setup_index": {
        "description": "Create a strategy's index and load the documents. rebuild=true deletes and reloads it. Runs in the background with progress in chat.",
        "schema": _schema({"name": _NAME, "rebuild": {"type": "boolean"}}, ["name"]),
        "run": t_setup_index,
    },
    "ingest": {
        "description": "Read, save, or install a strategy's ingest. action: read | save | install. save never reindexes.",
        "schema": _schema({
            "name": _NAME,
            "action": {"type": "string", "enum": ["read", "save", "install"]},
            "mode": {"type": "string", "enum": ["plain", "own", "pipeline"]},
            "pipeline": _S,
            "processors": {"type": "array", "items": {"type": "object"}},
        }, ["name", "action"]),
        "run": t_ingest,
    },
    "measure": {
        "description": "Save a dated run for one strategy (nDCG@10, per category, timing) after you create or edit it, or when the user asks to measure. To read or compare current scores, use performance instead; it is always current.",
        "schema": _schema({"name": _NAME}, ["name"]),
        "run": t_measure,
    },
    "performance": {
        "description": "The Performance table: strategies ranked by nDCG@10 with the overall best first, judge counts, and today's spend. Give left and right strategies to get each category's score difference from left to right, and what settings differ.",
        "schema": _schema({"left": _NAME, "right": _NAME, "history": {"type": "string", "description": "A strategy: list its measured scores over time."}}),
        "run": t_performance,
    },
    "compare": {
        "description": "Rank one query with two strategies and return both top lists. Optional brands (the facet values) filter the documents to those values of the facet field.",
        "schema": _schema({"query": _S, "left": _NAME, "right": _NAME, "brands": {"type": "array", "items": _S}, "field": _S}, ["query", "right"]),
        "run": t_compare,
    },
    "lane_failures": {
        "description": "The three worst queries in one category for one strategy (default overall best), with their top three results and grades. Use it to explain why a lane is weak.",
        "schema": _schema({"category": _S, "strategy": _NAME}, ["category"]),
        "run": t_lane_failures,
    },
    "results": {
        "description": "List the top results for one query under one strategy, with rank, score, grade, and facets. Defaults to the overall best strategy. With all_strategies true, show the query under every strategy instead: its categories, nDCG@10, and where its first relevant document ranks.",
        "schema": _schema({"query": _S, "strategy": _NAME, "limit": {"type": "integer", "description": "How many results, 1 to 25. Default 10."}, "all_strategies": {"type": "boolean"}}, ["query"]),
        "run": t_results,
    },
    "enrich_preview": {
        "description": "Preview an enrichment before a strategy uses it, with examples. known_values fills an empty field from values the field has elsewhere; llm asks the model to name an empty field's value; llm_terms has the model write the everyday words a searcher would use for each document (lay terms, common names, broader topics) into a new field, which bridges searches whose words the documents never use. LLM methods run once and are cached.",
        "schema": _schema({"field": {"type": "string", "description": "The field to fill. For llm_terms, a new field name such as search_terms."}, "from": _S, "method": {"type": "string", "enum": ["known_values", "llm", "llm_terms"]}, "run_llm": {"type": "boolean"}}, ["from"]),
        "run": t_enrich_preview,
    },
    "explain_score": {
        "description": "Explain why one document ranks where it does for a query: points per field and per matched word, the exact-match and title boosts, next to the document ranked first. Give a document id or a rank.",
        "schema": _schema({"query": _S, "strategy": _NAME, "document_id": _S, "rank": {"type": "integer"}}, ["query"]),
        "run": t_explain_score,
    },
    "playbook": {
        "description": "Read the search relevancy playbook. With no topic: how to tell an impossible query from a fixable one, a symptom-to-technique table, and how to choose a fix. With a topic (a section number like 6.3, or words like 'vector', 'synonyms', 'reranking'): that technique's use, limits, cost, the Elastic feature, and whether it is measured here.",
        "schema": _schema({"topic": {"type": "string"}}),
        "run": t_playbook,
    },
    "find_documents": {
        "description": "Look for documents that contain words, without ranking, and the closest documents by meaning. Use it to check whether a subject exists in the collection. Documents often use other words (generic or scientific names, broader terms), so also look for those before concluding the collection lacks a subject.",
        "schema": _schema({"words": _S, "field": {"type": "string", "description": "One searchable field, or leave empty for all."}, "limit": {"type": "integer"}}, ["words"]),
        "run": t_find_documents,
    },
    "explain_query": {
        "description": "Show which lane a query falls in and the retrieval body one strategy would send for it.",
        "schema": _schema({"query": _S, "strategy": _NAME}, ["query"]),
        "run": t_explain_query,
    },
    "schema": {
        "description": "Read the document schema (title, searchable fields, facets) and how many documents fill each field. Use it when a filter or facet looks empty. Pass title, id, text, or facets to propose a change; it is applied only when confirm is true, after the user agrees to the proposal.",
        "schema": _schema({
            "title": _S,
            "id": _S,
            "text": {"type": "array", "items": _S, "description": "Searchable fields."},
            "facets": {"type": "array", "items": _S, "description": "Fields to filter and facet by."},
            "confirm": {"type": "boolean", "description": "true only after the user agreed to the proposal."},
        }),
        "run": t_schema,
    },
    "judge_run": {
        "description": "Run the LLM judge over unjudged results in the top 10, for every strategy or one chosen strategy. It grades with the general rubric plus any category notes, and never asks rubric questions first. Runs in the background; progress appears in chat. estimate true returns how many documents it would grade and the dollar cost, and runs nothing.",
        "schema": _schema({"strategy": _NAME, "estimate": {"type": "boolean", "description": "True: only report the cost and document count."}}),
        "run": t_judge_run,
    },
    "judgments": {
        "description": "Record a human grade (action grade: query, document_id, grade 1-3) or summarize grading coverage (action gaps).",
        "schema": _schema({
            "action": {"type": "string", "enum": ["grade", "gaps"]},
            "query": _S,
            "document_id": _S,
            "grade": {"type": "integer", "minimum": 1, "maximum": 3},
        }),
        "run": t_judgments,
    },
    "list_questions": {
        "description": "Open questions from the judge: rubric clarifications (when your grades conflict) and low-confidence documents waiting for your answer.",
        "schema": _schema(),
        "run": t_list_questions,
    },
    "answer_question": {
        "description": "Answer an open judge question by id. A document question takes a grade 1, 2, or 3 as the answer. To accept the default rubric instead of answering rubric questions, pass default_rubric with a category name or all.",
        "schema": _schema({"question_id": _S, "answer": _S, "default_rubric": {"type": "string", "description": "A category name, or all, to accept the default rubric."}}),
        "run": t_answer_question,
    },
    "cluster_status": {
        "description": "Read index size and node CPU and memory from the connected cluster. include_mapping adds the mapping.",
        "schema": _schema({"include_mapping": {"type": "boolean"}}),
        "run": t_cluster_status,
    },
    "artifacts": {
        "description": "List artifact pointers, save one, or read the user's own judgment lists and query logs. action: list | save (slot, value) | imports (reads the strategy library's judgments/ and query-logs/ folders and the judgment list and query log checkouts; adds judged queries to categories; reports counts, top searches, and problems). search-api, search-ui, judgment list, and query logs are read-only to Melody.",
        "schema": _schema({"action": {"type": "string", "enum": ["list", "save", "imports"]}, "slot": {"type": "string", "enum": list(SLOTS)}, "value": _S}, ["action"]),
        "run": t_artifacts,
    },
    "strategy_library": {
        "description": "Pull the strategy library into Melody, or commit strategy folders to it. action: pull | publish.",
        "schema": _schema({"action": {"type": "string", "enum": ["pull", "publish"]}, "name": _NAME}, ["action"]),
        "run": t_strategy_library,
    },
    "ship": {
        "description": "Run local tests on a connected checkout, or open a PR from it. action: test | pr. Only when the user asks.",
        "schema": _schema({"action": {"type": "string", "enum": ["test", "pr"]}, "slot": {"type": "string", "enum": list(SLOTS)}}, ["action"]),
        "run": t_ship,
    },
}

def schemas(for_model: bool = False) -> list[dict]:
    """Tool definitions. Anthropic-style for the chat model; MCP-style for the MCP server."""
    if for_model:
        return [{"name": n, "description": t["description"], "input_schema": t["schema"]} for n, t in TOOLS.items()]
    return [{"name": n, "description": t["description"], "inputSchema": t["schema"]} for n, t in TOOLS.items()]


async def call_tool(name: str, arguments: dict | None = None) -> dict:
    """Run one tool. Raises ToolError for problems the user can fix."""
    if name not in TOOLS:
        raise ToolError(f"Unknown tool {name}.")
    return await TOOLS[name]["run"](arguments or {})
