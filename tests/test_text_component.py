"""文字元件：只取可見文字，換回譯文時其他節點不變。"""

from __future__ import annotations

import pytest

from translation_tool.core.format_diagnostics import analyze_format_diagnostics
from translation_tool.core.official_locale import build_translation_prompt
from translation_tool.core.text_component import (
    component_texts,
    looks_like_component,
    replace_component_texts,
    split_sentence_section,
)
from translation_tool.translation_db.models import QualityFilter
from translation_tool.translation_db.quality import (
    format_flag_statuses,
    format_quality_comparison,
    matches_quality,
)
from translation_tool.utils.config_schema import get_default

LINK = (
    '{ "clickEvent":{"action":"change_page","value":"26E6"},\t"text":"Click \\u0041",'
    '"underlined":"true","insertion":"Click A"}'
)


def _paths(raw: str) -> list[tuple[str, str]]:
    return [(item.path, item.text) for item in component_texts(raw) or []]


def test_only_visible_text_is_listed():
    raw = (
        '["",{"translate":"a.b","fallback":"Hi","with":["x",{"text":"y"}]},'
        '{"text":"A","extra":[{"text":"B"}],"clickEvent":{"value":"/say no"},'
        '"hoverEvent":{"action":"show_text","contents":["C",{"text":"D"}]}},'
        '{"text":"E","hoverEvent":{"action":"show_item","contents":{"id":"m:i"}}},'
        '{"selector":"@p","nbt":"Name","keybind":"key.jump"}]'
    )
    assert _paths(raw) == [
        ("[0]", ""),
        ("[1].fallback", "Hi"),
        ("[1].with[0]", "x"),
        ("[1].with[1].text", "y"),
        ("[2].text", "A"),
        ("[2].extra[0].text", "B"),
        ("[2].hoverEvent.contents[0]", "C"),
        ("[2].hoverEvent.contents[1].text", "D"),
        ("[3].text", "E"),
    ]


def test_replacement_keeps_every_other_character():
    assert replace_component_texts(LINK, {"text": '點"這\\裡\n'}) == LINK.replace(
        '"Click \\u0041"', r'"點\"這\\裡\n"'
    )


@pytest.mark.parametrize("texts", [{"missing": "x"}, {"clickEvent.value": "x"}])
def test_structural_fields_cannot_be_replaced(texts):
    assert replace_component_texts(LINK, texts) is None


@pytest.mark.parametrize(
    "raw",
    [
        '{"text":"a","text":"b"}',
        '{"text":',
        "[" * 100_000,
        '{"text":"a","extra":[' * 600 + '"z"' + "]}" * 600,
        '{"text":"a\\ud83d"}',
        "plain",
        '"a"',
    ],
    ids=["duplicate", "broken", "too-deep", "deep", "surrogate", "plain", "string"],
)
def test_unsafe_input_is_refused(raw):
    assert component_texts(raw) is None
    assert replace_component_texts(raw, {"text": "x"}) is None


def test_plain_text_in_brackets_is_not_a_component():
    assert not looks_like_component("[Optional] read this")
    assert not looks_like_component('["a", "b"]')
    assert not looks_like_component('{"name": "demo"}')


@pytest.mark.parametrize(
    ("line", "ok"),
    [
        (LINK.replace("Click \\u0041", "點這裡"), True),
        (LINK.replace("26E6", "26E7"), False),
        (LINK.replace("change_page", "換頁"), False),
        (LINK[:-1], False),
        (LINK.replace("Click \\u0041", '點"這"裡'), False),
        ("點這裡", False),
    ],
)
@pytest.mark.parametrize("kind", ["ftb_quest_lang", "ftb_quests"])
def test_component_line_inside_quest_text_must_stay_intact(line, ok, kind):
    result = analyze_format_diagnostics(f"Intro\n{LINK}", f"說明\n{line}", kind=kind)

    found = [i.delta for i in result.diagnostics if i.identifier == "component-json"]
    assert found == ([] if ok else [-1])


@pytest.mark.parametrize("link", [LINK, LINK.replace("Click \\", "&aClick \\")])
def test_every_quality_check_sees_a_damaged_component(link):
    good, bad = link.replace("Click \\", "點 \\"), link.replace("change_page", "換頁")

    assert format_flag_statuses(link, good, kind="ftb_quest_lang") == {"consistent"}
    assert format_flag_statuses(link, bad, kind="ftb_quest_lang") == {"mismatch"}
    assert matches_quality(link, bad, QualityFilter("mismatch"), kind="ftb_quest_lang")
    before, after, deltas = format_quality_comparison(
        link, good, bad, kind="ftb_quest_lang"
    )
    assert not before and after and deltas


def _fragment(path: str, text: str, field: str = "root.title") -> dict:
    # 與掃描產生的條目鍵相同：路徑後面還有任務 ID
    return {
        "path": f"a.snbt|{field}@json:{path}|id:3A5F",
        "text": text,
        "cache_type": "ftbquests",
    }


def test_fragments_of_one_component_are_shown_as_a_sentence():
    items = [
        _fragment("extra[10].text", " to open"),
        _fragment("extra[2].text", "here"),
        _fragment("extra[2].hoverEvent.contents.text", "Opens"),
        _fragment("text", "Click "),
        _fragment("extra[2].hoverEvent.contents.extra[0].text", " the page"),
        _fragment("with[0].text", "Sword"),
        _fragment("text", "Other field", "root.quests[0].title"),
        {"path": "plain", "text": "Plain", "cache_type": "ftbquests"},
    ]

    lines = split_sentence_section(items).splitlines()[2:]

    assert lines == [
        "- id 3、1、0：Click ｜here｜ to open",
        "- id 2、4：Opens｜ the page",
    ]
    assert split_sentence_section(items[3:4] + items[5:]) == ""


def test_the_prompt_includes_the_whole_sentence():
    prompt = get_default("lm_translator.patchouli_system_prompt")
    items = [_fragment("text", "Click "), _fragment("extra[0].text", "here")]

    def build(batch, ids):
        return build_translation_prompt(prompt, batch, profile="ftb", item_ids=ids)

    assert "- id 7、9：Click ｜here" in build(items, ["7", "9"])
    assert "片段】" not in build(items[:1], ["7"])
