from melody.agent import PRESENT_OPTIONS, _choices


def test_choices_keep_two_or_three_valid_options():
    got = _choices({
        "question": "Which way?",
        "options": [
            {"label": "Check stemming", "message": "Show the worst stemming queries.", "recommended": True},
            {"label": "", "message": "dropped, no label"},
            {"label": "Skip", "message": "Do nothing for now."},
        ],
    })
    assert got["question"] == "Which way?"
    assert [o["label"] for o in got["options"]] == ["Check stemming", "Skip"]
    assert got["options"][0]["recommended"] is True


def test_choices_reject_a_single_option():
    assert _choices({"question": "Only one?", "options": [{"label": "A", "message": "a"}]}) is None


def test_present_options_is_not_a_registry_tool():
    from melody.tools import TOOLS
    assert PRESENT_OPTIONS["name"] not in TOOLS


def test_every_tool_has_a_plain_title():
    from melody.agent import TOOL_TITLES
    from melody.tools import TOOLS
    assert set(TOOLS) <= set(TOOL_TITLES)
