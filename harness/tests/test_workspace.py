import asyncio
import io
import json
import subprocess
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

HARNESS = Path(__file__).resolve().parents[1]

from melody import agent, cluster, judge, store
from melody.tools import ToolError, call_tool, schemas


def run(coro):
    return asyncio.run(coro)


def fresh(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(store, "PATH", tmp_path / "workspace.json")
    store.load()
    return tmp_path


def test_use_case_persists(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    store.save_use_case({
        "Who are you?/What is your company?": "You are an ecommerce company selling shoes",
        "Primary User Profile": "Older people searching for wrenches",
        "who": "should not stick",
    })
    saved = store.get_use_case()
    assert saved["Who are you?/What is your company?"] == "You are an ecommerce company selling shoes"
    assert saved["metric"] == "ndcg@10"
    assert "who" not in saved


def test_chat_tabs_persist_with_their_sessions(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    entries = [
        {"kind": "greeting"},
        {"kind": "bubble", "who": "You", "text": "Which lane is weakest?"},
        {"kind": "log", "tool": "performance", "text": "Overall best: Baseline at 0.447 nDCG@10."},
        {"kind": "bubble", "who": "Melody", "text": "Stemming.", "options": [{"label": "Fix it", "message": "fix stemming"}], "used": True},
    ]
    store.save_chat("chat-a", entries, session_id="abc-123")
    store.save_chat("chat-b", entries[:2])
    tabs = store.chats()
    assert [t["id"] for t in tabs] == ["chat-a", "chat-b"]
    assert tabs[0]["session_id"] == "abc-123"
    assert tabs[0]["entries"][2]["tool"] == "performance"
    assert tabs[0]["entries"][3]["options"][0]["label"] == "Fix it"
    assert [t["id"] for t in store.delete_chat("chat-a")] == ["chat-b"]


def test_an_old_single_transcript_becomes_the_first_tab(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    data = store.load()
    data["chat_history"] = [{"kind": "bubble", "who": "You", "text": "hi"}]
    data.pop("chats", None)
    store.save(data)
    assert store.chats()[0]["entries"][0]["text"] == "hi"


def test_zip_unpacks_into_the_slot(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    monkeypatch.setattr(store, "UPLOADS", tmp_path / "uploads")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("repo/README.md", "hello")
    saved = store.save_zip("judgments", buffer.getvalue(), "repo.zip")
    assert Path(saved["path"], "README.md").read_text() == "hello"


def test_the_active_strategy_pointer_is_gone(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    data = store.load()
    data["active_strategy_id"] = "strategy-200841"
    store.save(data)
    assert "active_strategy_id" not in store.load()
    assert store.save_strategy.__module__ == "melody.store"


def test_search_api_and_ui_are_read_only(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    for slot in ("search_api", "search_ui"):
        with pytest.raises(ToolError, match="read-only"):
            run(call_tool("ship", {"action": "pr", "slot": slot}))


def test_compare_can_filter_by_brand(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    from melody.example import load_example
    from melody.text import plain_text

    brand = next(plain_text(p.get("brand", "")) for p in load_example()["products"] if plain_text(p.get("brand", "")))
    assert brand
    result = run(call_tool("compare", {"query": "shoes", "left": "baseline", "right": "title-heavier", "brands": [brand], "field": "brand"}))
    brands = {hit["facets"]["brand"] for hit in result["left"]["hits"] + result["right"]["hits"]}
    assert brands <= {brand}


def test_a_performance_evaluation_writes_a_csv(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    library = tmp_path / "library"
    library.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=library, check=True, capture_output=True)
    store.save_artifact("strategy_library", str(library))
    strategy = store.strategy_by_id("baseline")
    report = {
        "rows": [{
            "query": "running shoes",
            "category": "stemming",
            "ndcg": 0.5,
            "points": 1.25,
            "available": 2.5,
            "counts": {"0": 1, "1": 0, "2": 2},
            "relevant_rank": 4,
        }]
    }
    relative = store.write_performance_csv(strategy, report, "20261204120000")
    assert relative == "strategies/baseline/performance/20261204120000.csv"
    assert "running shoes,stemming,0.5" in (library / relative).read_text()


def test_ingest_is_optional_and_saving_never_reindexes(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    result = run(call_tool("ingest", {"name": "Baseline", "action": "save", "mode": "own", "pipeline": "shopper-enrich"}))
    assert result["reindexed"] is False
    assert "Nothing was reindexed" in result["summary"]
    read = run(call_tool("ingest", {"name": "Baseline", "action": "read"}))
    assert read["pipeline"] == "shopper-enrich"
    with pytest.raises(ToolError):
        run(call_tool("ingest", {"name": "Baseline", "action": "install"}))


def test_melody_esci_is_never_written(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    assert cluster._writable("melody-esci") is False
    assert cluster._writable("melody-strategy-x") is True
    with pytest.raises(ValueError):
        cluster.ensure_strategy_index("melody-esci", [])
    with pytest.raises(ValueError):
        cluster.delete_strategy_index("melody-esci")


def test_edit_changes_the_weight_without_reindexing(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    result = run(call_tool("edit_strategy", {"name": "Baseline", "field": "title", "weight": 4}))
    assert result["reindexed"] is False
    assert store.strategy_by_id("baseline")["field_weights"]["title"] == 4


def test_the_last_strategy_stays(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    data = store.load()
    data["strategies"] = data["strategies"][:1]
    store.save(data)
    with pytest.raises(ToolError, match="last strategy"):
        run(call_tool("delete_strategy", {"name": data["strategies"][0]["name"]}))


def test_an_ambiguous_strategy_name_is_refused(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    with pytest.raises(ToolError, match="more than one"):
        run(call_tool("read_strategy", {"name": "a"}))


def test_a_human_grade_is_never_overwritten_by_the_judge(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    store.save_judgment("running shoes", "B1", 3, source="human")
    store.save_judgment("running shoes", "B1", 1, source="llm")
    row = store.judgment_map()["running shoes"]
    assert row["grades"]["B1"] == 3
    assert row["sources"]["B1"] == "human"


def test_the_judge_grade_is_counted_with_its_source(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    store.save_judgment("running shoes", "B2", 2, source="llm")
    from melody.rank import ndcg_at

    queries = [{"query": "running shoes", "category": "stemming", "grades": {"B2": 2}, "sources": {"B2": "llm"}}]
    products = [{"id": "B2", "title": "running shoes", "brand": "", "description": ""}]
    report = ndcg_at(queries, products, {"title": 1, "brand": 1, "description": 1}, [], k=10)
    assert report["sources"]["llm"] == 1
    assert report["sources"]["unjudged"] == 0


def test_dataset_labels_default_to_grade_two_not_three():
    from melody.rank import _grades

    assert _grades({"relevant_ids": ["x"]}) == {"x": 2}
    assert _grades({"relevant_ids": ["x"], "grades": {"x": 3}}) == {"x": 3}


def test_a_document_answer_becomes_confirmed_when_you_agree(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    question = store.add_question("document", "Is it 2 or 3?", options=["1", "2", "3"], query="running shoes", document_id="B3", proposed=2)
    answered = store.answer_question(question["id"], "2")
    note = judge.apply_answer(answered)
    assert "confirmed" in note.lower() or "your grade" in note.lower()
    assert store.judgment_map()["running shoes"]["sources"]["B3"] == "confirmed"


def test_a_document_answer_that_differs_is_a_human_grade(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    question = store.add_question("document", "Is it 2 or 3?", options=["1", "2", "3"], query="running shoes", document_id="B4", proposed=2)
    judge.apply_answer(store.answer_question(question["id"], "3"))
    assert store.judgment_map()["running shoes"]["sources"]["B4"] == "human"


def test_rubric_completes_only_after_every_question_is_answered(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    first = store.add_question("rubric", "How many terms must match?", category="stemming")
    second = store.add_question("rubric", "Must the brand match?", category="stemming")
    store.answer_question(first["id"], "All of them.")
    assert judge._rubric_text("stemming") == ""
    judge.apply_answer(store.answer_question(second["id"], "Only when named."))
    assert "All of them." in judge._rubric_text("stemming")


def test_the_default_rubric_settles_a_category(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    store.add_question("rubric", "Question one?", category="one word")
    store.add_question("rubric", "Question two?", category="one word")
    note = judge.use_default_rubric("one word")
    assert "default rubric" in note
    assert judge.DEFAULT_RUBRIC in judge._rubric_text("one word")


def test_the_general_rubric_grades_without_asking_first(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    monkeypatch.setattr(judge, "list_categories", lambda: [{"name": "one word", "queries": ["stuff"]}])
    seen = []

    async def fake_call(system, body, max_tokens=1200):
        seen.append(body)
        return {}, ""

    monkeypatch.setattr(judge, "run_judge_call", fake_call)
    report = run(judge.run("task-test", None))
    assert report["waiting_categories"] == []
    assert not [q for q in store.open_questions() if q["kind"] == "rubric"]
    assert seen and "Not relevant" in seen[0]


def test_category_notes_go_under_the_general_rubric(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    assert judge.grading_rubric("one word") == judge.GENERAL_RUBRIC
    judge.set_category_notes("one word", "A single word matches its plural.")
    assert judge.grading_rubric("one word").startswith(judge.GENERAL_RUBRIC)
    assert "A single word matches its plural." in judge.grading_rubric("one word")
    judge.set_general_rubric("Be strict.")
    assert judge.grading_rubric("one word").startswith("Be strict.")


def test_the_judge_grades_and_queues_low_confidence_documents(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    judge.set_auto_accept(False)  # with auto-accept on, the judge keeps its own grades and asks nothing
    monkeypatch.setattr(judge, "list_categories", lambda: [{"name": "one word", "queries": ["stuff"]}])
    store.save_judgment("stuff", "seed", 1, source="human")
    store.save_judgment("stuff", "seed", 1, source="human")
    store.add_question("rubric", "How strict?", category="one word")
    answer = store.open_questions()[0]
    store.answer_question(answer["id"], "Strict.")
    judge._settle_rubric("one word")
    sample = [p for p in __import__("melody.example", fromlist=["load_example"]).load_example()["products"]][:4]

    calls = []

    async def fake_call(system, body, max_tokens=1200):
        # The judge replies with one line per document number: n grade confidence, and ? when unsure.
        # It skips two documents. The retry for those gets an empty reply, so they stay ungraded.
        calls.append(body)
        if len(calls) > 1:
            return {}, ""
        docs = json.loads(body)["searches"][0]["documents"]
        return {}, f"{docs[0]['n']} 3 0.95\n{docs[1]['n']} 2 0.5 ?"

    monkeypatch.setattr(judge, "run_judge_call", fake_call)
    monkeypatch.setattr(judge, "_pool_rows", lambda chosen: {"stuff": [str(p["id"]) for p in sample]})
    report = run(judge.run("task-test", None))
    assert len(calls) == 2  # one batch, then one retry for the skipped documents
    assert report["graded"] == 2
    assert report["asked"] == 1
    judged = store.judgment_map()["stuff"]
    assert judged["sources"][str(sample[0]["id"])] == "llm"
    doc_questions = [q for q in store.open_questions() if q["kind"] == "document"]
    assert len(doc_questions) == 1
    assert doc_questions[0]["proposed"] == 2


def test_the_judge_prompt_never_names_a_strategy(tmp_path, monkeypatch):
    assert "strategy" not in judge.GRADE_SYSTEM.lower()
    assert "strategy" not in judge.RUBRIC_SYSTEM.lower()


def test_spend_stops_at_the_cap_and_names_the_limit(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    monkeypatch.setattr(agent, "budget_cap", lambda: 0.01)
    store.record_spend(0.02)
    with pytest.raises(agent.BudgetStop, match="midnight UTC"):
        run(agent._post(None, "key", "claude-haiku-5-5", "system", [], 10))


def test_spend_resets_at_the_next_utc_day(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    store.record_spend(12.5)
    row = json.loads(store._spend_file().read_text())
    row["day"] = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    store._spend_file().write_text(json.dumps(row))
    assert store.spend_today()["usd"] == 0.0


def test_spend_is_shared_across_datasets(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    from melody import example

    monkeypatch.setattr(example, "DATASETS_DIR", tmp_path / "datasets")
    (tmp_path / "datasets").mkdir()
    (tmp_path / "datasets" / "other.json").write_text(json.dumps({"products": [{"id": "a", "title": "x", "text": "y"}], "queries": []}))
    store.record_spend(1.5)
    store.switch_dataset("other")
    assert store.workspace_file().name == "workspace-other.json"
    assert store.spend_today()["usd"] == 1.5
    store.switch_dataset("esci")
    assert store.workspace_file().name == "workspace.json"


def test_spend_survives_a_restart(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    store.record_spend(3.25)
    monkeypatch.setattr(store, "PATH", tmp_path / "workspace.json")
    assert store.spend_today()["usd"] == pytest.approx(3.25)


def test_the_tool_registry_is_consolidated_and_named_for_the_model():
    names = {tool["name"] for tool in schemas(for_model=True)}
    assert len(names) <= 30
    for removed in ("ask", "recommend", "apply_edit", "list_repo", "read_repo_file", "explain_performance", "suggest_improvement", "plan_strategy_change"):
        assert removed not in names
    for kept in ("create_strategy", "edit_strategy", "judge_run", "answer_question", "performance", "ship"):
        assert kept in names


def test_mcp_lists_the_tools_with_real_argument_schemas():
    payload = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
    ]) + "\n"
    result = subprocess.run(
        [sys.executable, "-m", "melody.mcp_server"],
        input=payload,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
        cwd=HARNESS,
    )
    tools = [json.loads(line) for line in result.stdout.splitlines() if line.strip()][1]["result"]["tools"]
    by_name = {tool["name"]: tool for tool in tools}
    assert "create_strategy" in by_name
    assert "note" in by_name["create_strategy"]["inputSchema"]["properties"]
    assert by_name["edit_strategy"]["inputSchema"]["required"] == ["name"]


def test_strategy_names_stay_short_and_readable():
    from melody.tools import _match

    for row in store.strategies():
        assert len(row["name"].split()) <= 6


def test_auto_accept_keeps_judge_grades_and_bulk_accept_closes_questions(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    assert judge.auto_accept() is True
    for n in range(3):
        store.add_question("document", f"Is doc {n} relevant?", options=["1", "2", "3"], query="stuff", document_id=f"d{n}", proposed=2, category="one word")
    assert judge.accept_proposals("one word") == 3
    assert not [q for q in store.open_questions() if q["kind"] == "document"]


def test_conflicting_grades_ask_to_clarify_the_rubric(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    monkeypatch.setattr(judge, "list_categories", lambda: [{"name": "one word", "queries": ["stuff", "wardrobe"]}])
    store.save_judgment("stuff", "a", 3, source="llm")
    store.save_judgment("wardrobe", "b", 1, source="llm")
    first = judge.record_human_grade("stuff", "a", 2)
    assert first["conflict"] == "the judge gave it 3"
    assert first["clarify_question"] is None
    second = judge.record_human_grade("wardrobe", "b", 2)
    asked = second["clarify_question"]
    assert asked and asked["kind"] == "clarify" and asked["category"] == "one word"
    # Answering updates the rubric and clears the judge's grades in that category for regrading.
    note = judge.apply_answer(store.answer_question(asked["id"], "A loose match on the main noun counts as 2."))
    assert "Updated the rubric" in note
    assert "Clarification from you" in judge._rubric_text("one word")


def test_client_code_keeps_nested_blocks_and_whole_functions():
    assert store.run_expand('out = text.lower()\nfor a in ["x"]:\n    if a in out:\n        out += " y"\nreturn out', "X") == "x y"
    table = 'SYN = {"heart attack": "myocardial infarction"}\n\ndef expand(text):\n    for a, b in SYN.items():\n        text = text.replace(a, a + " " + b)\n    return text'
    assert store.run_expand(table, "heart attack") == "heart attack myocardial infarction"
    assert store.run_expand("import os\nreturn text.upper()", "safe") == "safe"


def test_moving_queries_splits_a_category(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    store.save_categories([{"name": "one word", "queries": ["avocados", "Fosamax", "Japan"]}])
    out = run(call_tool("update_categories", {"action": "move", "name": "foods", "queries": ["Avocados", "kale"]}))
    names = {c["name"]: c["queries"] for c in store.list_categories()}
    assert names["foods"] == ["avocados"] and names["one word"] == ["Fosamax", "Japan"]
    assert out["missing"] == ["kale"]


def test_choice_text_keeps_quoted_questions():
    from melody.agent import _drop_trailing_questions

    text = "It failed on 'Are Dental X-Rays Safe?': a syntax error.\n\nShould I fix it?"
    assert _drop_trailing_questions(text) == "It failed on 'Are Dental X-Rays Safe?': a syntax error."


def test_new_queries_need_a_relevant_document(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    grade = {"value": 1}

    async def fake_call(system, body, max_tokens=1200):
        lines = "\n".join(f"{n} {grade['value']} 0.9" for n in range(1, 61))
        return {}, lines

    monkeypatch.setattr(judge, "run_judge_call", fake_call)
    with pytest.raises(ToolError):
        run(call_tool("update_categories", {"action": "add", "name": "made up", "queries": ["kids trail running shoes"]}))
    grade["value"] = 3
    out = run(call_tool("update_categories", {"action": "add", "name": "made up", "queries": ["kids trail running shoes"]}))
    assert out["kept"] == ["kids trail running shoes"]
    assert any(c["name"] == "made up" for c in store.list_categories())


def test_client_code_can_route_to_another_strategy(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    from melody import tools

    code = 'import re\n\ndef expand(text):\n    if re.match(r"(?i)^is ", text):\n        return {"text": text[3:], "strategy": "#2"}\n    return text'
    assert store.run_route(code, "is kale good") == ("kale good", "#2")
    assert store.run_route(code, "kale") == ("kale", "")
    rows = store.load()
    first, second = rows["strategies"][0], rows["strategies"][1]
    first["client_expand"] = code
    store.save(rows)
    store.save_categories([{"name": "q", "queries": ["is running shoes", "running shoes"]}])
    routed = {r["query"]: r for r in tools._queries_through_api(first["id"])}
    assert routed["is running shoes"]["routed_to"] == second["id"]
    assert "routed_to" not in routed["running shoes"]
    rank = tools._ranker(first)
    expected = [d for d, _ in tools.ranked_ids(second, "running shoes")][:5]
    assert [r["id"] for r in rank(routed["is running shoes"]["search_query"])][:5] == expected
    assert "with #2" in tools._client_search(first, "is running shoes")[2]


def test_audit_removes_queries_the_collection_cannot_answer(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    # Separate categories, so each query is graded in its own call.
    store.save_categories([{"name": "a", "queries": ["running shoes"]}, {"name": "b", "queries": ["stuff"]}])
    calls = {"n": 0}

    async def fake_call(system, body, max_tokens=1200):
        # The first query's documents are relevant, the second's are not.
        grade = 3 if '"running shoes"' in body else 1
        calls["n"] += 1
        return {}, "\n".join(f"{n} {grade} 0.9" for n in range(1, 61))

    monkeypatch.setattr(judge, "run_judge_call", fake_call)
    out = run(call_tool("update_categories", {"action": "audit"}))
    assert out["removed"] == ["stuff"]
    assert [c["name"] for c in store.list_categories()] == ["a"]
    # The dataset's own label for "stuff" is read, never overwritten by the judge.
    assert "2df2e0a9b0" not in (store.judgment_map().get("stuff") or {}).get("grades", {})


def test_hybrid_blends_words_and_meaning():
    from melody.rank import hybrid

    ranked = [{"id": "a", "score": 4.0}, {"id": "b", "score": 2.0}, {"id": "c", "score": 0.0}]
    # c matches no word but is the closest by meaning; a vector-only strategy ranks it first.
    vector = {"c": 0.9, "b": 0.5, "a": 0.1}
    only_meaning = {r["id"]: r["score"] for r in hybrid(ranked, vector, 1.0)}
    assert only_meaning["c"] > only_meaning["b"] > 0
    blended = {r["id"]: r["score"] for r in hybrid(ranked, vector, 0.5)}
    assert blended["c"] > 0  # the vector leg makes it a match
    assert blended["a"] == 0.5  # top word score, lowest meaning score
    words_only = {r["id"]: r["score"] for r in hybrid(ranked, {}, 0.0)}
    assert words_only["c"] == 0


def test_llm_rewrite_adds_words_and_is_measured(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    from melody import rewrite, tools

    monkeypatch.delenv("MELODY_NO_REWRITE", raising=False)
    seen = {"calls": 0}

    async def fake_call(system, body, max_tokens=1200, think=None):
        seen["calls"] += 1
        assert think is False
        return {}, "1 trainers sneakers\n2 -"

    monkeypatch.setattr("melody.agent.run_judge_call", fake_call)
    store.save_categories([{"name": "q", "queries": ["running shoes", "stuff"]}])
    first = store.load()["strategies"][0]
    out = run(call_tool("edit_strategy", {"name": first["id"], "llm_rewrite": True, "as_new": True, "new_name": "Rewrite copy"}))
    assert "LLM query rewriting on" in out["summary"]
    assert rewrite.expansion("running shoes") == "trainers sneakers"
    assert rewrite.expansion("stuff") == ""
    rows = {r["query"]: r for r in tools._queries_through_api(out["id"])}
    assert rows["running shoes"]["search_query"] == "running shoes trainers sneakers"
    assert "search_query" not in rows["stuff"]
    # Cached: a second copy makes no new call.
    run(call_tool("edit_strategy", {"name": first["id"], "llm_rewrite": True, "as_new": True, "new_name": "Rewrite again"}))
    assert seen["calls"] == 1


def test_finding_documents_counts_words_inside_longer_words(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    from melody.tools import t_find_documents

    out = run(t_find_documents({"words": "shoe"}))
    word = out["count"]
    inside = run(t_find_documents({"words": "sho"}))
    assert inside["count"] == 0 or inside["count"] <= word
    assert inside["inside_longer_words"]  # "sho" sits inside "shoe", "shorts", ...
    assert "other words" in inside["summary"] or inside["count"]


def test_a_hybrid_strategy_ships_a_linear_retriever_and_an_embedding_field():
    from melody.cluster import QUERY_VECTOR, VECTOR_FIELD, index_mapping, search_body

    body = search_body("{{query}}", {"title": 1.0}, vector_weight=0.4)
    legs = body["retriever"]["linear"]["retrievers"]
    assert [leg["weight"] for leg in legs] == [0.6, 0.4]
    assert legs[1]["retriever"]["knn"]["query_vector"] == QUERY_VECTOR
    assert "query" in search_body("x", {"title": 1.0})  # no vector leg, a plain query
    mapping = index_mapping({"id": "id", "title": "title", "text": ["title"], "facets": []}, extra_fields=["search_terms"], vector_dims=384)
    props = mapping["mappings"]["properties"]
    assert props["search_terms"]["type"] == "text"
    assert props[VECTOR_FIELD] == {"type": "dense_vector", "dims": 384, "index": True, "similarity": "cosine"}


def test_the_playbook_answers_by_section_and_by_word():
    from melody.tools import t_playbook

    overview = run(t_playbook({}))
    assert "impossible" in overview["text"].lower()
    assert run(t_playbook({"topic": "6.3"}))["sections"] == ["6.3 LLM query rewriting (query expansion)"]
    assert run(t_playbook({"topic": "vector"}))["sections"][0].startswith("7.")


def test_your_judgment_lists_and_query_logs_in_many_formats(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    from melody import imports, tools
    from melody.example import load_example

    docs = [str(p["id"]) for p in load_example()["products"][:4]]
    judged = tmp_path / "judged"
    judged.mkdir()
    (judged / "team.csv").write_text(f"query,doc_id,relevance,category\nwaterproof boots,{docs[0]},1\nwaterproof boots,{docs[1]},0\nred kettle,{docs[2]},1,kitchen\n")
    (judged / "old.qrels").write_text(f"q7 0 {docs[3]} 2\nq7 0 {docs[0]} 0\n")
    (judged / "queries.tsv").write_text("q7\tgarden hose\n")
    (judged / "more.json").write_text(json.dumps({"red kettle": {docs[3]: 3}}))
    (judged / "sample.example.csv").write_text(f"query,doc_id,grade\nignored,{docs[0]},3\n")
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "top.txt").write_text("boots\nboots\nkettle\n")
    (logs / "counts.csv").write_text("search_term,count\nboots,10\nhose,2\n")
    store.save_artifact("judgments", str(judged))
    store.save_artifact("query_logs", str(logs))

    got = imports.read_judgments()["grades"]
    assert got["waterproof boots"] == {docs[0]: 2, docs[1]: 1}  # binary 1/0 becomes 2/1
    assert got["garden hose"] == {docs[3]: 3, docs[0]: 1}  # TREC 0-2 becomes 1-3, names from queries.tsv
    assert got["red kettle"][docs[3]] == 3 and got["red kettle"][docs[2]] == 2
    assert "ignored" not in got
    assert dict(imports.read_query_logs()["queries"])["boots"] == 12

    added = imports.add_judged_queries_to_categories()
    assert set(added) == {"waterproof boots", "garden hose", "red kettle"}
    names = {c["name"]: c["queries"] for c in store.list_categories()}
    assert names["kitchen"] == ["red kettle"] and "garden hose" in names["Your judged queries"]
    row = next(r for r in tools._queries_for() if r["query"] == "waterproof boots")
    assert row["grades"][docs[0]] == 2 and row["sources"][docs[0]] == "human"
    # A grade given in Melody beats the file; the LLM judge does not.
    store.save_judgment("waterproof boots", docs[0], 3, source="human")
    store.save_judgment("waterproof boots", docs[1], 3, source="llm")
    row = next(r for r in tools._queries_for() if r["query"] == "waterproof boots")
    assert row["grades"][docs[0]] == 3 and row["grades"][docs[1]] == 1


def test_infer_moves_existing_queries_and_adds_checked_ones(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    from melody import infer

    store.save_categories([{"name": "everything", "queries": ["running shoes", "waterproof boots"]}])
    proposal = {"categories": [
        {"name": "footwear words", "why": "single product words", "queries": ["sneakers"], "move": ["running shoes"]},
        {"name": "nothing here", "why": "unanswerable", "queries": ["quantum flux capacitor"], "move": []},
    ]}

    async def fake_call(system, body, max_tokens=1200, think=None):
        if "design a test set" in system:
            return {}, json.dumps(proposal)
        grade = 1 if "quantum" in body else 3
        return {}, "\n".join(f"{n} {grade} 0.9" for n in range(1, 61))

    monkeypatch.setattr(judge, "run_judge_call", fake_call)
    monkeypatch.setattr("melody.agent.run_judge_call", fake_call)
    out = run(infer.infer_categories())
    cats = {c["name"]: c["queries"] for c in store.list_categories()}
    assert cats["Footwear words"] == ["running shoes", "sneakers"]  # moved with its label, plus a checked new search
    assert cats["everything"] == ["waterproof boots"]
    assert "Nothing here" not in cats and out["dropped"] == ["quantum flux capacitor"]
    assert out["moved"] == 1


def test_an_experiment_sweeps_a_setting_and_can_save_the_winner(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    first = store.load()["strategies"][0]
    field = next(iter(first["field_weights"]))
    out = run(call_tool("experiment", {"name": first["id"], "parameter": "field_weight", "field": field, "values": [0, 1, 3]}))
    assert [r["label"] for r in out["rows"]] == ["0", "1", "3"]
    assert out["best"]["ndcg"] == max(r["ndcg"] for r in out["rows"])
    assert "Best:" in out["summary"] and len(store.load()["experiments"]) == 1
    before = len(store.load()["strategies"])
    saved = run(call_tool("experiment", {"name": first["id"], "parameter": "field_weight", "field": field, "values": [0, 3], "save_best": True}))
    if not saved["best"].get("current"):
        assert len(store.load()["strategies"]) == before + 1 and "(from #" in saved["saved"]["label"]
    with pytest.raises(ToolError, match="no vector leg"):
        run(call_tool("experiment", {"name": first["id"], "parameter": "vector_k"}))


def test_a_decision_card_has_accept_experiment_and_reject():
    from melody.agent import suggestion_choice

    card = suggestion_choice({"finding": "Lists score 0.48.", "suggestion": "Vector weight 0.3 on title + text.", "why": "Lists need meaning.",
                              "accept_message": "Do it", "experiment_message": "Sweep the weight"})
    assert [o["label"] for o in card["options"]] == ["Accept", "Run an experiment", "Reject"]
    assert "**Why:** Lists need meaning." in card["answer"]
    assert suggestion_choice({"finding": "x"}) is None


def test_a_routed_search_uses_the_routed_strategys_rewriting(tmp_path, monkeypatch):
    fresh(tmp_path, monkeypatch)
    from melody import rewrite, tools

    rows = store.load()
    first, second = rows["strategies"][0], rows["strategies"][1]
    first["llm_rewrite"] = True
    first["client_expand"] = 'def expand(text):\n    if len(text.split()) == 1:\n        return {"text": text, "strategy": "#2"}\n    return text'
    rows["rewrite_cache"] = {"version": rewrite.VERSION, "entries": {"boots": "footwear", "running shoes": "sneakers trainers"}}
    store.save(rows)
    store.save_categories([{"name": "q", "queries": ["boots", "running shoes"]}])
    sent = {r["query"]: r for r in tools._queries_through_api(first["id"])}
    assert sent["boots"]["routed_to"] == second["id"]
    assert "footwear" not in sent["boots"]["search_query"]  # #2 does not rewrite
    assert sent["running shoes"]["search_query"] == "running shoes sneakers trainers"
