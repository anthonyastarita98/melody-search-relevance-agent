"""LLM judge for documents nobody has graded.

Blind by design: the judge sees the query, the rubric, and the document text.
It never sees a strategy name, and the pool is built from every strategy at once.

Flow per run:
1. Build the pool: for each query, the top 10 results of every strategy that
   have no human or LLM grade yet.
2. Each category needs a rubric. A category without one gets rubric questions
   queued for you first, and its queries wait until you answer.
3. Grade one query at a time. Confident grades are saved as source "llm".
   A low-confidence grade, or one the judge cannot place between 2 and 3, is also
   queued as a question for you. You answer, and the grade becomes "human", or
   "confirmed" when you agree with the judge.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading

from melody.agent import BudgetStop, parse_agent_json, run_judge_call
from melody.example import load_example
from melody.rank import score_products
from melody.store import (
    add_question,
    answer_question,
    judge_state,
    list_categories,
    load,
    open_questions,
    save,
    save_judgment,
    judgment_map,
    spend_today,
    strategies,
    strategy_by_id,
)
from melody.tasks import begin, fail, finish, update
from melody.text import plain_text

CONFIDENCE_FLOOR = 0.7
MAX_OPEN_DOCUMENT_QUESTIONS = 30
POOL_DEPTH = 10

RUBRIC_SYSTEM = """You help set a relevance rubric for one query category in a search engine.
Write 2 or 3 short questions a human must answer before anyone grades documents in this category.
Ask about strictness and matching, for example: how many query terms must match, whether a brand or size must match, whether a near-synonym counts.
Return JSON only: {"questions": ["...", "..."]}"""

GRADE_SYSTEM = """You grade search results for relevance. Use only each search, the rubric, and the document's fields (its title and text).
Scale: 1 = not relevant. 2 = relevant. 3 = one of the best documents for its search. The rubric and its examples decide every grade, even where you would be stricter.
Each document has a number n. Reply with one line per document and nothing else: n grade confidence
Confidence is 0 to 1. End the line with ? when you cannot choose between 2 and 3, or the text is too thin to judge.
Examples: 17 2 0.9   or   18 1 0.8 ?
Start your reply with the first line. No preamble, no notes, no headings."""

GRADE_LINE = re.compile(r"^\s*(\d+)\s+([123])\s+([01](?:\.\d+)?)\s*(\?)?\s*$", re.MULTILINE)
BATCH_DOCS = 40  # Documents per judge call. A search's pool is never split across calls.
OUTPUT_TOKENS_PER_DOC = 14  # Measured near 20 with a preamble. The prompt now asks for none.
CHARS_PER_TOKEN = 2.4  # Measured on a real judge request: JSON and document text tokenize densely.


DEFAULT_RUBRIC = (
    "Default: relevant (2) when the document is the one the query names. Every query term must match, "
    "allowing light stemming of plurals and possessives only. A facet value (such as a brand, status, or size) must match when the query names one. "
    "Near-synonyms count only when they name the same kind of document. Grade 3 only for the best match for the query."
)


# One rubric for every category, in plain words. Category notes (from your clarifications) are added under it.
GENERAL_RUBRIC = """3 - Best: mainly about what the searcher asked for, and it answers it well.
2 - Relevant: shares the search's main subject or helps answer it, even partly. Count as 2: a document on the main subject for a different population, age group, place, or time than the search names (a search for heart disease in children, and a study of heart disease in adults); a document where a short search's topic is one of several main subjects; a document that uses different words for the same thing (heart attack and coronary heart disease, sneakers and running shoes).
1 - Not relevant: a different subject. The search words appear only as a side mention.
Read misspelled words as the searcher meant them ("avacado" means "avocado").
A search that names one item (a food, drug, brand, model, or version: dragon fruit, Fosamax) is about that item. A document about a different item of the same kind (avocado for dragon fruit) is 1, even if it shares the general topic.
When you are torn between two grades, choose the higher one."""


def general_rubric() -> str:
    return str(judge_state().get("general_rubric") or GENERAL_RUBRIC).strip()


def set_general_rubric(text: str) -> str:
    data = load()
    judge = data.setdefault("judge", {"questions": [], "rubrics": {}})
    text = (text or "").strip()
    judge["general_rubric"] = text if text and text != GENERAL_RUBRIC else ""
    save(data)
    return general_rubric()


def set_category_notes(category: str, notes: str) -> str:
    data = load()
    rubrics = data.setdefault("judge", {"questions": [], "rubrics": {}}).setdefault("rubrics", {})
    notes = (notes or "").strip()
    if notes:
        rubrics[category] = notes
    else:
        rubrics.pop(category, None)
    save(data)
    return notes


def grading_rubric(category: str) -> str:
    """What the judge reads: the general rubric, then this category's notes if it has any."""
    notes = _rubric_text(category)
    if notes and notes != DEFAULT_RUBRIC:
        return general_rubric() + f"\nNotes for {category} searches:\n" + notes
    return general_rubric()


def use_default_rubric(category: str) -> str:
    """Accept the default rubric for a category. Answers its open rubric questions and settles it."""
    questions = _category_questions(category)
    if not questions:
        return f"No rubric questions for {category}."
    for question in questions:
        if question.get("status") == "open":
            answer_question(question["id"], DEFAULT_RUBRIC)
    # The default is the whole rubric. Store it once, not once per question.
    data = load()
    data.setdefault("judge", {"questions": [], "rubrics": {}}).setdefault("rubrics", {})[category] = DEFAULT_RUBRIC
    save(data)
    return f"Using the default rubric for {category}. The judge will grade that category on its next run."


def _rubric_text(category: str) -> str:
    return (judge_state().get("rubrics") or {}).get(category, "")


def _category_questions(category: str) -> list[dict]:
    return [q for q in judge_state()["questions"] if q.get("kind") == "rubric" and q.get("category") == category]


def _settle_rubric(category: str) -> str:
    """Build the rubric text once every rubric question for the category is answered."""
    questions = _category_questions(category)
    if not questions or any(q.get("status") != "answered" for q in questions):
        return ""
    text = "\n".join(f"Q: {q['text']} A: {q['answer']}" for q in questions)
    data = load()
    data.setdefault("judge", {"questions": [], "rubrics": {}}).setdefault("rubrics", {})[category] = text
    save(data)
    return text


JUDGE_TEXT_CHARS = 900  # Text the judge reads per document, across every field. An abstract's first lines carry its subject.


def _document_text(product: dict) -> dict:
    """What the judge reads for one document: the title, then the schema's other text fields, in schema order.
    The fields come from the dataset, so a health abstract is read the same way as a product description."""
    from melody.store import get_document_schema

    schema = get_document_schema()
    title_field = schema.get("title") or "title"
    out = {"title": plain_text(product.get(title_field, ""), 220)}
    budget = JUDGE_TEXT_CHARS
    for field in schema.get("text") or []:
        if field == title_field or budget <= 0:
            continue
        value = plain_text(product.get(field, ""), budget)
        if value and value.lower() != "none":
            out[field] = value
            budget -= len(value)
    return out


def _judged_ids(query_row: dict) -> set[str]:
    return set(query_row.get("grades", {})) | set(str(item) for item in query_row.get("relevant_ids") or [])


async def _rubric_questions_for(category: str, queries: list[str]) -> list[str]:
    body = json.dumps({"category": category, "example_searches": queries[:12]})
    _, text = await run_judge_call(RUBRIC_SYSTEM, body, max_tokens=500)
    payload = parse_agent_json(text)
    return [str(q).strip() for q in payload.get("questions", []) if str(q).strip()][:2]


def _batches(queries: list[str], rows: dict, by_id: dict) -> list[list[tuple[str, list[str]]]]:
    """Group one category's searches into calls of up to BATCH_DOCS documents, so the rubric and instructions are sent once per call."""
    batches: list[list[tuple[str, list[str]]]] = []
    current: list[tuple[str, list[str]]] = []
    size = 0
    for query in queries:
        pool = [doc for doc in rows.get(query, []) if doc in by_id]
        if not pool:
            continue
        if current and size + len(pool) > BATCH_DOCS:
            batches.append(current)
            current, size = [], 0
        current.append((query, pool))
        size += len(pool)
    if current:
        batches.append(current)
    return batches


def _batch_body(rubric: str, batch: list[tuple[str, list[str]]], by_id: dict) -> tuple[str, dict]:
    """The judge request for one batch, and a map from each document number to its query and document id."""
    numbers: dict[int, tuple[str, str]] = {}
    searches = []
    n = 0
    for query, pool in batch:
        documents = []
        for doc in pool:
            n += 1
            numbers[n] = (query, doc)
            documents.append({"n": n, **_document_text(by_id[doc])})
        searches.append({"query": query, "documents": documents})
    return json.dumps({"rubric": rubric, "searches": searches}), numbers


async def _grade_batch(rubric: str, batch: list[tuple[str, list[str]]], by_id: dict, retry: bool = True) -> list[dict]:
    body, numbers = _batch_body(rubric, batch, by_id)
    # Room for about 20 tokens a document plus a short preamble, so a reply is never cut off mid-list.
    _, text = await run_judge_call(GRADE_SYSTEM, body, max_tokens=20 * len(numbers) + 300)
    grades = []
    seen = set()
    for match in GRADE_LINE.finditer(text or ""):
        n, grade, confidence, unsure = int(match.group(1)), int(match.group(2)), float(match.group(3)), bool(match.group(4))
        if n in numbers and n not in seen:
            seen.add(n)
            query, doc = numbers[n]
            grades.append({"query": query, "id": doc, "grade": grade, "confidence": confidence, "ambiguous": unsure})
    missing = [numbers[n] for n in numbers if n not in seen]
    if missing and retry:
        # Ask once more for only the documents the reply skipped.
        regrouped: dict[str, list[str]] = {}
        for query, doc in missing:
            regrouped.setdefault(query, []).append(doc)
        grades += await _grade_batch(rubric, list(regrouped.items()), by_id, retry=False)
    return grades


def _document_question_count() -> int:
    return sum(1 for q in open_questions() if q.get("kind") == "document")


async def run(task_id: str, strategy_ids: list[str] | None) -> dict:
    products = load_example()["products"]
    by_id = {str(p["id"]): p for p in products}
    chosen = [strategy_by_id(sid) for sid in strategy_ids] if strategy_ids else strategies()
    if not chosen:
        raise RuntimeError("No strategies to judge against.")
    report = {"graded": 0, "asked": 0, "waiting_categories": [], "stopped": ""}
    spend_before = float(spend_today().get("usd") or 0)
    keep_judge = auto_accept()
    categories = list_categories()
    total_queries = sum(len(c.get("queries") or []) for c in categories)
    done = 0
    rows = _pool_rows(chosen)
    for category in categories:
        name = category["name"]
        queries = [q for q in category.get("queries") or []]
        if not await rubric_ready(name, queries, report):
            continue
        rubric = grading_rubric(name)
        for batch in _batches(queries, rows, by_id):
            done += len(batch)
            names = ", ".join(f"'{query}'" for query, _ in batch[:3]) + (" and more" if len(batch) > 3 else "")
            update(task_id, done=done, total=total_queries, message=f"Judging {names} ({name}).")
            try:
                grades = await _grade_batch(rubric, batch, by_id)
            except BudgetStop as exc:
                report["stopped"] = str(exc)
                fail(task_id, str(exc))
                return report
            for row in grades:
                doc = str(row["id"])
                query = row["query"]
                save_judgment(query, doc, row["grade"], source="llm")
                report["graded"] += 1
                if not keep_judge and (row["ambiguous"] or row["confidence"] < CONFIDENCE_FLOOR) and _document_question_count() < MAX_OPEN_DOCUMENT_QUESTIONS:
                    title = by_id.get(doc, {}).get("title", "")
                    add_question(
                        "document",
                        f"Is '{title}' grade 1, 2, or 3 for '{query}'?",
                        options=["1", "2", "3"],
                        query=query,
                        document_id=doc,
                        proposed=row["grade"],
                        reason="",
                        category=name,
                    )
                    report["asked"] += 1
    if report["waiting_categories"]:
        message = f"Graded {report['graded']} documents. Waiting on rubric answers for: {', '.join(report['waiting_categories'])}."
    else:
        message = f"Graded {report['graded']} documents with the LLM judge. {report['asked']} need your answer."
    flagged = queries_without_relevant()
    report["no_relevant"] = flagged
    if flagged:
        names = "; ".join(f"'{item['query']}' ({item['category']})" for item in flagged[:5])
        more = f" and {len(flagged) - 5} more" if len(flagged) > 5 else ""
        message += f" Warning: no judged document is graded 2 or 3 for {len(flagged)} queries: {names}{more}. Check the documents for matches before reading these scores as a search failure."
    if keep_judge:
        # Automatic grading also closes anything still waiting from earlier runs.
        report["asked"] = 0
        accept_proposals()
    if report["graded"]:
        # Remember what a graded document really cost, so the next estimate uses billed cost.
        spent = float(spend_today().get("usd") or 0) - spend_before
        if spent > 0:
            data = load()
            data.setdefault("judge", {"questions": [], "rubrics": {}})["cost_per_document"] = round(spent / report["graded"], 8)
            save(data)
            _remember_cost(round(spent / report["graded"], 8))
    finish(task_id, message)
    report["message"] = message
    return report


async def judge_variants(chosen: list[dict]) -> dict:
    """Grade the unjudged top-10 results of these strategies, saved or not (an experiment's variants), right away.
    Grades are saved as LLM grades, the same as a judge run."""
    products = load_example()["products"]
    by_id = {str(p["id"]): p for p in products}
    spend_before = float(spend_today().get("usd") or 0)
    rows = _pool_rows(chosen)
    graded = 0
    for category in list_categories():
        rubric = grading_rubric(category["name"])
        for batch in _batches(list(category.get("queries") or []), rows, by_id):
            for row in await _grade_batch(rubric, batch, by_id):
                save_judgment(row["query"], str(row["id"]), row["grade"], source="llm")
                graded += 1
    spent = float(spend_today().get("usd") or 0) - spend_before
    if graded and spent > 0:
        _remember_cost(round(spent / graded, 8))
    return {"graded": graded, "usd": round(spent, 4)}


def queries_without_relevant() -> list[dict]:
    """Queries that have judgments but no document graded 2 or 3. Their scores mean little until the collection has a match."""
    from melody.store import list_categories

    from melody.rank import _grades
    from melody.tools import _queries_for

    # Same grades nDCG uses: the dataset's relevant ids (grade 2) plus human and LLM judgments.
    judged = {row["query"]: _grades(row) for row in _queries_for()}
    found = []
    for category in list_categories():
        for query in category.get("queries") or []:
            grades = judged.get(query) or {}
            if grades and not any(int(value) >= 2 for value in grades.values()):
                found.append({"query": query, "category": category["name"], "judged": len(grades)})
    return found


_ESTIMATE_CACHE: dict = {"key": None, "value": None}
THINKING_SHARE = 0.4  # share of the thinking budget a judge call uses, on average


def _cost_file():
    from melody.store import workspace_dir

    return workspace_dir() / "judge_cost.json"


def _remember_cost(per_document: float) -> None:
    import json

    try:
        _cost_file().write_text(json.dumps({"cost_per_document": per_document}))
    except OSError:
        pass


def _last_cost() -> float:
    import json

    try:
        return float(json.loads(_cost_file().read_text()).get("cost_per_document") or 0)
    except (OSError, ValueError):
        return 0.0


def _estimate_key() -> tuple:
    from melody.store import workspace_file

    path = workspace_file()
    try:
        return (str(path), path.stat().st_mtime_ns)
    except OSError:
        return (str(path), 0)


def judge_estimate_cached() -> dict | None:
    """The cost estimate for the current workspace. Building the pools is slow, so a stale or missing estimate
    returns None at once and is computed in the background. The next Performance load picks it up."""
    key = _estimate_key()
    if _ESTIMATE_CACHE["key"] == key and _ESTIMATE_CACHE["value"] is not None:
        return dict(_ESTIMATE_CACHE["value"])
    if not _ESTIMATE_CACHE.get("busy"):
        _ESTIMATE_CACHE["busy"] = True

        def compute() -> None:
            try:
                value = {"all": _estimate_now(), "by_strategy": {row["id"]: _estimate_now([row]) for row in strategies()}}
                _ESTIMATE_CACHE.update(key=key, value=value)
            finally:
                _ESTIMATE_CACHE["busy"] = False

        threading.Thread(target=compute, daemon=True).start()
    return None


def _estimate_now(chosen: list[dict] | None = None) -> dict:
    """What one full judge run would cost: the batched calls, with input sized from the real request and output from the document count."""
    from melody.agent import ALLOWED, resolve_model
    from melody.tools import list_categories

    model = resolve_model()
    price_in, price_out = ALLOWED.get(model, (0.0, 0.0))
    by_id = {str(p["id"]): p for p in load_example()["products"]}
    rows = _pool_rows(chosen or strategies())
    calls = documents = 0
    input_chars = 0
    output_tokens = 0.0
    for category in list_categories():
        rubric = grading_rubric(category["name"])
        for batch in _batches(category.get("queries") or [], rows, by_id):
            body, numbers = _batch_body(rubric, batch, by_id)
            calls += 1
            documents += len(numbers)
            input_chars += len(body) + len(GRADE_SYSTEM)
            output_tokens += OUTPUT_TOKENS_PER_DOC * len(numbers)
    if not calls:
        return {"model": model, "calls": 0, "documents": 0, "usd": 0.0, "measured": False}
    # Billed cost per document: this workspace's last run, else the last run in any workspace on this machine.
    measured = float(judge_state().get("cost_per_document") or 0) or _last_cost()
    if measured:
        return {"model": model, "calls": calls, "documents": documents, "usd": round(measured * documents, 4), "measured": True}
    from melody.agent import JUDGE_THINKING_TOKENS, JUDGE_THINKS

    input_tokens = input_chars / CHARS_PER_TOKEN
    if JUDGE_THINKS:
        output_tokens += calls * JUDGE_THINKING_TOKENS * THINKING_SHARE  # the judge thinks briefly before grading
    usd = (input_tokens / 1_000_000) * price_in + (output_tokens / 1_000_000) * price_out
    return {"model": model, "calls": calls, "documents": documents, "usd": round(usd, 4), "measured": False}


def _pool_rows(chosen: list[dict]) -> dict[str, list[str]]:
    from melody.tools import _queries_for, _queries_through_api

    products = load_example()["products"]
    result: dict[str, list[str]] = {}
    judged_by_query = {row["query"]: _judged_ids(row) for row in _queries_for()}
    from melody.tools import _fingerprint

    keys = {s["id"]: _fingerprint(s) for s in chosen}
    from melody.tools import ranked_ids, routed, strategy_by_id

    for strategy in chosen:
        # The strategy as given, so an experiment's unsaved variant is judged with its own settings.
        for row in _queries_through_api(strategy["id"], strategy):
            judged = judged_by_query.get(row["query"], set())
            pool = result.setdefault(row["query"], [])
            sid, text = routed(row.get("search_query") or row["query"])
            target = strategy_by_id(sid) if sid and sid != strategy["id"] else strategy
            key = keys[strategy["id"]] if target is strategy else _fingerprint(target)
            # Cached rankings: grading never reruns a search.
            for doc, _score in ranked_ids(target, text, key)[:POOL_DEPTH]:
                if doc not in judged and doc not in pool:
                    pool.append(doc)
    return result


async def rubric_ready(category: str, queries: list[str], report: dict) -> bool:
    """Every category can be graded: the general rubric applies when it has no notes of its own.
    Older workspaces may still hold rubric questions; those no longer block grading."""
    return True
    if not _category_questions(category):
        for text in await _rubric_questions_for(category, queries):
            add_question("rubric", text, category=category)
    if _category_questions(category) and any(q.get("status") == "open" for q in _category_questions(category)):
        report["waiting_categories"].append(category)
        return False
    _settle_rubric(category)
    return bool(_rubric_text(category))


CONFLICTS_BEFORE_ASKING = 2  # Disagreements in one category before Melody asks to clarify its rubric.


def auto_accept() -> bool:
    """When on, the judge keeps its own grades and never queues a document for you to confirm."""
    return bool(judge_state().get("auto_accept", True))


def set_auto_accept(on: bool) -> dict:
    data = load()
    data.setdefault("judge", {"questions": [], "rubrics": {}})["auto_accept"] = bool(on)
    save(data)
    accepted = accept_proposals() if on else 0
    return {"auto_accept": bool(on), "accepted": accepted}


def accept_proposals(category: str = "") -> int:
    """Close open document questions by keeping the judge's proposed grade. The grade stays marked as an LLM grade."""
    data = load()
    count = 0
    for question in data.get("judge", {}).get("questions", []):
        if question.get("kind") == "document" and question.get("status") == "open" and (not category or question.get("category") == category):
            question["status"] = "accepted"
            question["answer"] = str(question.get("proposed") or "")
            count += 1
    if count:
        save(data)
    return count


def _category_of(query: str) -> str:
    return next((c["name"] for c in list_categories() if query in (c.get("queries") or [])), "")


def record_human_grade(query: str, doc: str, grade: int, proposed: int | None = None) -> dict:
    """Save a grade you gave, and watch for grades that disagree with the judge or with your own earlier grade.
    Enough disagreement in one category queues a question about that category's rubric."""
    row = next((r for r in load().get("judgments") or [] if r.get("query") == query), {}) or {}
    before = (row.get("grades") or {}).get(doc)
    before_source = (row.get("sources") or {}).get(doc)
    judge_grade = proposed if proposed else (before if before_source == "llm" else None)
    source = "confirmed" if judge_grade and int(judge_grade) == int(grade) else "human"
    save_judgment(query, doc, grade, source=source)
    category = _category_of(query)
    conflict = ""
    if before is not None and before_source in ("human", "confirmed") and int(before) != int(grade):
        conflict = f"you graded it {before} before"
    elif judge_grade and int(judge_grade) != int(grade):
        conflict = f"the judge gave it {judge_grade}"
    asked = None
    if conflict and category:
        data = load()
        notes = data.setdefault("judge", {"questions": [], "rubrics": {}}).setdefault("disagreements", {}).setdefault(category, [])
        title = plain_text(next((p.get("title", "") for p in load_example()["products"] if str(p["id"]) == doc), ""), 70)
        notes.append({"query": query, "document_id": doc, "title": title, "grade": int(grade), "note": conflict})
        save(data)
        severe = "before" in conflict or (judge_grade and abs(int(judge_grade) - int(grade)) >= 2)
        if len(notes) >= CONFLICTS_BEFORE_ASKING or severe:
            asked = _ask_for_clarification(category)
    return {"source": source, "conflict": conflict, "category": category, "clarify_question": asked}


def _ask_for_clarification(category: str) -> dict | None:
    if any(q.get("kind") == "clarify" and q.get("category") == category and q.get("status") == "open" for q in judge_state()["questions"]):
        return None
    notes = (judge_state().get("disagreements") or {}).get(category, [])[-3:]
    examples = " ".join(f"You gave \"{n['title']}\" a {n['grade']} for \"{n['query']}\", but {n['note']}." for n in notes)
    rubric = _rubric_text(category)
    text = (f"Your grades in {category} don't match the rubric the judge follows. {examples} "
            f"What should the rubric say instead? The rubric today: {plain_text(rubric, 220) or 'none yet'}")
    return add_question("clarify", text, options=[], category=category)


def _drop_llm_grades(category: str) -> int:
    """Remove the judge's grades in one category, so its next run grades them again with the new rubric."""
    queries = set(next((c.get("queries") or [] for c in list_categories() if c["name"] == category), []))
    data = load()
    dropped = 0
    for row in data.get("judgments") or []:
        if row.get("query") not in queries:
            continue
        for doc, source in list((row.get("sources") or {}).items()):
            if source == "llm":
                row["grades"].pop(doc, None)
                row["sources"].pop(doc, None)
                row["relevant_ids"] = [d for d in row.get("relevant_ids") or [] if str(d) != doc]
                dropped += 1
    data.setdefault("judge", {}).setdefault("disagreements", {})[category] = []
    save(data)
    return dropped


NEW_QUERY_POOL = 10
MEANING_POOL = 5  # Extra candidates per query: by meaning, and from the LLM-rewritten search.  # Top results per strategy the judge reads for a proposed new query.


async def check_new_queries(queries: list[str], category: str, labeled: dict[str, list[str]] | None = None) -> dict:
    """Grade the top results of queries right away. A query is kept only if the judge grades some document 2 or 3,
    so every query has something for search to find. labeled adds documents a dataset already marks relevant, so
    those labels are checked too. Grades for documents nobody graded yet are saved as LLM grades."""
    from melody.tools import ranked_ids

    products = load_example()["products"]
    by_id = {str(p["id"]): p for p in products}
    labeled = labeled or {}
    known = judgment_map()
    pool_from = list(strategies())
    if pool_from:
        # A wide pool too: stemming and fuzzy matching on every text field, so a misspelled or plural search
        # still finds the documents it means. The question is whether the collection can answer it at all.
        base = pool_from[0]
        fields = list((base.get("field_weights") or {}).keys())
        pool_from.append({**base, "id": "pool-wide", "client_expand": "", "analysis": {f: ["stem", "fuzzy"] for f in fields}})
    # Documents often use other words than the search (Splenda and sucralose). So the pool also takes the closest
    # documents by meaning and the top results for the search after an LLM adds likely document words. A query is
    # dropped only when none of those has a relevant document either.
    from melody import rewrite, vectors
    from melody.store import get_document_schema

    try:
        await rewrite.fill(list(queries))
    except Exception:
        pass
    use_vectors = vectors.available()
    schema = get_document_schema()
    batch = []
    for query in queries:
        docs: list[str] = []
        for strategy in pool_from:
            for doc, score in ranked_ids(strategy, query)[:NEW_QUERY_POOL]:
                if score > 0 and doc not in docs:
                    docs.append(doc)
        other_words: list[str] = []
        if pool_from and rewrite.rewritten(query) != query:
            other_words += [doc for doc, score in ranked_ids(pool_from[-1], rewrite.rewritten(query))[:MEANING_POOL] if score > 0]
        if use_vectors:
            other_words += list(vectors.nearest(query, products, schema, MEANING_POOL))
        pool = [d for d in labeled.get(query, []) if d in by_id] + docs[: NEW_QUERY_POOL * 2] + other_words
        batch.append((query, list(dict.fromkeys(pool))))
    empty = [q for q, docs in batch if not docs]
    batch = [(q, docs) for q, docs in batch if docs]
    best: dict[str, int] = {q: 0 for q in queries}
    if batch:
        rubric = grading_rubric(category)
        for start in range(0, len(batch), 3):
            for row in await _grade_batch(rubric, batch[start:start + 3], by_id):
                doc = str(row["id"])
                # Save only documents nobody graded: never over your grades or the dataset's own labels.
                if doc not in ((known.get(row["query"]) or {}).get("grades") or {}) and doc not in labeled.get(row["query"], []):
                    save_judgment(row["query"], doc, row["grade"], source="llm")
                best[row["query"]] = max(best.get(row["query"], 0), int(row["grade"]))
    kept = [q for q in queries if best.get(q, 0) >= 2]
    dropped = [q for q in queries if q not in kept]
    return {"kept": kept, "dropped": dropped, "no_match": empty}


async def audit_queries(category: str = "") -> dict:
    """Check that every query (or one category's) can be answered by the collection: the judge reads the documents
    the dataset labels relevant and the best candidates. Dataset labels can be loose (NFCorpus marks the articles a
    video cites), so a query whose labeled and found documents are all judged 1 cannot be answered."""
    shipped = {item["query"]: [str(d) for d in (item.get("grades") or {})] + [str(d) for d in item.get("relevant_ids") or []]
               for item in load_example().get("queries") or []}
    out = {"kept": [], "dropped": [], "no_match": []}
    for row in list_categories():
        if category and row["name"].casefold() != category.casefold():
            continue
        queries = list(row.get("queries") or [])
        if not queries:
            continue
        result = await check_new_queries(queries, row["name"], {q: shipped.get(q, []) for q in queries})
        for key in out:
            out[key] += result[key]
    return out


def llm_grade_count(category: str = "") -> int:
    queries = None
    if category:
        queries = set(next((c.get("queries") or [] for c in list_categories() if c["name"] == category), []))
    return sum(
        1
        for row in load().get("judgments") or []
        if queries is None or row.get("query") in queries
        for source in (row.get("sources") or {}).values()
        if source == "llm"
    )


def drop_all_llm_grades(category: str = "") -> int:
    """Clear the judge's grades (all categories, or one) so a new rubric applies. Your own grades stay."""
    names = [category] if category else [c["name"] for c in list_categories()]
    return sum(_drop_llm_grades(name) for name in names)


def apply_answer(row: dict) -> str:
    """Use a human answer. A rubric answer may complete a rubric. A document answer sets that grade."""
    if row.get("kind") == "rubric":
        text = _settle_rubric(row.get("category", ""))
        if text:
            return f"Saved the rubric for {row.get('category')}. The judge will grade that category on its next run."
        return "Saved your answer. The judge will use the rubric once every question for this category is answered."
    if row.get("kind") == "clarify":
        category = row.get("category", "")
        answer = str(row.get("answer") or "").strip()
        if not answer or answer.casefold().startswith("keep"):
            data = load()
            data.setdefault("judge", {}).setdefault("disagreements", {})[category] = []
            save(data)
            return f"Kept the rubric for {category}. Your grades stay as you gave them."
        data = load()
        rubrics = data.setdefault("judge", {"questions": [], "rubrics": {}}).setdefault("rubrics", {})
        rubrics[category] = (rubrics.get(category, "") + f"\nClarification from you: {answer}").strip()
        save(data)
        dropped = _drop_llm_grades(category)
        return f"Updated the rubric for {category}. The judge will grade its {dropped} LLM-graded results again on its next run."
    if row.get("kind") == "document":
        grade = int(str(row.get("answer", "")).strip()[:1] or 0)
        if grade not in (1, 2, 3):
            return "Answer 1, 2, or 3 for this document."
        result = record_human_grade(row["query"], row["document_id"], grade, int(row.get("proposed") or 0) or None)
        note = f"Saved grade {grade} for that document on '{row['query']}' ({'you confirmed the judge' if result['source'] == 'confirmed' else 'your grade'})."
        if result["clarify_question"]:
            note += f" Your grades in {result['category']} disagree with its rubric, so there is a question about the rubric."
        return note
    return "Saved your answer."


def start_judge(strategy_name: str | None) -> dict:
    """Start the judge in the background. Progress and questions come back through chat."""
    strategy_ids = None
    if strategy_name:
        from melody.tools import _match

        strategy_ids = [_match(strategy_name)["id"]]
    task_id = begin("judge_run", "Judging unjudged results.")

    def go() -> None:
        try:
            asyncio.run(run(task_id, strategy_ids))
        except BudgetStop as exc:
            fail(task_id, str(exc))
        except Exception as exc:
            fail(task_id, str(exc))

    threading.Thread(target=go, daemon=True).start()
    return {"task_id": task_id, "summary": "Judging unjudged results in the background. Progress is in the chat."}
