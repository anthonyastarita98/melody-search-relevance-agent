"""Bring your own judgment list and query logs.

Melody reads them from two places and never edits them:
- the strategy library's `judgments/` and `query-logs/` folders, and
- the judgment list and query logs checkouts saved under Artifacts (read-only repos or folders).

Judgment lists can be CSV or TSV with a header (query, document id, grade; optional category), TREC qrels
(`qid 0 docid grade`, with a `queries.tsv` or `topics.tsv` mapping qid to text), JSON (a list of rows, or
{query: {doc: grade}}), or JSON lines. Grades on any scale are mapped to Melody's 1 to 3.

Query logs can be plain text (one search per line), CSV or TSV with a query column (and an optional count),
or JSON lines. Counts are summed across files.

Imported grades count as human grades. They override the dataset's labels and the LLM judge, and your own
grades from the Judging page override them. Judged queries that are in no category are added to one named
after their file's category column, or "Your judged queries".
"""

from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path

JUDGMENT_DIR = "judgments"
LOG_DIR = "query-logs"
COMBINED_FILE = "melody-combined.csv"  # written by Melody; never read back as your judgments
TEXT_SUFFIXES = {".csv", ".tsv", ".txt", ".json", ".jsonl", ".qrels", ""}
QUERY_KEYS = ("query", "q", "search", "search_term", "searchterm", "query_text", "keywords", "term")
DOC_KEYS = ("doc_id", "docid", "document_id", "document", "doc", "id", "product_id", "corpus-id", "corpus_id", "item_id")
GRADE_KEYS = ("grade", "relevance", "rating", "score", "label", "judgment", "rel")
COUNT_KEYS = ("count", "frequency", "searches", "hits", "volume", "times")
CATEGORY_KEYS = ("category", "lane", "group", "intent", "type")
_CACHE: dict[str, tuple] = {}


def _skip(path: Path) -> bool:
    name = path.name.lower()
    return (name.startswith(".") or name.startswith("readme") or ".example." in name or name == COMBINED_FILE
            or path.suffix.lower() not in TEXT_SUFFIXES or not path.is_file())


def sources(kind: str) -> list[Path]:
    """Folders to read for 'judgments' or 'query_logs', in order: the library folder, then the Artifacts checkout."""
    from melody.store import library_checkout, load

    folders = []
    try:
        root = library_checkout()
    except Exception:
        root = None
    if root is not None:
        folders.append(root / (JUDGMENT_DIR if kind == "judgments" else LOG_DIR))
    value = str(((load().get("artifacts") or {}).get(kind) or {}).get("value") or "").strip()
    if value:
        path = Path(value).expanduser()
        if path.exists():
            folders.append(path)
    return folders


def files(kind: str) -> list[Path]:
    out = []
    for folder in sources(kind):
        if folder.is_file():
            out.append(folder)
        elif folder.is_dir():
            out += sorted(p for p in folder.rglob("*") if not _skip(p) and ".git" not in p.parts)
    return out


def _pick(row: dict, keys: tuple[str, ...]) -> str:
    lowered = {str(k).strip().lower(): v for k, v in row.items() if k is not None}
    for key in keys:
        if key in lowered and str(lowered[key]).strip() != "":
            return str(lowered[key]).strip()
    return ""


def _rows(path: Path) -> list[dict]:
    """Rows of a CSV, TSV, JSON, or JSON lines file as dicts. Plain lines come back as {"query": line}."""
    text = path.read_text(errors="replace")
    suffix = path.suffix.lower()
    if suffix == ".json":
        data = json.loads(text)
        if isinstance(data, dict):
            # {query: {doc: grade}} or {query: count}
            rows = []
            for query, value in data.items():
                if isinstance(value, dict):
                    rows += [{"query": query, "doc_id": doc, "grade": grade} for doc, grade in value.items()]
                else:
                    rows.append({"query": query, "count": value})
            return rows
        return [r if isinstance(r, dict) else {"query": str(r)} for r in data]
    if suffix == ".jsonl":
        return [json.loads(line) if line.strip().startswith("{") else {"query": line.strip()} for line in text.splitlines() if line.strip()]
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return []
    first = lines[0]
    delimiter = "\t" if "\t" in first else ("," if "," in first else None)
    header = [h.strip().lower() for h in re.split(r"\t|,", first)]
    if delimiter and any(h in QUERY_KEYS + DOC_KEYS + ("query-id", "query_id", "qid") for h in header):
        return list(csv.DictReader(io.StringIO("\n".join(lines)), delimiter=delimiter))
    return [{"_line": line} for line in lines]


def _trec(lines: list[str], folder: Path) -> list[dict]:
    """TREC qrels lines: qid iteration docid grade. Query text comes from queries.tsv or topics.tsv next to it."""
    names = {}
    for candidate in ("queries.tsv", "topics.tsv", "queries.txt"):
        f = folder / candidate
        if f.exists():
            for line in f.read_text(errors="replace").splitlines():
                parts = re.split(r"\t|\s{2,}", line.strip(), maxsplit=1)
                if len(parts) == 2:
                    names[parts[0]] = parts[1].strip()
    out = []
    for line in lines:
        parts = line.split()
        if len(parts) == 4 and parts[3].lstrip("-").isdigit():
            out.append({"query": names.get(parts[0], ""), "doc_id": parts[2], "grade": parts[3], "_qid": parts[0]})
    return out


def scale(values: list[float]) -> callable:
    """A map from a file's grade scale to Melody's 1 to 3."""
    found = set(values)
    if found <= {0, 1}:
        return lambda g: 2 if g >= 1 else 1  # binary labels: relevant, not the single best
    if found <= {1, 2, 3}:
        return lambda g: int(g)
    if found <= {0, 1, 2}:
        return lambda g: int(g) + 1
    low, high = min(found), max(found)
    return lambda g: 1 + round(2 * (g - low) / (high - low)) if high > low else 2


def read_judgments() -> dict:
    """{"grades": {query: {doc: grade}}, "categories": {query: name}, "files": [...], "problems": [...]}."""
    from melody.example import load_example

    found = files("judgments")
    key = "j:" + "|".join(f"{p}:{p.stat().st_mtime_ns}" for p in found)
    if key in _CACHE:
        return _CACHE[key][0]
    known_docs = {str(p["id"]) for p in load_example()["products"]}
    grades: dict[str, dict[str, int]] = {}
    categories: dict[str, str] = {}
    report, problems = [], []
    for path in found:
        try:
            rows = _rows(path)
            if rows and "_line" in rows[0]:
                rows = _trec([r["_line"] for r in rows], path.parent)
        except Exception as exc:
            problems.append(f"{path.name}: could not read it ({exc}).")
            continue
        parsed = []
        for row in rows:
            query, doc, grade = _pick(row, QUERY_KEYS), _pick(row, DOC_KEYS), _pick(row, GRADE_KEYS)
            try:
                value = float(grade)
            except ValueError:
                continue
            if query and doc:
                parsed.append((query, doc, value, _pick(row, CATEGORY_KEYS)))
        if not parsed:
            problems.append(f"{path.name}: no rows with a query, a document id, and a grade.")
            continue
        to_melody = scale([v for _, _, v, _ in parsed])
        unknown = 0
        for query, doc, value, category in parsed:
            if doc not in known_docs:
                unknown += 1
                continue
            grades.setdefault(query, {})[doc] = to_melody(value)
            if category:
                categories.setdefault(query, category)
        report.append({"file": str(path), "rows": len(parsed), "unknown_documents": unknown})
        if unknown:
            problems.append(f"{path.name}: {unknown} rows name documents that are not in this dataset.")
    result = {"grades": grades, "categories": categories, "files": report, "problems": problems}
    _CACHE.clear() if len(_CACHE) > 8 else None
    _CACHE[key] = (result,)
    return result


def read_query_logs() -> dict:
    """{"queries": [(query, count)] most searched first, "files": [...], "problems": [...]}."""
    found = files("query_logs")
    key = "q:" + "|".join(f"{p}:{p.stat().st_mtime_ns}" for p in found)
    if key in _CACHE:
        return _CACHE[key][0]
    counts: dict[str, int] = {}
    report, problems = [], []
    for path in found:
        try:
            rows = _rows(path)
        except Exception as exc:
            problems.append(f"{path.name}: could not read it ({exc}).")
            continue
        n = 0
        for row in rows:
            query = row.get("_line") if "_line" in row else _pick(row, QUERY_KEYS)
            query = " ".join(str(query or "").split())
            if not query:
                continue
            try:
                count = int(float(_pick(row, COUNT_KEYS) or 1))
            except ValueError:
                count = 1
            counts[query] = counts.get(query, 0) + max(1, count)
            n += 1
        report.append({"file": str(path), "rows": n})
    result = {"queries": sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])), "files": report, "problems": problems}
    _CACHE[key] = (result,)
    return result


def add_judged_queries_to_categories() -> list[str]:
    """Put imported judged queries that are in no category into one, so they are scored. Returns the added queries."""
    from melody.store import list_categories, save_categories

    imported = read_judgments()
    if not imported["grades"]:
        return []
    rows = [dict(c, queries=list(c.get("queries") or [])) for c in list_categories()]
    present = {q.casefold() for c in rows for q in c["queries"]}
    added = []
    for query in imported["grades"]:
        if query.casefold() in present:
            continue
        name = imported["categories"].get(query) or "Your judged queries"
        row = next((c for c in rows if c["name"].casefold() == name.casefold()), None)
        if row is None:
            row = {"name": name, "queries": []}
            rows.append(row)
        row["queries"].append(query)
        present.add(query.casefold())
        added.append(query)
    if added:
        save_categories(rows)
    return added


def write_combined(folder: Path) -> Path:
    """Write every grade Melody uses (yours, the dataset's, and the LLM judge's) to judgments/melody-combined.csv."""
    from melody.tools import _queries_for

    folder.mkdir(parents=True, exist_ok=True)
    path = folder / COMBINED_FILE
    with path.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["query", "category", "doc_id", "grade", "source"])
        for row in _queries_for():
            for doc, grade in sorted(row["grades"].items()):
                writer.writerow([row["query"], row["category"], doc, grade, row["sources"].get(doc, "")])
    return path


def summary() -> dict:
    j, q = read_judgments(), read_query_logs()
    return {
        "judgment_files": j["files"], "judged_queries": len(j["grades"]), "grades": sum(len(v) for v in j["grades"].values()),
        "log_files": q["files"], "logged_queries": len(q["queries"]), "top_logged": q["queries"][:10],
        "problems": j["problems"] + q["problems"],
        "folders": {"judgments": [str(p) for p in sources("judgments")], "query_logs": [str(p) for p in sources("query_logs")]},
    }
