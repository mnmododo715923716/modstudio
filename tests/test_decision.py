import json

from msshared import decision as d


def block(obj) -> str:
    return "```modstudio-decision\n" + (obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)) + "\n```"


def test_extract_valid_block_and_strip_it():
    text = "改好了。\n\n" + block({"question": " 用电  还是燃料？ ", "options": [{"label": "电", "description": "FE"}, "燃料", "电"], "recommended": 1})
    found, rest = d.extract(text)
    assert rest == "改好了。"
    assert found == {"question": "用电 还是燃料？", "options": [{"label": "电", "description": "FE"}, {"label": "燃料", "description": ""}],
                     "source": "reply", "recommended": 1}


def test_invalid_blocks_are_dropped_but_still_stripped():
    for bad in ["{not json", {"question": "只有一个选项", "options": ["A"]}, {"options": ["A", "B"]}, {"question": "x", "options": "AB"}]:
        found, rest = d.extract("正文\n" + block(bad))
        assert found is None and rest == "正文"
    assert d.extract("没有决定块")[0] is None


def test_normalize_bounds_untrusted_input():
    raw = {"question": "q" * 900, "options": [{"label": f"选项{i}" * 20, "description": "d" * 999} for i in range(10)],
           "recommended": True, "html": "<script>"}
    out = d.normalize(raw, source="evil")
    assert len(out["question"]) == d.MAX_QUESTION and len(out["options"]) == d.MAX_OPTIONS
    assert all(len(o["label"]) <= d.MAX_LABEL and len(o["description"]) <= d.MAX_DESC for o in out["options"])
    assert "recommended" not in out and out["source"] == "reply" and set(out) == {"question", "options", "source"}
    assert "recommended" not in d.normalize({"question": "q", "options": ["a", "b"], "recommended": 5})


def test_from_ask_user_question_call():
    call = {"questions": [{"question": "哪个？", "header": "H",
            "options": [{"label": "甲", "description": "1"}, {"label": "乙", "description": "2"}], "multiSelect": False}]}
    assert d.from_ask_user_question(call) == {"question": "哪个？", "options": [{"label": "甲", "description": "1"}, {"label": "乙", "description": "2"}],
                                              "source": "ask_user_question"}
    for bad in ({}, {"questions": "x"}, {"questions": [{"question": "q", "options": ["a"]}]}, None, "str"):
        assert d.from_ask_user_question(bad) is None
