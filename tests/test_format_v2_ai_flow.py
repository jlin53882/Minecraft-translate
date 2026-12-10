"""AI 翻譯流程與格式驗證（模擬 provider，不呼叫真實 API）。

printf 參數不在送出前遮蔽：模型看到原樣的 ``%s``／``%1$s``，回應後由共用的品質檢查
（``lm_format_retry.quality_issues``，最後一關是 ``translation_issues``）判斷。這裡驗證：

- 合法換序、同一參數重複引用、局部不確定（「50% de」）只是提示，不耗用 AI 重試；
- 型別錯置、刪掉完整 Java 語法的參數（``%S``）、自訂關卡的問題會帶著 format_issues 重試；
- 指南保護標記被刪掉或換成不存在的標記時重試，重試仍錯就不採用。

取消與快取層的保護標記檢查由 ``test_lm_same_source_retry``、``test_cancellation``、
``test_translate_flow_fixes`` 涵蓋。
"""

from __future__ import annotations

import pytest

from tests.test_lm_same_source_retry import (  # noqa: F401  (configure_batch 是 fixture)
    _item,
    _reply,
    _run_with_api,
    configure_batch,
)
from translation_tool.plugins.shared.rich_text_shield import shield_text


def _single(monkeypatch, source, replies, **extra):
    item = _item(source, 0, **extra)
    return item, *_run_with_api(
        monkeypatch,
        [item],
        [lambda call, text=text: _reply(call, {source: text}) for text in replies],
    )


@pytest.mark.parametrize(
    ("source", "translated"),
    [
        ("Hello %s", "你好 %s"),
        ("Crafted %s in %s", "已在 %2$s 內合成 %1$s"),  # 合法換序
        ("%1$s %2$s %1$s", "%2$s %1$s"),  # 次數與順序提示，不是錯誤
        ("%s %<s", "%1$s %1$s"),  # 相對參照
        ("Value %S at %tY", "%2$tY 年的數值 %1$S"),  # 完整 Java 語法
        ("50% de chance: %s", "50% 機率：%1$s"),  # 局部不確定，只提示
    ],
)
def test_advisory_only_results_use_one_request(
    monkeypatch,
    configure_batch,  # noqa: F811
    source,
    translated,
):
    configure_batch(retry=False)
    item, result, status, calls = _single(monkeypatch, source, [translated])
    assert status == "AUTO"
    assert len(calls) == 1, "非阻擋提示不能耗用 AI 重試"
    assert result == [{**item, "text": translated}]


@pytest.mark.parametrize(
    ("source", "broken", "fixed"),
    [
        ("%s %d", "%d %s", "%2$d %1$s"),  # 型別錯置（token 數量相同）
        ("Value %S", "數值", "數值 %S"),  # 刪掉完整 Java 語法的參數
        ("a%n b", "甲 乙", "甲%n 乙"),  # 刪掉不消耗參數的換行
        ("%s and %<d", "%1$s 與 %1$s", "%1$s 與 %1$d"),  # 相對參照的型別
    ],
)
def test_hard_format_errors_are_retried_with_issues(
    monkeypatch,
    configure_batch,  # noqa: F811
    source,
    broken,
    fixed,
):
    configure_batch(retry=False)
    item, result, status, calls = _single(monkeypatch, source, [broken, fixed])
    assert status == "AUTO"
    assert len(calls) == 2
    assert calls[1]["payload"]["items"][0]["format_issues"]
    assert result == [{**item, "text": fixed}]


def test_hard_error_that_remains_after_retry_is_not_accepted(
    monkeypatch,
    configure_batch,  # noqa: F811
):
    configure_batch(retry=False)
    item, result, _status, calls = _single(monkeypatch, "%s %d", ["%d %s", "%d 與 %s"])
    assert len(calls) == 2
    assert result == [{**item, "text": "%d %s"}]  # 保留第一次的結果，由人工校對


def test_custom_quality_gate_triggers_retry(monkeypatch, configure_batch):  # noqa: F811
    configure_batch(retry=False)

    def gate(_source, translated):
        return [] if "合成" in translated else ["自訂檢查：缺少「合成」"]

    _, result, _status, calls = _single(
        monkeypatch,
        "Crafted %s",
        ["製作了 %s", "合成了 %s"],
        _quality_gate=gate,
    )
    assert len(calls) == 2
    assert calls[1]["payload"]["items"][0]["format_issues"]
    assert result[0]["text"] == "合成了 %s"


def _shielded_item(source):
    shielded = shield_text(source)
    assert shielded.shields, "測試文字必須含保護標記"
    item = _item(shielded.clean, 0, source_text=source, _shielded=shielded)
    return shielded, item


@pytest.mark.parametrize("damage", ["missing", "unknown"])
def test_guide_shield_damage_is_retried_and_never_accepted(
    monkeypatch,
    configure_batch,  # noqa: F811
    damage,
):
    configure_batch(retry=False)
    shielded, item = _shielded_item("&aUse #minecraft:stone with %s")
    marker = shielded.shields[0].placeholder
    if damage == "missing":
        broken = shielded.clean.replace(marker, "")
    else:
        broken = shielded.clean.replace(marker, "$P999$")
    result, _status, calls = _run_with_api(
        monkeypatch,
        [item],
        [
            lambda call: _reply(call, {shielded.clean: broken}),
            lambda call: _reply(call, {shielded.clean: broken}),
        ],
    )
    assert len(calls) == 2
    assert calls[1]["payload"]["items"][0]["format_issues"]
    assert any(
        "保護格式" in issue
        for issue in calls[1]["payload"]["items"][0]["format_issues"]
    )
    # 重試仍錯：保留第一次的回應，由共用的快取閘門拒絕寫入（test_translate_flow_fixes）
    assert result[0]["text"] == broken


def test_shield_context_does_not_turn_prose_percent_into_retry():
    # 遮蔽把 ``&a% d`` 變成 ``$C0$% d``：原文空間的 ``% d`` 是可能的一般文字（不阻擋），
    # 重試判定必須與還原後的最終把關一致，不能因遮蔽多消耗一次重試
    from translation_tool.core.lm_format_retry import quality_issues
    from translation_tool.translation_db.quality import translation_issues

    source = "&a% d"
    shielded = shield_text(source)
    assert shielded.shields
    item = _item(shielded.clean, 0, source_text=source, _shielded=shielded)
    item["kind"] = "ftb_quests"
    candidate = shielded.clean.replace("% d", "")
    restored = "&a"
    assert translation_issues(source, restored, kind="ftb_quests") == []
    assert quality_issues(item, candidate) == []
    # 保護標記遺失時仍在遮蔽空間判定並重試
    assert quality_issues(item, "") != []


def test_printf_policy_and_retry_guidance_reach_the_model(
    monkeypatch,
    configure_batch,  # noqa: F811
):
    # 第一次請求就說明參數契約；重試時另外說明如何依「參數 N 的 …」以明確編號修正
    from translation_tool.core.lm_format_policy import PRINTF_FORMAT_POLICY_PROMPT

    configure_batch(retry=False)
    _first, _result, _status, calls = _single(
        monkeypatch, "%s %d", ["%d %s", "%2$d %1$s"]
    )
    assert len(calls) == 2
    assert PRINTF_FORMAT_POLICY_PROMPT in calls[0]["system_prompt"]
    assert PRINTF_FORMAT_POLICY_PROMPT in calls[1]["system_prompt"]
    assert "「參數 2 的 %d」" in calls[1]["system_prompt"]
    assert "「參數 2 的 %d」" not in calls[0]["system_prompt"]
    issues = calls[1]["payload"]["items"][0]["format_issues"]
    assert any("參數 1 的 %s" in issue for issue in issues)
