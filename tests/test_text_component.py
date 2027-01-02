"""文字元件：只取可見文字，換回譯文時其他節點不變。"""

from __future__ import annotations

import pytest

from translation_tool.core.format_diagnostics import analyze_format_diagnostics
from translation_tool.core.official_locale import build_translation_prompt
from translation_tool.core.provider_prompts import build_batch_prompt
from translation_tool.core.text_component import (
    component_texts,
    has_literal_translate,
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
        '{"text":"a","clickEvent":{"value":"\\ud800"}}',
        '{"text":"A","extra":[{"text":"B"}],"extra[0].text":"KEEP"}',
        '{"text":"a","metadata":{"\\ud800":"A"}}',
        '{"text":"a","x":NaN}',
        "plain",
        '"a"',
    ],
    ids=[
        "duplicate",
        "broken",
        "too-deep",
        "deep",
        "surrogate",
        "hidden-surrogate",
        "same-path",
        "surrogate-key",
        "not-a-json-number",
        "plain",
        "string",
    ],
)
def test_unsafe_input_is_refused(raw):
    assert component_texts(raw) is None
    assert replace_component_texts(raw, {"text": "x"}) is None


@pytest.mark.parametrize(
    "raw",
    [
        '{"text":"Hi"',
        '{"score":{"name":"A","objective":"B"}',
        '{"color":"gold","bold":true',
        '{"\\u0074ext":"Hi"',
        '{"text":"a","extra":[' * 1500 + '"z"' + "]}" * 1500,
        '{text:"Open",clickEvent:{action:"change_page",value:"1A"}}',
        "{'insertion':'x', 'text':'Open'}",
    ],
    ids=["broken", "score", "style", "escaped-key", "too-deep", "bare", "single"],
)
def test_a_component_that_cannot_be_read_is_not_plain_text(raw):
    assert looks_like_component(raw)
    # 語系檔裡的這種行只有逐字保留才算相同
    source = f"Intro\n{raw}"
    assert format_flag_statuses(source, "說明\n開啟", kind="ftb_quest_lang") == {
        "mismatch"
    }


@pytest.mark.parametrize(
    "raw",
    [
        "[Tip] Red, bold: both work",
        "{@pagebreak}",
        "{image:demo:a.png width:9 fit:true}",
    ],
)
def test_ordinary_lines_are_not_components(raw):
    assert not looks_like_component(raw)


@pytest.mark.parametrize(
    ("raw", "literal"),
    [
        ('{"translate":"item.a.b","extra":[{"text":"two words"}]}', False),
        ('{"translate":"Click here","extra":[{"text":"now"}]}', True),
        ('{"translate":"Click\\u0020here"}', True),
        ('{"text":"a","extra":[{"translate":"Click here"}]}', True),
        ('{"translate":"下一頁！","extra":[{"text":"Hi"}]}', True),
        ('{"translate":"Next","extra":[{"text":"Hi"}]}', True),
        ('{"translate":"Next...","extra":[{"text":"Hi"}]}', True),
        ('{"translate":"block.my-mod.a_b","extra":[{"text":"Hi"}]}', False),
    ],
)
def test_text_written_as_a_translation_key_is_found(raw, literal):
    assert has_literal_translate(raw) is literal


_PAGES = f"Read\n{{@pagebreak}}\n{LINK}"


@pytest.mark.parametrize(
    ("source", "translated", "ok"),
    [
        (_PAGES, f"閱讀\n{{@pagebreak}}\n{LINK}", True),
        (_PAGES, f"{LINK}\n{{@pagebreak}}\n閱讀", False),
        ('{"text":"a","text":"b","x":"1"}', '{"text":"a","text":"b","x":"1"}', True),
        ('{"text":"a","text":"b","x":"1"}', '{"text":"a","text":"b","x":"2"}', False),
    ],
    ids=["same-page", "other-page", "unreadable-kept", "unreadable-changed"],
)
def test_component_lines_keep_their_place_and_target(source, translated, ok):
    statuses = format_flag_statuses(source, translated, kind="ftb_quest_lang")
    assert (statuses == {"mismatch"}) is not ok


def test_translation_cannot_add_a_component():
    result = analyze_format_diagnostics(
        "Read\nIntro", f"{LINK}\n說明", kind="ftb_quest_lang"
    )

    found = [i.delta for i in result.diagnostics if i.identifier == "component-json"]
    assert found == [1]


def test_translating_one_fragment_keeps_the_others():
    raw = r'{"text":"A \u0042","extra":[{"text":"two"},{"text":"\u0043"}]}'

    assert replace_component_texts(raw, {"extra[0].text": "二"}) == raw.replace(
        '"two"', '"二"'
    )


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


def _fragment(
    path: str, text: str, field: str = "root.title", object_id: str = "3A5F"
) -> dict:
    # 與掃描產生的條目鍵相同：路徑後面還有任務 ID
    return {
        "path": f"a.snbt|{field}@json:{path}|id:{object_id}",
        "text": text,
        "cache_type": "ftbquests",
        "_kind": "ftb_quests",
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
    # 別種條目的鍵剛好長得像，也不是拆開的句子
    others = [{**item, "_kind": "kubejs_lang"} for item in items]
    assert split_sentence_section(others) == ""


def test_fragments_of_different_or_ambiguous_components_are_not_joined():
    first = [_fragment("text", "Smelt "), _fragment("extra[0].text", "Iron")]
    other = [
        _fragment("text", "Craft ", object_id="BB"),
        _fragment("extra[0].text", "Sword", object_id="BB"),
    ]

    assert split_sentence_section(first + other).splitlines()[2:] == [
        "- id 0、1：Smelt ｜Iron",
        "- id 2、3：Craft ｜Sword",
    ]
    # 同一段有新舊兩份原文，分不出誰和誰是同一句
    assert split_sentence_section([*first, _fragment("text", "Melt ")]) == ""


@pytest.mark.parametrize("provider", [None, "gemini", "chatgpt"])
def test_long_sentences_do_not_cut_the_rest_of_the_prompt(provider):
    prompt = get_default("lm_translator.patchouli_system_prompt")
    items = [
        _fragment(path, letter * 700, f"root.quests[{index}].title")
        for index in range(20)
        for path, letter in (("text", "a"), ("extra[0].text", "b"))
    ]

    def build(batch):
        return build_batch_prompt(prompt, batch, provider=provider, profile="ftb")

    sentences = split_sentence_section(items)
    assert len(sentences) > 24_000 and sentences in build(items)
    without = [{**item, "_kind": "other"} for item in items]
    assert len(build(items)) >= len(build(without)) + len(sentences)


def test_long_or_many_sentences_are_all_shown():
    items = [
        _fragment(path, letter * 300, f"root.quests[{index}].title")
        for index in range(50)
        for path, letter in (("text", "a"), ("extra[0].text", "b"))
    ]

    assert split_sentence_section(items).count("a" * 300 + "｜" + "b" * 300) == 50


def test_the_prompt_includes_the_whole_sentence():
    prompt = get_default("lm_translator.patchouli_system_prompt")
    items = [_fragment("text", "Click "), _fragment("extra[0].text", "here")]

    def build(batch, ids):
        return build_translation_prompt(prompt, batch, profile="ftb", item_ids=ids)

    assert "- id 7、9：Click ｜here" in build(items, ["7", "9"])
    assert "片段】" not in build(items[:1], ["7"])
