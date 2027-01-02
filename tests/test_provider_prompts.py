"""依翻譯服務切換提示詞，以及 Gemini flash-lite 的思考強度與批次大小。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from translation_tool.core import lm_moddb_context
from translation_tool.core import lm_translator_main as main
from translation_tool.core import lm_translator_shared_loop as shared_loop
from translation_tool.core import provider_prompts as prompts
from translation_tool.core.lm_batch_budget import BudgetConfig, estimate_payload_tokens
from translation_tool.core.lm_format_policy import (
    build_translation_payload,
    restore_marker_style,
)
from translation_tool.core.lm_session import (
    TranslationSessionState,
    estimate_conversation_history_tokens,
)
from translation_tool.core.official_locale import build_translation_prompt
from translation_tool.utils.config_schema import get_default

LANG_DEFAULT = get_default("lm_translator.lang_system_prompt")
PATCHOULI_DEFAULT = get_default("lm_translator.patchouli_system_prompt")
LITE = "gemini-3.1-flash-lite"
DETAILED = {"gemini_prompt_strategy": "detailed-v1"}
PROFILES = ("lang", "kubejs", "ftb", "patch")


def _item(text: str, path: str = "item.demo.a", **extra) -> dict:
    return {
        "path": path,
        "text": text,
        "source_text": text,
        "cache_type": "lang",
        **extra,
    }


def _prompt(provider: str, configured: str, items, profile: str = "lang") -> str:
    return prompts.build_batch_prompt(
        configured, items, provider=provider, profile=profile
    )


# --- 提示詞的選擇 ---------------------------------------------------------


@pytest.mark.parametrize("profile", PROFILES)
def test_each_provider_gets_its_own_prompt_while_the_setting_is_a_default(profile):
    gemini = _prompt("gemini", LANG_DEFAULT, [_item("Hi")], profile)
    chatgpt = _prompt("chatgpt", LANG_DEFAULT, [_item("Hi")], profile)

    assert gemini.startswith("你是資深的 Minecraft 模組在地化譯者")
    assert chatgpt.startswith("你把 Minecraft 模組的文字翻譯成繁體中文")
    assert len(chatgpt) < len(gemini)


@pytest.mark.parametrize("provider", ["gemini", "chatgpt"])
@pytest.mark.parametrize("profile", PROFILES)
def test_a_customised_prompt_is_sent_exactly_as_before(provider, profile):
    custom = LANG_DEFAULT + "12. 本整合包的 Core 一律翻成「核心」\n"
    items = [_item("Dark Oak Stairs"), _item("Copper Core", "item.demo.b")]

    assert _prompt(provider, custom, items, profile) == build_translation_prompt(
        custom, items, profile=profile
    )


@pytest.mark.parametrize("provider", ["gemini", "chatgpt"])
def test_markdown_batches_keep_the_shared_prompt(provider):
    items = [_item("# Title", "blocks[0]", cache_type="md")]

    assert _prompt(
        provider, PATCHOULI_DEFAULT, items, "md"
    ) == build_translation_prompt(PATCHOULI_DEFAULT, items, profile="md")


@pytest.mark.parametrize("configured", [LANG_DEFAULT, PATCHOULI_DEFAULT])
def test_current_defaults_are_recognised_whatever_the_line_endings(configured):
    """改了 schema 的預設提示詞，就要把新內容的雜湊加進 ``_SHIPPED_PROMPT_HASHES``。"""
    variants = (configured, configured.replace("\n", " \r\n"), f"\n{configured}\n\n")

    assert all(prompts._is_shipped_prompt(text) for text in variants)
    assert not prompts._is_shipped_prompt("  \n")
    assert not prompts._is_shipped_prompt(configured + "多一條規則")


def test_source_locale_supplement_is_kept_in_dedicated_prompts():
    items = [_item("Escada de Pedra", source_locale="pt_br")]

    for provider in ("gemini", "chatgpt"):
        assert "`pt_br`" in _prompt(provider, LANG_DEFAULT, items)


# --- 術語 -----------------------------------------------------------------


def test_official_terms_are_a_reference_for_gemini_and_mandatory_for_chatgpt():
    items = [_item("Place the Dark Oak Stairs")]

    gemini = _prompt("gemini", LANG_DEFAULT, items)
    chatgpt = _prompt("chatgpt", LANG_DEFAULT, items)

    assert "黑橡木階梯" in gemini and "黑橡木階梯" in chatgpt
    assert "【逐筆必用術語" not in gemini and prompts._TERMS_NOTE in gemini
    assert "【逐筆必用術語" in chatgpt and prompts._TERMS_NOTE not in chatgpt


def test_colour_codes_and_plurals_do_not_hide_official_terms_from_gemini():
    prompt = _prompt("gemini", LANG_DEFAULT, [_item("Bring &6Blaze Rods&r here")])

    assert "Blaze Rod → 烈焰桿" in prompt


def test_reviewed_names_stay_mandatory_for_gemini():
    reviewed = [
        {"en_us": "Copper Sieve", "zh_tw": "銅篩子", "key": "block.demo.copper_sieve"}
    ]
    item = _item(
        "Use the Copper Sieve with Dark Oak Stairs", _reviewed_glossary=reviewed
    )

    terms = prompts.required_terms(item, official_required=False)
    prompt = _prompt("gemini", LANG_DEFAULT, [item])

    assert terms == [("Copper Sieve", "銅篩子")]
    assert "【逐筆必用術語" in prompt and "銅篩子" in prompt


# --- 思考強度與批次上限 ----------------------------------------------------


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("gemini-3.1-flash-lite", "high"),
        ("gemini-3.5-flash-lite-preview", "high"),
        ("models/gemini-3.1-flash-lite", "high"),
        ("gemini-2.5-flash-lite", None),
        ("gemini-3.6-flash", None),
    ],
)
def test_only_gemini_3_flash_lite_gets_a_thinking_level(model, expected):
    assert prompts.gemini_thinking_level(DETAILED, model) == expected


def test_thinking_level_follows_the_setting_and_ignores_invalid_values():
    for value, expected in (
        ("low", "low"),
        ("最高", "high"),
        (None, "high"),
        (3, "high"),
    ):
        cfg = {**DETAILED, "gemini_thinking_level": value}
        assert prompts.gemini_thinking_level(cfg, LITE) == expected


def _lm_cfg(**extra) -> dict:
    return {
        "provider": "gemini",
        "gemini_prompt_strategy": "detailed-v1",
        "chatgpt_prompt_strategy": "compact-v1",
        "models": {LITE: {"enabled": True}},
        "initial_batch_size_lang": 300,
        "initial_batch_size_patchouli": 100,
        "batch_shrink_factor": 0.5,
        "min_batch_size": 50,
        "temperature": 0.8,
        "lang_system_prompt": LANG_DEFAULT,
        "patchouli_system_prompt": PATCHOULI_DEFAULT,
        **extra,
    }


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({}, 40),
        ({"gemini_lite_batch_size": 10}, 10),
        ({"gemini_lite_batch_size": 0}, 300),
        ({"gemini_lite_batch_size": -5}, 40),
        ({"initial_batch_size_lang": 20}, 20),
        ({"provider": "chatgpt"}, 300),
        ({"gemini_prompt_strategy": "current"}, 300),
        ({"models": {LITE: {"enabled": False}}}, 300),
        ({"models": {"gemini-3.6-flash": {"enabled": True}}}, 300),
    ],
)
def test_planner_and_live_batches_use_the_same_cap(monkeypatch, extra, expected):
    lm_cfg = _lm_cfg(**extra)
    monkeypatch.setattr(shared_loop, "load_config", lambda: {"lm_translator": lm_cfg})

    assert shared_loop._get_default_batch_size("lang", None) == expected
    assert main._profile_max_batch_sizes(lm_cfg)["lang"] == expected


@pytest.mark.parametrize(
    ("extra", "cache_type", "sent"),
    [
        ({}, "lang", 2),
        ({"gemini_lite_batch_size": 0}, "lang", 2),
        ({}, "md", 6),
        ({"lang_system_prompt": "自訂"}, "lang", 6),
        ({"lang_system_prompt": "自訂"}, "patchouli", 2),
        ({"gemini_prompt_strategy": "current"}, "lang", 6),
    ],
)
def test_capped_batches_resend_less_history_but_the_session_keeps_it(
    run, monkeypatch, extra, cache_type, sent
):
    run.cfg = _lm_cfg(**extra)
    monkeypatch.setattr(
        lm_moddb_context, "load_config", lambda: {"lm_translator": run.cfg}
    )
    items = [_item("Copper Sieve", mod_id="demo", cache_type=cache_type)]
    lm_moddb_context.attach_moddb_context(items, operation_id="op")
    session = items[0]["_translation_session"]
    old = [
        {"role": role, "text": f"{i}" + "銅篩" * 1000}
        for i in range(3)
        for role in ("user", "model")
    ]
    session.replace(old)
    run.reply = lambda _text, _n: "銅篩"

    run.execute(items)

    assert session.max_history_tokens == 32_000
    assert run.calls[0]["conversation_history"] == old[-sent:]
    assert session.history[:6] == old and len(session.history) == 8


def _history_tokens(run) -> list[float]:
    estimator = BudgetConfig.from_config(run.cfg).token_estimator
    return [
        estimate_conversation_history_tokens(
            call.get("conversation_history") or [], estimator=estimator
        )
        for call in run.calls
    ]


@pytest.mark.parametrize("batch_cap", [40, 0])
@pytest.mark.parametrize("with_session", [True, False])
def test_every_request_stays_within_the_history_limit(run, with_session, batch_cap):
    """一般請求、品質重送、沒有 session 的內層分批都不超過上限；重送不因歷史太長而被略過。

    每批上限設為 0 只解除筆數限制，歷史上限照樣有效。
    """
    run.cfg = _lm_cfg(
        max_input_token_budget=9_000,
        gemini_lite_batch_size=batch_cap,
        initial_batch_size_lang=40,
    )
    text = "Copper Sieve filters gravel and sand quickly near water, part"
    items = [_item(f"{text} {i}", f"item.demo.k{i}") for i in range(120)]
    if with_session:
        session = TranslationSessionState("s")
        items = [{**item, "_translation_session": session} for item in items]
    seen = set()

    def reply(source, _n):
        first = source not in seen
        seen.add(source)
        return source if first else "銅篩會快速篩選水邊的礫石與沙子"

    run.reply = reply
    results, _status = run.execute(items)

    assert len(results) == 120
    tokens = _history_tokens(run)
    assert max(tokens) <= 4_000 and tokens[-1] > 0
    assert len(run.calls) > 3
    assert all(result["text"].startswith("銅篩") for result in results)
    if with_session:
        assert len(session.history) == 2 * len(run.calls)


def test_a_single_turn_over_the_limit_is_not_sent(run):
    session = TranslationSessionState("s")
    session.replace(
        [{"role": role, "text": "銅篩" * 4000} for role in ("user", "model")]
    )
    run.reply = lambda _text, _n: "銅篩"

    run.execute([_item("Copper Sieve", _translation_session=session)])

    assert _history_tokens(run) == [0]
    assert len(session.history) == 4


def test_item_keys_are_counted_in_the_token_estimate():
    lm_cfg = _lm_cfg()
    items = [_item(f"Copper Sieve {i}", "category.demo." + "x" * 100) for i in range(9)]
    estimator = BudgetConfig.from_config(lm_cfg).token_estimator

    context = main._build_batch_prompt_context(items, lm_cfg)
    sent = prompts.add_item_keys(build_translation_payload(items), items)

    assert context.gemini_prompt
    assert context.history_input_tokens + estimate_payload_tokens(
        build_translation_payload(items), estimator=estimator
    ) == pytest.approx(estimate_payload_tokens(sent, estimator=estimator))
    assert context.history_input_tokens > 0


def test_keys_that_were_already_sent_are_not_counted_twice():
    lm_cfg = _lm_cfg()
    items = [
        _item("Lead", f"config.demo.{'x' * 100}.{i}", _kind="lang") for i in range(9)
    ]

    assert all("key" in entry for entry in build_translation_payload(items)["items"])
    context = main._build_batch_prompt_context(items, lm_cfg)
    assert context.history_input_tokens == 0


# --- 從送出到合併的整條流程 -------------------------------------------------


@pytest.fixture
def run(monkeypatch):
    """用假的供應商執行 ``translate_batch_smart``；``reply(原文, 第幾次)`` 決定譯文。"""
    state = SimpleNamespace(calls=[], cfg=_lm_cfg(), reply=lambda text, n: "譯文")
    monkeypatch.setattr(main, "load_config", lambda: {"lm_translator": state.cfg})
    monkeypatch.setattr(
        "translation_tool.core.lm_config_rules._get_all_keys", lambda: ["k"]
    )
    monkeypatch.setattr(main, "interruptible_sleep", lambda *_: None)
    monkeypatch.setattr(
        main, "chatgpt_account_status", lambda: {"active_profile_id": "p1"}
    )

    def fake(*, payload, meta_out=None, **kwargs):
        state.calls.append({"payload": payload, **kwargs})
        if meta_out is not None:
            meta_out.update(finish_reason="STOP")
        n = len(state.calls)
        reply = [
            {"id": entry["id"], "value": state.reply(entry["value"], n)}
            for entry in payload["items"]
        ]
        return state.broken if n in state.broken_calls else json.dumps({"items": reply})

    state.broken, state.broken_calls = "不是 JSON", ()
    monkeypatch.setattr(main, "call_gemini_requests", fake)

    def execute(items):
        return main.translate_batch_smart(items, len(items))

    state.execute = execute
    return state


CHATGPT = {
    "provider": "chatgpt",
    "chatgpt_model": "codex-test",
    "chatgpt_model_profile_id": "p1",
}


def test_gemini_flash_lite_requests(run):
    items = [_item(f"Copper Sieve {i}", f"item.demo.k{i}") for i in range(90)]

    results, status = run.execute(items)

    assert status == "AUTO" and len(results) == 90
    assert [len(call["payload"]["items"]) for call in run.calls] == [40, 40, 10]
    assert {call["reasoning_effort"] for call in run.calls} == {"high"}
    sent = [entry for call in run.calls for entry in call["payload"]["items"]]
    assert [entry["key"] for entry in sent] == [item["path"] for item in items]
    assert all("key" not in result for result in results)


@pytest.mark.parametrize(
    ("extra", "cache_type"),
    [
        ({"lang_system_prompt": "自訂提示詞"}, "lang"),
        ({"lang_system_prompt": " "}, "lang"),
        ({"patchouli_system_prompt": "自訂提示詞"}, "ftbquests"),
        ({}, "md"),
    ],
)
@pytest.mark.parametrize("broken", [(), (1,)])
def test_batches_without_the_dedicated_prompt_behave_as_current(
    run, extra, cache_type, broken
):
    """提示詞、思考強度、切批與失敗縮批都和 ``current`` 相同。"""
    items = [
        _item(f"Copper Sieve {i}", f"k{i}", cache_type=cache_type) for i in range(90)
    ]
    sent = []
    for strategy in ("current", "detailed-v1"):
        run.cfg = _lm_cfg(
            **extra, gemini_prompt_strategy=strategy, initial_batch_size_md=90
        )
        run.calls.clear()
        run.broken_calls = broken
        run.execute([dict(item) for item in items])
        sent.append(
            [
                {
                    key: call.get(key)
                    for key in ("payload", "system_prompt", "reasoning_effort")
                }
                for call in run.calls
            ]
        )
        assert (
            shared_loop.capped_batch_size(
                90, run.cfg, main._detect_batch_profile(items)
            )
            == 90
        )

    assert sent[0] == sent[1] and sent[0][0]["reasoning_effort"] is None


@pytest.mark.parametrize("strategy", ["current", None, "沒有這個版本", 3])
@pytest.mark.parametrize("provider", ["gemini", "chatgpt"])
def test_current_strategy_sends_what_was_sent_before(run, provider, strategy):
    extra = CHATGPT if provider == "chatgpt" else {}
    run.cfg = _lm_cfg(**extra, **{f"{provider}_prompt_strategy": strategy})
    run.reply = lambda _text, _n: "銅篩"
    items = [_item(f"Copper Sieve {i}", f"item.demo.k{i}") for i in range(90)]

    run.execute(items)

    assert len(run.calls) == 1
    call = run.calls[0]
    assert call["system_prompt"] == build_translation_prompt(
        LANG_DEFAULT, items, profile="lang"
    )
    assert all("key" not in entry for entry in call["payload"]["items"])
    assert (call.get("reasoning_effort") is None) or provider == "chatgpt"


@pytest.mark.parametrize(("strategy", "calls"), [("current", 2), ("detailed-v1", 1)])
def test_marker_style_is_only_restored_with_the_dedicated_prompt(run, strategy, calls):
    run.cfg = _lm_cfg(gemini_prompt_strategy=strategy)
    run.reply = lambda _text, n: (
        "保持乾燥！\r\n帶上船。" if n == 1 else r"保持乾燥！\n帶上船。"
    )

    results, _status = run.execute([_item(r"Stay dry!\nBring a boat.")])

    assert len(run.calls) == calls
    assert results[0]["text"] == r"保持乾燥！\n帶上船。"


def test_gemini_uses_the_dedicated_prompt_unless_told_otherwise(run):
    """沒有調過設定的使用者（設定檔沒有這一欄）也要得到品質較好的做法。"""
    assert get_default("lm_translator.gemini_prompt_strategy") == "detailed-v1"
    assert get_default("lm_translator.chatgpt_prompt_strategy") == "current"
    assert prompts.dedicated_provider({"provider": "chatgpt"}) is None
    chosen = {"provider": "gemini", "gemini_prompt_strategy": "current"}
    assert prompts.dedicated_provider(chosen) is None

    run.cfg = _lm_cfg()
    del run.cfg["gemini_prompt_strategy"]
    run.execute([_item(f"Copper Sieve {i}", f"item.demo.k{i}") for i in range(41)])

    assert [len(call["payload"]["items"]) for call in run.calls] == [40, 1]
    assert {call["reasoning_effort"] for call in run.calls} == {"high"}
    assert run.calls[0]["system_prompt"] != LANG_DEFAULT


def test_long_keys_are_trimmed_from_the_front(run):
    run.execute([_item("Copper Sieve", "a/" * 200 + "item.demo.sieve")])

    key = run.calls[0]["payload"]["items"][0]["key"]
    assert len(key) == prompts.GEMINI_KEY_MAX_CHARS and key.endswith("item.demo.sieve")


def test_chatgpt_requests_have_no_gemini_only_settings(run):
    run.cfg = _lm_cfg(**CHATGPT)
    run.reply = lambda _text, _n: "銅篩"

    run.execute([_item(f"Copper Sieve {i}", f"item.demo.k{i}") for i in range(90)])

    assert [len(call["payload"]["items"]) for call in run.calls] == [90]
    assert run.calls[0]["reasoning_effort"] != "high"
    assert all("key" not in entry for entry in run.calls[0]["payload"]["items"])
    assert run.calls[0]["system_prompt"].startswith("你把 Minecraft 模組的文字")


@pytest.mark.parametrize(("extra", "expected"), [({}, 1), (CHATGPT, 2)])
def test_missing_official_term_is_only_resent_for_chatgpt(run, extra, expected):
    run.cfg = _lm_cfg(**extra)
    run.reply = lambda _text, _n: "放置那個東西"

    run.execute([_item("Place the Dark Oak Stairs")])

    assert len(run.calls) == expected


@pytest.mark.parametrize("reviewed_name", ["黑橡木階梯", "深橡木樓梯"])
def test_reviewed_name_is_resent_even_when_it_is_also_an_official_term(
    run, reviewed_name
):
    run.reply = lambda _text, n: "放置那個東西" if n == 1 else f"放置{reviewed_name}"
    entry = {
        "en_us": "Dark Oak Stairs",
        "zh_tw": reviewed_name,
        "key": "item.demo.stairs",
    }

    results, _status = run.execute(
        [_item("Place the Dark Oak Stairs", _reviewed_glossary=[entry])]
    )

    assert len(run.calls) == 2 and results[0]["text"] == f"放置{reviewed_name}"


def test_quality_resend_for_gemini_also_carries_the_key(run):
    run.reply = lambda text, n: text if n == 1 else "銅篩"

    results, _status = run.execute([_item("Copper Sieve", "item.demo.sieve")])

    assert len(run.calls) == 2 and results[0]["text"] == "銅篩"
    assert run.calls[1]["payload"]["items"][0]["key"] == "item.demo.sieve"
    assert run.calls[1]["reasoning_effort"] == "high"


@pytest.mark.parametrize(("cache_type", "sizes"), [("lang", 20), ("ftbquests", 20)])
def test_a_capped_batch_can_still_shrink_after_a_bad_reply(run, cache_type, sizes):
    run.broken_calls = (1,)
    items = [
        _item(f"Copper Sieve {i}", f"item.demo.k{i}", cache_type=cache_type)
        for i in range(40)
    ]

    results, status = run.execute(items)

    assert status == "AUTO"
    assert [len(c["payload"]["items"]) for c in run.calls] == [40, sizes, sizes]
    assert not any(result.get("_untranslated") for result in results)


def test_shrinking_a_capped_batch_always_ends(run):
    run.broken_calls = range(1, 1000)

    results, _status = run.execute(
        [_item(f"Copper Sieve {i}", f"item.demo.k{i}") for i in range(80)]
    )

    assert all(result["_untranslated"] for result in results)
    assert len(run.calls) < 30


def test_uncapped_batches_keep_their_shrink_limits():
    unchanged = (50, main.MIN_LANG_BATCH_SIZE)
    assert main._min_batch_sizes(_lm_cfg(**CHATGPT), "lang") == unchanged
    assert main._min_batch_sizes(_lm_cfg(), "md") == unchanged
    assert main._min_batch_sizes(_lm_cfg(), "lang") == (10, 10)
    assert main._min_batch_sizes(_lm_cfg(gemini_lite_batch_size=2), "lang") == (1, 1)


# --- 還原格式記號 -----------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "translated", "expected"),
    [
        (r"Dry!\n\nBoat.", "乾燥！\n\n船。", r"乾燥！\n\n船。"),
        (r"Dry!\nBoat.", "乾燥！\r\n船。", r"乾燥！\n船。"),
        (r"Dry!\nBoat.", "乾燥！\r船。\n", "乾燥！\r船。\n"),
        (r"Dry!\nBoat.", "乾燥！\r\n", "乾燥！\r\n"),
        ("&aGo&r now", "§a出發§r吧", "&a出發&r吧"),
        # 數量、順序或寫法對不上時不猜
        (r"Dry!\n\nBoat.", "乾燥！\n船。", "乾燥！\n船。"),
        (r"A\nB" + "\nC", "甲\n乙\n丙", "甲\n乙\n丙"),
        ("&aGo&r now", "§r出發§a吧", "§r出發§a吧"),
        ("&aGo §rnow", "§a出發§r吧", "§a出發§r吧"),
        ("&aSee section 2&r", "§a參見 § 2§r", "&a參見 § 2&r"),
        ("Salt & Pepper", "鹽和胡椒", "鹽和胡椒"),
    ],
)
def test_restore_marker_style(source, translated, expected):
    assert restore_marker_style(source, translated) == expected


@pytest.mark.parametrize("provider", ["gemini", "chatgpt"])
def test_dedicated_prompts_show_the_whole_sentence_of_a_component(provider):
    item = {"cache_type": "ftbquests", "_kind": "ftb_quests"}
    path = "root.quests[0].description[0]@json:"
    items = [
        {**item, "path": f"{path}text", "text": "Click "},
        {**item, "path": f"{path}extra[0].text", "text": "here"},
    ]
    assert "Click ｜here" in _prompt(provider, PATCHOULI_DEFAULT, items, "ftb")
    assert "Click ｜here" not in _prompt(provider, PATCHOULI_DEFAULT, items[:1], "ftb")
