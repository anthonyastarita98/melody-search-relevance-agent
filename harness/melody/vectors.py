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
_MODEL = None
_DOCS: dict[str, tuple[list[str], object]] = {}
_QUERIES: dict[str, object] = {}


def _model_path() -> Path | None:
    for base in _CACHE_DIRS:
        for candidate in (base / f"sentence-transformers_{MODEL_NAME}", base / MODEL_NAME):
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


def _model():
    global _MODEL
    with _LOCK:
        if _MODEL is None:
            os.environ.setdefault("HF_HUB_OFFLINE", "1")
            os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
            from sentence_transformers import SentenceTransformer

            _MODEL = SentenceTransformer(str(_model_path()), device="cpu")
        return _MODEL


def _vector_dir() -> Path:
    from melody.store import workspace_dir

    path = workspace_dir() / "vectors"
    path.mkdir(parents=True, exist_ok=True)
    return path


def document_text(product: dict, schema: dict) -> str:
    """What gets embedded for one document: the title, then the other searchable fields."""
    title = schema.get("title") or "title"
    parts = [str(product.get(title) or "")]
    parts += [str(product.get(f) or "") for f in schema.get("text") or [] if f != title]
    return " ".join(p for p in parts if p and p.lower() != "none")[:2000]


def document_vectors(products: list[dict], schema: dict):
    """(ids, matrix) for these documents, normalized. Cached in memory and on disk by content."""
    import numpy as np

    texts = [document_text(p, schema) for p in products]
    ids = [str(p["id"]) for p in products]
    key = hashlib.sha1((MODEL_NAME + "\n" + "\n".join(i + "\t" + t for i, t in zip(ids, texts))).encode()).hexdigest()[:16]
    if key in _DOCS:
        return _DOCS[key]
    path = _vector_dir() / f"{MODEL_NAME}-{key}.npy"
    if path.exists():
        matrix = np.load(path)
    else:
        matrix = _model().encode(texts, batch_size=32, normalize_embeddings=True, show_progress_bar=False).astype("float32")
        np.save(path, matrix)
    _DOCS[key] = (ids, matrix)
    return _DOCS[key]


def query_vector(text: str):
    vec = _QUERIES.get(text)
    if vec is None:
        vec = _model().encode([text], normalize_embeddings=True, show_progress_bar=False)[0].astype("float32")
        if len(_QUERIES) > 5000:
            _QUERIES.clear()
        _QUERIES[text] = vec
    return vec


def nearest(text: str, products: list[dict], schema: dict, k: int = VECTOR_K) -> dict[str, float]:
    """The top k documents by meaning for one search, as {id: cosine similarity}."""
    import numpy as np

    if not text.strip():
        return {}
    ids, matrix = document_vectors(products, schema)
    sims = matrix @ query_vector(text)
    top = np.argsort(-sims)[:k]
    return {ids[i]: float(sims[i]) for i in top}


def vectors_by_id(products: list[dict], schema: dict) -> dict[str, list[float]]:
    """Every document's embedding by id, for indexing a strategy that uses the vector leg."""
    ids, matrix = document_vectors(products, schema)
    return {doc: matrix[i].tolist() for i, doc in enumerate(ids)}
