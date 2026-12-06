from melody.schema import describe_change, infer_schema, normalize_schema, rebuild_needed
from melody.tools import _move


SUPPORT = [
    {"ticket": "T-1", "subject": "Refund not received", "body": "I paid twice and want my money back", "status": "open", "team": "billing"},
    {"ticket": "T-2", "subject": "Cannot log in", "body": "Password reset email never arrives", "status": "closed", "team": "accounts"},
    {"ticket": "T-3", "subject": "Invoice question", "body": "Which plan is my invoice for", "status": "open", "team": "billing"},
]


def test_inference_works_for_a_non_ecommerce_shape():
    schema = infer_schema(SUPPORT)
    assert schema["id"] == "ticket"
    assert schema["title"] == "subject"
    assert set(schema["text"]) == {"subject", "body", "status", "team"}
    assert set(schema["facets"]) == {"status", "team"}


def test_unique_text_is_never_a_facet():
    schema = infer_schema(SUPPORT)
    assert "body" not in schema["facets"] and "subject" not in schema["facets"]


def test_weight_only_change_needs_no_rebuild():
    old = infer_schema(SUPPORT)
    new = dict(old, facets=["status"])
    assert rebuild_needed(old, dict(old, facets=list(old["facets"]))) is False
    assert rebuild_needed(old, new) is True  # facet set changed, so the mapping changes


def test_describe_change_names_the_change():
    old = infer_schema(SUPPORT)
    new = normalize_schema({"title": "subject", "text": ["subject", "body"], "facets": []}, old)
    lines = describe_change(old, new)
    assert any("removed" in line for line in lines)


def test_move_labels_up_down_new_and_dropped():
    before = {"1": 1, "2": 3, "3": 7}
    after = {"1": 4, "2": 2, "4": 1}
    up = _move({"id": "2", "title": "A"}, before, after, "title", ())
    assert up["change"]["label"] == "▲ 1" and up["change"]["delta"] == 1
    down = _move({"id": "1", "title": "B"}, before, after, "title", ())
    assert down["change"]["label"] == "▼ 3"
    new = _move({"id": "4", "title": "C"}, before, after, "title", ())
    assert new["change"]["label"] == "NEW"
    dropped = _move({"id": "3", "title": "D"}, before, after, "title", ())
    assert dropped["change"]["label"] == "dropped out"


def test_compare_reports_rank_moves_for_any_facet_shape():
    import asyncio

    from melody.tools import call_tool

    from melody.store import strategies

    right = strategies()[-1]["id"]
    result = asyncio.run(call_tool("compare", {"query": "wrench", "left": "baseline", "right": right}))
    assert result["summary"]
    assert result["movement"]["top"] == 50
    assert result["facet_groups"] and all(group["field"] for group in result["facet_groups"])
    for side in ("left", "right"):
        for hit in result[side]["hits"]:
            assert set(hit["change"]) == {"from", "to", "delta", "label", "kind"}


def test_a_strategy_can_be_found_by_its_full_label():
    from melody.store import strategies, strategy_label
    from melody.tools import _match

    row = strategies()[0]
    assert _match(strategy_label(row))["id"] == row["id"]


def test_find_documents_counts_catalog_matches_with_plural_folding():
    import asyncio

    from melody.tools import call_tool

    none = asyncio.run(call_tool("find_documents", {"words": "zzzz unlikely word"}))
    assert none["count"] == 0
    shoes = asyncio.run(call_tool("find_documents", {"words": "shoe"}))
    plural = asyncio.run(call_tool("find_documents", {"words": "shoes"}))
    assert shoes["count"] == plural["count"] > 0


def test_client_code_that_changes_no_query_says_so():
    from melody.tools import _client_code_effect

    effect = _client_code_effect({}, {"client_expand": "return text.lower()"})
    assert effect["changed"] == 0
    assert "cannot move the score" in effect["summary"]


def test_stemming_reaches_the_elasticsearch_mapping():
    from melody.cluster import index_mapping

    mapping = index_mapping(analysis={"title": ["stem"]})
    assert mapping["mappings"]["properties"]["title"]["analyzer"] == "product_text_stem"
    assert "product_text_stem" in mapping["settings"]["analysis"]["analyzer"]


def test_saved_client_code_runs_without_a_strategy_library():
    from melody.store import saved_expander

    assert saved_expander('return text or ""') is None
    fn = saved_expander("return text.replace('helemt', 'helmet')")
    assert fn("bike helemt") == "bike helmet"


def test_explain_adds_up_to_the_real_score():
    import asyncio

    from melody.store import strategies
    from melody.tools import call_tool, ranked_ids

    row = strategies()[0]
    out = asyncio.run(call_tool("explain_score", {"query": "running shoes", "rank": 1, "strategy": row["id"]}))
    real = ranked_ids(row, "running shoes")[0][1]
    assert abs(out["document"]["total"] - real) < 0.01


def test_enrichment_preview_changes_nothing_and_rules_fill_only_empty_fields():
    from melody.enrich import apply

    docs = [{"id": "1", "title": "Nike running shoe", "brand": ""}, {"id": "2", "title": "Plain mug", "brand": "Nike"}, {"id": "3", "title": "Adidas cap", "brand": "Adidas"}]
    out = apply(docs, [{"field": "brand", "from": "title", "method": "known_values"}])
    assert out[0]["brand"] == "Nike" and docs[0]["brand"] == ""
    assert out[2]["brand"] == "Adidas"


def test_grading_reuses_cached_rankings(monkeypatch):
    from melody import rank, tools
    from melody.store import strategies

    row = strategies()[0]
    tools.ranked_ids(row, "running shoes")
    calls = []
    monkeypatch.setattr(tools, "score_products", lambda *a, **k: calls.append(1) or [])
    tools.ranked_ids(row, "running shoes")
    assert calls == []
