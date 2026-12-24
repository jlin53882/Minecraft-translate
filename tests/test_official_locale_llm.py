"""官方 Minecraft 語系、LLM 術語提示與 Mod DB batch 邊界契約。"""

from __future__ import annotations

import json

import pytest

from app.services_impl.moddb_translate_service import (
    _attach_translation_sessions,
    build_items,
)
from translation_tool.core import official_locale
from translation_tool.core.lm_batch_budget import TokenEstimatorConfig
from translation_tool.core.lm_format_policy import (
    FORMAT_POLICY_PROMPT,
    LANG_SEMANTIC_FORMAT_POLICY_PROMPT,
    PATCHOULI_SEMANTIC_FORMAT_POLICY_PROMPT,
    STRUCTURED_FORMAT_POLICY_PROMPT,
    normalize_legacy_prompt,
)
from translation_tool.core.lm_session import (
    TranslationSessionState,
    estimate_conversation_history_tokens,
)
from translation_tool.core.lm_translator_shared_loop import (
    translate_items_with_cache_loop,
)
from translation_tool.core.official_locale import (
    OfficialLocaleIndex,
    OfficialLocaleRecord,
    build_translation_prompt,
    load_official_locale_index,
    terminology_issues,
    terminology_terms_for_item,
)
from translation_tool.translation_db.schema import (
    KIND_ADVANCEMENT,
    KIND_GUIDE,
    KIND_LANG,
    KIND_PATCHOULI,
)


def test_bundled_official_locale_is_valid_and_key_aware() -> None:
    index = load_official_locale_index()

    assert index.available
    assert len(index.records_by_key) >= 8_500
    assert (
        index.lookup_exact("block.minecraft.cobblestone", "Cobblestone", "圓石") is None
    )
    assert (
        index.lookup_exact("block.minecraft.cobblestone", "Cobblestone", "圆石")
        == "鵝卵石"
    )


def test_official_terminology_matching_reuses_the_loaded_prefix_index(
    monkeypatch,
) -> None:
    """官方索引命中時不得為每筆來源重新建立整份術語前綴索引。"""
    index = load_official_locale_index()
    assert index.terminology_terms
    assert index.terminology_prefix_index

    def fail_rebuild(_terms):
        raise AssertionError("不應在已載入官方索引後重新建立術語前綴索引")

    monkeypatch.setattr(official_locale, "build_term_prefix_index", fail_rebuild)
    matches = index.official_terminology_matches_for_item(
        {
            "path": "custom:obtain_block",
            "source_text": "Obtain a Netherite-Diamond Block",
        }
    )

    assert {match.source_text for match in matches} >= {
        "Netherite",
        "Diamond",
        "Block",
    }


def test_ambiguous_text_fallback_is_not_used() -> None:
    index = OfficialLocaleIndex(
        records_by_key={
            "one": OfficialLocaleRecord("one", "Same", "相同", "甲"),
            "two": OfficialLocaleRecord("two", "Same", "相同", "乙"),
        },
        unique_by_text_pair={},
        unique_tw_by_en={},
        revision="test",
    )

    assert index.lookup_unique_text("Same", "相同") is None


def test_official_terms_are_injected_for_every_translation_profile() -> None:
    items = [
        {
            "path": "block.minecraft.cobblestone",
            "source_text": "Cobblestone",
            "text": "Cobblestone",
        }
    ]

    for profile in ("lang", "patch", "md"):
        prompt = build_translation_prompt("基礎提示詞", items, profile=profile)
        assert "官方 Minecraft 術語" in prompt
        assert "Cobblestone → 鵝卵石" in prompt


def test_official_compound_terms_are_shared_by_prompt_and_match_resolver() -> None:
    """完整 key 不存在時仍解析官方複合詞，且提示詞與 resolver 結果一致。"""
    index = load_official_locale_index()
    item = {
        "path": "advancednetherite:custom.obtain_block",
        "source_text": "Obtain a Netherite-Diamond Block",
        "text": "Obtain a Netherite-Diamond Block",
    }

    matches = index.official_terminology_matches_for_item(item)
    pairs = {(match.source_text, match.target_text) for match in matches}

    assert {("Netherite", "獄髓"), ("Diamond", "鑽石"), ("Block", "方塊")} <= pairs
    assert len({match.stable_id for match in matches}) == len(matches)
    assert pairs == set(terminology_terms_for_item(item, index=index))
    assert "Netherite → 獄髓" in build_translation_prompt(
        "基礎", [item], profile="lang"
    )
    assert "Diamond → 鑽石" in build_translation_prompt("基礎", [item], profile="lang")
    assert "Block → 方塊" in build_translation_prompt("基礎", [item], profile="lang")


def test_official_compound_matching_keeps_boundaries_and_empty_fallback() -> None:
    """驗證此測試案例的預期結果與相容性。"""
    index = load_official_locale_index()

    assert (
        index.official_terminology_matches_for_item(
            {"path": "custom:blocker", "source_text": "Blocker"}
        )
        == []
    )
    assert (
        index.official_terminology_matches_for_item(
            {"path": "custom:unknown", "source_text": "Zzqv Qwrtv Plmn"}
        )
        == []
    )


def test_legacy_prompt_normalization_preserves_custom_rules() -> None:
    legacy_breaks = (
        "13. 保留每筆 value 原有的實際換行數量；可依譯文語意調整換行位置，但不可新增或刪除實際換行\n"
        "14. 字面上的反斜線+n（\\n）必須原樣保留，不可轉成實際換行；實際換行也不可改成字面上的反斜線+n。"
    )
    custom = "專有名詞 Cobblestone 一律翻譯為鵝卵石。"

    normalized = normalize_legacy_prompt(f"自訂翻譯規則\n{legacy_breaks}\n{custom}\n")

    assert custom in normalized
    assert "保留每筆 value 原有的實際換行數量" not in normalized
    assert "字面上的反斜線+n" not in normalized

    effective = build_translation_prompt(normalized, [], profile="lang")
    assert FORMAT_POLICY_PROMPT in effective
    assert "以下格式契約優先於前文任何互相衝突的換行或格式規則。" in effective


def test_existing_prompt_normalization_is_exact_line_scoped() -> None:
    custom_variant = "我的規則：保留每筆 value 原有的實際換行數量，但允許語意重排。"

    assert normalize_legacy_prompt(custom_variant) == custom_variant


def test_stored_prompt_no_longer_tells_the_model_to_return_english() -> None:
    """設定檔存的舊預設「不確定就原樣回傳」與術語指令矛盾，送出前必須移除。"""
    stored = (
        "3. items 的數量與順序必須與輸入完全一致\n"
        "4. 如果你不確定如何翻譯，請原樣回傳 value\n"
        "5. 回傳必須是合法 JSON"
    )
    prompt = build_translation_prompt(stored, [], profile="lang")
    assert "請原樣回傳 value" not in prompt
    assert "3. items 的數量" in prompt
    assert "5. 回傳必須是合法 JSON" in prompt
    assert "不要因為不確定就把整個 value 原樣回傳" in prompt


def test_default_prompts_do_not_contradict_the_appended_instructions() -> None:
    from translation_tool.utils.config_schema import SETTINGS

    defaults = {
        s.path: s.default for s in SETTINGS if s.path.endswith("_system_prompt")
    }
    assert len(defaults) == 2
    for text in defaults.values():
        assert "請原樣回傳 value" not in text
        assert normalize_legacy_prompt(text) == text


def test_translation_prompt_includes_naming_rules_for_every_profile() -> None:
    for profile in ("lang", "patchouli"):
        prompt = build_translation_prompt("基礎", [], profile=profile)
        assert "【命名一致與台灣用語】" in prompt
        assert "不可填入相鄰項目的譯文" in prompt


def test_patchouli_structure_policy_is_kind_scoped() -> None:
    prompt = build_translation_prompt(
        "基礎",
        [{"text": "Book", "source_text": "Book", "cache_type": "patchouli"}],
        profile="patch",
    )

    assert FORMAT_POLICY_PROMPT in prompt
    assert STRUCTURED_FORMAT_POLICY_PROMPT in prompt
    assert PATCHOULI_SEMANTIC_FORMAT_POLICY_PROMPT in prompt

    lang_prompt = build_translation_prompt(
        "基礎",
        [{"text": "Hello", "source_text": "Hello", "cache_type": "lang"}],
        profile="lang",
    )
    assert STRUCTURED_FORMAT_POLICY_PROMPT not in lang_prompt
    assert LANG_SEMANTIC_FORMAT_POLICY_PROMPT in lang_prompt
    assert PATCHOULI_SEMANTIC_FORMAT_POLICY_PROMPT not in lang_prompt


def test_semantic_newline_policies_are_precise_and_kind_scoped() -> None:
    patchouli_prompt = build_translation_prompt(
        "基礎",
        [{"text": "了解 this", "source_text": "了解 this", "cache_type": "patchouli"}],
        profile="patch",
    )
    lang_prompt = build_translation_prompt(
        "基礎",
        [{"text": "了解 this", "source_text": "了解 this", "cache_type": "lang"}],
        profile="lang",
    )

    assert "了解\\n這個" in patchouli_prompt
    assert "護甲和\\n武器" in patchouli_prompt
    assert "完整句子、完整段落" in patchouli_prompt
    assert "了解\\n這個" in lang_prompt
    assert "護甲和\\n武器" in lang_prompt
    assert PATCHOULI_SEMANTIC_FORMAT_POLICY_PROMPT not in lang_prompt


def test_translation_prompt_requires_semantic_completeness_after_custom_rules() -> None:
    prompt = build_translation_prompt(
        "基礎提示詞\n如果你不確定如何翻譯，請原樣回傳 value",
        [
            {
                "path": "item.example",
                "source_text": "Increase speed by 20% while sneaking.",
                "text": "Increase speed by 20% while sneaking.",
                "cache_type": "lang",
            }
        ],
        profile="lang",
    )

    assert "語意完整性契約（高優先）" in prompt
    assert "主體、動作、對象、條件、否定、數量、單位、時間與因果" in prompt
    assert "不要因單一片語不確定而整筆複製英文" in prompt
    assert "數字、否定、條件、比較、因果與操作步驟" in prompt


def test_reviewed_translation_for_item_reuses_only_a_unique_full_source() -> None:
    from translation_tool.core.official_locale import reviewed_translation_for_item

    item = {
        "source_text": "The Pressure Chamber processes compressed air.",
        "text": "The Pressure Chamber processes compressed air.",
        "_reviewed_exact_glossary": [
            {
                "en_us": "The Pressure Chamber processes compressed air.",
                "zh_tw": "壓力室會處理壓縮空氣。",
            },
            {"en_us": "Pressure Chamber", "zh_tw": "壓力室"},
        ],
    }

    assert reviewed_translation_for_item(item) == "壓力室會處理壓縮空氣。"


def test_reviewed_translation_for_item_rejects_conflicting_full_source() -> None:
    from translation_tool.core.official_locale import reviewed_translation_for_item

    item = {
        "source_text": "The Pressure Chamber processes compressed air.",
        "_reviewed_exact_glossary": [
            {
                "en_us": "The Pressure Chamber processes compressed air.",
                "zh_tw": "壓力室會處理壓縮空氣。",
            },
            {
                "en_us": "The Pressure Chamber processes compressed air.",
                "zh_tw": "氣壓室會處理壓縮空氣。",
            },
        ],
    }

    assert reviewed_translation_for_item(item) is None


def test_reviewed_translation_does_not_reuse_term_glossary_as_exact() -> None:
    from translation_tool.core.official_locale import reviewed_translation_for_item

    item = {
        "source_text": "The Pressure Chamber processes compressed air.",
        "_reviewed_glossary": [
            {
                "en_us": "The Pressure Chamber processes compressed air.",
                "zh_tw": "壓力室會處理壓縮空氣。",
            }
        ],
    }

    assert reviewed_translation_for_item(item) is None


def test_reviewed_exact_translation_finishes_without_api_credentials(
    monkeypatch,
) -> None:
    from translation_tool.core import lm_translator_main as main

    monkeypatch.setattr(
        main,
        "_execute_translation",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("不應呼叫 API 流程")
        ),
    )
    item = {
        "path": "guide.pressure_chamber",
        "source_text": "The Pressure Chamber processes compressed air.",
        "text": "The Pressure Chamber processes compressed air.",
        "cache_type": "patchouli",
        "_reviewed_exact_glossary": [
            {
                "en_us": "The Pressure Chamber processes compressed air.",
                "zh_tw": "壓力室會處理壓縮空氣。",
            }
        ],
    }

    result, status = main.translate_batch_smart([item], 1)

    assert status == "AUTO"
    assert result[0]["text"] == "壓力室會處理壓縮空氣。"
    assert result[0]["_reviewed_exact"] is True


def test_advancement_kind_does_not_inherit_patchouli_soft_reflow_policy() -> None:
    prompt = build_translation_prompt(
        "基礎",
        [
            {
                "text": "First line\\nsecond line.",
                "source_text": "First line\\nsecond line.",
                "cache_type": "patchouli",
                "_kind": KIND_ADVANCEMENT,
            }
        ],
        profile="patch",
    )

    assert FORMAT_POLICY_PROMPT in prompt
    assert STRUCTURED_FORMAT_POLICY_PROMPT not in prompt
    assert PATCHOULI_SEMANTIC_FORMAT_POLICY_PROMPT not in prompt


def test_missing_prompt_uses_new_builtin_prompt() -> None:
    from translation_tool.core import lm_translator_main as main

    context = main._build_batch_prompt_context(
        [
            {
                "path": "key",
                "source_text": "Hello",
                "text": "Hello",
                "cache_type": "lang",
            }
        ],
        {},
    )

    assert "你正在翻譯 Minecraft 語言檔案" in context.effective_prompt
    assert "以下格式契約優先於前文任何互相衝突的換行或格式規則。" in (
        context.effective_prompt
    )


def test_gemini_and_openai_share_the_same_effective_prompt() -> None:
    from translation_tool.core import lm_translator_main as main

    items = [
        {
            "path": "key",
            "source_text": "Hello",
            "text": "Hello",
            "cache_type": "lang",
        }
    ]
    base = {
        "lang_system_prompt": "自訂 prompt\n保留專有名詞 Cobblestone",
        "patchouli_system_prompt": "Patchouli prompt",
    }

    gemini = main._build_batch_prompt_context(items, {**base, "provider": "gemini"})
    openai = main._build_batch_prompt_context(items, {**base, "provider": "chatgpt"})

    assert gemini.effective_prompt == openai.effective_prompt
    assert "保留專有名詞 Cobblestone" in gemini.effective_prompt


def test_moddb_reviewed_lang_glossary_is_injected_for_patchouli_routes() -> None:
    item = {
        "path": "item.example",
        "source_text": "Copper Gate",
        "text": "Copper Gate",
        "_reviewed_glossary": [
            {"en_us": "Copper Gate", "zh_tw": "銅製閘門"},
        ],
    }

    assert "Copper Gate → 銅製閘門" in build_translation_prompt(
        "基礎", [item], profile="lang"
    )
    for profile in ("patch", "md"):
        assert "Copper Gate → 銅製閘門" in build_translation_prompt(
            "基礎", [{**item}], profile=profile
        )


def test_terminology_directives_bind_reviewed_terms_to_payload_ids() -> None:
    """驗證專有名詞指令將已審核術語綁定到負載識別碼。"""
    items = [
        {
            "path": "first",
            "source_text": "Copper Gate",
            "text": "Copper Gate",
            "_reviewed_glossary": [
                {"en_us": "Copper Gate", "zh_tw": "銅製閘門"},
            ],
        },
        {
            "path": "second",
            "source_text": "Pressure Chamber",
            "text": "Pressure Chamber",
            "_reviewed_glossary": [
                {"en_us": "Pressure Chamber", "zh_tw": "壓力室"},
            ],
        },
    ]

    prompt = build_translation_prompt("基礎", items, profile="lang")

    assert "不要因為不確定就把整個 value 原樣回傳" in prompt
    assert "id「0」 key「first」：Copper Gate → 銅製閘門" in prompt
    assert "id「1」 key「second」：Pressure Chamber → 壓力室" in prompt


def test_terminology_directives_use_current_stable_payload_ids() -> None:
    """驗證內部縮批重建提示詞時使用實際負載的穩定 id。"""
    items = [
        {
            "path": "second",
            "source_text": "Pressure Chamber",
            "_reviewed_glossary": [
                {"en_us": "Pressure Chamber", "zh_tw": "壓力室"},
            ],
        }
    ]

    prompt = build_translation_prompt("基礎", items, profile="lang", item_ids=["17"])

    assert "id「17」 key「second」：Pressure Chamber → 壓力室" in prompt
    assert "id「0」 key「second」：Pressure Chamber → 壓力室" not in prompt


def test_terminology_issues_are_boundary_heuristic_not_substring_matching() -> None:
    """驗證術語命中使用邊界啟發式，且不宣稱完整語意正確。"""
    item = {"source_text": "Brick Slab"}
    assert (
        terminology_issues(
            item,
            "紅磚半磚",
            include_official=False,
            terms=[("Brick Slab", "紅磚半磚")],
        )
        == []
    )
    assert terminology_issues(
        item,
        "紅磚頭",
        include_official=False,
        terms=[("Brick Slab", "紅磚半磚")],
    )
    assert (
        terminology_issues(
            {"source_text": "Brick"},
            "紅磚",
            include_official=False,
            terms=[("Brick", "紅磚")],
        )
        == []
    )


def test_terminology_directives_use_official_subterms_and_prefer_longest(
    monkeypatch,
) -> None:
    """驗證專有名詞指令使用官方子術語並優先最長匹配。"""
    from translation_tool.core import official_locale

    index = official_locale.OfficialLocaleIndex(
        records_by_key={},
        unique_by_text_pair={},
        unique_tw_by_en={
            "Crossbow": "弩",
            "Brick Slab": "紅磚半磚",
            "Brick": "紅磚頭",
        },
        revision="test",
        name_like_terms=frozenset({"crossbow", "brick"}),
    )
    monkeypatch.setattr(official_locale, "load_official_locale_index", lambda: index)

    prompt = build_translation_prompt(
        "基礎",
        [
            {
                "path": "item.crossbow",
                "source_text": "Ruby Heavy Crossbow",
                "text": "Ruby Heavy Crossbow",
            },
            {
                "path": "block.slab",
                "source_text": "Brick Slab",
                "text": "Brick Slab",
            },
        ],
        profile="lang",
    )

    assert "id「0」 key「item.crossbow」：Crossbow → 弩" in prompt
    assert "id「1」 key「block.slab」：Brick Slab → 紅磚半磚" in prompt
    assert "id「1」 key「block.slab」：Brick → 紅磚頭" not in prompt


def test_terminology_plan_handles_format_codes_and_contextual_short_words():
    """驗證專有名詞規劃正確處理格式碼與上下文短詞。"""
    from translation_tool.core import official_locale

    index = official_locale.OfficialLocaleIndex(
        records_by_key={},
        unique_by_text_pair={},
        unique_tw_by_en={
            "Fire Resistance": "抗火",
            "Resistance": "抗性",
            "Air": "空氣",
            "Close": "關閉",
        },
        revision="test",
        name_like_terms=frozenset({"resistance", "air"}),
    )

    assert official_locale._item_terminology_terms(
        {"source_text": "§9Fire Resistance (1:00)"}, index
    ) == [("Fire Resistance", "抗火")]
    assert official_locale._item_terminology_terms(
        {"source_text": "§78 Mid-Air Jumps§r"}, index
    ) == [("Air", "空氣")]
    assert (
        official_locale._item_terminology_terms({"source_text": "Blocker"}, index) == []
    )
    assert (
        official_locale._item_terminology_terms(
            {"source_text": "Calms attacking Piglins when Player gets close"}, index
        )
        == []
    )


def test_reviewed_terminology_uses_the_same_context_filter_as_official_terms():
    """驗證已審核專有名詞使用與官方術語相同的上下文篩選。"""
    from translation_tool.core import official_locale

    index = official_locale.OfficialLocaleIndex(
        records_by_key={},
        unique_by_text_pair={},
        unique_tw_by_en={},
        revision="test",
    )

    item = {
        "path": "tooltip.fire_resistance",
        "source_text": "§9Fire Resistance (1:00)",
        "_reviewed_glossary": [
            {
                "key": "tooltip.fire_resistance",
                "en_us": "Fire Resistance",
                "zh_tw": "抗火",
            },
            {"key": "tooltip.air", "en_us": "Air", "zh_tw": "空氣"},
        ],
    }
    assert official_locale.terminology_terms_for_item(
        item, index=index, include_official=False
    ) == [("Fire Resistance", "抗火")]

    assert (
        official_locale.terminology_terms_for_item(
            {
                "path": "tooltip.close",
                "source_text": "Calms attacking Piglins when Player gets close",
                "_reviewed_glossary": [
                    {"key": "tooltip.close", "en_us": "Close", "zh_tw": "關閉"}
                ],
            },
            index=index,
            include_official=False,
        )
        == []
    )

    assert (
        official_locale.terminology_terms_for_item(
            {
                "path": "tooltip.air",
                "source_text": "§78 Mid-Air Jumps§r",
                "_reviewed_glossary": [
                    {"key": "tooltip.air", "en_us": "Air", "zh_tw": "空氣"}
                ],
            },
            index=index,
            include_official=False,
        )
        == []
    )


def test_moddb_items_form_module_and_kind_batch_boundaries() -> None:
    items = build_items(
        [
            (1, KIND_LANG, "mod-a", "a", "A"),
            (2, KIND_LANG, "mod-a", "b", "B"),
            (3, KIND_GUIDE, "mod-a", "guide.md#0", "Guide"),
            (4, KIND_PATCHOULI, "mod-b", "book#0", "Book"),
            (5, KIND_ADVANCEMENT, "mod-b", "adv#0", "Adv"),
        ]
    )
    calls: list[list[dict]] = []

    def fake_translate(batch, _total):
        calls.append(list(batch))
        return [{**item, "text": f"翻:{item['text']}"} for item in batch], "DONE"

    result = translate_items_with_cache_loop(
        items,
        total_for_smart=len(items),
        sleep_seconds_between_batches=0,
        translate_batch_smart=fake_translate,
        write_new_cache=False,
        reload_cache=False,
        cache_add=lambda *_args, **_kwargs: True,
        cache_save=lambda *_args, **_kwargs: True,
    )

    assert result.status == "DONE"
    assert [
        {(item["_mod_id"], item["_kind"]) for item in batch} for batch in calls
    ] == [
        {("mod-a", KIND_LANG)},
        {("mod-a", KIND_GUIDE)},
        {("mod-b", KIND_PATCHOULI)},
        {("mod-b", KIND_ADVANCEMENT)},
    ]


def test_moddb_sessions_are_shared_by_module_and_isolated_between_modules() -> None:
    items = build_items(
        [
            (1, KIND_LANG, "mod-a", "lang.key", "Language"),
            (2, KIND_GUIDE, "mod-a", "guide.md#0", "Guide"),
            (3, KIND_LANG, "mod-a", "lang.other", "Other"),
            (4, KIND_LANG, "mod-b", "lang.key", "Language"),
        ]
    )
    glossary_calls: list[str] = []

    class FakeDB:
        def reviewed_lang_glossary(
            self, mod_id: str, _version=None, _source_texts=(), **_kw
        ) -> list[dict[str, str]]:
            glossary_calls.append(mod_id)
            return []

    _attach_translation_sessions(items, operation_id="op-1", db=FakeDB())

    assert items[0]["_translation_session"] is items[2]["_translation_session"]
    assert items[0]["_translation_session"] is items[1]["_translation_session"]
    assert items[0]["_translation_session"] is not items[3]["_translation_session"]
    assert items[0]["_translation_session"].key.endswith(":mod-a")
    assert items[1]["_translation_session"].key.endswith(":mod-a")
    assert glossary_calls == ["mod-a", "mod-b"]


def test_moddb_context_skips_reviewed_glossary_when_disabled(monkeypatch) -> None:
    from translation_tool.core import lm_moddb_context

    monkeypatch.setattr(
        lm_moddb_context,
        "load_config",
        lambda: {"lm_translator": {"moddb_reviewed_glossary": False}},
    )
    items = build_items([(1, KIND_LANG, "mod-a", "lang.key", "Language")])
    calls: list[str] = []

    _attach_translation_sessions(
        items,
        operation_id="disabled-glossary",
        db=type(
            "FakeDB",
            (),
            {
                "reviewed_lang_glossary": lambda _self, mod_id, *_args: calls.append(
                    mod_id
                ),
            },
        )(),
    )

    assert calls == []
    assert "_reviewed_glossary" not in items[0]


def test_moddb_context_skips_exact_reviewed_glossary_when_disabled(monkeypatch) -> None:
    from translation_tool.core import lm_moddb_context

    monkeypatch.setattr(
        lm_moddb_context,
        "load_config",
        lambda: {"lm_translator": {"moddb_reviewed_glossary": False}},
    )
    items = build_items([(1, KIND_PATCHOULI, "mod-a", "guide.key", "Guide")])
    calls: list[str] = []

    class FakeDB:
        def reviewed_lang_glossary(self, *_args, **_kw):
            calls.append("terms")
            return []

        def reviewed_exact_glossary(self, *_args, **_kw):
            calls.append("exact")
            return []

    _attach_translation_sessions(
        items, operation_id="disabled-exact-glossary", db=FakeDB()
    )

    assert calls == []
    assert "_reviewed_glossary" not in items[0]
    assert "_reviewed_exact_glossary" not in items[0]


def test_moddb_context_clears_stale_reviewed_context_when_disabled(monkeypatch) -> None:
    from translation_tool.core import lm_moddb_context

    enabled = True
    monkeypatch.setattr(
        lm_moddb_context,
        "load_config",
        lambda: {"lm_translator": {"moddb_reviewed_glossary": enabled}},
    )
    items = build_items([(1, KIND_LANG, "mod-a", "lang.key", "Language")])

    class FakeDB:
        def reviewed_lang_glossary(self, *_args, **_kw):
            return [{"en_us": "Language", "zh_tw": "語言"}]

        def reviewed_exact_glossary(self, *_args, **_kw):
            return [{"en_us": "Language", "zh_tw": "語言"}]

    _attach_translation_sessions(items, operation_id="enabled-glossary", db=FakeDB())
    assert "_reviewed_glossary" in items[0]
    assert "_reviewed_exact_glossary" in items[0]

    enabled = False
    _attach_translation_sessions(items, operation_id="disabled-glossary", db=FakeDB())
    assert "_reviewed_glossary" not in items[0]
    assert "_reviewed_exact_glossary" not in items[0]


def test_reviewed_glossary_is_batch_scoped_and_conflicts_are_omitted() -> None:
    items = [
        {
            "source_text": "Cobblestone",
            "text": "Cobblestone",
            "_reviewed_glossary": [
                {"en_us": "Cobblestone", "zh_tw": "鵝卵石"},
                {"en_us": "Pressure Chamber", "zh_tw": "壓力室"},
                {"en_us": "Pressure Chamber", "zh_tw": "氣壓室"},
            ],
        }
    ]

    prompt = build_translation_prompt("基礎", items, profile="lang")

    assert "Cobblestone → 鵝卵石" in prompt
    assert "Pressure Chamber" not in prompt


def test_reviewed_glossary_matches_terms_inside_patchouli_sentences() -> None:
    items = [
        {
            "source_text": "The Pressure Chamber processes compressed air.",
            "text": "The Pressure Chamber processes compressed air.",
            "_reviewed_glossary": [
                {"en_us": "Pressure Chamber", "zh_tw": "壓力室"},
                {"en_us": "Pressured", "zh_tw": "受壓"},
            ],
        }
    ]

    prompt = build_translation_prompt("基礎", items, profile="patch")

    assert "Pressure Chamber → 壓力室" in prompt
    assert "Pressured → 受壓" not in prompt


def test_reviewed_glossary_omits_casefolded_conflicts() -> None:
    items = [
        {
            "source_text": "The Pressure Chamber processes compressed air.",
            "text": "The Pressure Chamber processes compressed air.",
            "_reviewed_glossary": [
                {"en_us": "Pressure Chamber", "zh_tw": "壓力室"},
                {"en_us": "pressure chamber", "zh_tw": "氣壓室"},
            ],
        }
    ]

    prompt = build_translation_prompt("基礎", items, profile="patch")

    assert "Pressure Chamber" not in prompt


def test_moddb_context_passes_version_and_source_scope_to_glossary_loader() -> None:
    items = build_items([(1, KIND_LANG, "mod-a", "a", "Cobblestone")])
    calls = []

    class FakeDB:
        def reviewed_lang_glossary(self, mod_id, version, source_texts, **_kw):
            calls.append((mod_id, version, tuple(source_texts)))
            return []

    _attach_translation_sessions(
        items, operation_id="versioned", db=FakeDB(), version="1.21.1"
    )

    assert calls == [("mod-a", "1.21.1", ("Cobblestone",))]


def test_moddb_context_attaches_kind_scoped_exact_glossary() -> None:
    items = build_items(
        [
            (
                1,
                KIND_PATCHOULI,
                "mod-a",
                "guide.pressure",
                "The Pressure Chamber processes air.",
            )
        ]
    )
    calls = []

    class FakeDB:
        def reviewed_lang_glossary(self, _mod_id, _version, _source_texts, **_kw):
            return []

        def reviewed_exact_glossary(self, mod_id, version, kind, source_texts, **_kw):
            calls.append((mod_id, version, kind, tuple(source_texts)))
            return [
                {
                    "key": "guide.pressure",
                    "en_us": "The Pressure Chamber processes air.",
                    "zh_tw": "壓力室會處理空氣。",
                }
            ]

    _attach_translation_sessions(
        items, operation_id="exact-glossary", db=FakeDB(), version="1.21.1"
    )

    assert calls == [
        (
            "mod-a",
            "1.21.1",
            KIND_PATCHOULI,
            ("The Pressure Chamber processes air.",),
        )
    ]
    assert items[0]["_reviewed_exact_glossary"][0]["zh_tw"] == "壓力室會處理空氣。"


def test_official_glossary_keeps_key_specific_duplicate_english_values(
    monkeypatch,
) -> None:
    from translation_tool.core import official_locale

    index = official_locale.OfficialLocaleIndex(
        records_by_key={
            "key.a": official_locale.OfficialLocaleRecord(
                "key.a", "Charge", "充能", "充電"
            ),
            "key.b": official_locale.OfficialLocaleRecord(
                "key.b", "Charge", "充能", "收費"
            ),
        },
        unique_by_text_pair={},
        unique_tw_by_en={},
        revision="test",
    )
    monkeypatch.setattr(official_locale, "load_official_locale_index", lambda: index)

    items = [
        {"path": "key.a", "source_text": "Charge"},
        {"path": "key.b", "source_text": "Charge"},
    ]
    assert index.glossary_for_items(items) == [
        ("key.a", "Charge", "充電"),
        ("key.b", "Charge", "收費"),
    ]
    prompt = official_locale.build_translation_prompt("基礎", items, profile="lang")
    assert "key「key.a」：Charge → 充電" in prompt
    assert "key「key.b」：Charge → 收費" in prompt


def test_official_exact_items_can_finish_without_api_credentials(monkeypatch) -> None:
    from translation_tool.core import lm_translator_main as main

    monkeypatch.setattr(
        main,
        "_execute_translation",
        lambda *_args: (_ for _ in ()).throw(AssertionError("不應呼叫 API 流程")),
    )
    item = {
        "path": "block.minecraft.cobblestone",
        "source_text": "Cobblestone",
        "text": "Cobblestone",
        "zh_cn": "圆石",
        "cache_type": "lang",
    }

    result, status = main.translate_batch_smart([item], 1)

    assert status == "AUTO"
    assert result[0]["text"] == "鵝卵石"
    assert result[0]["_official_exact"] is True


def test_translation_session_rolls_history_without_changing_session_key() -> None:
    state = TranslationSessionState("moddb:operation-1:mod-a", max_history_tokens=20)
    state.replace(
        [
            {"role": "user", "text": "第一批"},
            {"role": "model", "text": "第一批譯文"},
            {"role": "user", "text": "第二批"},
            {"role": "model", "text": "第二批譯文"},
        ]
    )

    assert state.key == "moddb:operation-1:mod-a"
    assert state.history[-1]["text"] == "第二批譯文"
    assert all(turn["role"] in {"user", "model"} for turn in state.history)


def test_translation_session_history_uses_prompt_estimator_coefficients() -> None:
    estimator = TokenEstimatorConfig(
        prompt_ascii_tokens_per_char=0.2,
        prompt_cjk_tokens_per_char=0.8,
        item_ascii_tokens_per_char=0.1,
        item_cjk_tokens_per_char=0.1,
    )
    state = TranslationSessionState(
        "moddb:operation-1:mod-a",
        estimator=estimator,
    )
    state.replace([{"role": "user", "text": "中" * 10}])

    assert state._token_count() == estimate_conversation_history_tokens(
        state.history,
        estimator=estimator,
    )
    assert state._token_count() == 12


def test_translation_runtime_uses_trimmed_session_history_between_internal_batches(
    monkeypatch,
) -> None:
    from translation_tool.core import lm_translator_main as main

    config = {
        "lm_translator": {
            "models": {"m": {"enabled": True}},
            "temperature": 0.2,
            "retry_same_as_source": False,
            "token_budget_enabled": False,
            "max_output_tokens": 2048,
            "initial_batch_size_lang": 1,
            "initial_batch_size_patchouli": 1,
            "initial_batch_size_md": 1,
            "initial_batch_size_ftb": 1,
            "initial_batch_size_kubejs": 1,
            "lang_system_prompt": "P",
            "patchouli_system_prompt": "P",
        }
    }
    monkeypatch.setattr(main, "load_config", lambda: config)
    monkeypatch.setattr(main, "get_translation_provider", lambda: "gemini")
    monkeypatch.setattr(main, "get_api_key_count", lambda: 1)
    monkeypatch.setattr(main, "interruptible_sleep", lambda _seconds: None)
    monkeypatch.setattr(main, "raise_if_cancelled", lambda: None)
    state = TranslationSessionState("moddb:operation-1:mod-a", max_history_tokens=1)
    calls = []

    def fake_api(**kwargs):
        calls.append(kwargs)
        return json.dumps(
            {
                "items": [
                    {"id": item["id"], "value": "T"}
                    for item in kwargs["payload"]["items"]
                ]
            }
        )

    monkeypatch.setattr(main, "call_gemini_requests", fake_api)
    items = [
        {
            "path": str(index),
            "text": f"source{index}",
            "source_text": f"source{index}",
            "cache_type": "lang",
            "_translation_session": state,
        }
        for index in range(3)
    ]

    result, status = main.translate_batch_smart(items, 3)

    assert status == "AUTO"
    assert len(result) == 3
    assert [len(call.get("conversation_history", [])) for call in calls] == [0, 2, 2]
    assert len(state.history) == 2


def test_item_matches_are_resolved_once_per_source(monkeypatch) -> None:
    """批次規劃、token 預算與送出前會對同一筆來源重複建立提示詞：只掃描一次術語表。"""
    index = load_official_locale_index()
    scans: list[tuple[str, ...]] = []
    real_matching_terms = official_locale.matching_terms

    def counting_matching_terms(sources, *args, **kwargs):
        scans.append(sources)
        return real_matching_terms(sources, *args, **kwargs)

    monkeypatch.setattr(official_locale, "matching_terms", counting_matching_terms)
    item = {"path": "custom:q1", "source_text": "Obtain a Netherite-Diamond Block"}

    first = index.official_terminology_matches_for_item(item)
    for _ in range(5):
        again = index.official_terminology_matches_for_item(dict(item))

    assert again == first
    assert len(scans) == 1
    # 呼叫端可以任意修改回傳的 list，不影響下一次結果
    again.clear()
    assert index.official_terminology_matches_for_item(item) == first


def test_item_matches_cache_distinguishes_key_and_source() -> None:
    """同一段文字在不同 key 下的 exact_key 命中不同，快取不能混用。"""
    index = OfficialLocaleIndex(
        records_by_key={
            "item.a": OfficialLocaleRecord("item.a", "Same", "相同", "甲"),
            "item.b": OfficialLocaleRecord("item.b", "Same", "相同", "乙"),
        },
        unique_by_text_pair={},
        unique_tw_by_en={},
        revision="test",
    )

    a = index.official_terminology_matches_for_item({"path": "item.a", "text": "Same"})
    b = index.official_terminology_matches_for_item({"path": "item.b", "text": "Same"})

    assert [m.target_text for m in a] == ["甲"]
    assert [m.target_text for m in b] == ["乙"]


def test_moddb_reviewed_lang_glossary_is_injected_for_kubejs_and_ftb_profiles() -> None:
    item = {
        "path": "item.example",
        "source_text": "Copper Gate",
        "text": "Copper Gate",
        "_reviewed_glossary": [{"en_us": "Copper Gate", "zh_tw": "銅製閘門"}],
    }
    for profile in ("kubejs", "ftb"):
        assert "Copper Gate → 銅製閘門" in build_translation_prompt(
            "基礎", [{**item}], profile=profile
        ), profile


def test_reviewed_lang_glossary_is_injected_for_every_translation_profile() -> None:
    item = {
        "path": "item.example",
        "source_text": "Copper Gate",
        "text": "Copper Gate",
        "_reviewed_glossary": [{"en_us": "Copper Gate", "zh_tw": "銅製閘門"}],
    }
    for profile in ("lang", "patch", "md", "kubejs", "ftb", "guide", "advancement"):
        assert "Copper Gate → 銅製閘門" in build_translation_prompt(
            "基礎", [{**item}], profile=profile
        ), profile


def test_printf_policy_is_added_only_for_printf_items() -> None:
    from translation_tool.core.lm_format_policy import PRINTF_FORMAT_POLICY_PROMPT

    with_args = build_translation_prompt(
        "基礎",
        [{"text": "Crafted %s in %s", "source_text": "Crafted %s in %s"}],
        profile="lang",
    )
    assert PRINTF_FORMAT_POLICY_PROMPT in with_args
    assert "%2$s" in PRINTF_FORMAT_POLICY_PROMPT  # 說明以明確編號換序
    for text in ("Hello", "50% de chance", "Line%nBreak"):
        prompt = build_translation_prompt(
            "基礎", [{"text": text, "source_text": text}], profile="lang"
        )
        assert (PRINTF_FORMAT_POLICY_PROMPT in prompt) == ("%n" in text), text


def _lang(text: str) -> dict:
    return {"text": text, "source_text": text, "_kind": "lang"}


def _guide(text: str, **extra) -> dict:
    return {"text": text, "source_text": text, "_kind": "guide", **extra}


@pytest.mark.parametrize(
    ("items", "profile", "expected"),
    [
        ([_lang("Crafted %s in %s")], "lang", True),
        ([_lang("Line%nBreak")], "lang", True),
        ([_lang("50%%")], "lang", True),
        ([_lang("50% de chance")], "lang", False),
        ([_lang("See https://example.com/my%20file")], "lang", False),
        # 手冊的行內程式碼、圍欄程式碼與連結目標是範例，不是執行期參數
        ([_guide("Use `%s` to print a string.")], "md", False),
        ([_guide("Example:\n\n```\n%s %d %n %%\n```\n")], "md", False),
        ([_guide("See [the docs](https://x.org/%s?fmt=%d) now.")], "md", False),
        ([_guide("Use `%s` for text; you have %d items.")], "md", True),
        ([_guide("Docs at https://example.com/my%20file")], "md", False),
        # 多筆一般文字只有一筆真正含參數：加入一次
        ([_lang("Hello"), _lang("50% de"), _lang("Mined %s")], "lang", True),
        # 沒有 _kind 時依 db_ident／cache_type 解析類型，與品質檢查相同
        (
            [{"text": "Use `%s`.", "source_text": "Use `%s`.", "db_ident": ("guide",)}],
            "md",
            False,
        ),
        (
            [{"text": "Use `%s`.", "source_text": "Use `%s`.", "cache_type": "md"}],
            "md",
            False,
        ),
        (
            [{"text": "Use `%s`.", "source_text": "Use `%s`.", "cache_type": "lang"}],
            "lang",
            True,
        ),
    ],
)
def test_printf_policy_follows_the_runtime_scope_of_the_quality_gate(
    items, profile, expected
) -> None:
    from translation_tool.core.lm_format_policy import PRINTF_FORMAT_POLICY_PROMPT

    prompt = build_translation_prompt("基礎", items, profile=profile)
    assert prompt.count(PRINTF_FORMAT_POLICY_PROMPT) == (1 if expected else 0)


def test_printf_policy_reads_the_unshielded_source() -> None:
    # 遮蔽後的 text 讓 ``% d`` 變成確定參數；判定用未遮蔽的 source_text，與品質檢查相同
    from translation_tool.core.lm_format_policy import PRINTF_FORMAT_POLICY_PROMPT

    item = {"text": "$C0$% de chance", "source_text": "&a% de chance", "_kind": "lang"}
    prompt = build_translation_prompt("基礎", [item], profile="lang")
    assert PRINTF_FORMAT_POLICY_PROMPT not in prompt


def test_printf_policy_follows_an_explicit_dialect() -> None:
    from translation_tool.core.lm_format_policy import (
        PRINTF_FORMAT_POLICY_PROMPT,
        format_dialect_for_item,
    )

    url = "See https://example.com/my%20file"
    java = {**_lang(url), "_format_dialect": "java"}
    assert PRINTF_FORMAT_POLICY_PROMPT in build_translation_prompt(
        "基礎", [java], profile="lang"
    )
    # 明確方言下手冊範例也交給格式器
    guide = _guide("Use `%s` to print a string.", _format_dialect="java")
    assert PRINTF_FORMAT_POLICY_PROMPT in build_translation_prompt(
        "基礎", [guide], profile="md"
    )
    with pytest.raises(ValueError):
        format_dialect_for_item({"_format_dialect": "strict"})
