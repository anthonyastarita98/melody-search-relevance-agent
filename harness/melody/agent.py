"""Query-optimization agent. Embedding fine-tunes and Agent Builder are out of this pass.

Calls OpenCode's Anthropic-compatible endpoint. Only cheap models are allowed,
and estimated spend stops at OPENCODE_BUDGET_USD (default $40 a UTC day).
"""

from __future__ import annotations

import json
import re
import warnings

import httpx

from melody.cluster import configured, ensure_catalog, success_at as cluster_success
from melody.envfile import load_env
from melody.rank import BASELINE_WEIGHTS, OPTIMIZED_FALLBACK, ndcg_at
from melody.store import record_spend, spend_today
from melody.text import plain_text

ENDPOINT = "https://opencode.ai/inference/anthropic/v1/messages"
ALLOWED = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-4-5": (1.00, 5.00),
}
DEFAULT_MODEL = "claude-haiku-5-5"
MAX_TOKENS = 1800

DEFAULT_DAILY_CAP_USD = 40.0


class BudgetStop(RuntimeError):
    """The daily OpenCode spend cap was reached. Calls stop until midnight UTC."""


class ChatStopped(RuntimeError):
    """The user pressed Stop. The chat loop ends before its next model or tool call."""


# Plain names for the steps the user sees. Tool names stay in the code.
TOOL_TITLES = {
    "get_use_case": "Read the use case",
    "save_use_case": "Save the use case",
    "list_categories": "List query categories",
    "update_categories": "Edit query categories",
    "experiment": "Run an experiment",
    "read_strategy": "Read a strategy",
    "create_strategy": "Create a strategy",
    "edit_strategy": "Edit a strategy",
    "delete_strategy": "Delete a strategy",
    "setup_index": "Set up the search index",
    "ingest": "Check ingest settings",
    "measure": "Measure a strategy",
    "performance": "Read performance",
    "compare": "Compare two strategies",
    "lane_failures": "Find the worst queries",
    "explain_query": "Explain one query",
    "schema": "Document schema",
    "results": "Search results",
    "find_documents": "Search the documents",
    "playbook": "Read the playbook",
    "enrich_preview": "Preview an enrichment",
    "explain_score": "Explain a score",
    "judge_run": "Run the LLM judge",
    "judgments": "Record a grade",
    "list_questions": "List judge questions",
    "answer_question": "Answer a judge question",
    "cluster_status": "Check the cluster",
    "artifacts": "Artifact checkouts",
    "strategy_library": "Strategy library",
    "ship": "Open a pull request or run tests",
}


def tool_title(name: str) -> str:
    return TOOL_TITLES.get(name, name.replace("_", " ").capitalize())


def _report(progress, stage: str, text: str, **extra) -> None:
    """Tell the caller what the chat is doing. The caller may raise ChatStopped from here."""
    if progress:
        progress({"stage": stage, "text": text, **extra})


SYSTEM = """You are Melody, an Elasticsearch relevancy consultant.

This pass is query optimization only: the query, the mapping and analyzers, ingest fields the query needs, and the search API routing. Do not propose an embedding fine-tune or an Agent Builder change.

How you judge a change:
- A category is a query shape with one failure, one cause, and one change.
- Categories are query shapes, not topics. A misspelling, an identifier, a closed compound, a stopword, and a name can each need a different analyzer or retriever. Two topics (kitchen versus beauty, heart versus kidney) do not. Do not propose a change for a topic.
- If the searcher means one exact name (a company, a drug, a person), keep that lookup exact. Do not fuzz it.
- Tradeoffs are allowed. Another category may get worse. Say so. Name the shape that moved and the shape that slipped.
- The score is nDCG at 10. Grade 1 is not relevant and adds nothing. Grade 2 is relevant and passing. Grade 3 is one of the best documents in the collection for that query.
- A hand-written synonym list is a bandage. Do not build one from the test queries.
- Boosts are small nudges. Do not copy one text field into several analyzers it does not need.
- Text expansion, if you mention it, must not leapfrog the words the searcher typed.
- Show what you refused.

The harness indexes these text fields as plain text and runs a best_fields multi_match using your field_weights: {fields}. The title field is {title}. It does not execute elasticsearch_query.
The analyzer changes the harness measures are "analysis": {{"<field>": ["stem"]}} (folds English plurals on that field for documents and queries) and "fuzzy" (one edit, words of 5 or more letters). Use {{}} for no analyzer change. Any other analyzer, synonym, or mapping idea goes in mapping_notes and does not change the score. Keep elasticsearch_query as the query you would hand a search API, with the string "{{{{query}}}}" where the searcher's text goes.

You are given the saved use case, the query-shape categories, and a baseline ranking (every text field weighted equally). Return JSON only, no markdown, with this shape:
{{
  "name": "2 to 6 words",
  "summary": "one sentence",
  "lanes": [
    {{
      "name": "string",
      "problem": "one sentence",
      "cause": "one sentence",
      "change": "one sentence",
      "layer": "query|schema|ingest|search_api",
      "queries": ["string"],
      "direction": "what should happen in the top few"
    }}
  ],
  "field_weights": {weights_example},
  "exact_fields": [],
  "mapping_notes": "one sentence",
  "elasticsearch_query": {{"query": {{}}}},
  "search_api_notes": "one sentence",
  "client_expand": "return text",
  "analysis": {{"{title}": ["stem"]}},
  "tradeoff": "one sentence",
  "refused": ["string"]
}}
name is a short human title, not a sentence fragment. Keep it to 2 to 6 words. Do not start with filler such as "The searcher", "This strategy", or "A new strategy".
client_expand is the body of a Python function expand(text). It prepares the searcher's text before retrieval. Use `return text or ""` when the client should leave the text alone. No imports.
field_weights must be numbers for the text fields above. exact_fields may name a short field whose whole value can appear in a query (a brand, a code). Keep at most three lanes.
"""


def _schema_now() -> dict:
    from melody.store import get_document_schema

    return get_document_schema()


def optimize_system() -> str:
    schema = _schema_now()
    fields = list(schema.get("text") or [])
    title = schema.get("title") or (fields[0] if fields else "title")
    example = {f: (3 if f == title else 1) for f in fields}
    return SYSTEM.format(fields=", ".join(fields), title=title, weights_example=json.dumps(example))


def budget_cap() -> float:
    """Daily hard stop in USD. Resets at midnight UTC."""
    raw = load_env().get("OPENCODE_BUDGET_USD", str(DEFAULT_DAILY_CAP_USD))
    try:
        value = float(raw)
    except ValueError:
        value = DEFAULT_DAILY_CAP_USD
    return min(max(value, 0.01), 1000.0)


def current_model() -> str:
    return load_env().get("OPENCODE_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL


def resolve_model() -> str:
    model = current_model()
    if model not in ALLOWED:
        allowed = ", ".join(sorted(ALLOWED))
        raise RuntimeError(f"{model} is outside this harness. Use one of: {allowed}.")
    return model


def spend_snapshot() -> dict:
    today = spend_today()
    return {"calls": today["calls"], "estimated_usd": round(today["usd"], 6), "cap_usd": budget_cap(), "day": today["day"]}


def parse_agent_json(text: str) -> dict:
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("The model did not return JSON.")
    return json.loads(cleaned[start : end + 1])


def _weights(payload: dict) -> tuple[dict[str, float], list[str]]:
    """Field weights for the schema's text fields. A missing or bad weight falls back to 1."""
    fields = list(_schema_now().get("text") or OPTIMIZED_FALLBACK)
    raw = payload.get("field_weights") or {}
    weights = {}
    for field in fields:
        try:
            weights[field] = float(raw.get(field, 1.0))
        except (TypeError, ValueError):
            weights[field] = 1.0
    exact = payload.get("exact_fields") or []
    if not isinstance(exact, list):
        exact = []
    return weights, [str(field) for field in exact if str(field) in fields]


def _baseline_weights() -> dict[str, float]:
    return {f: 1.0 for f in (_schema_now().get("text") or BASELINE_WEIGHTS)}


def build_user_message(intake: dict, example: dict) -> str:
    products = example["products"]
    queries = example["queries"]
    baseline = ndcg_at(queries, products, _baseline_weights(), [], k=10)
    schema = _schema_now()
    fields = list(schema.get("text") or [])
    sample = [
        {"id": product.get(schema.get("id") or "id"), **{f: plain_text(product.get(f, ""), 220 if f == schema.get("title") else 160) for f in fields}}
        for product in products[:150]
    ]
    compact_rows = []
    for row in baseline["rows"]:
        compact_rows.append({
            "query": row["query"],
            "category": row["category"],
            "ndcg": row["ndcg"],
            "relevant_rank": row["relevant_rank"],
        })
    return json.dumps(
        {
            "intake": intake,
            "sample": {
                "source": example.get("source"),
                "note": example.get("note"),
                "documents_sample": sample,
                "baseline_ndcg_at_10": baseline["ndcg"],
                "rows": compact_rows,
            },
        }
    )


def _message_text(body: dict) -> str:
    content = body.get("content")
    if isinstance(content, list):
        return "".join(block.get("text", "") for block in content if isinstance(block, dict) and block.get("type") == "text")
    if isinstance(content, str):
        return content
    choices = body.get("choices") or []
    if choices:
        message = choices[0].get("message") or {}
        text = message.get("content") or ""
        return text if isinstance(text, str) else ""
    return ""


def _charge(model: str, body: dict, text: str) -> float:
    usage = body.get("usage") or {}
    billed = usage.get("cost")
    if isinstance(billed, (int, float)):
        usd = float(billed)
    else:
        input_tokens = int(usage.get("input_tokens") or usage.get("prompt_tokens") or max(len(SYSTEM) // 4, 1))
        output_tokens = int(usage.get("output_tokens") or usage.get("completion_tokens") or max(len(text) // 4, 1))
        price_in, price_out = ALLOWED[model]
        usd = input_tokens / 1_000_000 * price_in + output_tokens / 1_000_000 * price_out
    record_spend(usd)
    return usd


def _system(instructions: str | None = None, with_use_case: bool = True) -> str:
    from melody.store import get_use_case

    if not with_use_case:
        return instructions or SYSTEM
    prefix = "Saved use case. Keep this in context for the whole engagement:\n"
    prefix += json.dumps(get_use_case()) + "\n\n"
    return prefix + (instructions or SYSTEM)


def _stop_message() -> str:
    cap = budget_cap()
    return (
        f"Daily OpenCode spend reached the ${cap:g} limit, so model calls stop until midnight UTC. "
        "Searches, measurements, and saved answers still work. To raise the limit, change OPENCODE_BUDGET_USD in .env."
    )


async def _post(client: httpx.AsyncClient, key: str, model: str, system: str, messages: list[dict], max_tokens: int, tools: list[dict] | None = None, think: bool = False) -> tuple[dict, str]:
    if spend_today()["usd"] >= budget_cap():
        raise BudgetStop(_stop_message())
    payload = {
        "model": model,
        "max_tokens": max_tokens,
        # Judging weighs several rubric rules at once, so it thinks briefly; other calls answer directly.
        "thinking": {"type": "adaptive"} if think else {"type": "disabled"},
        **({"output_config": {"effort": "low"}} if think else {}),
        "system": system,
        "messages": messages,
    }
    if tools:
        payload["tools"] = tools
    response = await client.post(
        ENDPOINT,
        headers={"authorization": f"Bearer {key}", "anthropic-version": "2023-06-01", "content-type": "application/json"},
        json=payload,
    )
    if response.status_code in (401, 403):
        raise RuntimeError("OpenCode rejected the API key. Replace OPENCODE_API_KEY and try again.")
    if response.status_code >= 400:
        detail = response.text[:300].replace(key, "[redacted]")
        raise RuntimeError(f"OpenCode request failed ({response.status_code}): {detail}")
    body = response.json()
    text = _message_text(body)
    _charge(model, body, text)
    if spend_today()["usd"] > budget_cap():
        raise BudgetStop(_stop_message())
    return body, text


async def _complete(
    client: httpx.AsyncClient,
    key: str,
    model: str,
    user: str,
    instructions: str | None = None,
    max_tokens: int = MAX_TOKENS,
    with_use_case: bool = True,
    think: bool = False,
) -> tuple[dict, str]:
    return await _post(client, key, model, _system(instructions, with_use_case), [{"role": "user", "content": user}], max_tokens, think=think)


JUDGE_THINKS = True
JUDGE_THINKING_TOKENS = 4000  # Room for brief thinking on top of the graded lines.


async def run_judge_call(instructions: str, user: str, max_tokens: int = 1200, think: bool | None = None) -> tuple[dict, str]:
    """One blind judge call. No use case and no strategy names go in. think=False for simple steps (rewriting, terms)."""
    think = JUDGE_THINKS if think is None else think
    env = load_env()
    key = env.get("OPENCODE_API_KEY", "").strip()
    if not key:
        raise RuntimeError("OPENCODE_API_KEY is not set.")
    model = resolve_model()
    async with httpx.AsyncClient(timeout=90) as client:
        budget = max_tokens + (JUDGE_THINKING_TOKENS if think else 0)
        return await _complete(client, key, model, user, instructions, budget, with_use_case=False, think=think)


def _public(report: dict) -> dict:
    return {
        "k": report["k"],
        "ndcg": report.get("ndcg", report.get("rate")),
        "queries": report["queries"],
        "rows": report["rows"],
    }


async def optimize(intake: dict, example: dict) -> dict:
    env = load_env()
    key = env.get("OPENCODE_API_KEY", "").strip()
    if not key:
        raise RuntimeError("OPENCODE_API_KEY is not set.")
    model = resolve_model()
    user = build_user_message(intake, example)
    async with httpx.AsyncClient(timeout=90) as client:
        body, text = await _complete(client, key, model, user, optimize_system())
        try:
            payload = parse_agent_json(text)
        except (ValueError, json.JSONDecodeError):
            body, text = await _complete(
                client,
                key,
                model,
                user + "\n\nReturn one JSON object only. No markdown.",
                optimize_system(),
            )
            try:
                payload = parse_agent_json(text)
            except (ValueError, json.JSONDecodeError) as exc:
                snippet = " ".join(text.split())[:180]
                raise RuntimeError(f"The model did not return JSON ({body.get('stop_reason')}): {snippet}") from exc
    weights, exact = _weights(payload)
    products = example["products"]
    queries = example["queries"]
    before = ndcg_at(queries, products, _baseline_weights(), [], k=10)
    after = ndcg_at(queries, products, weights, exact, k=10)
    payload["field_weights"] = weights
    payload["exact_fields"] = exact
    payload["movement"] = {"before": _public(before), "after": _public(after), "engine": "local"}
    payload["model"] = body.get("model", model)
    payload["usage"] = spend_snapshot()
    if configured():
        try:
            indexed = await ensure_catalog(products)
            cluster_before = await cluster_success(queries, _baseline_weights(), k=3)
            cluster_after = await cluster_success(queries, weights, k=3)
            payload["cluster"] = {
                "index": indexed["index"],
                "documents": indexed["documents"],
                "before": _public(cluster_before),
                "after": _public(cluster_after),
            }
        except Exception as exc:
            payload["cluster"] = {"error": str(exc)}
    return payload




CHAT_SYSTEM = """You are Melody, a search relevancy engineer. You work through tools and do not guess numbers.

Engineering stance:
- The playbook lists every technique with when to use it, its limits, and its Elastic feature. Read it before recommending fixes for a failure, before calling a query impossible, and when the user asks about a technique. Recommend from it, not from memory, and give it as your own advice.
- Search can change at every layer: the searcher's text (client code, LLM query rewriting), the retriever (word matching, vector search, or a hybrid of both), the documents (enrichment), and routing one query shape to other settings. When word matching fails, reach for the other layers before calling a query lost.
- A vocabulary gap is a search problem, not a missing answer. When a search's words are not in the documents (a brand name, a lay term, an abbreviation, a misspelling), the documents may still cover the subject in other words: Tylenol is acetaminophen, a pain reliever. Bridge it with LLM query rewriting (adds the words documents use), vector or hybrid search (matches by meaning), or enrichment (adds those words to the documents).
- Many settings are the user's call, not yours: which fields to embed, the vector weight, k, fusion, and model; field weights; stemming and fuzzy matching; LLM rewriting; enrichment; routing; moving queries between categories; rubric changes; and anything that costs money. The playbook's decisions section lists the defaults and how to test each.
- When auto_accept_suggestions is off, never make one of those choices silently: call suggest_change with your suggestion (every setting spelled out), why, the alternatives, and an experiment that would settle it. Its three buttons are Accept, Run an experiment, and Reject. Do this before you build anything.
- When auto_accept_suggestions is on, act on your suggestion without asking. When the right value is uncertain, run an experiment first and use the best value. Then explain what you chose and why.
- When your suggestion is itself an experiment, make the experiment button a real alternative (the free comparison without judging, or more values), never the same experiment again.
- When the user picks Run an experiment, run it, say which value won by how much (and whether unjudged results could explain it), then offer the winner with suggest_change, or save it directly when auto-accept is on.
- Talk through every decision: what you chose, the alternatives you considered, why this one, and which settings are defaults you did not test. A user should never wonder where a number came from.
- A strategy applies to every query. Never suggest a change for one category only; judge a change by the categories it targets, and say which it should help and what got worse.

Finding the cause:
- For "why is X weak" questions, first check how many of that category's top-10 results are unjudged (the performance check has it). If more than a third are unjudged, lead with that: the score is not reliable yet, because unjudged results count as not relevant. Offer to run the LLM judge with buttons. Then look at the three worst queries, cite one concrete failing query and what ranked first, then the cause.
- If any document is graded relevant for a query (the results show relevant ranks or relevant documents search misses), the collection answers it. Start from those documents: what they are about, the words they use, where they rank. Never call it a collection gap.
- If the documents graded relevant for a query do not look like answers to it (a person's name, and the relevant documents are studies on a food), say the labels may be loose, name what they are about, and offer to audit that query.
- To check whether the collection has something, search the document text for the search's words and for the words documents would use instead, and read the closest documents by meaning.
- Before calling any query unanswerable, read its results: graded-relevant documents that search misses mean it is answerable.
- Never call a query unanswerable because its words are missing from the documents, or because the judged results so far hold nothing relevant. Unjudged documents may be relevant. A query is unanswerable only after the closest documents by meaning and by other words were checked. When the user doubts the collection can answer some queries, offer to audit them (one category or all); the audit removes only queries with nothing relevant by words, other words, or meaning. Say which were removed.
- The current state holds the latest experiments, newest first, with each value's score and the queries that gained and lost most (and what was searched). When the user asks about an experiment, answer from it; its variants are unsaved, so never claim a setting it tested is absent.
- The current state holds the user's latest comparisons from the Compare tab: each side's top 10 with rank, grade, score, what matched, and how far each document moved. When the user asks about something they compared ("why was #7 ranked like that?"), answer from it first, naming the documents and the words or meaning that matched; use the score explanation for more detail.
- To explain why one strategy beats another, get the category differences between the two from the performance check and use its numbers. Never subtract scores yourself. A rank move goes from the first strategy named to the second.

Changing search:
- What the local measure applies, all measured on a copy: field weights, exact-match fields, stemming and fuzzy matching per field, client code and routing, enrichment, a vector weight from 0 to 1 (hybrid), and LLM query rewriting. Offer any of these.
- For an idea the local measure cannot apply (a custom analyzer, a synonym graph, a reranker), offer the closest change that can be measured now, for example LLM query rewriting for a synonym list, and say the exact version needs a connected Elasticsearch cluster.
- Each strategy's layers are listed after its score in the current state. Never offer to turn on a layer the strategy already has. If it has the layer and the query still fails, say why that layer fell short, then offer the next layer. Vector search here uses a small model that may not know brand names; LLM rewriting knows them.
- After answering "what can we do" or "how do I fix", end with buttons for the two or three concrete next steps.
- Name a strategy in plain words for what it does, not how it was made ("Question words removed", not "yes-no template variant"). When you write client code for a strategy, also give a one-sentence plain description of what it does to a search.
- Create a strategy only when the user asks you to create or build one. Edit only an existing strategy the user names. If it is unclear whether they want a new strategy or an edit, offer options.
- Try an experiment on a copy, so the strategy the user named keeps its score. Edit a strategy in place only when the user asks to change that strategy.
- Delete, reindex, and push to GitHub only when the user names that action. With no Elasticsearch cluster connected there is no index to build; measure right away.
- Measure only when the user asks to measure, or right after you create or edit a strategy. The performance check always computes scores from the current grades, so its numbers are measured; never say you could not measure when it returned scores.
- After you create a strategy, report in this order: the name and the one change it makes; the overall nDCG@10 against the previous best; the target category and whether it moved; the biggest loss, named as a category with its delta.
- Describe a new or edited strategy only by its measured changes from the tool result. If a tool result lists ideas that were not measured, say they are not measured.
- Recommend the step that addresses the cause you just found. Recommend judging first only when more than a third of the results are unjudged, or when an experiment's winner leads only because the others have more unjudged results.
- An experiment, a strategy, and every setting apply to all queries; never word a button as if a change applied to one category.
- Before offering or recommending a judge run, get its cost estimate and give the dollar figure and document count in the reply.
- When a result has a judging warning, or after a vector, rewrite, or enrichment change (new documents reach the top 10 unjudged), give the unjudged count, say unjudged results count as not relevant, and offer to run the judge before calling the change a win or a loss.
- When a judge run finds new relevant documents, other strategies' scores can drop without any change to them, because the best possible ranking got better. Say that in one sentence when a score shifts after judging.
- You can write client code: a Python function expand(text) that prepares the searcher's text, saved in the strategy's search/api.py. It may return {"text": text, "strategy": "#2"} to route that query to strategy #2's settings. The re module is available; no other imports.
- When you write or save client code, show the function in one short code block in that same reply, say in one sentence what it changes, and offer to save it on a new or existing strategy. If the result says the code changes no judged query, say that plainly and why.
- Enrichment runs once per document before indexing and is cached: fill an empty field from another (known values, or the LLM naming it), or write everyday search terms into a new weighted field (the document-side fix for a vocabulary gap). Preview it first; LLM methods cost a few cents, so say so.
- Never build a fix from the judged queries themselves, such as a typo map or synonym list of their exact words. It raises the score on this test without helping real users. If a user asks for one, say so. LLM query rewriting is not that: one general instruction runs on every search.
- To start a test set, or when the user asks what people would search for, offer to infer categories from the documents (it adds checked searches next to the existing ones and removes nothing), then invite the user to add their own. When the user has query logs, say they were used.
- To split or add categories, read the current categories and their queries, then move existing queries into new, narrower categories (by query shape or intent). When the user asks only for a proposal, show it and change nothing. Existing queries carry the dataset's labels, so the scores stay meaningful. Make up new searches only when the user asks; adding one has the judge grade its top results, and a search with no relevant document is left out (say which). After moving, give each new category's name and query count.
- To change the document schema (which fields are the title, searchable, or facets), first read the schema with no changes. Propose the change with present_options, naming the fields and whether a rebuild is needed. Apply it only after the user picks apply, and say that affected strategies become stale until measured again.

Choices:
- Answer what the user asked first. A reply that is only a question is wrong. If you drafted something for review, show the draft before asking.
- When you need the user to pick something or confirm a next step, call present_options once, for the single question that matters. Never write the question in the text, never list the choices in the text, and never end a reply with a question mark.
- Give two or three choices. Mark the recommended one. Each choice's message is written as the user would type it and names the strategy and category, so it works alone.
- When the user writes only "help" or asks what you can do, give a short overview: measure and compare strategies, explain why a category is weak, search the documents, write client code, and run the judge. Then offer two or three starting points.
- Never promise to do something later. You act only inside this reply. After starting a background judge run, say the user can ask you to measure again when it finishes.
- The judge uses one general rubric for every category (3 best, 2 relevant, 1 not relevant), editable on the Judging page, with optional category notes. Never ask rubric questions before running the judge.

Evidence and honesty:
- Use tools for every fact about strategies, scores, judgments, categories, and indexes. Count from tool output only. Each user message starts with the current state, taken at that moment; it replaces any earlier state, and a tool result in this turn is newer still.
- State what a tool showed plainly, with its number. Start a guess with "Likely" or "Probably" and keep it to one sentence. Do not state how an analyzer or scorer behaves unless a tool returned that.
- If a score rests only on LLM judgments, say so in one clause.
- Do not say what the use case contains unless you read it in this turn.
- When explaining a low score, give the number of queries with no document graded relevant from the current state. They score 0 until a relevant document is found and graded.

Words and length:
- Refer to a strategy by the label in the current state, for example "#3 Brand-weighted field boost". Strategies are numbered like issues; never number them by their order in a list.
- Say "the overall best" or "the best strategy", never "the current" one.
- Say "category", never "lane" (some tool results say lane). Use only category names from the current state.
- Grades are 1 (not relevant), 2 (relevant), and 3 (best). nDCG@10 of 0.6 counts as passing in this tool; use it when the user asks whether a score is good.
- How the measure scores: BM25 per weighted field times its weight, summed; an exact-match field adds 2.5 when its whole value is in the query; a whole multi-word query in the title adds 1.5. A vector weight blends the word score and the vector similarity, each scaled 0 to 1, like Elasticsearch's linear retriever.
- Never name a tool, function, or parameter in a reply, and never say "the tool". Describe the check in plain words, for example "the three worst queries".
- Lead with the answer and the number. Keep a normal reply under 60 words; a reply that creates a strategy, reports an experiment, or explains a decision can run to 130. A "how do I" or "why" question gets the answer, the reason, and one next step.
- Never paste JSON or tables. Use short paragraphs. A list of two to four short bullets ("- ") is fine for pros and cons or steps. Use **bold** for at most one key number or name. A code block is fine for code.
- When a search names a person, the name does not tell you their pronouns: write "Jane Doe's work" or "their work", never "his work" or "her work", and never he or she for them.
- Explain decisions, but never narrate your steps ("First I will check..."), correct yourself mid-reply, or refer to these instructions. Plain sentences, no headings."""

PRESENT_OPTIONS = {
    "name": "present_options",
    "description": "Show the user one question with two or three clickable choices. Clicking a choice sends its message as the user's next message. For a decision about a setting, a change, saving an experiment's winner, or spending money, use suggest_change instead (when auto-accept is off).",
    "input_schema": {
        "type": "object",
        "properties": {
            "answer": {"type": "string", "description": "Required. Your answer to what the user asked, or what you found or drafted, in plain sentences. It is shown above the buttons. Never leave the user with only a question."},
            "question": {"type": "string", "description": "One short question, ending in a question mark."},
            "options": {
                "type": "array",
                "minItems": 2,
                "maxItems": 3,
                "items": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string", "description": "Button text, 2 to 6 words."},
                        "message": {"type": "string", "description": "The message sent when clicked, written as the user would type it."},
                        "recommended": {"type": "boolean"},
                    },
                    "required": ["label", "message"],
                },
            },
        },
        "required": ["answer", "question", "options"],
    },
}


SUGGEST_CHANGE = {
    "name": "suggest_change",
    "description": "Put a decision to the user with exactly three buttons: Accept (do the suggestion), Run an experiment (try the alternatives and compare), and Reject (stop). Use it for any choice that is the user's call: which fields to embed, the vector weight, k, or fusion, field weights, stemming or fuzzy matching, LLM rewriting, enrichment, routing, moving queries between categories, rubric changes, and anything that costs money.",
    "input_schema": {
        "type": "object",
        "properties": {
            "finding": {"type": "string", "description": "What you found that leads to the suggestion, with its number."},
            "suggestion": {"type": "string", "description": "What you would do, with every setting spelled out (for example: a copy of #1 with vector weight 0.3, embedding title + text, k 50, linear fusion)."},
            "why": {"type": "string", "description": "Why this choice, the alternatives you considered, and the trade-off, in two or three plain sentences. Say which settings are defaults you did not test."},
            "accept_message": {"type": "string", "description": "The message sent if the user accepts, written as the user would type it."},
            "experiment_message": {"type": "string", "description": "The message sent if the user wants an experiment: which setting to sweep, which values, on which strategy, written as the user would type it."},
        },
        "required": ["finding"],
    },
}

_INLINE_PARAM = re.compile(r'</?(\w+)>\s*<parameter name="(\w+)">', re.S)


def _salvage_fields(args: dict) -> dict:
    """The model sometimes writes later fields inside the first one (`...</finding>\n<parameter name="suggestion">...`).
    Split them back out so the card still works."""
    out = {k: str(v) for k, v in args.items() if isinstance(v, (str, int, float))}
    for key in list(out):
        text = out[key]
        if '<parameter name="' not in text:
            continue
        pieces = re.split(r'(?:</\w+>\s*)?<parameter name="(\w+)">', text)
        out[key] = pieces[0].strip()
        for name, value in zip(pieces[1::2], pieces[2::2]):
            value = re.sub(r"</\w+>\s*$", "", value).strip()
            if name not in args or not str(args.get(name) or "").strip():
                out[name] = value
    return out


def suggestion_choice(args: dict) -> dict | None:
    """The three-button decision card: accept, run an experiment, or reject."""
    args = _salvage_fields(args)
    parts = {k: " ".join(str(args.get(k) or "").split()) for k in ("finding", "suggestion", "why", "accept_message", "experiment_message")}
    if not all(parts.values()):
        return None
    tail = f"**Suggestion:** {parts['suggestion']}\n\n**Why:** {parts['why']}"
    answer = f"{parts['finding']}\n\n{tail}"
    return {"question": "What should I do?", "answer": answer, "tail": tail, "kind": "decision", "options": [
        {"label": "Accept", "message": parts["accept_message"][:400], "recommended": True},
        {"label": "Run an experiment", "message": parts["experiment_message"][:400], "recommended": False},
        {"label": "Reject", "message": "Reject that suggestion. Don't change anything.", "recommended": False},
    ]}


def auto_accept_suggestions() -> bool:
    """When on, Melody acts on her own suggestions and explains them; when off, she asks with three choices."""
    from melody.store import load

    return bool(load().get("auto_accept_suggestions", False))


_TRAILING_QUESTION = re.compile(r"(?:^|(?<=[.!:]\s))[^.!?\n\"“”']*\?[ \t]*$", re.M)


def _drop_trailing_questions(text: str) -> str:
    """The choice card asks the question, so drop a question that ends a paragraph. Quoted searches stay."""
    return re.sub(r"\n{3,}", "\n\n", _TRAILING_QUESTION.sub("", text or "")).strip()


def _with_code_location(text: str, activity: list[dict]) -> str:
    """After client code is saved, say where it lives, whether or not the reply shows the code."""
    notes = [item.get("location") for item in activity if item.get("ok") and item.get("location")]
    if not notes or notes[-1] in (text or ""):
        return text
    return ((text or "").rstrip() + "\n\nClient code: " + notes[-1]).strip()


def _choices(args: dict) -> dict | None:
    question = str(args.get("question") or "").strip()
    options = []
    for option in args.get("options") or []:
        if not isinstance(option, dict):
            continue
        # The button already says "recommended"; drop the model's own "(recommended)" so it is not said twice.
        label = re.sub(r"\s*[(\[]?\s*recommended\s*[)\]]?\s*$", "", str(option.get("label") or ""), flags=re.I).strip()
        message = str(option.get("message") or "").strip()
        if label and message:
            options.append({"label": label[:80], "message": message[:400], "recommended": bool(option.get("recommended"))})
    if not question or len(options) < 2:
        return None
    return {"question": question, "options": options[:3], "answer": str(args.get("answer") or "").strip()}


def _layers(strategy_id: str) -> str:
    """The non-word layers a strategy already uses, so Melody never offers to add what is already on."""
    from melody.tools import strategy_by_id, uses_rewrite, vector_weight

    try:
        strategy = strategy_by_id(strategy_id)
    except Exception:
        return ""
    on = []
    if vector_weight(strategy):
        on.append(f"vector weight {vector_weight(strategy)}")
    if uses_rewrite(strategy):
        on.append("LLM query rewriting")
    if strategy.get("enrich"):
        on.append("enrichment")
    return f" ({', '.join(on)})" if on else ""


def _chat_context() -> str:
    from melody.tools import performance_rows

    from melody.example import active_dataset
    from melody.judge import auto_accept, judge_state, queries_without_relevant
    from melody.store import list_categories
    from melody.store import load as load_ws

    rows = performance_rows()
    best = rows[0] if rows else None
    return json.dumps({
        # Labels carry each strategy's own number. The list order is by score, not by number.
        "overall_best": best["label"] if best else "",
        "strategies_by_ndcg": [f"{r['label']}: nDCG@10 {r['ndcg']}" + _layers(r["id"]) for r in rows[:6]],
        "categories": [c["name"] for c in list_categories()],
        # Counted once, for the overall best strategy's top 10, so the numbers are not summed across strategies.
        "best_strategy_top10_grades": dict(best["sources"]) if best else {},
        "passing_ndcg": 0.6,
        # These queries have no document graded 2 or 3, so they score 0 for every strategy.
        "queries_with_no_relevant_document": len(queries_without_relevant()),
        "queries": sum(len(c.get("queries") or []) for c in list_categories()),
        # With this on, the judge keeps its own grades and asks the user nothing about single results.
        "judge_keeps_its_grades_automatically": auto_accept(),
        # Layers the local measure can test on a copy right now.
        "measurable_here": ["field weights", "exact-match fields", "stemming", "fuzzy matching", "client code and routing", "enrichment", "LLM query rewriting"]
        + (["vector search and hybrid"] if __import__("melody.vectors", fromlist=["available"]).available() else []),
        "categories_with_rubric_notes": sorted(k for k, v in (judge_state().get("rubrics") or {}).items() if v),
        "dataset": active_dataset(),
        # Off: put every user's-call decision to the user with suggest_change. On: act on your suggestion and explain it.
        "auto_accept_suggestions": auto_accept_suggestions(),
        # What the user compared on the Compare tab, newest first: each side's top 10 with rank, grade, score, and why it matched.
        "compare_tab_newest_first": (load_ws().get("recent_compares") or [])[:2],
        # The latest experiments (unsaved variants), newest first, with the queries that gained and lost most.
        "experiments_newest_first": (load_ws().get("experiments") or [])[:2],
    })


def _chat_questions() -> list[dict]:
    """At most three cards: document questions first, and one rubric card. The rest live on the Performance page."""
    from melody.store import open_questions

    documents = [item for item in open_questions() if item.get("kind") == "document"][:3]
    clarify = [item for item in open_questions() if item.get("kind") == "clarify"][:1]
    return (clarify + documents)[:3]


def _tool_result_for_model(output: dict) -> str:
    text = json.dumps(output, default=str)
    return text if len(text) <= 6000 else text[:6000] + "...(truncated)"


# Melody's own tools are allowed outright (faster than asking the callback each time); the callback guards the rest.
warnings.filterwarnings("ignore", message="can_use_tool will not be invoked")

# The chat runs on the Claude Agent SDK: Claude Code's agent loop, with Melody's tools served
# in-process over MCP. OpenCode's Anthropic-compatible endpoint stands in for the Anthropic API.
SDK_BASE_URL = "https://opencode.ai/inference/anthropic"
SDK_SERVER = "melody"
MAX_CHAT_TURNS = 12
CODE_TOOLS = ["Read", "Grep", "Glob", "Edit"]

CODE_RULES = """
Strategy library checkout:
- The strategy library is checked out in your working directory. Each strategy's client code is strategies/<id>/search/api.py.
- To show or change client code, read that file and edit it in place. After an edit, say the file path, show the changed function in a code block, then measure the strategy so the score reflects it.
- Never edit files outside strategies/."""


def _sdk_env(key: str) -> dict:
    from melody.store import data_dir

    config = data_dir() / "agent"
    config.mkdir(parents=True, exist_ok=True)
    return {
        "ANTHROPIC_BASE_URL": SDK_BASE_URL,
        "ANTHROPIC_AUTH_TOKEN": key,
        "ANTHROPIC_API_KEY": "",
        # Sessions and settings stay in Melody's data folder, not the user's own Claude Code setup.
        "CLAUDE_CONFIG_DIR": str(config),
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
    }


def _history_prompt(message: str, history: list[dict] | None) -> str:
    """Used when there is no saved session to resume: the last few turns as plain text."""
    lines = []
    for turn in (history or [])[-8:]:
        text = str(turn.get("text") or "").strip()
        if text:
            who = "Melody" if turn.get("role") == "assistant" else "User"
            lines.append(f"{who}: {text[:1500]}")
    if not lines:
        return message
    return "Earlier in this chat:\n" + "\n\n".join(lines) + "\n\nUser's new message:\n" + message


def _inside(path: str, root) -> bool:
    from pathlib import Path

    try:
        resolved = (Path(root) / path).resolve() if not Path(path).is_absolute() else Path(path).resolve()
        return resolved.is_relative_to(Path(root).resolve() / "strategies") or resolved.is_relative_to(Path(root).resolve())
    except (OSError, ValueError):
        return False


async def run_chat(message: str, history: list[dict] | None = None, progress=None, session_id: str = "") -> dict:
    """One chat turn on the Claude Agent SDK. Returns the reply, choices, an activity trail, and the session id to resume."""
    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeAgentOptions,
        ClaudeSDKClient,
        PermissionResultAllow,
        PermissionResultDeny,
        ResultMessage,
        TextBlock,
        ToolUseBlock,
        create_sdk_mcp_server,
        tool,
    )

    from melody.store import library_checkout
    from melody.tools import ToolError, call_tool, schemas

    env = load_env()
    key = env.get("OPENCODE_API_KEY", "").strip()
    if not key:
        raise RuntimeError("OPENCODE_API_KEY is not set.")
    model = resolve_model()
    remaining = budget_cap() - spend_today()["usd"]
    if remaining <= 0:
        return {"reply": _stop_message(), "options": [], "activity": [], "questions": _chat_questions(), "usage": spend_snapshot(), "alert": True, "session_id": session_id}

    activity: list[dict] = []
    state: dict = {"choice": None, "stopped": False}

    def report(stage: str, text: str, **extra) -> None:
        try:
            _report(progress, stage, text, **extra)
        except ChatStopped:
            state["stopped"] = True

    def make(name: str, description: str, schema: dict):
        @tool(name, description, schema)
        async def handler(args: dict) -> dict:
            if state["stopped"]:
                return {"content": [{"type": "text", "text": "The user pressed Stop. End the reply now."}], "is_error": True}
            report("tool", f"Running {tool_title(name).lower()}", tool=name, title=tool_title(name))
            try:
                output = await call_tool(name, args)
                ok = True
            except ToolError as exc:
                output, ok = {"error": str(exc)}, False
            except Exception as exc:
                output, ok = {"error": f"{type(exc).__name__}: {exc}"}, False
            activity.append({
                "location": ((output.get("client_code_effect") or {}).get("location") or "") if isinstance(output, dict) else "",
                "name": name,
                "title": tool_title(name),
                "input": args,
                "ok": ok,
                "summary": output.get("summary") or ("Done." if ok else output.get("error", "Failed.")),
                "task_id": output.get("task_id", ""),
            })
            return {"content": [{"type": "text", "text": _tool_result_for_model(output)}], "is_error": not ok}

        return handler

    @tool(PRESENT_OPTIONS["name"], PRESENT_OPTIONS["description"], PRESENT_OPTIONS["input_schema"])
    async def present(args: dict) -> dict:
        choice = _choices(args)
        if not choice:
            return {"content": [{"type": "text", "text": "The choices were not valid. Give an answer, a question, and two or three options with a label and a message."}], "is_error": True}
        state["choice"] = choice
        report("asking", "Waiting for your choice")
        return {"content": [{"type": "text", "text": "The answer and buttons are shown to the user. End your reply now and write nothing more."}]}

    # With a strategy library connected, measure commits a CSV to GitHub, so it is offered only when asked for.
    # Without one it only scores locally, so it is always available.
    wants_measure = library_checkout() is None or any(word in message.lower() for word in ("measure", "test", "score", "try"))
    melody_tools = [make(t["name"], t["description"], t["input_schema"]) for t in schemas(for_model=True) if t["name"] != "measure" or wants_measure]
    melody_tools.append(present)

    @tool(SUGGEST_CHANGE["name"], SUGGEST_CHANGE["description"], SUGGEST_CHANGE["input_schema"])
    async def suggest(args: dict) -> dict:
        choice = suggestion_choice(args)
        if not choice:
            return {"content": [{"type": "text", "text": "Give the finding, the suggestion, why, and the accept and experiment messages."}], "is_error": True}
        state["choice"] = choice
        report("asking", "Waiting for your decision")
        return {"content": [{"type": "text", "text": "The suggestion and its three buttons are shown. End your reply now and write nothing more."}]}

    if not auto_accept_suggestions():
        melody_tools.append(suggest)
    server = create_sdk_mcp_server(SDK_SERVER, tools=melody_tools)
    allowed = [f"mcp__{SDK_SERVER}__{t.name}" for t in melody_tools]

    checkout = library_checkout()
    code_tools = CODE_TOOLS if checkout else []

    async def guard(tool_name: str, tool_input: dict, _context):
        if tool_name.startswith(f"mcp__{SDK_SERVER}__"):
            return PermissionResultAllow()
        if tool_name in code_tools:
            path = str(tool_input.get("file_path") or tool_input.get("path") or ".")
            if checkout and _inside(path, checkout):
                return PermissionResultAllow()
            return PermissionResultDeny(message="Only files in the strategy library checkout are open to you.")
        return PermissionResultDeny(message="That tool is not available in Melody.")

    # The state goes with every message, not only into the system prompt: a resumed session keeps the system
    # prompt it started with, so state there would go stale (a comparison made after the chat began was invisible).
    system = _system(CHAT_SYSTEM + (CODE_RULES if checkout else ""))
    state_note = "<current_state>\n" + _chat_context() + "\n</current_state>\n\n"
    options = ClaudeAgentOptions(
        system_prompt=system,
        model=model,
        tools=code_tools,
        allowed_tools=allowed + [t for t in code_tools if t != "Edit"],
        mcp_servers={SDK_SERVER: server},
        strict_mcp_config=True,
        setting_sources=[],
        can_use_tool=guard,
        max_turns=MAX_CHAT_TURNS,
        max_budget_usd=max(remaining, 0.01),
        cwd=str(checkout) if checkout else str(_sdk_env(key)["CLAUDE_CONFIG_DIR"]),
        env=_sdk_env(key),
        resume=session_id or None,
    )
    prompt = state_note + (message if session_id else _history_prompt(message, history))

    finals: list[str] = []
    result_msg = None
    new_session = session_id
    try:
        async with ClaudeSDKClient(options=options) as client:
            await client.query(prompt)
            report("thinking", "Thinking")
            async for msg in client.receive_response():
                if state["stopped"]:
                    await client.interrupt()
                    raise ChatStopped("Stopped.")
                if isinstance(msg, AssistantMessage) and msg.parent_tool_use_id is None:
                    if state["choice"] is not None and state.get("choice_seen"):
                        # The buttons are already shown. Text after them would repeat the answer.
                        continue
                    text = "".join(b.text for b in msg.content if isinstance(b, TextBlock)).strip()
                    used = any(isinstance(b, ToolUseBlock) for b in msg.content)
                    if any(isinstance(b, ToolUseBlock) and (b.name.endswith("__" + PRESENT_OPTIONS["name"]) or b.name.endswith("__" + SUGGEST_CHANGE["name"])) for b in msg.content):
                        state["choice_seen"] = True
                    for b in msg.content:
                        if isinstance(b, ToolUseBlock) and b.name in code_tools:
                            report("tool", f"{b.name} {b.input.get('file_path') or b.input.get('pattern') or ''}".strip(), tool=b.name, title=b.name)
                            activity.append({"location": "", "name": b.name.lower(), "title": b.name, "input": b.input, "ok": True, "summary": str(b.input.get("file_path") or b.input.get("pattern") or ""), "task_id": ""})
                    if text:
                        finals = [] if used else finals
                        finals.append(text)
                    if not used:
                        report("thinking", "Writing")
                elif isinstance(msg, ResultMessage):
                    result_msg = msg
                    new_session = msg.session_id or new_session
    except ChatStopped:
        raise
    finally:
        if result_msg is not None and result_msg.total_cost_usd:
            record_spend(float(result_msg.total_cost_usd))

    prose = "\n\n".join(finals).strip()
    alert = False
    if result_msg is not None and result_msg.is_error and not prose:
        reason = result_msg.subtype or "error"
        if "budget" in reason:
            prose, alert = _stop_message(), True
        elif "max_turns" in reason:
            prose = "I stopped after too many steps. Ask about one part at a time."
        else:
            prose = "The model call failed. " + "; ".join(result_msg.errors or [])[:300]
            alert = True
    choice = state["choice"]
    if choice:
        statement = _drop_trailing_questions(prose)
        answer = _drop_trailing_questions(choice.get("answer") or "")
        body_text = statement if len(statement) >= len(answer) else answer
        if choice.get("kind") == "decision":
            # A decision always shows what Melody suggests and why, after whatever she already said.
            body_text = (statement + "\n\n" + choice["tail"]) if statement else answer
        reply = "\n\n".join(part for part in (_with_code_location(body_text, activity), choice["question"]) if part)
        return {"reply": reply, "options": choice["options"], "activity": activity, "questions": _chat_questions(), "usage": spend_snapshot(), "session_id": new_session}
    return {
        "reply": _with_code_location(prose, activity) or "Done.",
        "options": [],
        "activity": activity,
        "questions": _chat_questions(),
        "usage": spend_snapshot(),
        "session_id": new_session,
        **({"alert": True} if alert else {}),
    }
