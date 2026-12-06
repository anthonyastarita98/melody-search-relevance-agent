"""Sandbox index for the sample documents.

Writes only the configured index (melody-esci unless overridden). Search
uses field weights from the query plan. The model's query JSON is shown
in the plan and is not sent to the cluster.
"""

from __future__ import annotations

import json
import os
import re

import httpx

from melody.envfile import load_env
from melody.text import plain_text

INDEX_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,60}$")
# The live index is never written by Melody. Its name is reserved, and writes go to melody-* only.
RESERVED_INDEXES = {"melody-esci"}
CATALOG_DEFAULT = "melody-catalog"


def _writable(name: str) -> bool:
    return bool(name) and name.startswith("melody-") and name not in RESERVED_INDEXES and bool(INDEX_NAME.match(name))


def cluster_settings() -> dict[str, str]:
    env = load_env()
    index = (env.get("ELASTICSEARCH_INDEX") or CATALOG_DEFAULT).strip()
    if not INDEX_NAME.match(index) or index in RESERVED_INDEXES:
        index = CATALOG_DEFAULT
    return {
        "url": (env.get("ELASTICSEARCH_URL") or "").strip().rstrip("/"),
        "api_key": (env.get("ELASTICSEARCH_API_KEY") or "").strip(),
        "index": index,
    }


def configured() -> bool:
    saved = cluster_settings()
    return bool(saved["url"] and saved["api_key"])


def index_mapping(schema: dict | None = None, analysis: dict | None = None, extra_fields: list[str] | None = None, vector_dims: int = 0) -> dict:
    """The index settings and mapping for the document schema. The schema also goes into the mapping's _meta.
    A strategy's analysis (for example {"title": ["stem"]}) gives those fields a minimal English stemmer, the same folding the local measure uses."""
    from melody.schema import mapping_properties, schema_meta

    if schema is None:
        from melody.store import get_document_schema

        schema = get_document_schema()
    properties = _with_analysis(mapping_properties(schema), analysis or {})
    # Fields a strategy's enrichment adds (for example search_terms) are searchable text too.
    for field in extra_fields or []:
        properties.setdefault(field, {"type": "text", "analyzer": "product_text"})
    if vector_dims:
        # Filled by Melody at index time with the same embedding model the local measure uses.
        properties[VECTOR_FIELD] = {"type": "dense_vector", "dims": vector_dims, "index": True, "similarity": "cosine"}
    return {
        "settings": {
            "analysis": {
                "char_filter": {"html": {"type": "html_strip"}},
                "filter": {"minimal_english_stem": {"type": "stemmer", "language": "minimal_english"}},
                "analyzer": {
                    "product_text": {
                        "tokenizer": "standard",
                        "char_filter": ["html"],
                        "filter": ["lowercase", "asciifolding"],
                    },
                    "product_text_stem": {
                        "tokenizer": "standard",
                        "char_filter": ["html"],
                        "filter": ["lowercase", "asciifolding", "minimal_english_stem"],
                    },
                },
            }
        },
        "mappings": {
            "_meta": schema_meta(schema),
            "properties": properties,
        },
    }


def _with_analysis(properties: dict, analysis: dict) -> dict:
    for field, options in analysis.items():
        if field in properties and "stem" in (options or []):
            properties[field] = dict(properties[field], analyzer="product_text_stem")
    return properties


async def write_schema_meta(schema: dict) -> dict:
    """Write the schema into the mapping _meta of every melody index that exists. Other indexes are never touched."""
    from melody.schema import mapping_properties, schema_meta
    from melody.store import strategies

    saved = cluster_settings()
    if not saved["url"] or not saved["api_key"]:
        return {"connected": False, "written": [], "note": "No cluster is connected. The schema is saved here and will be written when one is."}
    names = [saved["index"]] + [row.get("index") or strategy_index_name(row["id"]) for row in strategies()]
    written, skipped, errors = [], [], []
    body = {"_meta": schema_meta(schema), "properties": mapping_properties(schema)}
    async with httpx.AsyncClient(timeout=30) as client:
        headers = _headers(saved["api_key"])
        for name in dict.fromkeys(names):
            if not _writable(name):
                skipped.append(name)
                continue
            exists = await client.head(f"{saved['url']}/{name}", headers=headers)
            if exists.status_code != 200:
                skipped.append(name)
                continue
            response = await client.put(f"{saved['url']}/{name}/_mapping", headers=headers, json=body)
            if response.status_code >= 300:
                errors.append(f"{name}: {response.text[:160]}")
            else:
                written.append(name)
    return {"connected": True, "written": written, "skipped": skipped, "errors": errors}


VECTOR_FIELD = "embedding"
QUERY_VECTOR = "{{query_vector}}"  # The search API puts the embedded query here.


def search_body(query: str, weights: dict[str, float], brands: list[str] | None = None, facet: str = "", title: str = "title", fuzzy_fields: list[str] | None = None, vector_weight: float = 0.0, vector_k: int = 50, fusion: str = "linear") -> dict:
    fuzzy_fields = [f for f in (fuzzy_fields or []) if weights.get(f)]
    fields = [f"{name}^{weight:g}" for name, weight in weights.items() if weight and name not in fuzzy_fields]
    if not fields and not fuzzy_fields:
        fields = [title]
    multi = {
        "multi_match": {
            "query": query,
            "fields": fields,
            "type": "best_fields",
        }
    }
    if fuzzy_fields:
        # Fuzzy fields get their own clause so plain fields keep exact spelling. AUTO:5,8 leaves words under 5 letters exact.
        fuzzy = {"multi_match": {"query": query, "fields": [f"{f}^{weights[f]:g}" for f in fuzzy_fields], "type": "best_fields", "fuzziness": "AUTO:5,8", "prefix_length": 1}}
        multi = {"dis_max": {"queries": [multi, fuzzy] if fields else [fuzzy]}}
    chosen = [value for value in (brands or []) if value]
    query_clause = multi
    if chosen and facet:
        query_clause = {"bool": {"must": [multi], "filter": [{"terms": {f"{facet}.raw": chosen}}]}}
    source = list(dict.fromkeys([title, *weights.keys()]))
    if vector_weight:
        # Hybrid: word matching and kNN, each scaled 0 to 1 by minmax and blended, as the local measure scores it.
        knn = {"knn": {"field": VECTOR_FIELD, "query_vector": QUERY_VECTOR, "k": vector_k, "num_candidates": vector_k * 2}}
        if chosen and facet:
            knn["knn"]["filter"] = [{"terms": {f"{facet}.raw": chosen}}]
        if fusion == "rrf":
            # Reciprocal rank fusion: by rank only, so there is no weight.
            return {"size": 10, "_source": source, "retriever": {"rrf": {"retrievers": [{"standard": {"query": query_clause}}, knn],
                                                                        "rank_window_size": max(vector_k, 50), "rank_constant": 60}}}
        legs = [{"retriever": knn, "weight": round(vector_weight, 3), "normalizer": "minmax"}]
        if vector_weight < 1:
            legs.insert(0, {"retriever": {"standard": {"query": query_clause}}, "weight": round(1 - vector_weight, 3), "normalizer": "minmax"})
        return {"size": 10, "_source": source, "retriever": {"linear": {"retrievers": legs, "rank_window_size": max(vector_k, 50)}}}
    return {
        "size": 10,
        "_source": source,
        "query": query_clause,
    }


def _headers(api_key: str) -> dict[str, str]:
    return {"authorization": f"ApiKey {api_key}", "content-type": "application/json"}


async def ensure_catalog(products: list[dict]) -> dict:
    saved = cluster_settings()
    if not saved["url"] or not saved["api_key"]:
        raise RuntimeError("No Elasticsearch URL or API key is configured.")
    index = saved["index"]
    if not _writable(index):
        raise RuntimeError(f"{index} is reserved. Melody writes only to melody-* indexes other than melody-esci.")
    mapping = index_mapping()
    async with httpx.AsyncClient(timeout=30) as client:
        headers = _headers(saved["api_key"])
        existing = await client.head(f"{saved['url']}/{index}", headers=headers)
        if existing.status_code < 400:
            return {"index": index, "documents": len(products), "created": False}
        created = await client.put(f"{saved['url']}/{index}", headers=headers, json=mapping)
        if created.status_code >= 400:
            raise RuntimeError(f"Could not create index {index} ({created.status_code}).")
        lines = []
        for product in products:
            lines.append(json.dumps({"index": {"_id": product["id"]}}))
            lines.append(json.dumps({
                "title": plain_text(product.get("title", "")),
                "brand": plain_text(product.get("brand", "")),
                "description": plain_text(product.get("description", "")),
            }))
        bulk = await client.post(
            f"{saved['url']}/{index}/_bulk",
            headers={**headers, "content-type": "application/x-ndjson"},
            content=("\n".join(lines) + "\n").encode(),
        )
        if bulk.status_code >= 400 or bulk.json().get("errors"):
            raise RuntimeError(f"Indexing the sample failed ({bulk.status_code}).")
        await client.post(f"{saved['url']}/{index}/_refresh", headers=headers)
    return {"index": index, "documents": len(products), "created": True}


def strategy_index_name(strategy_id: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", (strategy_id or "").lower()).strip("-") or "strategy"
    name = f"melody-{slug}"[:61].strip("-")
    catalog = cluster_settings()["index"]
    if name == catalog or not INDEX_NAME.match(name):
        raise ValueError("That strategy needs its own index name.")
    return name


def _may_call_cluster() -> bool:
    return configured() and not os.environ.get("PYTEST_CURRENT_TEST")


def _product_line(product: dict, extra_fields: list[str] | None = None, vector: list[float] | None = None) -> str:
    """One document for the bulk API: every schema field, any enrichment fields, and the embedding when the strategy has one."""
    from melody.store import get_document_schema

    schema = get_document_schema()
    fields = list(dict.fromkeys([schema["title"], *schema["text"], *schema["facets"], *(extra_fields or [])]))
    line = {field: plain_text(product.get(field, "")) for field in fields}
    if vector is not None:
        line[VECTOR_FIELD] = [round(float(x), 6) for x in vector]
    return json.dumps(line)


def _index_products(client, base_url: str, index: str, products: list[dict], headers: dict, pipeline: str = "", on_progress=None, extra_fields: list[str] | None = None, vectors: dict | None = None) -> None:
    total = len(products)
    if on_progress:
        on_progress(0, total)
    target = f"{base_url}/{index}/_bulk"
    if pipeline:
        target += f"?pipeline={pipeline}"
    sent = 0
    step = 40
    while sent < total:
        chunk = products[sent:sent + step]
        lines = []
        for product in chunk:
            lines.append(json.dumps({"index": {"_id": product["id"]}}))
            lines.append(_product_line(product, extra_fields, (vectors or {}).get(str(product["id"]))))
        bulk = client.post(
            target,
            headers={**headers, "content-type": "application/x-ndjson"},
            content=("\n".join(lines) + "\n").encode(),
        )
        if bulk.status_code >= 400 or bulk.json().get("errors"):
            raise RuntimeError(f"Indexing {index} failed ({bulk.status_code}).")
        sent += len(chunk)
        if on_progress:
            on_progress(sent, total)
    client.post(f"{base_url}/{index}/_refresh", headers=headers)


def strategy_pipeline_name(strategy_id: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", (strategy_id or "").lower()).strip("-") or "strategy"
    name = f"melody-{slug}-ingest"
    if len(name) > 61:
        name = name[:61].strip("-")
    if not name.endswith("-ingest"):
        name = name[:54].strip("-") + "-ingest"
    if not INDEX_NAME.match(name):
        raise ValueError("That strategy needs its own pipeline name.")
    return name


def install_ingest_pipeline(name: str, processors: list[dict], description: str = "") -> dict:
    """Put one strategy pipeline on the cluster. Plain reindexing does not call this."""
    if not name.startswith("melody-") or not name.endswith("-ingest") or not INDEX_NAME.match(name):
        raise ValueError("Melody only installs a pipeline that belongs to a strategy.")
    if not _may_call_cluster():
        return {"pipeline": name, "installed": False, "note": "No cluster is connected."}
    saved = cluster_settings()
    body = {"description": description or "Melody strategy ingest.", "processors": processors}
    with httpx.Client(timeout=30) as client:
        response = client.put(
            f"{saved['url']}/_ingest/pipeline/{name}",
            headers=_headers(saved["api_key"]),
            json=body,
        )
    if response.status_code >= 400:
        raise RuntimeError(f"Could not install pipeline {name} ({response.status_code}).")
    return {"pipeline": name, "installed": True}


def delete_ingest_pipeline(name: str) -> None:
    """Delete a pipeline Melody installed for a strategy."""
    if not name or not name.startswith("melody-") or not name.endswith("-ingest") or not INDEX_NAME.match(name):
        raise ValueError("Melody only deletes a pipeline that belongs to a strategy.")
    if not _may_call_cluster():
        return
    saved = cluster_settings()
    with httpx.Client(timeout=30) as client:
        response = client.delete(f"{saved['url']}/_ingest/pipeline/{name}", headers=_headers(saved["api_key"]))
    if response.status_code >= 400 and response.status_code != 404:
        raise RuntimeError(f"Could not delete pipeline {name} ({response.status_code}).")


def ensure_strategy_index(name: str, products: list[dict], pipeline: str = "", on_progress=None, attach_pipeline: bool = False, analysis: dict | None = None, extra_fields: list[str] | None = None, vectors: dict | None = None) -> dict:
    """Create one strategy index when it is missing. An existing index stays as it is."""
    catalog = cluster_settings()["index"]
    if name == catalog or not _writable(name):
        raise ValueError("Melody only creates an index for a strategy.")
    if not _may_call_cluster():
        return {"index": name, "documents": 0, "created": False, "pipeline": pipeline}
    saved = cluster_settings()
    headers = _headers(saved["api_key"])
    dims = len(next(iter(vectors.values()))) if vectors else 0
    mapping = index_mapping(analysis=analysis, extra_fields=extra_fields, vector_dims=dims)
    if attach_pipeline and pipeline:
        mapping["settings"]["index"] = {"default_pipeline": pipeline}
    with httpx.Client(timeout=120) as client:
        existing = client.head(f"{saved['url']}/{name}", headers=headers)
        if existing.status_code < 400:
            counted = client.get(f"{saved['url']}/{name}/_count", headers=headers)
            documents = counted.json().get("count", 0) if counted.status_code < 400 else 0
            return {"index": name, "documents": documents, "created": False, "pipeline": pipeline}
        created = client.put(f"{saved['url']}/{name}", headers=headers, json=mapping)
        if created.status_code >= 400:
            raise RuntimeError(f"Could not create index {name} ({created.status_code}).")
        _index_products(client, saved["url"], name, products, headers, pipeline, on_progress, extra_fields, vectors)
    return {"index": name, "documents": len(products), "created": True, "pipeline": pipeline}


def setup_strategy_index(name: str, products: list[dict], rebuild: bool = False, pipeline: str = "", on_progress=None, attach_pipeline: bool = False, analysis: dict | None = None, extra_fields: list[str] | None = None, vectors: dict | None = None) -> dict:
    """Create a strategy index, or replace it when rebuild is true. The catalog index stays."""
    if rebuild:
        delete_strategy_index(name)
    report = ensure_strategy_index(name, products, pipeline, on_progress, attach_pipeline, analysis, extra_fields, vectors)
    report["rebuilt"] = bool(rebuild and report.get("created"))
    if not _may_call_cluster():
        report["note"] = "No cluster is connected."
    return report


def delete_strategy_index(name: str) -> None:
    """Delete the index that belongs to one strategy. The shared catalog index stays."""
    catalog = cluster_settings()["index"]
    if not name or name == catalog or not _writable(name):
        raise ValueError("Melody only deletes the index that belongs to a strategy.")
    if not _may_call_cluster():
        return
    saved = cluster_settings()
    with httpx.Client(timeout=30) as client:
        response = client.delete(f"{saved['url']}/{name}", headers=_headers(saved["api_key"]))
    if response.status_code >= 400 and response.status_code != 404:
        raise RuntimeError(f"Could not delete index {name} ({response.status_code}).")


_SETTINGS_NOISE = {
    "uuid",
    "version",
    "creation_date",
    "creation_date_string",
    "provided_name",
    "routing",
    "resize",
    "verified_before_close",
}


def _unwrap(payload: dict, key: str) -> dict:
    if key in payload and isinstance(payload[key], dict):
        return payload[key]
    for value in payload.values():
        if isinstance(value, dict) and isinstance(value.get(key), dict):
            return value[key]
    return {}


async def read_index(index: str) -> dict | None:
    """One index's mapping and settings from the cluster, or None when it is not there (or no cluster is set)."""
    if not configured() or not index:
        return None
    saved = cluster_settings()
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(f"{saved['url']}/{index}", headers=_headers(saved["api_key"]))
    if response.status_code >= 400:
        return None
    body = response.json().get(index) or next(iter(response.json().values()), {})
    settings = (body.get("settings") or {}).get("index") or {}
    return {"mappings": body.get("mappings") or {}, "settings": {"index": {k: v for k, v in settings.items() if k not in _SETTINGS_NOISE}}}


async def read_mapping() -> dict:
    local = index_mapping()["mappings"]
    if not configured():
        return local
    saved = cluster_settings()
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(
            f"{saved['url']}/{saved['index']}/_mapping",
            headers=_headers(saved["api_key"]),
        )
    if response.status_code >= 400:
        return local
    return _unwrap(response.json(), "mappings") or local


async def read_settings() -> dict:
    local = index_mapping()["settings"]
    if not configured():
        return local
    saved = cluster_settings()
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(
            f"{saved['url']}/{saved['index']}/_settings",
            headers=_headers(saved["api_key"]),
        )
    if response.status_code >= 400:
        return local
    settings = _unwrap(response.json(), "settings")
    index = settings.get("index") if isinstance(settings.get("index"), dict) else None
    if index is None:
        return local
    return {"index": {key: value for key, value in index.items() if key not in _SETTINGS_NOISE}}


async def cluster_stats(index: str | None = None) -> dict:
    blank = {"store_size": None, "docs": None, "cpu_percent": None, "memory_percent": None, "note": ""}
    if not configured():
        blank["note"] = "No cluster is connected."
        return blank
    saved = cluster_settings()
    index = index or saved["index"]
    headers = _headers(saved["api_key"])
    async with httpx.AsyncClient(timeout=15) as client:
        stats = await client.get(f"{saved['url']}/{index}/_stats/store,docs", headers=headers)
        nodes = await client.get(f"{saved['url']}/_nodes/stats/os", headers=headers)
    if stats.status_code >= 400:
        blank["note"] = f"Index stats were refused ({stats.status_code})."
        return blank
    total = ((stats.json().get("indices") or {}).get(index) or {}).get("total") or {}
    store = (total.get("store") or {}).get("size") or (total.get("store") or {}).get("size_in_bytes")
    docs = (total.get("docs") or {}).get("count")
    cpu = None
    memory = None
    if nodes.status_code < 400:
        for node in ((nodes.json().get("nodes") or {}).values()):
            os_stats = node.get("os") or {}
            cpu = (os_stats.get("cpu") or {}).get("percent")
            mem = os_stats.get("mem") or {}
            memory = mem.get("used_percent")
            break
    elif nodes.status_code >= 400:
        blank["note"] = f"Node stats were refused ({nodes.status_code})."
    return {
        "store_size": store,
        "docs": docs,
        "cpu_percent": cpu,
        "memory_percent": memory,
        "note": blank["note"],
        "index": index,
    }


async def search(query: str, weights: dict[str, float], brands: list[str] | None = None, index: str | None = None, facet: str = "", title: str = "title") -> list[dict]:
    saved = cluster_settings()
    index = index or saved["index"]
    body = search_body(query, weights, brands, facet, title)
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            f"{saved['url']}/{index}/_search",
            headers=_headers(saved["api_key"]),
            json=body,
        )
    if response.status_code >= 400:
        raise RuntimeError(f"Search failed ({response.status_code}).")
    hits = []
    for rank, hit in enumerate(response.json().get("hits", {}).get("hits", []), start=1):
        source = hit.get("_source") or {}
        hits.append({
            "rank": rank,
            "id": hit.get("_id"),
            "title": source.get("title", ""),
            "brand": source.get("brand", ""),
            "description": source.get("description", ""),
            "score": hit.get("_score") or 0,
        })
    return hits


async def success_at(queries: list[dict], weights: dict[str, float], k: int = 3) -> dict:
    hits = 0
    rows = []
    for item in queries:
        ranked = await search(item["query"], weights)
        relevant = set(item.get("relevant_ids") or [])
        found = next((row["rank"] for row in ranked if row["id"] in relevant), None)
        ok = found is not None and found <= k
        hits += int(ok)
        rows.append({
            "query": item["query"],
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
                for row in ranked[:k]
            ],
        })
    return {
        "k": k,
        "hits": hits,
        "queries": len(queries),
        "rate": round(hits / len(queries), 3) if queries else 0,
        "rows": rows,
        "engine": "elasticsearch",
    }
