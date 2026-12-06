"""The dataset a workspace searches: documents, judged queries, and its use case.

The default is the ESCI shopping sample. Other datasets live in data/datasets/<name>.json, and the
choice is kept in active_dataset.txt next to the workspace, so each dataset has its own workspace file.
"""

import json
import os
import re
from pathlib import Path

DATA_ROOT = Path(__file__).resolve().parents[1] / "data"
SAMPLE_PATH = DATA_ROOT / "esci_sample.json"
DATASETS_DIR = DATA_ROOT / "datasets"
DEFAULT_DATASET = "esci"
_LOADED: dict = {}


def _pointer() -> Path:
    from melody.store import workspace_dir

    return workspace_dir() / "active_dataset.txt"


def active_dataset() -> str:
    try:
        name = _pointer().read_text().strip()
    except OSError:
        return DEFAULT_DATASET
    return name if name == DEFAULT_DATASET or dataset_path(name).exists() else DEFAULT_DATASET


def set_active_dataset(name: str) -> str:
    name = clean_name(name)
    if name != DEFAULT_DATASET and not dataset_path(name).exists():
        raise ValueError(f"No dataset named {name}.")
    path = _pointer()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(name)
    return name


def clean_name(name: str) -> str:
    return re.sub(r"[^a-z0-9_-]", "", str(name or "").lower())[:40] or DEFAULT_DATASET


def dataset_path(name: str) -> Path:
    name = clean_name(name)
    return SAMPLE_PATH if name == DEFAULT_DATASET else DATASETS_DIR / f"{name}.json"


def available_datasets() -> list[dict]:
    out = []
    for name in [DEFAULT_DATASET] + sorted(p.stem for p in DATASETS_DIR.glob("*.json")):
        try:
            data = _read(dataset_path(name))
        except (OSError, ValueError):
            continue
        out.append({"name": name, "source": data.get("source", ""), "task": data.get("task", ""),
                    "label": data.get("label") or data.get("task") or name, "description": data.get("description", ""),
                    "documents": len(data.get("products") or []), "queries": len(data.get("queries") or [])})
    return out


def _read(path: Path) -> dict:
    stamp = (str(path), path.stat().st_mtime_ns)
    if _LOADED.get("stamp") != stamp:
        _LOADED.clear()
        _LOADED.update(stamp=stamp, data=json.loads(path.read_text()))
    return _LOADED["data"]


def load_example() -> dict:
    """The active dataset. Parsed once per file change; callers must not modify it."""
    return _read(dataset_path(active_dataset()))
