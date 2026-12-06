import json

import pytest

from melody.agent import budget_cap, parse_agent_json, resolve_model
from melody.cluster import search_body
from melody.example import load_example
from melody.rank import BASELINE_WEIGHTS, ndcg_at, score_products, success_at


def test_brand_match_rises_into_the_top_when_description_spam_led():
    products = [
        {"id": "right", "title": "Costzon ride on", "brand": "Costzon", "description": "bucket seat"},
        {"id": "wrong", "title": "Utility tires", "brand": "Ram-Pro", "description": "go kart go kart go kart"},
    ]
    queries = [{"query": "costzon go kart", "relevant_ids": ["right"]}]
    before = success_at(queries, products, BASELINE_WEIGHTS, [], k=1)
    after = success_at(queries, products, {"title": 3, "brand": 2, "description": 0.4}, ["brand"], k=1)
    assert before["rows"][0]["top"][0]["id"] == "wrong"
    assert after["rows"][0]["in_top"] is True


def test_ndcg_at_10_uses_grades_1_to_3():
    products = [
        {"id": "best", "title": "go kart", "brand": "", "description": ""},
        {"id": "other", "title": "tire", "brand": "", "description": ""},
    ]
    perfect = ndcg_at([{"query": "go kart", "grades": {"best": 3, "other": 2}}], products, {"title": 1, "brand": 0, "description": 0}, [], k=10)
    assert perfect["ndcg"] == 1
    assert perfect["counts"] == {"0": 0, "1": 1, "2": 1}
    assert perfect["points"] == perfect["available"]
    missed = ndcg_at([{"query": "go kart", "grades": {"missing": 3}}], products, {"title": 1, "brand": 0, "description": 0}, [], k=10)
    assert missed["ndcg"] == 0
    assert missed["counts"]["2"] == 0
    assert missed["points"] == 0


def test_counts_are_judged_documents_that_land_in_the_top_10():
    products = [
        {"id": "best", "title": "go kart", "brand": "", "description": ""},
        {"id": "pass", "title": "go kart tire", "brand": "", "description": ""},
        {"id": "bad", "title": "go kart cover", "brand": "", "description": ""},
    ]
    products += [{"id": f"filler-{i:02d}", "title": "unrelated", "brand": "", "description": ""} for i in range(12)]
    products.append({"id": "zzz-buried", "title": "unrelated", "brand": "", "description": ""})
    report = ndcg_at(
        [{"query": "go kart", "grades": {"best": 3, "pass": 2, "bad": 1, "zzz-buried": 3, "missing": 1}}],
        products,
        {"title": 1, "brand": 0, "description": 0},
        [],
        k=10,
    )
    assert report["counts"] == {"0": 1, "1": 1, "2": 1}


def test_shape_lanes_are_not_departments():
    from melody.lanes import classify_query
    assert classify_query("dron")["category"] == "misspelling"
    assert classify_query("dronehub")["category"] == "closed compound"
    assert classify_query("drone hub")["category"] == "open compound"
    assert classify_query("drones")["category"] == "stemming"
    assert classify_query("running shoes")["category"] == "stemming"
    assert classify_query("women's boots")["category"] == "stemming"
    assert classify_query("roasted coffee")["category"] == "stemming"
    assert classify_query("dried mango")["category"] == "stemming"
    assert classify_query("walked")["category"] != "stemming"
    assert "prose" not in classify_query("running shoes")["change"].lower()
    assert classify_query("the drone")["category"] == "stopwords"
    assert classify_query("COMP_002201")["category"] == "identifier"
    assert classify_query("fixed wing drone")["category"] == "explicit qualifier"
    assert classify_query("long flight time drone")["category"] == "implied qualifier"
    assert classify_query("kitchen lamp")["category"] == "open compound"


def test_binary_sample_loads_from_mteb_esci():
    example = load_example()
    assert example["source"] == "mteb/esci"
    assert len(example["queries"]) >= 200
    categories = {item["category"] for item in example["queries"]}
    assert len(categories) >= 10
    assert example["products"]
    report = success_at(example["queries"], example["products"], BASELINE_WEIGHTS, [], k=3)
    assert report["queries"] == len(example["queries"])
    assert 0 <= report["rate"] <= 1


def test_parse_agent_json_ignores_a_fence():
    payload = parse_agent_json('```json\n{"summary": "ok", "field_weights": {"title": 3}}\n```')
    assert payload["summary"] == "ok"


def test_expensive_models_are_refused(monkeypatch):
    monkeypatch.setenv("OPENCODE_MODEL", "claude-opus-5-5")
    with pytest.raises(RuntimeError):
        resolve_model()


def test_daily_budget_defaults_to_forty_dollars(monkeypatch):
    monkeypatch.setattr("melody.agent.load_env", lambda: {})
    assert budget_cap() == 40


def test_daily_budget_is_what_the_user_sets(monkeypatch):
    monkeypatch.setattr("melody.agent.load_env", lambda: {"OPENCODE_BUDGET_USD": "80"})
    assert budget_cap() == 80


def test_cluster_query_boosts_title_over_description():
    body = search_body("go kart", {"title": 3, "brand": 0, "description": 1})
    assert body["query"]["multi_match"]["fields"] == ["title^3", "description^1"]


def test_search_breaks_ties_on_id():
    products = [
        {"id": "b", "title": "same", "brand": "", "description": ""},
        {"id": "a", "title": "same", "brand": "", "description": ""},
    ]
    ranked = score_products("same", products, {"title": 1, "brand": 0, "description": 0}, [])
    assert [row["id"] for row in ranked] == ["a", "b"]
    assert json.dumps(ranked)


def test_stemming_on_a_field_matches_plurals_both_ways():
    from melody.rank import score_products

    products = [{"id": "a", "title": "Running shoe for trails"}, {"id": "b", "title": "Coffee mug"}]
    plain = score_products("shoes", products, {"title": 1.0})
    stemmed = score_products("shoes", products, {"title": 1.0}, analysis={"title": ["stem"]})
    assert plain[0]["score"] == 0
    assert stemmed[0]["id"] == "a" and stemmed[0]["score"] > 0


def test_strategy_changes_lists_only_what_the_score_sees():
    from melody.tools import _strategy_changes

    before = {"field_weights": {"title": 3, "brand": 2}, "exact_fields": ["brand"]}
    after = {"field_weights": {"title": 3, "brand": 1}, "exact_fields": ["brand"], "analysis": {"title": ["stem"]}, "mapping_notes": "english analyzer"}
    changes = _strategy_changes(before, after)
    assert "brand weight 2 to 1" in changes
    assert any(c.startswith("analyzer title: stem") for c in changes)
    assert len(changes) == 2


def test_fuzzy_on_a_field_matches_one_typo_but_not_short_words():
    from melody.rank import score_products

    products = [{"id": "a", "title": "Bike helmet for adults"}, {"id": "b", "title": "Coffee cart"}]
    assert score_products("helemt", products, {"title": 1.0})[0]["score"] == 0
    fuzzy = score_products("helemt", products, {"title": 1.0}, analysis={"title": ["fuzzy"]})
    assert fuzzy[0]["id"] == "a" and fuzzy[0]["score"] > 0
    # "card" is under 5 letters, so it never fuzzes to "cart".
    assert score_products("card", products, {"title": 1.0}, analysis={"title": ["fuzzy"]})[0]["score"] == 0


def test_fuzzy_fields_get_their_own_es_clause():
    from melody.cluster import search_body

    body = search_body("helemt", {"title": 3, "description": 1}, fuzzy_fields=["title"])
    queries = body["query"]["dis_max"]["queries"]
    assert queries[1]["multi_match"]["fuzziness"] == "AUTO:5,8"
    assert queries[0]["multi_match"]["fields"] == ["description^1"]
