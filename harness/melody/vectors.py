"""A local vector leg: dense embeddings for documents and searches, so hybrid search can be measured here.

The model is a small sentence-transformers retrieval model read from the local cache (no download, no network).
Document vectors are computed once per dataset and kept on disk. Like an Elasticsearch kNN retriever, the leg
returns only the top VECTOR_K documents for a search; the rest get nothing from it.
"""

from __future__ import annotations

import hashlib
import os
import threading
from pathlib import Path

VECTOR_K = 50  # Documents the vector leg returns per search, like knn k.
MODEL_NAME = os.environ.get("MELODY_VECTOR_MODEL", "msmarco-MiniLM-L-12-v3")
_CACHE_DIRS = [
    Path.home() / ".cache/torch/sentence_transformers",
    Path.home() / ".cache/huggingface/hub",
]

_LOCK = threading.Lock()
_MODELS: dict[str, object] = {}
KNOWN_MODELS = {
    "msmarco-MiniLM-L-12-v3": "trained for search: short queries against passages",
    "all-MiniLM-L12-v2": "general sentence similarity",
}
_DOCS: dict[str, tuple[list[str], object]] = {}
_QUERIES: dict[tuple, object] = {}
_BY_LIST: dict[tuple, tuple] = {}


def models() -> list[str]:
    """Embedding models on this machine that the vector leg can use."""
    return [name for name in KNOWN_MODELS if _model_path(name) is not None]


def _model_path(name: str | None = None) -> Path | None:
    name = name or MODEL_NAME
    for base in _CACHE_DIRS:
        for candidate in (base / f"sentence-transformers_{name}", base / name):
            if candidate.exists():
                return candidate
    return None


def available() -> bool:
    """True when the embedding model is on this machine and sentence-transformers is installed."""
    if os.environ.get("MELODY_NO_VECTORS"):
        return False
    if _model_path() is None:
        return False
    try:
        import sentence_transformers  # noqa: F401
    except Exception:
        return False
    return True


def unavailable_reason() -> str:
    if _model_path() is None:
        return f"The embedding model {MODEL_NAME} is not on this machine."
    return "sentence-transformers is not installed."


def _model(name: str | None = None):
    name = name or MODEL_NAME
    with _LOCK:
        if name not in _MODELS:
            os.environ.setdefault("HF_HUB_OFFLINE", "1")
            os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
            from sentence_transformers import SentenceTransformer

            path = _model_path(name)
            if path is None:
                raise ValueError(f"The embedding model {name} is not on this machine.")
            _MODELS[name] = SentenceTransformer(str(path), device="cpu")
        return _MODELS[name]


def _vector_dir() -> Path:
    from melody.store import workspace_dir

    path = workspace_dir() / "vectors"
    path.mkdir(parents=True, exist_ok=True)
    return path


def document_text(product: dict, schema: dict, fields: list[str] | None = None) -> str:
    """What gets embedded for one document: the chosen fields joined in order (by default the title, then the other
    searchable fields). A small model reads about the first 250 words, so a long field after the title is cut short."""
    title = schema.get("title") or "title"
    chosen = fields or [title] + [f for f in schema.get("text") or [] if f != title]
    parts = [str(product.get(f) or "") for f in chosen]
    return " ".join(p for p in parts if p and p.lower() != "none")[:2000]


def document_vectors(products: list[dict], schema: dict, fields: list[str] | None = None, model: str | None = None):
    """(ids, matrix) for these documents, normalized. Cached in memory and on disk by model and content."""
    import numpy as np

    model = model or MODEL_NAME
    # The same document list is searched many times; remember its matrix by identity, so the text is built once.
    memo_key = (id(products), tuple(fields or ()), model, tuple(schema.get("text") or ()), schema.get("title"))
    memo = _BY_LIST.get(memo_key)
    if memo is not None and memo[0] is products:
        return memo[1]
    texts = [document_text(p, schema, fields) for p in products]
    ids = [str(p["id"]) for p in products]
    key = hashlib.sha1((model + "\n" + "\n".join(i + "\t" + t for i, t in zip(ids, texts))).encode()).hexdigest()[:16]
    if key in _DOCS:
        _BY_LIST[memo_key] = (products, _DOCS[key])
        return _DOCS[key]
    path = _vector_dir() / f"{model}-{key}.npy"
    if path.exists():
        matrix = np.load(path)
    else:
        matrix = _model(model).encode(texts, batch_size=32, normalize_embeddings=True, show_progress_bar=False).astype("float32")
        np.save(path, matrix)
    _DOCS[key] = (ids, matrix)
    if len(_BY_LIST) > 32:
        _BY_LIST.clear()
    _BY_LIST[memo_key] = (products, _DOCS[key])
    return _DOCS[key]


def query_vector(text: str, model: str | None = None):
    model = model or MODEL_NAME
    vec = _QUERIES.get((model, text))
    if vec is None:
        vec = _model(model).encode([text], normalize_embeddings=True, show_progress_bar=False)[0].astype("float32")
        if len(_QUERIES) > 5000:
            _QUERIES.clear()
        _QUERIES[(model, text)] = vec
    return vec


def prefetch(texts: list[str], model: str | None = None) -> None:
    """Embed many searches in batches, which is far faster than one at a time."""
    model = model or MODEL_NAME
    todo = list(dict.fromkeys(t for t in texts if t and t.strip() and (model, t) not in _QUERIES))
    if not todo:
        return
    matrix = _model(model).encode(todo, batch_size=64, normalize_embeddings=True, show_progress_bar=False).astype("float32")
    for text, vec in zip(todo, matrix):
        _QUERIES[(model, text)] = vec


def nearest(text: str, products: list[dict], schema: dict, k: int = VECTOR_K, fields: list[str] | None = None, model: str | None = None) -> dict[str, float]:
    """The top k documents by meaning for one search, as {id: cosine similarity}."""
    import numpy as np

    if not text.strip():
        return {}
    ids, matrix = document_vectors(products, schema, fields, model)
    sims = matrix @ query_vector(text, model)
    top = np.argsort(-sims)[:k]
    return {ids[i]: float(sims[i]) for i in top}


def vectors_by_id(products: list[dict], schema: dict, fields: list[str] | None = None, model: str | None = None) -> dict[str, list[float]]:
    """Every document's embedding by id, for indexing a strategy that uses the vector leg."""
    ids, matrix = document_vectors(products, schema, fields, model)
    return {doc: matrix[i].tolist() for i, doc in enumerate(ids)}
