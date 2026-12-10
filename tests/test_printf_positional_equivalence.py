"""printf 參數換序的等價判定：合法換序放寬，其他格式差異照常回報。

涵蓋 ``analyze_format_diagnostics``（最終寫入、品質旗標、UI 共用）與
``token_issues_for_kind``／``lm_format_retry.quality_issues``（AI 重試）必須一致。
"""

from __future__ import annotations

import pytest

from translation_tool.core.format_diagnostics import (
    analyze_format_diagnostics,
    printf_arguments,
)
from translation_tool.core.lm_format_retry import quality_issues
from translation_tool.plugins.shared.rich_text_shield import shield_text
from translation_tool.translation_db.models import QualityFilter
from translation_tool.translation_db.quality import (
    matches_quality,
    token_issues_for_kind,
    translation_issues,
)

ACCEPT = [
    ("Crafted %s in %s", "已在 %2$s 內合成 %1$s"),
    ("%2$s / %1$d", "%d / %s"),
    ("%5.2f%% of %s", "%2$s 的 %1$5.2f%%"),
    ("%%s %s", "%%s %1$s"),
    ("%%%s", "%%%1$s"),
    ("%ss", "%s 秒"),
    ("%ss", "%1$s 秒"),
    ("%1$s and %1$s", "%1$s 與 %1$s 與 %1$s"),  # 只有引用次數不同：非阻擋提示
    ("%1$s %1$s", "%1$s"),
    ("$(item)%s$()", "$(item)%1$s$()"),
    # 大寫 conversion 與 %n 依 Java 完整語法解析：編號寫法與位置改變但契約相同
    ("%s %S", "%2$S %1$s"),
    ("%s %n", "%n %1$s"),
    ("%s %<s", "%1$s %1$s"),
]

REJECT = [
    ("%5.2f", "%f"),
    ("%.2f", "%.6f"),
    ("%,d", "%d"),
    ("%05d", "%d"),
    ("%1$-10s", "%1$s"),
    ("%s", "%2$s"),
    ("%s %d", "%2$s %1$d"),
    ("%s %s", "%1$s"),
    ("%s", "%1$s %2$s"),
    ("%%s %s", "%%s %2$s"),
    ("50%% done: %s", "完成 50%：%s"),
    ("%s", "%0$s"),
    ("&a%s&r", "&b%1$s&r"),
    ("§a%s§r", "§b%1$s§r"),
    ("%s {0}", "%1$s"),
    ("%ss", "秒"),
    ("%ss", "%d 秒"),
    ("%ss", "%2$s 秒"),
    ("%ss", "%5s 秒"),
    ("%s %tY", "%tY %1$s"),  # 參數 1 變成日期、參數 2 變成字串
    ("%s %<s", "%<s %1$s"),  # 譯文開頭的 %<s 沒有前一個參數可指
    ("%s", "%" + "9" * 5000 + "$s"),  # 極長編號不得拋出例外
]


@pytest.mark.parametrize(("source", "translated"), ACCEPT)
def test_equivalent_rewrite_passes_every_gate(source, translated):
    kind = "ftbquests" if "&" in source else "lang"
    assert translation_issues(source, translated, kind=kind) == []
    assert token_issues_for_kind(source, translated, kind=kind) == []
    item = {"text": source, "source_text": source, "kind": kind}
    assert quality_issues(item, translated) == []


@pytest.mark.parametrize(("source", "translated"), REJECT)
def test_non_equivalent_rewrite_is_reported_by_every_gate(source, translated):
    kind = "ftbquests" if "&" in source else "lang"
    assert translation_issues(source, translated, kind=kind)
    item = {"text": source, "source_text": source, "kind": kind}
    assert quality_issues(item, translated)


def test_percent_escape_does_not_consume_an_argument_index():
    assert printf_arguments("%%s %s") == {(1, "s"): 1}
    assert printf_arguments("%%%s") == {(1, "s"): 1}
    assert printf_arguments("%%%%") == {}
    # 明確編號不推進順序計數：參數 2、1、2
    assert printf_arguments("%2$s %s %s") == {(2, "s"): 2, (1, "s"): 1}


def test_macro_contents_are_not_printf_arguments():
    assert printf_arguments("$(l:path/%s)text$() %s") == {(1, "s"): 1}


def test_unsupported_or_invalid_formats_are_not_parsed():
    # 完整 Java 語法：大寫、日期時間與相對參照可以解析；%n 不消耗參數
    assert printf_arguments("%S") == {(1, "S"): 1}
    assert printf_arguments("%tY %<tm") == {(1, "tY"): 1, (1, "tm"): 1}
    assert printf_arguments("%s %<s") == {(1, "s"): 2}
    assert printf_arguments("%n") == {}
    # Java 不接受的寫法（沒有前一個參數的相對參照、編號 0、超長編號）不判定
    for text in ("%<s", "%0$s", "%" + "9" * 50 + "$s"):
        assert printf_arguments(text) is None, text
    # 沒有空白旗標形狀的百分比文字不是格式
    assert printf_arguments("100%, 5%!") == {}
    # Java 接受空白旗標（``% d`` 消耗一個參數），「50% de」因此無法可靠判定：不放寬，
    # 但也不產生新的錯誤或疑義（沒有任何可辨識的參數）
    assert printf_arguments("50% de chance, 5% off, 100%") is None
    prose = analyze_format_diagnostics("50% de chance", "50% 機率")
    assert not prose.diagnostics and not prose.advisories


def test_repeat_count_change_is_a_non_blocking_advisory():
    result = analyze_format_diagnostics("%1$s %1$s", "%1$s", kind="lang")
    assert not result.diagnostics
    assert any("引用次數" in note for note in result.advisories)
    assert [item.category for item in result.advisory_items] == ["argument_count"]
    reordered = analyze_format_diagnostics("Crafted %s in %s", "已在 %2$s 內合成 %1$s")
    assert not reordered.diagnostics
    assert [item.category for item in reordered.advisory_items] == ["argument_order"]
    same_order = analyze_format_diagnostics("Crafted %s in %s", "合成 %1$s 於 %2$s")
    assert not same_order.advisories


def test_shielded_retry_path_uses_the_same_rule():
    # 指南段落：數量標記在佔位符空間比對，換序仍須放寬
    item = {
        "text": "Crafted %s in %s",
        "source_text": "Crafted %s in %s",
        "kind": "lang",
    }
    assert quality_issues(item, "已在 %2$s 內合成 %1$s") == []
    assert quality_issues(item, "已在 %2$s 內合成 %2$s")


def test_custom_quality_gate_is_still_honoured():
    item = {
        "text": "Crafted %s in %s",
        "source_text": "Crafted %s in %s",
        "kind": "lang",
        "_quality_gate": lambda _s, _t: ["自訂檢查失敗"],
    }
    assert quality_issues(item, "已在 %2$s 內合成 %1$s") == ["自訂檢查失敗"]


@pytest.mark.parametrize(
    ("source", "translated", "consistent"),
    [(s, t, True) for s, t in ACCEPT] + [(s, t, False) for s, t in REJECT],
)
def test_quality_filter_agrees_with_per_entry_diagnostics(
    source, translated, consistent
):
    kind = "ftbquests" if "&" in source else "lang"
    assert (
        matches_quality(
            source, translated, QualityFilter(status="consistent"), kind=kind
        )
        is consistent
    )
    assert (
        matches_quality(source, translated, QualityFilter(status="mismatch"), kind=kind)
        is not consistent
    )


def test_real_shielded_path_relaxes_rewrite_and_keeps_shield_checks():
    source = "&aMined %s with %s"
    shielded = shield_text(source)
    assert shielded.shields
    item = {
        "path": "quests[0]",
        "text": shielded.clean,
        "source_text": source,
        "_shielded": shielded,
        "kind": "ftbquests",
    }
    rewritten = shielded.clean.replace("Mined %s with %s", "用 %2$s 挖到 %1$s")
    assert rewritten != shielded.clean
    assert quality_issues(item, rewritten) == []
    # 參數契約錯誤仍須觸發重試
    assert quality_issues(item, rewritten.replace("%1$s", "%2$s"))
    # 遮蔽的色碼遺失仍須觸發重試
    assert quality_issues(item, "用 %2$s 挖到 %1$s")


# ---------- codex 審查第一輪的回歸案例 ----------


@pytest.mark.parametrize(
    ("source", "translated"),
    [
        ("%s %s %-<10s", "%2$s %1$s %-<10s"),  # 相對參照 + 旗標：無法可靠解析
        ("% 5d %s", "% 5d %1$s"),  # 空白旗標：參數 1 是 % 5d
        ("%s", "%١$s"),  # 非 ASCII 數字
        ("%s %1$%", "%s"),  # 編號的字面百分號仍須逐一比對
    ],
)
def test_round1_rewrites_that_must_stay_strict(source, translated):
    assert translation_issues(source, translated, kind="lang")
    item = {"text": source, "source_text": source, "kind": "lang"}
    assert quality_issues(item, translated)


def test_round1_same_argument_in_several_formats_is_equivalent():
    source, translated = "%1$d (%05d)", "%1$d (%1$05d)"
    assert translation_issues(source, translated, kind="lang") == []
    item = {"text": source, "source_text": source, "kind": "lang"}
    assert quality_issues(item, translated) == []


def test_round1_long_zero_run_is_linear():
    import time

    from translation_tool.core.format_tokens import format_tokens

    text = "%" + "0" * 20000 + "q"
    start = time.perf_counter()
    format_tokens(text)
    printf_arguments(text)
    assert time.perf_counter() - start < 0.5
