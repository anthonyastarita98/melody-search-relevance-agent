"""Saved engagement. The use case in this file is always sent to the model."""

from __future__ import annotations

import contextvars
import csv
import importlib.util
import io
import json
import textwrap
import threading
import os
import re
import shutil
import subprocess
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from melody.example import load_example
from melody.lanes import lane_by_name
from melody.rank import BASELINE_WEIGHTS, OPTIMIZED_FALLBACK

_DATA_ROOT = Path(__file__).resolve().parents[1] / "data"
PATH = _DATA_ROOT / "workspace.json"
UPLOADS = _DATA_ROOT / "uploads"
_team: contextvars.ContextVar[str] = contextvars.ContextVar("melody_team", default="")
MAX_ZIP_BYTES = 80 * 1024 * 1024
MAX_ZIP_FILES = 4000
MAX_ZIP_UNCOMPRESSED = 200 * 1024 * 1024
SLOTS = ("search_api", "search_ui", "strategy_library", "judgments", "query_logs")
USE_CASE_FIELDS = (
    "Who are you?/What is your company?",
    "Primary User Profile",
    "Non-negotiables/Unique query behaviors",
    "Variety of Documents",
    "Intent Profiles (different users, different use cases)",
)


def data_dir() -> Path:
    raw = os.environ.get("MELODY_DATA_DIR", "").strip()
    return Path(raw) if raw else _DATA_ROOT


def team_slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")[:40]
    if not slug:
        raise ValueError("A team needs a name.")
    return slug


def use_team(slug: str):
    return _team.set(slug)


def reset_team(token) -> None:
    _team.reset(token)


def _base_workspace_file() -> Path:
    slug = _team.get()
    if slug:
        return data_dir() / "teams" / slug / "workspace.json"
    if PATH != _DATA_ROOT / "workspace.json":
        return PATH
    if os.environ.get("MELODY_DATA_DIR", "").strip():
        return data_dir() / "workspace.json"
    return PATH


def workspace_dir() -> Path:
    return _base_workspace_file().parent


def workspace_file() -> Path:
    """Each dataset keeps its own workspace, so switching datasets never overwrites the other one."""
    from melody.example import DEFAULT_DATASET, active_dataset

    base = _base_workspace_file()
    name = active_dataset()
    return base if name == DEFAULT_DATASET else base.with_name(f"workspace-{name}.json")


def switch_dataset(name: str) -> dict:
    """Make another dataset active. Its workspace is created from the dataset the first time."""
    from melody.example import set_active_dataset

    set_active_dataset(name)
    return load()


def uploads_dir() -> Path:
    slug = _team.get()
    if slug:
        return data_dir() / "teams" / slug / "uploads"
    if os.environ.get("MELODY_DATA_DIR", "").strip():
        return data_dir() / "uploads"
    return UPLOADS


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_strategies(example: dict) -> tuple[list[dict], list[str]]:
    from melody.schema import infer_schema

    fields = {k for doc in example.get("products") or [] for k, v in doc.items() if isinstance(v, str)}
    if {"title", "brand", "description"} <= fields:
        return [
            {"id": "baseline", "name": "Baseline", "summary": "Title and description weighted equally. Brand is ignored.",
             "field_weights": dict(BASELINE_WEIGHTS), "exact_fields": [], "elasticsearch_query": {}, "lanes": [], "created": _now()},
            {"id": "title-heavier", "name": "Title heavier", "summary": "Title leads, brand is a nudge, description stays light.",
             "field_weights": dict(OPTIMIZED_FALLBACK), "exact_fields": ["brand"], "elasticsearch_query": {}, "lanes": [], "created": _now()},
        ], ["brand"]
    schema = infer_schema((example.get("products") or [])[:400])
    text = [f for f in schema["text"]]
    title = schema["title"]
    return [
        {"id": "baseline", "name": "Baseline", "summary": "Every text field weighted equally.",
         "field_weights": {f: 1.0 for f in text}, "exact_fields": [], "elasticsearch_query": {}, "lanes": [], "created": _now()},
        {"id": "title-heavier", "name": "Title heavier", "summary": f"The {title} counts three times as much as the other fields.",
         "field_weights": {f: (3.0 if f == title else 1.0) for f in text}, "exact_fields": [], "elasticsearch_query": {}, "lanes": [], "created": _now()},
    ], list(schema["facets"])


def _default() -> dict:
    example = load_example()
    account = example.get("account") or {}
    strategies, facets = _default_strategies(example)
    grouped: dict[str, list[str]] = {}
    for item in example.get("queries") or []:
        grouped.setdefault(item.get("category") or "unlabeled", []).append(item["query"])
    return {
        "use_case": {
            # A sample dataset ships a filled-in use case, so a new workspace starts with an example to read.
            **{field: account.get(field) or (example.get("use_case") or {}).get(field, "") for field in USE_CASE_FIELDS},
            "metric": "ndcg@10",
            "grade_scheme": "1-3",
        },
        "artifacts": {slot: {"value": ""} for slot in SLOTS},
        "categories": [
            {"name": name, "queries": queries, "change": lane_by_name(name)["change"]}
            for name, queries in grouped.items()
        ],
        "strategies": strategies,
        "spend": {"day": "", "usd": 0.0, "calls": 0, "stopped": False},
        "judge": {"questions": [], "rubrics": {}},
        "facet_field": facets[0] if facets else "",
        "facet_fields": facets,
        "chat_history": [],
        "documentation": [],
        "judgments": [],
        "runs": [],
    }


_DEFAULT_KEYS = ("use_case", "artifacts", "categories", "strategies", "spend", "judge", "facet_field", "facet_fields",
                 "chat_history", "documentation", "judgments", "runs")
_SCHEMA_CACHE: dict = {}


def load() -> dict:
    path = workspace_file()
    if not path.exists():
        data = _default()
        save(data)
        return data
    data = json.loads(path.read_text())
    # Building the defaults reads the dataset, so only do it when a key is actually missing.
    if any(key not in data for key in _DEFAULT_KEYS):
        base = _default()
        for key, value in base.items():
            data.setdefault(key, value)
    for slot in SLOTS:
        data["artifacts"].setdefault(slot, {"value": ""})
    data.pop("active_strategy_id", None)
    if _number_strategies(data):
        save(data)
    return data


def _number_strategies(data: dict) -> bool:
    """Give every strategy a number, like an issue number. Numbers are never reused. Returns True when any changed."""
    rows = data.get("strategies") or []
    changed = False
    next_number = int(data.get("next_strategy_number") or 1)
    for row in rows:
        if isinstance(row.get("number"), int):
            next_number = max(next_number, row["number"] + 1)
    for row in rows:
        if not isinstance(row.get("number"), int):
            row["number"] = next_number
            next_number += 1
            changed = True
    if int(data.get("next_strategy_number") or 0) != next_number:
        data["next_strategy_number"] = next_number
        changed = True
    return changed


def strategy_label(row: dict) -> str:
    """How a strategy is named to people: '#3 Brand-weighted field boost'."""
    number = row.get("number")
    return f"#{number} {row.get('name') or row.get('id')}" if isinstance(number, int) else str(row.get("name") or row.get("id"))


def save(data: dict) -> dict:
    path = workspace_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Write a temp file and swap it in, so a reader never sees a half-written workspace.
    temp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    temp.write_text(json.dumps(data, indent=2))
    os.replace(temp, path)
    return data


def _clean_entries(entries: list[dict]) -> list[dict]:
    cleaned = []
    for item in entries or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip().lower()
        if kind not in {"bubble", "log", "greeting"}:
            continue
        row = {"kind": kind}
        if kind == "bubble":
            who = str(item.get("who") or "").strip()
            text = str(item.get("text") or "").strip()
            if not who or not text:
                continue
            row["who"] = who
            row["text"] = text
            if isinstance(item.get("options"), list) and item["options"]:
                row["options"] = item["options"][:3]
                row["used"] = bool(item.get("used"))
        elif kind == "greeting":
            row["who"] = "Melody"
        else:
            tool = str(item.get("tool") or "").strip()
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            row["tool"] = tool
            row["text"] = text
            row["bad"] = bool(item.get("bad"))
            if item.get("done"):
                row["done"] = True
        cleaned.append(row)
    return cleaned[-400:]


MAX_CHATS = 12


def chats() -> list[dict]:
    """Chat tabs. An older workspace with one saved transcript becomes the first tab."""
    data = load()
    tabs = data.get("chats")
    if tabs is None:
        tabs = []
        if data.get("chat_history"):
            tabs.append({"id": "chat-1", "title": "", "session_id": "", "entries": data["chat_history"]})
    return tabs


def save_chat(chat_id: str, entries: list[dict], title: str = "", session_id: str | None = None) -> list[dict]:
    """Save one chat tab: its transcript, title, and the agent session it resumes."""
    chat_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(chat_id or ""))[:40] or "chat-1"
    tabs = chats()
    tab = next((t for t in tabs if t["id"] == chat_id), None)
    if tab is None:
        tab = {"id": chat_id, "title": "", "session_id": "", "entries": []}
        tabs.append(tab)
    tab["entries"] = _clean_entries(entries)
    if title:
        tab["title"] = str(title).strip()[:60]
    if session_id is not None:
        tab["session_id"] = re.sub(r"[^a-zA-Z0-9_-]", "", str(session_id))[:80]
    data = load()
    data["chats"] = tabs[-MAX_CHATS:]
    data.pop("chat_history", None)
    save(data)
    return data["chats"]


def delete_chat(chat_id: str) -> list[dict]:
    data = load()
    data["chats"] = [t for t in chats() if t["id"] != chat_id]
    data.pop("chat_history", None)
    save(data)
    return data["chats"]


def save_chat_history(entries: list[dict]) -> list[dict]:
    """Older callers: save into the first chat tab."""
    tabs = chats()
    return save_chat(tabs[0]["id"] if tabs else "chat-1", entries)


def get_use_case() -> dict:
    return load()["use_case"]


def save_use_case(use_case: dict) -> dict:
    data = load()
    current = {field: str(use_case.get(field) or "") for field in USE_CASE_FIELDS}
    current["metric"] = "ndcg@10"
    current["grade_scheme"] = "1-3"
    data["use_case"] = current
    save(data)
    return current


def list_artifacts() -> dict:
    return load()["artifacts"]


def save_artifact(slot: str, value: str) -> dict:
    if slot not in SLOTS:
        raise ValueError(f"Unknown artifact slot {slot}.")
    data = load()
    data["artifacts"][slot] = {"value": (value or "").strip()}
    save(data)
    return data["artifacts"]


def _safe_zip_name(name: str) -> None:
    path = Path(name)
    if path.is_absolute() or ".." in path.parts or name.startswith(("/", "\\")):
        raise ValueError("The zip contains a path that leaves the folder.")


def save_zip(slot: str, payload: bytes, filename: str = "") -> dict:
    if slot not in SLOTS:
        raise ValueError(f"Unknown artifact slot {slot}.")
    if not payload:
        raise ValueError("The zip is empty.")
    if len(payload) > MAX_ZIP_BYTES:
        raise ValueError("That zip is larger than 80 MB.")
    if filename and not filename.lower().endswith(".zip"):
        raise ValueError("Drop a .zip file.")
    try:
        archive = zipfile.ZipFile(io.BytesIO(payload))
    except zipfile.BadZipFile as exc:
        raise ValueError("That file is not a zip.") from exc
    files = [info for info in archive.infolist() if not info.is_dir()]
    if not files:
        raise ValueError("The zip has no files.")
    if len(files) > MAX_ZIP_FILES:
        raise ValueError("That zip has too many files.")
    if sum(info.file_size for info in files) > MAX_ZIP_UNCOMPRESSED:
        raise ValueError("That zip expands past 200 MB.")
    for info in files:
        _safe_zip_name(info.filename)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
    dest = (uploads_dir() / slot / stamp).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    for info in files:
        target = (dest / info.filename).resolve()
        if target != dest and not str(target).startswith(str(dest) + "/"):
            raise ValueError("The zip contains a path that leaves the folder.")
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(info) as source, target.open("wb") as handle:
            handle.write(source.read())
    roots = {Path(info.filename).parts[0] for info in files}
    saved = dest / next(iter(roots)) if len(roots) == 1 and (dest / next(iter(roots))).is_dir() else dest
    return {"slot": slot, "path": str(saved), "artifacts": save_artifact(slot, str(saved))}


def list_categories() -> list[dict]:
    return load()["categories"]


def save_categories(categories: list[dict]) -> list[dict]:
    cleaned = []
    for item in categories:
        name = str(item.get("name") or "").strip()
        queries = [str(query).strip() for query in item.get("queries") or [] if str(query).strip()]
        if name:
            row = {"name": name, "queries": queries}
            change = str(item.get("change") or "").strip()
            if change:
                row["change"] = change
            cleaned.append(row)
    if not cleaned:
        raise ValueError("Keep at least one category.")
    data = load()
    data["categories"] = cleaned
    save(data)
    return cleaned


def list_runs() -> list[dict]:
    return load()["runs"]


def strategies() -> list[dict]:
    return load()["strategies"]


def strategy_by_id(strategy_id: str) -> dict:
    for item in strategies():
        if item["id"] == strategy_id:
            return item
    raise ValueError(f"No strategy named {strategy_id}.")


_GITHUB_REPO = re.compile(r"^(?:https://github\.com/)?([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")
_LIBRARY_README = """# Melody strategy library

Each search strategy has one folder, with a search side and an ingest side.

- `strategies/<id>/search/api.py` is the search API. Copy it into search-api. `GET /search?q=` prepares the searcher's text and returns the Elasticsearch body.
- `strategies/<id>/ingest/` is optional. Plain reindexing uses no pipeline. `own` names a pipeline you already run. `pipeline.json` is a pipeline Melody can put on the cluster.
- `strategies/<id>/performance/` holds a CSV for each performance evaluation.
- `strategies/<id>/README.md` explains the strategy for a customer and for Melody.
- `strategies/<id>/strategy.json` is the short record of the query, the field weights, and the ingest mode.

This repository is separate from search-api and search-ui. Adding a strategy in Melody adds a folder here. Deleting a strategy in Melody removes that folder.
"""


def client_code_location(strategy_id: str) -> str:
    """Where a strategy's client code lives, in words a user can open: the repo and file path, or why there is none."""
    value = str((load().get("artifacts") or {}).get("strategy_library", {}).get("value") or "").strip()
    path = f"strategies/{strategy_id}/search/api.py"
    if not value:
        return f"Saved on the strategy in this workspace. Connect a strategy library under Artifacts to write it to {path}."
    if _GITHUB_REPO.match(value):
        return f"Written to {path} in the {value} repository (https://github.com/{value}/blob/main/{path})."
    return f"Written to {path} in the strategy library at {value}."


def library_checkout() -> Path | None:
    value = str((load().get("artifacts") or {}).get("strategy_library", {}).get("value") or "").strip()
    if not value:
        return None
    path = Path(value).expanduser()
    if path.is_file():
        path = path.parent
    if path.is_dir():
        return path
    if _GITHUB_REPO.match(value):
        return _clone_strategy_repo(value)
    return None


def _clone_strategy_repo(value: str) -> Path:
    match = _GITHUB_REPO.match(value.strip())
    if not match:
        raise ValueError("The strategy library needs a GitHub repo such as owner/name.")
    owner, repo = match.group(1), match.group(2)
    dest = data_dir() / "checkouts" / f"{owner}--{repo}"
    if (dest / ".git").is_dir():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest)
    result = subprocess.run(
        ["gh", "repo", "clone", f"{owner}/{repo}", str(dest)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if result.returncode != 0 or not (dest / ".git").is_dir():
        detail = (result.stderr or result.stdout or "Could not clone the strategy library.").strip()
        raise ValueError(detail[-400:])
    return dest


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _library_readme(root: Path) -> None:
    readme = root / "README.md"
    if not readme.exists():
        readme.write_text(_LIBRARY_README)


def publish_strategy_library(message: str) -> str:
    """Commit strategy-folder changes and push them when the checkout has an origin."""
    root = library_checkout()
    if root is None or not (root / ".git").is_dir():
        return ""
    _library_readme(root)
    status = _git(root, "status", "--porcelain")
    if status.returncode != 0:
        raise ValueError((status.stderr or "git status failed").strip()[-400:])
    if not status.stdout.strip():
        return ""
    added = _git(root, "add", "-A", "--", "strategies", "README.md")
    if added.returncode != 0:
        raise ValueError((added.stderr or "git add failed").strip()[-400:])
    staged = _git(root, "diff", "--cached", "--quiet")
    if staged.returncode == 0:
        return ""
    commit = _git(root, "commit", "-m", message)
    if commit.returncode != 0:
        raise ValueError((commit.stderr or commit.stdout or "git commit failed").strip()[-400:])
    remote = _git(root, "remote")
    if remote.returncode != 0 or "origin" not in remote.stdout.split():
        return "committed"
    branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    name = (branch.stdout or "").strip()
    if not name or name == "HEAD":
        created = _git(root, "checkout", "-B", "main")
        if created.returncode != 0:
            raise ValueError((created.stderr or "Could not create the main branch.").strip()[-400:])
        name = "main"
    push = _git(root, "push", "-u", "origin", name)
    if push.returncode != 0:
        raise ValueError((push.stderr or push.stdout or "git push failed").strip()[-400:])
    return "pushed"


def publish_all_strategies(message: str = "Keep the saved search strategies in the library.") -> dict:
    root = library_checkout()
    if root is None:
        raise ValueError("Connect the strategy library in Artifacts. It is a separate checkout from search-api and search-ui.")
    ids = []
    for strategy in strategies():
        write_strategy_folder(strategy)
        ids.append(strategy["id"])
    _library_readme(root)
    return {"strategies": ids, "published": publish_strategy_library(message)}


_BANNED_CLIENT_CODE = ("import ", "exec(", "eval(", "open(", "__", "subprocess", "os.", "sys.", "compile(", "globals(", "getattr(")


# Client code may use the re module. It is provided by Melody, so the import line is dropped before the check.
_ALLOWED_IMPORT = re.compile(r"^\s*import re\s*$", re.M)


def _without_allowed_imports(source: str) -> str:
    return _ALLOWED_IMPORT.sub("", source or "")


def _client_code_allowed(source: str, limit: int = 1500) -> bool:
    source = _without_allowed_imports(source)
    return not any(word in source for word in _BANNED_CLIENT_CODE) and len(source) <= limit


def split_route(prepared, original: str) -> tuple[str, str]:
    """expand() may return text, or {"text": ..., "strategy": "#2"} to search with another strategy's settings."""
    if isinstance(prepared, dict):
        text = prepared.get("text")
        return (str(text) if text is not None else original), str(prepared.get("strategy") or "").strip()
    if isinstance(prepared, (tuple, list)) and len(prepared) == 2:
        return str(prepared[0]), str(prepared[1] or "").strip()
    return (str(prepared) if prepared is not None else original), ""


def _safe_expand_body(source: str) -> str:
    if not _client_code_allowed(source):
        return '    return text or ""'
    # Keep nested blocks: dedent, drop a leading def line, then indent the whole body once.
    lines = [line for line in textwrap.dedent(source).splitlines() if not line.strip().startswith("def expand")]
    body = textwrap.indent(textwrap.dedent("\n".join(lines)).strip("\n"), "    ")
    if not body.strip():
        body = '    return text or ""'
    if "return " not in body:
        body += '\n    return text or ""'
    return body


def _expand_function(strategy: dict, existing: str) -> str:
    custom = str(strategy.get("client_expand") or "").strip()
    if not custom and existing:
        match = re.search(r"def expand\(text: str\) -> str:.*?(?=\ndef |\Z)", existing, re.S)
        if match:
            return match.group(0).rstrip() + "\n"
    if custom and re.search(r"^def expand\(", textwrap.dedent(custom), re.M) and _client_code_allowed(custom, 3000):
        # Melody sometimes writes the whole function, with a table above it. Keep that as written.
        return textwrap.dedent(_without_allowed_imports(custom)).strip() + "\n"
    body = _safe_expand_body(_without_allowed_imports(custom)) if custom else '    return text or ""'
    return (
        "def expand(text: str) -> str:\n"
        '    """Prepare the searcher\'s text before retrieval. Text expansion belongs here."""\n'
        f"{body}\n"
    )


def _route_bodies() -> dict:
    """Every strategy's query body by its number, so client code can route a query to another strategy."""
    from melody.cluster import search_body

    out = {}
    for row in load().get("strategies") or []:
        weights = {k: float(v) for k, v in (row.get("field_weights") or {}).items() if isinstance(v, (int, float))}
        fuzzy = [f for f, options in (row.get("analysis") or {}).items() if "fuzzy" in (options or [])]
        if row.get("number"):
            out[f"#{row['number']}"] = search_body("{{query}}", weights, fuzzy_fields=fuzzy, vector_weight=_vector_weight(row),
                                                   vector_k=int(row.get("vector_k") or 50), fusion=row.get("vector_fusion") or "linear")
    return out


def _vector_weight(strategy: dict) -> float:
    try:
        return max(0.0, min(1.0, float(strategy.get("vector_weight") or 0)))
    except (TypeError, ValueError):
        return 0.0


def _rewrite_block(on: bool) -> str:
    """The LLM rewrite step for api.py, the same instruction the local measure used."""
    if not on:
        return 'def rewrite(original: str, prepared: str) -> str:\n    return prepared\n'
    from melody.rewrite import MAX_ADDED_WORDS, REWRITE_SYSTEM, _collection

    system = REWRITE_SYSTEM.format(collection=_collection(), max_words=MAX_ADDED_WORDS)
    return f'''# LLM query rewriting: an LLM adds the words relevant documents would likely use. The searcher's words stay.
# Needs the anthropic package and ANTHROPIC_API_KEY. Rewrites are cached in memory by query.
REWRITE_MODEL = "claude-haiku-5-5"
REWRITE_SYSTEM = {json.dumps(system)}
_REWRITES: dict[str, str] = {{}}


def rewrite(original: str, prepared: str) -> str:
    if original not in _REWRITES:
        import anthropic

        reply = anthropic.Anthropic().messages.create(
            model=REWRITE_MODEL, max_tokens=200, system=REWRITE_SYSTEM,
            messages=[{{"role": "user", "content": "1 " + original}}],
        )
        line = "".join(block.text for block in reply.content if block.type == "text").strip()
        words = re.sub(r"^\\s*1[.):]?\\s*", "", line)
        own = set(re.findall(r"[a-z0-9]+", original.lower()))
        kept = [w for w in re.findall(r"[A-Za-z0-9][A-Za-z0-9'-]*", words) if w.lower() not in own and words.strip() != "-"]
        _REWRITES[original] = " ".join(kept[:{MAX_ADDED_WORDS}])
    extra = _REWRITES[original]
    return f"{{prepared}} {{extra}}".strip() if extra else prepared
'''


def _vector_block(on: bool, model: str = "") -> str:
    """The query embedding step for api.py: the same model that embedded the index."""
    if not on:
        return 'def embed(text: str) -> list:\n    raise RuntimeError("This strategy has no vector leg.")\n'
    from melody.vectors import MODEL_NAME as DEFAULT_MODEL

    MODEL_NAME = model or DEFAULT_MODEL

    return f'''# Vector leg: the query is embedded with the model that embedded the index ({MODEL_NAME}).
# Needs the sentence-transformers package. Another model needs the index re-embedded too.
EMBED_MODEL = "sentence-transformers/{MODEL_NAME}"
_MODEL = None


def embed(text: str) -> list:
    global _MODEL
    if _MODEL is None:
        from sentence_transformers import SentenceTransformer

        _MODEL = SentenceTransformer(EMBED_MODEL)
    return [round(float(x), 6) for x in _MODEL.encode([text], normalize_embeddings=True)[0]]
'''


def _strategy_api(strategy: dict, existing: str) -> str:
    from melody.cluster import search_body

    weights = strategy.get("field_weights") or {}
    fuzzy = [f for f, options in (strategy.get("analysis") or {}).items() if "fuzzy" in (options or [])]
    query = search_body("{{query}}", {key: float(value) for key, value in weights.items() if isinstance(value, (int, float))}, fuzzy_fields=fuzzy,
                        vector_weight=_vector_weight(strategy), vector_k=int(strategy.get("vector_k") or 50), fusion=strategy.get("vector_fusion") or "linear")
    expand = _expand_function(strategy, existing)
    uses_vectors = _vector_weight(strategy) > 0 or any(_vector_weight(r) for r in load().get("strategies") or [])
    uses_rewrite = bool(strategy.get("llm_rewrite"))
    return f'''"""Search API for {strategy.get("name") or strategy.get("id")}.

Copy this file into search-api and run it with uvicorn. GET /search?q= prepares
the searcher's text and returns the Elasticsearch body.
"""

import json
import re

from fastapi import FastAPI, Query

{expand}
{_rewrite_block(uses_rewrite)}
{_vector_block(uses_vectors, strategy.get("vector_model") or "")}
QUERY = {json.dumps(query, indent=2)}

# expand() may return {{"text": ..., "strategy": "#2"}} to use another strategy's query. Their bodies are here.
ROUTES = {json.dumps(_route_bodies(), indent=2)}
# Whether each strategy rewrites with the LLM; a routed search follows the strategy it is routed to.
ROUTE_REWRITE = {json.dumps({f"#{r['number']}": bool(r.get("llm_rewrite")) for r in load().get("strategies") or [] if r.get("number")})}

app = FastAPI(title={json.dumps(strategy.get("name") or strategy.get("id"))})


INDEX = {json.dumps(strategy.get("index") or "")}


def search(q: str) -> dict:
    prepared = expand(q)
    body, route = QUERY, ""
    if isinstance(prepared, dict):
        route = str(prepared.get("strategy") or "")
        body = ROUTES.get(route, QUERY)
        prepared = prepared.get("text") or q
    if not route or ROUTE_REWRITE.get(route, False):
        prepared = rewrite(q, prepared)
    text = json.dumps(body).replace("{{{{query}}}}", json.dumps(prepared)[1:-1])
    if '"{{{{query_vector}}}}"' in text:
        text = text.replace('"{{{{query_vector}}}}"', json.dumps(embed(q)))
    return {{"q": prepared, "route": route, "index": INDEX, "elasticsearch": json.loads(text)}}


@app.get("/search")
def search_route(q: str = Query("")):
    return search(q)
'''


def _strategy_readme(strategy: dict, previous: str) -> str:
    marker = "## Notes for Melody"
    notes = ""
    if previous and marker in previous:
        notes = previous.split(marker, 1)[1].strip()
    if not notes:
        notes = (strategy.get("tradeoff") or "").strip() or "Add a note here when the client expansion gets complicated."
    weights = strategy.get("field_weights") or {}
    weight_line = ", ".join(f"{key} {value:g}" for key, value in weights.items() if isinstance(value, (int, float)))
    summary = (strategy.get("summary") or "").strip() or "This strategy ranks title, brand, and description."
    return (
        f"# {strategy.get('name') or strategy.get('id')}\n\n"
        f"{summary}\n\n"
        "## For the customer\n\n"
        "Copy `search/api.py` into the search API. `GET /search?q=` prepares the searcher's text in `expand` and returns the Elasticsearch body for this strategy's index.\n\n"
        "Ingest is optional. `ingest/` can stay on plain reindexing, name your own pipeline, or hold a pipeline Melody installs.\n\n"
        f"## Query\n\nField weights: {weight_line or 'title, brand, and description'}.\n\n"
        f"{marker}\n\n{notes}\n"
    )


def strategy_ingest(strategy: dict | None) -> dict:
    raw = (strategy or {}).get("ingest") or {}
    mode = str(raw.get("mode") or "plain")
    if mode not in {"plain", "own", "pipeline"}:
        mode = "plain"
    processors = raw.get("processors") if isinstance(raw.get("processors"), list) else []
    return {"mode": mode, "pipeline": str(raw.get("pipeline") or ""), "processors": processors}


def _ingest_readme(strategy: dict) -> str:
    ingest = strategy_ingest(strategy)
    pipeline = ingest["pipeline"] or "none"
    return (
        "# Ingest\n\n"
        "Ingest is optional.\n\n"
        "- plain: reindex the documents with no pipeline.\n"
        "- own: use a pipeline that already exists on the cluster. Melody does not create it.\n"
        "- pipeline: `pipeline.json` is installed on the cluster for this strategy.\n\n"
        f"Current mode: {ingest['mode']}. Pipeline: {pipeline}.\n"
    )


def search_api_path(strategy_id: str) -> Path | None:
    root = library_checkout()
    if root is None:
        return None
    folder = root / "strategies" / strategy_id
    modern = folder / "search" / "api.py"
    if modern.is_file():
        return modern
    legacy = folder / "api.py"
    return legacy if legacy.is_file() else modern


def write_strategy_folder(strategy: dict) -> Path | None:
    root = library_checkout()
    if root is None:
        return None
    folder = root / "strategies" / strategy["id"]
    search = folder / "search"
    ingest_dir = folder / "ingest"
    search.mkdir(parents=True, exist_ok=True)
    ingest_dir.mkdir(parents=True, exist_ok=True)
    notes = search / "README.md"
    legacy_notes = folder / "client" / "README.md"
    if not notes.exists():
        copied = legacy_notes.read_text() if legacy_notes.is_file() else ""
        if not copied or copied.startswith("Extra client notes"):
            copied = "The search API is api.py in this folder. Copy it into search-api.\n"
        notes.write_text(copied)
    ingest = strategy_ingest(strategy)
    (ingest_dir / "README.md").write_text(_ingest_readme(strategy))
    pipeline_path = ingest_dir / "pipeline.json"
    if ingest["mode"] == "pipeline":
        pipeline_path.write_text(json.dumps({
            "description": f"Ingest for {strategy.get('name') or strategy.get('id')}.",
            "processors": ingest["processors"],
        }, indent=2) + "\n")
    elif pipeline_path.is_file():
        pipeline_path.unlink()
    payload = {
        "id": strategy.get("id"),
        "name": strategy.get("name"),
        "summary": strategy.get("summary", ""),
        "field_weights": strategy.get("field_weights") or {},
        "exact_fields": strategy.get("exact_fields") or [],
        "elasticsearch_query": strategy.get("elasticsearch_query") or {},
        "client_steps": strategy.get("client_steps") or [],
        "client_expand": strategy.get("client_expand") or "",
        "index": strategy.get("index") or "",
        "ingest": ingest,
        "search": "search",
        "ingest_folder": "ingest",
    }
    (folder / "strategy.json").write_text(json.dumps(payload, indent=2) + "\n")
    api_path = search / "api.py"
    existing = ""
    if api_path.is_file():
        existing = api_path.read_text()
    elif (folder / "api.py").is_file():
        existing = (folder / "api.py").read_text()
    api_path.write_text(_strategy_api(strategy, existing))
    legacy_api = folder / "api.py"
    if legacy_api.is_file():
        legacy_api.unlink()
    legacy_client = folder / "client"
    if legacy_client.is_dir():
        shutil.rmtree(legacy_client)
    readme_path = folder / "README.md"
    previous = readme_path.read_text() if readme_path.is_file() else ""
    readme_path.write_text(_strategy_readme(strategy, previous))
    return folder


def save_strategy_ingest(strategy_id: str, mode: str, pipeline: str = "", processors: list | None = None) -> dict:
    """Record how a strategy is ingested. Does not reindex."""
    chosen = mode.strip().lower()
    if chosen not in {"plain", "own", "pipeline"}:
        raise ValueError("Ingest is plain, own, or pipeline.")
    data = load()
    row = next((item for item in data["strategies"] if item["id"] == strategy_id), None)
    if row is None:
        raise ValueError(f"No strategy named {strategy_id}.")
    cleaned = [item for item in (processors or []) if isinstance(item, dict)]
    if chosen == "pipeline":
        if not cleaned or any(len(item) != 1 for item in cleaned):
            raise ValueError("A Melody pipeline needs a list of processors. Plain reindexing and your own ingest do not.")
        if len(json.dumps(cleaned)) > 20000:
            raise ValueError("That pipeline is too large.")
        from melody.cluster import strategy_pipeline_name

        pipeline_name = strategy_pipeline_name(strategy_id)
    elif chosen == "own":
        pipeline_name = pipeline.strip()
        cleaned = []
        if pipeline_name and not re.fullmatch(r"[a-z][a-z0-9_-]{0,80}", pipeline_name):
            raise ValueError("Your pipeline name has to be a cluster pipeline name.")
    else:
        pipeline_name = ""
        cleaned = []
    row["ingest"] = {"mode": chosen, "pipeline": pipeline_name, "processors": cleaned}
    save(data)
    write_strategy_folder(row)
    publish_strategy_library(f"Update the ingest for {row['name']}.")
    return row["ingest"]


_EXPANDERS: dict[str, tuple[tuple, object]] = {}


def strategy_expander(strategy_id: str):
    """The strategy's expand(text) from its api.py, or None. Cached until the file changes."""
    root = library_checkout()
    if root is None:
        return None
    folder = root / "strategies" / strategy_id
    path = folder / "search" / "api.py"
    if not path.is_file():
        path = folder / "api.py"
    if not path.is_file():
        return None
    key = (str(path), path.stat().st_mtime_ns)
    cached = _EXPANDERS.get(strategy_id)
    if cached and cached[0] == key:
        return cached[1]
    spec = importlib.util.spec_from_file_location(f"melody_strategy_{re.sub(r'[^a-z0-9_]', '_', strategy_id)}", path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    expand = getattr(module, "expand", None)
    fn = expand if callable(expand) else None
    _EXPANDERS[strategy_id] = (key, fn)
    return fn


_SAVED_EXPANDERS: dict[str, object] = {}


def saved_expander(client_expand: str):
    """expand(text) compiled from a strategy's saved client code, for when no strategy library file exists. None for plain code."""
    body = (client_expand or "").strip()
    if body in ("", 'return text or ""', "return text"):
        return None
    if body not in _SAVED_EXPANDERS:
        space: dict = {"re": re}
        exec(compile(_expand_function({"client_expand": body}, ""), "<client_expand>", "exec"), space)
        _SAVED_EXPANDERS[body] = space["expand"]
    return _SAVED_EXPANDERS[body]


def run_expand(client_expand: str, text: str) -> str:
    """Run client code text as the strategy's api.py would, without writing a file. Used to preview its effect."""
    return run_route(client_expand, text)[0]


def run_route(client_expand: str, text: str) -> tuple[str, str]:
    """Run client code as the strategy's api.py would: the text to search and, if it routes, the strategy to search with."""
    source = _expand_function({"client_expand": client_expand}, "")
    space: dict = {"re": re}
    exec(compile(source, "<client_expand>", "exec"), space)  # the same code the strategy's api.py would run
    return split_route(space["expand"](text), text)


def expand_query(strategy_id: str, text: str) -> str:
    expand = strategy_expander(strategy_id)
    if expand is None:
        return text
    try:
        prepared = expand(text)
    except Exception:
        return text
    return str(prepared) if prepared is not None else text


def strategy_readme(strategy_id: str) -> str:
    root = library_checkout()
    if root is None:
        return ""
    path = root / "strategies" / strategy_id / "README.md"
    if not path.is_file():
        return ""
    return path.read_text(errors="replace")[:4000]


def refresh_strategy_library() -> None:
    root = library_checkout()
    if root is None or not (root / ".git").is_dir():
        return
    remote = _git(root, "remote")
    if remote.returncode != 0 or "origin" not in remote.stdout.split():
        return
    head = _git(root, "rev-parse", "--verify", "HEAD")
    if head.returncode != 0:
        return
    result = _git(root, "pull", "--ff-only")
    if result.returncode != 0:
        raise ValueError((result.stderr or result.stdout or "git pull failed").strip()[-400:])


def remove_strategy_folder(strategy_id: str) -> None:
    root = library_checkout()
    if root is None:
        return
    folder = root / "strategies" / strategy_id
    if folder.is_dir():
        shutil.rmtree(folder)


def client_files(strategy_id: str) -> list[str]:
    root = library_checkout()
    if root is None:
        return []
    folder = root / "strategies" / strategy_id
    relative = (
        "README.md",
        "strategy.json",
        "search/api.py",
        "search/README.md",
        "ingest/README.md",
        "ingest/pipeline.json",
        "api.py",
    )
    names = [name for name in relative if (folder / name).is_file()]
    client = folder / "client"
    if client.is_dir():
        names.extend("client/" + str(path.relative_to(client)) for path in sorted(client.rglob("*")) if path.is_file())
    performance = folder / "performance"
    if performance.is_dir():
        names.extend(sorted(str(path.relative_to(folder)) for path in performance.glob("*.csv")))
    return names


def import_strategy_library() -> dict:
    """Read every strategy folder from the strategy library."""
    root = library_checkout()
    if root is None:
        raise ValueError("Connect the strategy library in Artifacts. It is a separate checkout from search-api and search-ui.")
    data = load()
    imported: list[str] = []
    folder = root / "strategies"
    fields = ("name", "summary", "field_weights", "exact_fields", "elasticsearch_query", "client_steps", "client_expand", "index", "ingest")
    if folder.is_dir():
        for child in sorted(path for path in folder.iterdir() if path.is_dir()):
            spec = child / "strategy.json"
            if not spec.is_file():
                continue
            row = json.loads(spec.read_text())
            row["id"] = child.name
            existing = next((item for item in data["strategies"] if item["id"] == row["id"]), None)
            if existing:
                for key in fields:
                    if key in row:
                        existing[key] = row[key]
            else:
                data["strategies"].append({
                    "id": row["id"],
                    "name": row.get("name") or row["id"],
                    "summary": row.get("summary", ""),
                    "field_weights": row.get("field_weights") or {"title": 1, "brand": 0, "description": 1},
                    "exact_fields": row.get("exact_fields") or [],
                    "elasticsearch_query": row.get("elasticsearch_query") or {},
                    "client_expand": row.get("client_expand") or "",
                    "index": row.get("index") or "",
                    "ingest": strategy_ingest(row),
                    "lanes": [],
                    "created": _now(),
                })
            imported.append(row["id"])
    save(data)
    return {"imported": imported}


def _cluster_ready() -> bool:
    """Only build embeddings for an index when a cluster will receive them."""
    from melody.cluster import _may_call_cluster

    return _may_call_cluster()


def strategy_index_inputs(strategy: dict) -> dict:
    """What a strategy's index needs beyond the documents: enrichment fields to map, and embeddings when it blends in vectors."""
    from melody.enrich import enriched_products, rules

    products = enriched_products(strategy)
    extra = [r["field"] for r in rules(strategy) if r["field"] not in get_document_schema()["text"]]
    vectors = None
    try:
        weight = float(strategy.get("vector_weight") or 0)
    except (TypeError, ValueError):
        weight = 0.0
    if weight:
        from melody import vectors as vec

        if vec.available():
            from melody.tools import vector_settings

            v = vector_settings(strategy)
            vectors = vec.vectors_by_id(products, get_document_schema(), v["fields"], v["model"])
    return {"products": products, "extra_fields": extra, "vectors": vectors}


def save_strategy(strategy: dict) -> dict:
    from melody.cluster import ensure_strategy_index, strategy_index_name
    from melody.example import load_example

    data = load()
    previous = next((item for item in data["strategies"] if item["id"] == strategy["id"]), None)
    if previous and "number" in previous:
        strategy["number"] = previous["number"]
    if not strategy.get("index"):
        strategy["index"] = (previous or {}).get("index") or strategy_index_name(strategy["id"])
    if previous is None or not previous.get("index"):
        inputs = strategy_index_inputs(strategy) if _cluster_ready() else {"products": [], "extra_fields": [], "vectors": None}
        ensure_strategy_index(strategy["index"], inputs["products"], analysis=strategy.get("analysis") or {},
                              extra_fields=inputs["extra_fields"], vectors=inputs["vectors"])
    data["strategies"] = [item for item in data["strategies"] if item["id"] != strategy["id"]]
    data["strategies"].append(strategy)
    _number_strategies(data)
    strategy["number"] = next(item["number"] for item in data["strategies"] if item["id"] == strategy["id"])
    save(data)
    root = library_checkout()
    existed = bool(root and (root / "strategies" / strategy["id"] / "strategy.json").is_file())
    write_strategy_folder(strategy)
    verb = "Update" if existed else "Add"
    publish_strategy_library(f"{verb} the search strategy {strategy.get('name') or strategy['id']}.")
    return strategy


def delete_strategy(strategy_id: str) -> dict:
    data = load()
    removed = next((item for item in data["strategies"] if item["id"] == strategy_id), None)
    if removed is None:
        raise ValueError(f"No strategy named {strategy_id}.")
    kept = [item for item in data["strategies"] if item["id"] != strategy_id]
    if not kept:
        raise ValueError("Keep at least one search strategy.")
    from melody.cluster import delete_ingest_pipeline, delete_strategy_index, strategy_index_name

    index_name = removed.get("index") or strategy_index_name(removed["id"])
    delete_strategy_index(index_name)
    ingest = strategy_ingest(removed)
    if ingest["mode"] == "pipeline" and ingest["pipeline"]:
        delete_ingest_pipeline(ingest["pipeline"])
    data["strategies"] = kept
    save(data)
    remove_strategy_folder(strategy_id)
    publish_strategy_library(f"Delete the search strategy {removed['name']}.")
    return removed


def add_category(name: str, queries: list[str] | None = None, change: str = "") -> dict:
    label = name.strip()
    if not label:
        raise ValueError("A category needs a name.")
    incoming = []
    for query in queries or []:
        text = str(query).strip()
        if text and text not in incoming:
            incoming.append(text)
    data = load()
    for item in data["categories"]:
        if item["name"].casefold() == label.casefold():
            saved = list(item.get("queries") or [])
            for query in incoming:
                if query not in saved:
                    saved.append(query)
            item["queries"] = saved
            if change and not item.get("change"):
                item["change"] = change
            save(data)
            return item
    row = {"name": label, "queries": incoming}
    if change:
        row["change"] = change
    data["categories"].append(row)
    save(data)
    return row


def delete_category(name: str) -> dict:
    data = load()
    removed = next((item for item in data["categories"] if item["name"].casefold() == name.strip().casefold()), None)
    if removed is None:
        raise ValueError(f"No category named {name}.")
    kept = [item for item in data["categories"] if item is not removed]
    if not kept:
        raise ValueError("Keep at least one query category.")
    data["categories"] = kept
    save(data)
    return removed


def get_document_schema() -> dict:
    """The schema for this workspace. Inferred from the sample on first use, then kept as saved."""
    from melody.example import load_example
    from melody.schema import infer_schema, normalize_schema

    # Read on every search; cached until the workspace file changes.
    path = workspace_file()
    try:
        stamp = (str(path), path.stat().st_mtime_ns, path.stat().st_size)
    except OSError:
        stamp = None
    if stamp and _SCHEMA_CACHE.get("stamp") == stamp:
        return dict(_SCHEMA_CACHE["schema"])
    data = load()
    saved = data.get("document_schema")
    if isinstance(saved, dict) and saved.get("text"):
        schema = normalize_schema(saved, saved)
        if stamp:
            _SCHEMA_CACHE.update(stamp=stamp, schema=schema)
        return dict(schema)
    inferred = infer_schema(load_example()["products"])
    data["document_schema"] = inferred
    save(data)
    return inferred


def save_document_schema(raw: dict) -> dict:
    """Save an edited schema. A change that needs an index rebuild marks every strategy stale. Measures are kept."""
    from melody.schema import describe_change, normalize_schema, rebuild_needed

    old = get_document_schema()
    new = normalize_schema(raw, old)
    rebuild = rebuild_needed(old, new)
    data = load()
    data["document_schema"] = new
    if rebuild:
        for row in data.get("strategies") or []:
            row["stale"] = True
    save(data)
    return {"old": old, "new": new, "rebuild": rebuild, "changes": describe_change(old, new)}


def set_strategy_stale(strategy_id: str, stale: bool) -> None:
    data = load()
    for row in data.get("strategies") or []:
        if row.get("id") == strategy_id:
            row["stale"] = stale
    save(data)


def facet_fields() -> list[str]:
    """The facet fields are whatever the document schema marks as facets."""
    return list(get_document_schema()["facets"])


def facet_field() -> str:
    fields = facet_fields()
    return fields[0] if fields else ""


def documentation_sections() -> list[dict]:
    rows = load().get("documentation") or []
    return [row for row in rows if isinstance(row, dict)]


def save_doc_section(title: str, body: str) -> dict:
    label = title.strip() or "Notes"
    text = body.strip()
    if not text:
        raise ValueError("Documentation needs text.")
    data = load()
    sections = data.setdefault("documentation", [])
    for section in sections:
        if str(section.get("title", "")).casefold() == label.casefold():
            section["title"] = label
            section["body"] = text
            save(data)
            return section
    row = {"title": label, "body": text}
    sections.append(row)
    save(data)
    return row


def save_judgment(query: str, document_id: str, grade: int, source: str = "human") -> dict:
    text = query.strip()
    doc_id = str(document_id).strip()
    if not text or not doc_id:
        raise ValueError("A judgment needs a query and a document.")
    try:
        stored = int(grade)
    except (TypeError, ValueError) as exc:
        raise ValueError("A judgment grade is 1, 2, or 3.") from exc
    if stored not in (1, 2, 3):
        raise ValueError("A judgment grade is 1, 2, or 3.")
    data = load()
    rows = data.setdefault("judgments", [])
    row = next((item for item in rows if item.get("query") == text), None)
    if row is None:
        row = {"query": text, "grades": {}, "relevant_ids": []}
        rows.append(row)
    if source == "llm" and doc_id in (row.get("grades") or {}) and (row.get("sources") or {}).get(doc_id) == "human":
        return row
    row.setdefault("grades", {})[doc_id] = stored
    row.setdefault("sources", {})[doc_id] = source
    relevant = [str(item) for item in row.get("relevant_ids") or []]
    if stored >= 2 and doc_id not in relevant:
        relevant.append(doc_id)
    if stored < 2:
        relevant = [item for item in relevant if item != doc_id]
    row["relevant_ids"] = relevant
    save(data)
    return row


def judgment_map() -> dict[str, dict]:
    found = {}
    for row in load().get("judgments") or []:
        if isinstance(row, dict) and row.get("query"):
            found[row["query"]] = row
    return found



def write_performance_csv(strategy: dict, report: dict, run_id: str) -> str:
    """Write one evaluation CSV under the strategy and commit it to the strategy library."""
    root = library_checkout()
    if root is None:
        return ""
    folder = root / "strategies" / strategy["id"] / "performance"
    folder.mkdir(parents=True, exist_ok=True)
    filename = f"{run_id}.csv"
    with (folder / filename).open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["query", "category", "ndcg", "points", "available", "grade_0", "grade_1", "grade_2", "relevant_rank"])
        for row in report.get("rows") or []:
            counts = row.get("counts") or {}
            rank = row.get("relevant_rank")
            writer.writerow([
                row.get("query") or "",
                row.get("category") or "",
                row.get("ndcg") if row.get("ndcg") is not None else "",
                round(float(row.get("points") or 0), 4),
                round(float(row.get("available") or 0), 4),
                counts.get("0", 0),
                counts.get("1", 0),
                counts.get("2", 0),
                "" if rank is None else rank,
            ])
    publish_strategy_library(f"Record the performance evaluation for {strategy.get('name') or strategy['id']}.")
    return f"strategies/{strategy['id']}/performance/{filename}"


def add_run(run: dict) -> dict:
    data = load()
    data["runs"].insert(0, run)
    data["runs"] = data["runs"][:40]
    save(data)
    return run


JUDGE_SOURCES = ("human", "llm", "confirmed")


def judge_state() -> dict:
    return load().setdefault("judge", {"questions": [], "rubrics": {}})


def add_question(kind: str, text: str, options: list[str] | None = None, **fields) -> dict:
    """Queue a question for the user. The judge and the chat both use this list."""
    data = load()
    judge = data.setdefault("judge", {"questions": [], "rubrics": {}})
    for item in judge["questions"]:
        if item.get("status") == "open" and item.get("kind") == kind and item.get("text") == text:
            return item
    row = {
        "id": f"q-{len(judge['questions']) + 1}-{datetime.now(timezone.utc).strftime('%H%M%S')}",
        "kind": kind,
        "text": text,
        "options": options or [],
        "status": "open",
        "answer": "",
        "created": _now(),
        **fields,
    }
    judge["questions"].append(row)
    judge["questions"] = judge["questions"][-300:]
    save(data)
    return row


def open_questions() -> list[dict]:
    return [item for item in judge_state()["questions"] if item.get("status") == "open"]


def answer_question(question_id: str, answer: str) -> dict:
    data = load()
    judge = data.setdefault("judge", {"questions": [], "rubrics": {}})
    row = next((item for item in judge["questions"] if item.get("id") == question_id), None)
    if row is None:
        raise ValueError(f"No question with id {question_id}.")
    row["status"] = "answered"
    row["answer"] = answer.strip()
    row["answered"] = _now()
    save(data)
    return row


_SPEND_LOCK = threading.Lock()


def _spend_file() -> Path:
    """Spend is shared by every dataset in this workspace folder, so the daily cap cannot be dodged by switching."""
    return workspace_dir() / "spend.json"


def _read_spend() -> dict:
    path = _spend_file()
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        # First run with the shared file: start from the default workspace's own record.
        try:
            return dict(json.loads(_base_workspace_file().read_text()).get("spend") or {})
        except (OSError, ValueError):
            return {}


def _write_spend(row: dict) -> None:
    path = _spend_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(row))
    os.replace(tmp, path)


def spend_today() -> dict:
    """Estimated OpenCode spend for the current UTC day. Resets at midnight UTC."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with _SPEND_LOCK:
        spend = {"day": "", "usd": 0.0, "calls": 0, "stopped": False, **_read_spend()}
        if spend.get("day") != today:
            spend.update({"day": today, "usd": 0.0, "calls": 0, "stopped": False})
            _write_spend(spend)
        return dict(spend)


def record_spend(usd: float, stopped: bool = False) -> dict:
    spend_today()
    with _SPEND_LOCK:
        row = {"day": "", "usd": 0.0, "calls": 0, "stopped": False, **_read_spend()}
        row["usd"] = round(float(row.get("usd") or 0) + float(usd), 6)
        row["calls"] = int(row.get("calls") or 0) + 1
        if stopped:
            row["stopped"] = True
        _write_spend(row)
        return dict(row)

