"""AI 譯文的 ``[文字](目標)`` 連結：提示只在需要時說明，遺失目標時重試且不寫入。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from translation_tool.core.lm_format_policy import (
    LINK_TAG_FORMAT_POLICY_PROMPT,
    MARKDOWN_LINK_FORMAT_POLICY_PROMPT,
    format_policy_for_items,
    lost_link_issues,
)
from translation_tool.core.lm_format_retry import quality_issues
from translation_tool.core.lm_translator_main import translate_batch_smart
from translation_tool.core.lm_translator_shared_cache import cache_quality_issues
from translation_tool.core.lm_translator_shared_loop import (
    translate_items_with_cache_loop,
)
from translation_tool.core.official_locale import terminology_terms_for_item

SOURCE = "See the [Rune page](category://runes) first."
GOOD = "請先看[符文頁面](category://runes)。"
REWRITTEN = "請先看 <link;runes;符文頁面>。"


def _item(source: str = SOURCE, **extra) -> dict:
    return {
        "path": "book.page.text",
        "text": source,
        "source_text": source,
        "cache_type": "lang",
        **extra,
    }


@pytest.mark.parametrize(
    ("source", "tag", "markdown"),
    [
        ("Iron Ingot", False, False),
        ("Array [1] (left)", False, False),
        (SOURCE, False, True),
        ("The [#](4A0080)Aura[#]()", False, True),
        ("Open <link;runes;Runes>", True, False),
        ("Open <link;runes;Runes> or [Runes](category://runes)", True, True),
    ],
)
def test_link_rules_are_only_described_when_the_batch_uses_them(source, tag, markdown):
    prompt = format_policy_for_items([_item("Stone"), _item(source)])

    assert (LINK_TAG_FORMAT_POLICY_PROMPT in prompt) is tag
    assert ("<link;" in prompt) is tag
    assert (MARKDOWN_LINK_FORMAT_POLICY_PROMPT in prompt) is markdown


@pytest.mark.parametrize(
    ("translated", "lost"),
    [
        (GOOD, False),
        (REWRITTEN, True),
        ("請先看符文頁面。", True),
        ("請先看[符文頁面](category://符文)。", True),
        ("請先看符文頁面](category://runes)。", True),
        ("[提示] 請先看符文頁面](category://runes)。", True),
        ("請先看[[重要] 符文頁面](category://runes)。", False),
        ("請先看[右方括號 \\] 頁面](category://runes)。", False),
        ("請先看[左方括號 \\[ 頁面](category://runes)。", False),
        ("請先看[右方括號 `]` 頁面](category://runes)。", False),
        ("請先看[反斜線 \\\\](category://runes)。", False),
        ("請先看\\[符文頁面](category://runes)。", True),
        ("請先看[符文頁面](category://runes)與[符文](category://runes)。", False),
    ],
)
def test_lost_link_targets_are_reported(translated, lost):
    assert bool(lost_link_issues(_item(), translated)) is lost
    assert any("連結目標" in i for i in quality_issues(_item(), translated)) is lost


@pytest.mark.parametrize(
    ("source", "translated", "lost"),
    [
        (
            "Press `K` [`Tab`](category://keys)",
            "按 `K`[`Tab`](category://keys)",
            False,
        ),
        (
            "See [shortcuts](category://keys) for `Ctrl+[`.",
            "請參閱 `Ctrl+[` 快捷鍵](category://keys)。",
            True,
        ),
        (
            r"Details (see [guide](https://e.org/a\(b)).",
            r"詳細資訊（請看[指南](https://e.org/a\(b)）。",
            False,
        ),
        (
            r"See [guide](https://e.org/a\)old).",
            r"請看[指南](https://e.org/a\)wrong)。",
            True,
        ),
        ("[A](a:1)[B](b:2)", "[甲](a:1)、[乙](b:2)", False),
        ("![icon](a:1) x", "![圖示](a:1) 甲", False),
        ("[[A](a:1)](b:2)", "[[甲](a:1)](b:2)", False),
    ],
)
def test_code_and_escaped_parentheses_do_not_confuse_link_matching(
    source, translated, lost
):
    assert bool(lost_link_issues(_item(source), translated)) is lost


def test_repeated_targets_are_counted():
    source = "[A](item://m:a) and [B](item://m:a)"
    assert lost_link_issues(_item(source), "[甲](item://m:a)和乙") == [
        "少了 1 個連結目標「item://m:a」"
    ]


def test_text_that_is_not_a_page_link_is_not_checked():
    """顏色碼與括號裡的一般文字沒有冒號目標，不以連結規則擋下。"""
    for source in ("The [#](4A0080)Aura[#]()", "arr[0](left)", "[A] (b:c)"):
        assert lost_link_issues(_item(source), "譯文") == []


def test_existing_translations_are_not_judged_by_the_ai_rule():
    """快取與資料庫命中共用的檢查不變，已審核的人工譯文不會因此退回重翻。"""
    assert cache_quality_issues(_item(), REWRITTEN) == []
    repair = _item(_quality_gate=lambda _source, _translated: [])
    assert lost_link_issues(repair, REWRITTEN) == []


@pytest.mark.parametrize(
    "target", ["https://e.org/wiki/Item_(mod)", "a:b(c(d))e", r"https://e.org/a\)Item"]
)
def test_targets_with_paired_parentheses_are_checked_and_not_terms(target):
    source = f"See [help]({target})."
    reviewed = [{"en_us": "Item", "zh_tw": "物品", "key": "item.name"}]

    assert lost_link_issues(_item(source), "請看物品。") == [
        f"少了 1 個連結目標「{target}」"
    ]
    assert lost_link_issues(_item(source), f"請看[說明]({target})。") == []
    assert terminology_terms_for_item(_item(source, _reviewed_glossary=reviewed)) == []


def test_words_inside_a_link_target_are_not_required_terms():
    """``item://`` 裡的 item 要原樣保留，不可要求譯文出現「物品」；文字部分照常比對。"""
    reviewed = [{"en_us": "Item", "zh_tw": "物品", "key": "item.name"}]
    target_only = "Locate [ores](item://minecraft:iron_ore) with the rod."
    in_text = "Locate the Item near [ores](page://m:iron_ore) with the rod."

    def terms(source: str) -> list[str]:
        item = _item(source, _reviewed_glossary=reviewed)
        return [en.lower() for en, _zh in terminology_terms_for_item(item)]

    assert "item" not in terms(target_only)
    assert "item" in terms(in_text)


@pytest.fixture
def gemini(monkeypatch):
    state = SimpleNamespace(replies=[], prompts=[])
    main = "translation_tool.core.lm_translator_main"
    config = {
        "lm_translator": {
            "initial_batch_size_lang": 50,
            "min_batch_size": 1,
            "models": {"m": {"enabled": True}},
            "temperature": 0.2,
            "lang_system_prompt": "p",
            "patchouli_system_prompt": "p",
        }
    }
    monkeypatch.setattr(f"{main}.load_config", lambda: config)
    monkeypatch.setattr(
        "translation_tool.core.lm_config_rules._get_all_keys", lambda: ["k"]
    )
    monkeypatch.setattr(f"{main}.interruptible_sleep", lambda *_: None)

    def fake(*, payload, system_prompt, meta_out=None, **_kw):
        reply = state.replies[min(len(state.prompts), len(state.replies) - 1)]
        state.prompts.append((system_prompt, payload))
        if meta_out is not None:
            meta_out.update(finish_reason="STOP")
        return json.dumps(
            {"items": [{"id": i["id"], "value": reply} for i in payload["items"]]}
        )

    monkeypatch.setattr(f"{main}.call_gemini_requests", fake)
    return state


def _run(cached: list, item: dict | None = None):
    return translate_items_with_cache_loop(
        [item or _item()],
        translate_batch_smart=translate_batch_smart,
        cache_add=lambda *a, **_k: cached.append(a) or True,
        cache_save=lambda *_a, **_k: True,
        reload_cache=False,
        sleep_seconds_between_batches=0,
    )


def test_rewritten_link_is_retried_and_the_fixed_reply_is_kept(gemini):
    gemini.replies = [REWRITTEN, GOOD]
    cached: list = []

    result = _run(cached)

    assert len(gemini.prompts) == 2
    assert "少了 1 個連結目標" in str(gemini.prompts[1][1])
    assert result.untranslated == 0 and len(cached) == 1 and GOOD in str(cached[0])


@pytest.mark.parametrize("kind", ["guide", "patchouli", "ftb_quests", "ftb_quest_lang"])
@pytest.mark.parametrize(
    ("retry", "accepted"),
    [
        ("先找[這個東西](item://m:a)。", True),
        ("先找這個東西](item://m:a)。", False),
        ("先找這個東西。", False),
    ],
)
def test_every_kind_keeps_complete_links(gemini, kind, retry, accepted):
    gemini.replies = ["先找這個東西。", retry]
    item = _item("Find [this object](item://m:a) first.", _kind=kind)
    item["cache_type"] = "patchouli" if kind in {"guide", "patchouli"} else "lang"
    cached: list = []

    result = _run(cached, item)

    assert len(gemini.prompts) >= 2
    assert [retry in str(entry) for entry in cached] == ([True] if accepted else [])
    assert result.quality_rejected == (0 if accepted else 1)


def test_reviewed_sentence_with_an_adjusted_link_is_reused(gemini):
    """已審核的整句譯文刻意改了連結目標：直接重用，不送 AI，也不當成遺失連結。"""
    adjusted = "請先看[符文頁面](category://runes_v2)。"
    item = _item(
        _reviewed_exact_glossary=[
            {"en_us": SOURCE, "zh_tw": adjusted, "key": "book.page.text"}
        ]
    )
    cached: list = []

    result = _run(cached, item)

    assert gemini.prompts == []
    assert result.quality_rejected == 0 and result.untranslated == 0
    assert len(cached) == 1 and adjusted in str(cached[0])


@pytest.mark.parametrize("retry", [REWRITTEN, "請先看符文頁面](category://runes)。"])
def test_link_that_stays_broken_is_not_cached(gemini, retry):
    gemini.replies = [REWRITTEN, retry]
    cached: list = []

    result = _run(cached)

    assert cached == []
    assert result.quality_rejected == 1
