"""printf 參數契約的主動檢查與診斷分級。

- token 數量完全相同、參數編號或型別卻對不上（``%s %d`` → ``%d %s``）仍是硬錯誤。
- 契約相同時：引用次數變動是「參數引用次數變動」提示，實際引用順序改變是「參數順序調換」
  提示；兩者都不阻擋、不觸發 AI 重試，但不會靜默消失。
- 最終寫入檢查、AI 重試、品質篩選共用同一判定。
"""

from __future__ import annotations

import pytest

from translation_tool.core.format_diagnostics import (
    analyze_format_diagnostics,
    relaxed_positional_identifiers,
)
from translation_tool.core.lm_format_retry import quality_issues
from translation_tool.core.printf_contract import (
    compare_printf_contract,
    default_sample_value,
    parse_printf,
    simulate_printf,
)
from translation_tool.translation_db import quality_flags
from translation_tool.translation_db.quality import (
    format_flag_statuses,
    token_issues_for_kind,
    translation_issues,
)

ADVANCED_SOURCE = (
    "%5.2f%% de chance de um %s extra por grau abaixo de %d°C "
    "(limite do multiplicador: x%5.2f)"
)
ADVANCED_TARGET = (
    "溫度低於 %3$d°C 時，每低一度就有 %1$5.2f%% 的機率額外獲得一個 %2$s"
    "（倍率上限：x%4$5.2f）"
)

# (原文, 譯文, 預期)：hard = 硬錯誤；否則為非阻擋提示類別的集合
MATRIX = [
    ("%s %d", "%d %s", "hard"),  # token 數量相同仍要抓到
    ("%s %d", "%2$d %1$s", {"argument_order"}),
    ("%1$s %2$s", "%2$s %1$s", {"argument_order"}),
    ("%1$s %2$s", "%s %s", set()),
    ("%2$s / %1$d", "%d / %s", {"argument_order"}),
    ("%1$s %2$d", "%1$d %2$s", "hard"),
    ("%s %s", "%1$s %1$s", "hard"),
    ("%1$s and %1$s", "%1$s 與 %1$s 與 %1$s", {"argument_count"}),
    ("%1$s %1$s", "%1$s", {"argument_count"}),
    ("%1$5.2f %1$5.2f", "%1$5.2f", {"argument_count"}),
    ("%1$5.2f", "%1$5.2f %1$5.3f", "hard"),  # 新增不同格式描述，不是純次數變更
    ("%%s %s", "%% %s %s", "hard"),
    ("%%s %s", "%%s %1$s", set()),
    ("%%s %s", "%%s %2$s", "hard"),
    ("%%%s", "%%%1$s", set()),
    ("50%% %s", "50% %1$s", "hard"),  # 字面百分號缺少
    ("%5.2f", "%1$5.2f", set()),
    ("%5.2f %s %d %5.2f", "%3$d %1$5.2f %2$s %4$5.2f", {"argument_order"}),
    ("%5.2f", "%5.3f", "hard"),
    ("%5.2f", "%2$5.2f", "hard"),
    ("值 %5.2f", "數值", "hard"),
    ("% d", "%d", "hard"),  # Java 空白旗標：原文無法可靠解析，維持逐一比對
    ("hi % s", "你好 %s", "hard"),  # 不擅自當成等價
    ("%ss", "%1$s 秒", set()),
    ("%1$d (%05d)", "%1$d (%1$05d)", set()),  # 同一參數以兩種格式顯示
    (ADVANCED_SOURCE, ADVANCED_TARGET, {"argument_order"}),
    (ADVANCED_SOURCE, ADVANCED_TARGET.replace("%1$5.2f", ""), "hard"),
    (ADVANCED_SOURCE, ADVANCED_TARGET.replace("%1$5.2f", "%1$5.1f"), "hard"),
    (
        ADVANCED_SOURCE,
        ADVANCED_TARGET.replace("%3$d", "%2$d").replace("%2$s", "%3$s"),
        "hard",
    ),
    # codex 審查第二輪
    ("% d / %s", "% d / %1$s", "hard"),  # 不帶寬度的空白旗標也會消耗參數
    ("%s [%5%]", "%1$s", "hard"),  # 帶寬度的字面百分號
]


def _item(source: str) -> dict:
    return {"text": source, "source_text": source, "kind": "lang"}


@pytest.mark.parametrize(("source", "translated", "expected"), MATRIX)
def test_matrix_final_gate_and_retry_agree(source, translated, expected):
    result = analyze_format_diagnostics(source, translated, kind="lang")
    final = translation_issues(source, translated, kind="lang")
    retry = token_issues_for_kind(source, translated, kind="lang")
    retry_item = quality_issues(_item(source), translated)
    if expected == "hard":
        assert result.has_issues and final and retry and retry_item
        return
    assert not result.has_issues
    assert final == [] and retry == [] and retry_item == []
    printf_categories = {
        item.category
        for item in result.advisory_items
        if item.category in {"argument_count", "argument_order"}
    }
    assert printf_categories == expected


def test_same_token_counts_still_report_located_type_swap():
    result = analyze_format_diagnostics("%s %d", "%d %s", kind="lang")
    assert result.source_counts == result.target_counts  # raw token 完全相同
    by_direction = {
        (item.direction, item.identifier): item for item in result.diagnostics
    }
    missing = by_direction[("missing", "%1$s")]
    assert missing.category == "placeholder"
    assert [(s.token, s.start) for s in missing.source_occurrences] == [("%s", 0)]
    extra = by_direction[("extra", "%1$d")]
    assert [(s.token, s.start) for s in extra.target_occurrences] == [("%d", 0)]
    assert "參數 1 的 %s" in missing.legacy_message


def test_count_change_and_order_change_are_reported_together():
    # 次數變動時改比較共同格式描述第一次出現的順序：參數 2 移到參數 1 前面，兩種提示同時成立
    contract = compare_printf_contract("%1$s %2$s %1$s", "%2$s %1$s")
    assert contract.count_changes and contract.reordered


def test_plain_percent_text_is_not_a_false_positive():
    for source, translated in [
        ("50% de chance", "50% 機率"),
        ("5% off", "九五折"),
        ("100%", "100%"),
        ("80%-complete", "完成 80%"),  # ``-`` 沒有寬度，不是 ``%-c``
    ]:
        result = analyze_format_diagnostics(source, translated, kind="lang")
        assert not result.has_issues, source
        assert not result.advisories, source


def test_uncertain_format_is_flagged_without_new_hard_error():
    # 「50% de」可能是 Java 的 % d：後面的 %s 編號是候選 {1, 2}，無法證明等價也無法證明錯誤
    result = analyze_format_diagnostics(
        "50% de chance: %s", "50% 機率：%s", kind="lang"
    )
    assert not result.has_issues
    assert [item.category for item in result.advisory_items] == ["format_uncertain"]


def test_many_ambiguous_items_stop_widening_and_proving():
    # 超過上限的模糊寫法不再擴大候選範圍：成本維持線性，也不做「不存在」的證明（只提示）
    from translation_tool.core.printf_contract import MAX_AMBIGUOUS

    source = "5% d " * (MAX_AMBIGUOUS + 4) + "%s"
    parsed = parse_printf(source)
    assert parsed.saturated
    assert len(parsed.references[-1].candidates) == MAX_AMBIGUOUS + 1
    # 每個「% d」都是參數時 %s 是第 MAX_AMBIGUOUS + 5 個參數：候選被截斷，不能據此判定譯文多出參數
    last = MAX_AMBIGUOUS + 5
    result = analyze_format_diagnostics(source, source[:-2] + f"%{last}$s", kind="lang")
    assert not result.has_issues
    assert result.has_advisory("format_uncertain")
    # 未達上限時仍可證明：%s 的候選是 1..MAX_AMBIGUOUS+1，%99$s 不在其中
    small = "5% d " * MAX_AMBIGUOUS + "%s"
    assert not parse_printf(small).saturated
    assert analyze_format_diagnostics(
        small, small[:-2] + "%99$s", kind="lang"
    ).has_issues


def test_saturated_side_still_compares_exact_references():
    # 模糊寫法超過上限後，編號確定的引用仍逐一比較；只有候選被截斷的引用改比格式描述
    from translation_tool.core.printf_contract import MAX_AMBIGUOUS

    prose = "50% de " * (MAX_AMBIGUOUS + 1)
    result = analyze_format_diagnostics(prose + "%1$s", prose + "%2$s", kind="lang")
    assert result.has_issues
    assert {item.identifier for item in result.diagnostics} >= {"%1$s", "%2$s"}
    # 候選被截斷的 %s 對到沒有出現過的格式描述：任何解讀下都不存在
    source = "5% d " * (MAX_AMBIGUOUS + 4) + "%s"
    mutated = source[:-2] + f"%{MAX_AMBIGUOUS + 5}$x"
    assert analyze_format_diagnostics(source, mutated, kind="lang").has_issues
    # 候選被截斷、但另一側有同樣格式描述的引用：可能對應，不能報錯
    kept = source[:-2] + f"%{MAX_AMBIGUOUS + 5}$s"
    assert not analyze_format_diagnostics(source, kept, kind="lang").has_issues
    assert not analyze_format_diagnostics(kept, source, kind="lang").has_issues
    # 只有一側超過上限：截斷的 %s 對另一側任何 %…s 都可能對應
    for target in ("%s", f"%{MAX_AMBIGUOUS + 9}$s", "x %3$s"):
        assert not analyze_format_diagnostics(source, target, kind="lang").has_issues


def test_saturated_exact_references_stay_linear():
    # 模糊寫法超過上限後，每個編號確定的引用都要比對：另一側的集合只建一次
    from translation_tool.core.printf_contract import MAX_AMBIGUOUS

    prose = "50% de " * (MAX_AMBIGUOUS + 1)
    text = prose + " ".join(f"%{i}$s" for i in range(1, 2401))
    assert not analyze_format_diagnostics(text, text, kind="lang").has_issues
    assert _best_elapsed(text, text, "lang") < 0.3


def test_scan_cache_is_bounded_by_estimated_size():
    # 快取以筆數與估計記憶體為上限：大量不同的高密度文字不會全部留在快取
    from translation_tool.core import format_tokens

    format_tokens.scan_text.cache_clear()
    for number in range(500):
        format_tokens.scan_text(f"{number} " + "%s " * 600)
    entries, used = format_tokens._SCAN_CACHE.stats()
    assert used <= format_tokens._SCAN_CACHE_BYTES
    assert entries < 500
    # 相同文字仍沿用快取
    text = "Mined %s"
    assert format_tokens.scan_text(text) is format_tokens.scan_text(text)
    format_tokens.scan_text.cache_clear()
    assert format_tokens._SCAN_CACHE.stats() == (0, 0)


def _best_elapsed(source: str, target: str, kind: str) -> float:
    """三次中最快的一次（避開長時間執行後的 GC 停頓；平方級的實作每次都要數秒）。"""
    import time

    from translation_tool.core import format_tokens

    best = float("inf")
    for _ in range(3):
        format_tokens.scan_text.cache_clear()
        start = time.perf_counter()
        analyze_format_diagnostics(source, target, kind=kind)
        best = min(best, time.perf_counter() - start)
    return best


def test_long_inputs_stay_linear():
    for text in (
        "%" + "0" * 20000 + "q",
        "%-" + "0" * 20000 + "q",
        "% " + "0" * 20000 + "q",
        "%1$" + " " * 20000 + "q",
        "%s " * 5000,
    ):
        assert _best_elapsed(text, text[::-1], "lang") < 0.5, text[:10]
    # 沒有閉合的連結目標與巨集：每個開頭都重新掃描到結尾時是平方級
    for text, kind in (
        ("](" * 20000 + " %s", "guide"),
        (" $(" * 20000 + " %s", "patchouli"),
        ("```x\n\n" * 5000, "guide"),  # 每段都是沒有結尾的圍欄開頭
    ):
        assert _best_elapsed(text, text, kind) < 0.5, (text[:10], kind)


# ---------- 模擬預覽 ----------


def test_simulate_uses_same_value_per_argument_on_both_sides():
    values = {1: "物品 A", 2: "工作站 B"}
    source = "Crafted %s in %s"
    target = "已在 %2$s 內合成 %1$s"
    assert simulate_printf(source, parse_printf(source), values).text == (
        "Crafted 物品 A in 工作站 B"
    )
    assert simulate_printf(target, parse_printf(target), values).text == (
        "已在 工作站 B 內合成 物品 A"
    )


def test_simulate_formats_supported_specs():
    text = "%5.2f|%03d|%+d|%,d|%1$-10s|%.2f|%%|%5%"
    preview = simulate_printf(text, parse_printf(text), {1: 12.345})
    assert preview.text == "12.35|042|+42|42|12.345    |12.34|%|    %"


def test_simulate_refuses_unparseable_text():
    preview = simulate_printf("%S %s", parse_printf("%S %s"), {})
    assert preview.text is None and preview.reason


# ---------- codex 審查第三輪 ----------


@pytest.mark.parametrize(
    ("source", "translated"),
    [
        ("%١$s", "文字"),  # 非 ASCII 數字編號仍逐一比對
        ("50%١$% off", "九五折"),
    ],
)
def test_round3_opaque_numbered_tokens_stay_protected(source, translated):
    assert translation_issues(source, translated, kind="lang")
    assert token_issues_for_kind(source, translated, kind="lang")


def test_round3_relative_reference_without_previous_is_a_source_warning():
    # Java 對開頭的 %<s 拋 MissingFormatArgumentException：原樣保留只提示，不要求修正原文
    result = analyze_format_diagnostics("%<s", "%<s", kind="lang")
    assert not result.has_issues
    assert [item.category for item in result.advisory_items] == ["format_uncertain"]


@pytest.mark.parametrize("text", ["%S", "Line%nBreak", "%tY"])
def test_round3_full_java_syntax_is_parsed_and_protected(text):
    # 大寫 conversion、%n 與日期時間依 Java Formatter 完整解析：原樣保留沒有疑義，刪掉是硬錯誤
    result = analyze_format_diagnostics(text, text, kind="lang")
    assert not result.has_issues and not result.advisory_items
    assert analyze_format_diagnostics(text, "文字", kind="lang").has_issues


def test_round3_preview_bounds_width_and_precision():
    for text in ("%999999s", "%.999999f", "%999999%", "%-999999%"):
        preview = simulate_printf(text, parse_printf(text), {})
        assert preview.text is None, text


# ---------- codex 審查第四輪 ----------


def test_round4_swapped_types_in_long_text_stay_linear():
    import time

    source, translated = "%s %d " * 2500, "%d %s " * 2500
    start = time.perf_counter()
    result = analyze_format_diagnostics(source, translated, kind="lang")
    assert result.has_issues
    assert time.perf_counter() - start < 1.0


def test_round4_overflowing_preview_value_is_reported_not_raised():
    preview = simulate_printf("%d", parse_printf("%d"), {1: float("inf")})
    assert preview.text is None


@pytest.mark.parametrize("text", ["Mode: %o", "Hash %h", "%B"])
def test_round4_standalone_java_conversions_are_parsed(text):
    result = analyze_format_diagnostics(text, text, kind="lang")
    assert not result.advisory_items and not result.has_issues
    assert analyze_format_diagnostics(text, "文字", kind="lang").has_issues


@pytest.mark.parametrize("text", ["5% off", "50% de chance", "100%"])
def test_round4_percent_prose_has_no_advisory(text):
    assert not analyze_format_diagnostics(text, text, kind="lang").advisory_items


@pytest.mark.parametrize(
    "text", ["50%HP", "w/N%C3%ADvel", "%COST%: Awakening", "50%of max"]
)
def test_round4_letters_after_percent_in_prose_are_not_conversions(text):
    assert not analyze_format_diagnostics(text, text, kind="lang").advisory_items


# ---------- codex 審查第五輪 ----------


@pytest.mark.parametrize("translated", ["10%–20%", "10% - 20%", "10%～20%"])
def test_round5_percentage_ranges_are_not_tokens(translated):
    assert not translation_issues("10%-20%", translated, kind="lang")
    assert not token_issues_for_kind("10%-20%", translated, kind="lang")


def test_round5_width_literal_percent_still_protected():
    assert translation_issues("Speed: %5%", "速度：", kind="lang")


@pytest.mark.parametrize("digits", ["9" * 5000, "1" * 5])
def test_round5_huge_preview_dimensions_are_rejected(digits):
    for text in (f"%{digits}s", f"%.{digits}f", f"%{digits}%"):
        if not parse_printf(text).reliable:
            continue
        assert simulate_printf(text, parse_printf(text), {}).text is None


def test_round5_char_conversion_uses_code_points():
    text = "%1$d / %1$c"
    assert simulate_printf(text, parse_printf(text), {1: 65}).text == "65 / A"
    assert simulate_printf("%c", parse_printf("%c"), {1: "AB"}).text is None


# ---------- codex 審查第六輪 ----------


def test_round6_indexed_width_percent_after_digit_is_protected():
    assert translation_issues("%s: 50%1$5%", "%1$s: 50", kind="lang")
    assert token_issues_for_kind("%s: 50%1$5%", "%1$s: 50", kind="lang")


def test_round6_url_percent_escapes_are_not_arguments():
    url = "https://example.org/mod%20files"
    source = f"Download %s from {url}"
    translated = f"從 {url} 下載 %1$s"
    assert not translation_issues(source, translated, kind="lang")
    assert not token_issues_for_kind(source, translated, kind="lang")
    result = analyze_format_diagnostics(source, translated, kind="lang")
    assert result.printf_contract.status == "equivalent"
    # 網址外的 %20f 仍是格式符號
    assert parse_printf("Value: %20f").references


def test_round6_boolean_preview_follows_java():
    text = "%1$d %1$b"
    assert simulate_printf(text, parse_printf(text), {1: 0}).text == "0 true"
    assert simulate_printf("%b", parse_printf("%b"), {1: False}).text == "false"


def test_round6_g_conversion_is_not_simulated():
    assert simulate_printf("%.4g", parse_printf("%.4g"), {1: 12.0}).text is None


def test_round6_references_grouped_by_index():
    parsed = parse_printf("%s %d %1$s")
    assert [item.token for item in parsed.by_index[1]] == ["%s", "%1$s"]
    assert [item.token for item in parsed.by_index[2]] == ["%d"]


# ---------- codex 審查第七輪 ----------


@pytest.mark.parametrize(
    ("source", "translated"),
    [
        ("Open https://example.org/%10$s", "開啟 https://example.org/"),
        ("Open https://example.org/%%20files", "開啟 https://example.org/20files"),
    ],
)
def test_round7_format_tokens_inside_urls_stay_protected(source, translated):
    assert translation_issues(source, translated, kind="lang")
    assert token_issues_for_kind(source, translated, kind="lang")


@pytest.mark.parametrize("text", ["Value: [% 5d]", "Ratio: % .2f%%"])
def test_round7_unmistakable_space_flag_is_a_protected_argument(text):
    # 帶寬度或精度、後面不接英數字的空白旗標不可能是一般文字：是參數，刪掉是硬錯誤
    result = analyze_format_diagnostics(text, text, kind="lang")
    assert not result.advisory_items and not result.has_issues
    assert parse_printf(text).references[0].spec.startswith(" ")
    assert analyze_format_diagnostics(text, "數值", kind="lang").has_issues


@pytest.mark.parametrize("text", ["50% de chance", "50% e 30%"])
def test_round7_space_after_percent_in_prose_has_no_advisory(text):
    assert not analyze_format_diagnostics(text, text, kind="lang").advisory_items


@pytest.mark.parametrize(
    ("text", "value", "expected"),
    [
        ("[%6.2b]", True, "[    tr]"),
        ("%.0f", 12.5, "13"),
        ("%.1f", 1.25, "1.3"),
        ("%x", -42, "ffffffd6"),
        ("%X", -(2**40), "FFFFFF0000000000"),
        ("%.2e", 12.34, "1.23e+01"),
        ("%.2E", 0.0, "0.00E+00"),
        ("%0,10d", 1234, "000001,234"),
        ("%+d", 5, "+5"),
        ("%-6d|", 42, "42    |"),
        ("%s", True, "true"),
    ],
)
def test_round7_preview_matches_java_formatter(text, value, expected):
    assert simulate_printf(text, parse_printf(text), {1: value}).text == expected


@pytest.mark.parametrize("text", ["%+x", "%,x", "%,e"])
def test_round7_flags_java_rejects_are_not_simulated(text):
    assert simulate_printf(text, parse_printf(text), {1: 5}).text is None


# ---------- codex 審查第八輪 ----------


def test_round8_type_swap_reported_next_to_unrelated_missing_token():
    from translation_tool.translation_db.quality import format_quality_comparison

    source = "%s %d %3$f"
    before, after, deltas = format_quality_comparison(
        source, "%s %d", "%d %s", kind="lang"
    )
    assert len(after) > len(before)
    assert deltas


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://example.org/%5%%20files", ["%5%"]),
        ("https://example.org/%25%20files", []),
        ("https://example.org/%%20files", ["%%"]),
        ("https://example.org/%10$s", ["%10$s"]),
    ],
)
def test_round8_url_escapes_after_complete_format_tokens(url, expected):
    from translation_tool.core.format_tokens import format_token_spans

    assert [token for token, _s, _e in format_token_spans(url)] == expected


def test_round8_url_text_edit_after_width_percent_passes():
    source = "See https://example.org/%5%%20files"
    translated = "參見 https://example.org/%5%%20resources"
    assert not translation_issues(source, translated, kind="lang")


@pytest.mark.parametrize(
    ("text", "value"),
    [("%d", 12.34), ("%d", "42"), ("%f", 42), ("%c", 65.0)],
)
def test_round8_incompatible_sample_types_are_not_coerced(text, value):
    assert simulate_printf(text, parse_printf(text), {1: value}).text is None


def test_round8_default_sample_fits_every_reference():
    for text in ("%1$s (%1$d)", "%1$d (%1$s)"):
        assert simulate_printf(text, parse_printf(text), {}).text in ("42 (42)",)
    assert default_sample_value({"s", "d"}, 1) == 42
    assert default_sample_value("s", 2) == "參數 2"


@pytest.mark.parametrize("text", ["%.2d", "%+s", "%0s", "%-+-5d", "%,x", "%,e", "%05c"])
def test_round8_java_rejected_flag_combinations_are_not_simulated(text):
    preview = simulate_printf(text, parse_printf(text), {})
    assert preview.text is None or not parse_printf(text).references


# ---------- codex 審查第九輪 ----------


@pytest.mark.parametrize(
    ("source", "translated"),
    [
        ("Gain 50%(base chance)", "獲得 50% (基礎機率)"),
        ("Bonus 10%+speed", "加成 10% +速度"),
    ],
)
def test_round9_java_rejected_flag_patterns_are_plain_text(source, translated):
    assert not translation_issues(source, translated, kind="lang")
    assert not token_issues_for_kind(source, translated, kind="lang")


@pytest.mark.parametrize(
    "token", ["%(d", "%,d", "%+.2f", "%#x", "%05d", "%-5s", "%(,.2f"]
)
def test_round9_java_accepted_flags_stay_protected(token):
    assert translation_issues(f"Value {token}", "數值", kind="lang")


@pytest.mark.parametrize("token", ["%(b", "%+s", "%,x", "%0d", "%-05d", "%.2d", "%,e"])
def test_round9_java_rejected_flags_are_not_tokens(token):
    from translation_tool.core.format_tokens import format_token_spans

    assert not [t for t, _s, _e in format_token_spans(token) if t.startswith("%")]


def test_round9_url_multi_digit_literal_percent_is_protected():
    from translation_tool.core.format_tokens import format_token_spans

    assert [
        t for t, _s, _e in format_token_spans("https://example.org/%10%/guide")
    ] == ["%10%"]
    assert not format_token_spans("https://example.org/%25%20files")
    assert translation_issues(
        "See https://example.org/%10%/guide",
        "參見 https://example.org/guide",
        kind="lang",
    )


# ---------- codex 審查第十輪 ----------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://example.org/%20%1$s", ["%1$s"]),
        ("https://example.org/%1$5%%20files", ["%1$5%"]),
        ("https://example.org/%10%/guide", ["%10%"]),
        ("https://example.org/%10%", ["%10%"]),
        ("https://example.org/%25%20files", []),
        ("https://example.org/%5%%20files", ["%5%"]),
    ],
)
def test_round10_url_boundaries_use_complete_tokens(url, expected):
    from translation_tool.core.format_tokens import format_token_spans

    assert [t for t, _s, _e in format_token_spans(url)] == expected


def test_round10_dropped_placeholder_after_url_escape_is_reported():
    source = "Open https://example.org/%20%1$s"
    assert translation_issues(source, "開啟 https://example.org/%20", kind="lang")


def test_round10_non_ascii_width_is_unparseable():
    # 「%1$」後面不是合法的描述：譯文新增 Java 不接受的格式寫法，是硬錯誤並附提示
    result = analyze_format_diagnostics("%s", "%1$s %1$\u0661d", kind="lang")
    assert result.has_issues
    assert "%1$" in {item.identifier for item in result.diagnostics}
    assert result.has_advisory("format_uncertain")


# ---- 第 11 輪：百分比文字、落單尖括號、手冊範例文字 ----------------------------------
def _issues(source: str, translated: str, kind: str = "lang") -> list[str]:
    result = analyze_format_diagnostics(source, translated, kind=kind)
    return [item.identifier for item in result.diagnostics]


def test_flagged_spec_after_a_number_is_percentage_prose():
    from translation_tool.core.format_tokens import format_token_spans

    assert _issues("100%+damage", "100% bonus damage") == []
    assert format_token_spans("100%+damage") == ()
    assert format_token_spans("x 50%,dmg") == ()
    # 不接在數字後、或帶編號時照常是參數
    assert _issues("Bonus %+d", "加成")
    assert _issues("Bonus 5%1$+d", "加成")


def test_unpaired_bracket_in_command_usage_is_reported():
    assert _issues("/foo <label>", "/foo <<label_localized>", "kubejs_lang")
    assert _issues("/foo <label>", "/foo <標籤>>", "kubejs_lang")
    assert _issues("/foo <label>", "/foo <標籤>", "kubejs_lang") == []
    # 原文本來就有的落單括號（``->``）保留時照常通過
    assert _issues("/foo <label> -> b", "/foo <標籤> -> 乙", "kubejs_lang") == []


def test_guide_inline_code_and_link_targets_are_not_argument_references():
    source = "Use `%s` for text and `%d` for numbers"
    target = "For numbers use `%d`; for text use `%s`"
    for kind in ("guide", "patchouli"):
        assert _issues(source, target, kind) == []
        assert token_issues_for_kind(source, target, kind=kind) == []
    # 一般文字中的參數仍要比對；語言檔的反引號不是 Markdown
    assert _issues(
        "See [x](page%s.md) and %s %d", "見 [x](page%s.md) 與 %d %s", "guide"
    )
    assert _issues(source, target, "lang")
    # 範例文字本身被拿掉仍由手冊分析器回報
    assert _issues(source, "文字用 `%s`", "guide")


# ---- 第 12 輪：範例文字不被放寬、百分比文字不讓契約失準、預覽保留範例 ----------------
def test_guide_literal_tokens_are_not_relaxed_by_runtime_equivalence():
    source = "Value %s; example: `%d`"
    target = "Value %1$s; example: `number`"
    assert _issues(source, target, "guide") == ["%d"]
    assert token_issues_for_kind(source, target, kind="guide")
    # 範例文字原樣保留、只改執行期參數的編號寫法時仍放寬
    assert _issues(source, "值 %1$s；範例：`%d`", "guide") == []


def test_percentage_prose_does_not_make_the_contract_uncertain():
    source = "100%+damage %s %d"
    assert _issues(source, "100% 傷害 %d %s")  # 型別對調仍是硬錯誤
    assert _issues(source, "100% 傷害 %2$d %1$s") == []  # 合法的換序
    assert parse_printf(source).reliable


def test_complete_spec_after_a_digit_without_continuation_is_an_argument():
    assert _issues("Build 0%05d", "Build 0") == ["%05d"]
    assert _issues("Build 0%05d items", "Build 0 個") == ["%05d"]
    assert _issues("100%+damage", "100% bonus damage") == []


def test_preview_keeps_guide_literal_percent_examples():
    from translation_tool.core.format_diagnostics import printf_contract_for_kind

    target = "值 %s；範例：`%%`"
    contract = printf_contract_for_kind("Value %s; example: `%%`", target, "guide")
    preview = simulate_printf(target, contract.target, {1: "A"})
    assert preview.text == "值 A；範例：`%%`"
    # 一般文字中的字面百分號照常顯示成 %
    plain = parse_printf("%s 100%%")
    assert simulate_printf("%s 100%%", plain, {1: "A"}).text == "A 100%"


# ---- 第 13 輪：雙反引號、各種換行、非 ASCII 數字的百分比範圍、UTF-16 長度 --------------
def test_double_backtick_code_span_is_not_an_argument():
    source = "Use ``%s``; value: %d"
    assert _issues(source, "值：%d；用 ``%s``", "guide") == []
    assert _issues(source, "值：%s；用 ``%d``", "guide")


@pytest.mark.parametrize("brk", ["\\n", "\r", "\r\n", "\n"])
def test_command_slots_stay_on_their_lines_across_break_forms(brk):
    source = f"/give <recipient>{brk}/time set day"
    assert _issues(source, f"/give{brk}/time set day <destination>", "kubejs_lang")
    assert _issues(source, f"/give <收件人>{brk}/time set day", "kubejs_lang") == []


def test_percentage_range_after_non_ascii_digits_is_prose():
    assert _issues("10%-20%", "１０%-20%") == []
    assert _issues("Bonus %-20%", "加成") == ["%-20%"]


def test_preview_uses_java_utf16_lengths():
    emoji = "\U0001f600"
    cases = [
        ("%4s", emoji, "  " + emoji),
        ("%-4s|", emoji, emoji + "  |"),
        ("%.2s", emoji + "X", emoji),
        ("%3c", 0x1F600, " " + emoji),
    ]
    for spec, value, expected in cases:
        assert simulate_printf(spec, parse_printf(spec), {1: value}).text == expected
    # 精度會切開補充平面字元時不模擬
    assert simulate_printf("%.1s", parse_printf("%.1s"), {1: emoji + "X"}).text is None


# ---- 第 14 輪：子指令、跨行程式碼、網址內的 conversion、反引號掃描成本 ----------------
def test_slots_follow_their_subcommand():
    source = "/time set <value>\n/time query daytime"
    assert _issues(source, "/time query <數值>\n/time set", "kubejs_lang")
    assert _issues(source, "/time set <數值>\n/time query daytime", "kubejs_lang") == []


def test_multiline_code_span_is_a_guide_example():
    source = "Use `format(%d,\n%s)` to print %s."
    assert _issues(source, "用 %s 印出；範例 `format(%d,\n%s)`。", "guide") == []
    # 空白行（段落）不屬於同一段程式碼
    assert _issues("A `%d\n\n%s` %s", "A %s `%d\n\n%s`", "guide")


def test_url_escape_that_is_also_a_conversion_stays_a_token():
    assert _issues("https://example.org/v%d0", "https://example.org/v0") == ["%d"]
    assert (
        _issues("https://example.org/mod%20files", "見 https://example.org/mod%20files")
        == []
    )
    assert (
        _issues("https://example.org/%E3%81%82", "https://example.org/%E3%81%82") == []
    )


def test_long_unmatched_backtick_run_is_linear():
    text = "%s " + "`" * 20000
    assert _best_elapsed(text, text, "guide") < 0.5


# ---- 第 15 輪：範例 token 分開比對、UTF-8 網址編碼、接中文單位的補零參數、跳脫反引號 ----
def test_guide_example_tokens_are_compared_apart_from_arguments():
    source = "Value %1$s then `%s`"
    # 執行期參數改寫成 %s、同時刪掉範例的 %s：合計數量相同，仍要回報範例的差異
    assert _issues(source, "Value %s then `removed`", "guide") == ["%s"]
    assert token_issues_for_kind(source, "Value %s then `removed`", kind="guide")
    assert _issues(source, "值 %s，範例 `%s`", "guide") == []


def test_complete_utf8_url_escape_is_not_an_argument():
    assert (
        _issues(
            "See %s https://example.org/%E4%B8%AD",
            "https://example.org/%E4%B8%AD 見 %s",
        )
        == []
    )
    # 不完整的序列照既有規則當參數比對
    assert _issues("https://example.org/v%d0", "https://example.org/v0") == ["%d"]
    assert _issues("https://example.org/%E4%B8", "https://example.org/") == ["%E"]


def test_zero_padded_argument_before_a_chinese_unit():
    assert _issues("Time: 0%02d seconds", "時間：0%02d秒") == []
    assert _issues("Deal 100%+damage %s", "造成 100%+damage %s") == []


def test_escaped_backticks_do_not_open_code():
    source = "\\`Value\\`: %s then %d"
    assert _issues(source, "Value: \\`%s\\` then %d", "guide") == []
    # 沒有跳脫的反引號照常是程式碼
    assert "%s" in _issues("Use `%s` then %d", "用 %d", "guide")


# ---- 第 16 輪：同名指令次數不同、括號的連結目標、%c 代理碼位、品質旗標不算 reset 提示 ----
def test_repeated_command_slot_cannot_move_to_another_command():
    source = "/give\n/time\n/give <amount>"
    assert _issues(source, "/give\n/time\n/time <數量>", "kubejs_lang")
    assert _issues(source, "/give\n/time\n/give <數量>", "kubejs_lang") == []


def test_link_destination_with_balanced_parentheses_is_an_example():
    source = "[A](folder(foo)/%s) [B](other/(bar)/%d)"
    assert _issues(source, "[B](other/(bar)/%d) [A](folder(foo)/%s)", "guide") == []
    escaped = "[A](x\\)%s) %d"
    assert _issues(escaped, "%d [A](x\\)%s)", "guide") == []
    # 連結目標外的參數照常比對
    assert _issues("[A](a/(b)) %s %d", "[A](a/(b)) %d %s", "guide")


def test_character_preview_rejects_surrogate_code_points():
    from translation_tool.core.printf_contract import _character

    with pytest.raises(ValueError, match="代理碼位"):
        _character(0xD800)
    assert _character(0x1F600) == "\U0001f600"


def test_quality_flags_use_contract_advisories_only(monkeypatch):
    from translation_tool.core import format_diagnostics
    from translation_tool.translation_db.quality import format_flag_statuses

    def fail(self):
        raise AssertionError("品質旗標不需要 reset 提示")

    monkeypatch.setattr(
        format_diagnostics.FormatDiagnosticsResult, "_reset_advisories", fail
    )
    assert format_flag_statuses("%s %d", "%2$d %1$s") == {
        "consistent",
        "argument_order",
    }
    assert format_flag_statuses("§ca§r %s", "§c甲§r %s") == {"consistent"}


# ---- 第 17 輪：帶寬度的參數、字面選項、顯示欄位只限 KubeJS／FTB --------------------------
def test_width_bearing_argument_after_digit_is_not_prose():
    assert _issues("Stage 1%02dA: %s", "Stage 1%02dA: %2$s") == []
    assert _issues("Stage 1%02dA: %s", "Stage 1A: %s")
    assert _issues("Deal 100%+damage %s", "造成 100%+damage %s") == []


def test_command_alternatives_are_protected_syntax():
    source = "/tbalignment <jogador> <show|set> <quantidade>"
    assert _issues(source, "/tbalignment <玩家> <動作> <數值>", "kubejs_lang")
    assert _issues(source, "/tbalignment <玩家> <show|set> <數值>", "kubejs_lang") == []
    assert _issues(
        "/tbalignment <jogador> <show|set>", "/tbalignment <玩家>", "kubejs_lang"
    )


def test_display_slots_are_translatable_only_in_kubejs_and_ftb_text():
    assert _issues("Hit <TargetName>", "攻擊 <目標>") == ["<TargetName>"]
    assert _issues("/teach <alvo>", "/teach <目標>") == ["<alvo>"]
    for kind in ("kubejs_lang", "kubejs_script", "ftb_quests", "ftb_quest_lang"):
        assert _issues("<Desligado>", "<關閉>", kind) == []
        assert _issues("/teach <alvo>", "/teach <目標>", kind) == []


def test_localized_alternatives_in_source_stay_translatable():
    # 模組包的在地化原文：選項本身是顯示文字，不是要照打的子指令
    source = "Настраивает\n/tbalignment <игрок> <показать|установить> <значение>"
    target = "設定\n/tbalignment <玩家> <show|set> <數值>"
    assert _issues(source, target, "kubejs_lang") == []
    pt = "/%s <informações | reativar | centro>"
    assert _issues(pt, "/%s <資訊 | 重新啟用 | 中心>", "kubejs_lang") == []


# ---------- 整體關聯：模糊寫法的取捨同時影響後面所有一般編號 ----------


@pytest.mark.parametrize(
    ("source", "target", "expected"),
    [
        # 「% d」是文字時 %s、%d 是參數 1、2；是參數時是 2、3。譯文兩個引用都指參數 2：
        # 每個引用單獨看都有可能，整體在任何解讀下都對不上
        ("50% de chance: %s %d", "50% 機率：%2$s %2$d", "inconsistent"),
        ("50% de chance: %s %d", "50% 機率：%d %s", "mismatch"),
        ("50% de chance: %s %d", "50% 機率：%1$s %2$d", "uncertain"),
        ("50% de chance: %s", "50% 機率：%1$s", "uncertain"),
        # 「% d」是參數 1 時 %s 是參數 2；模糊寫法本身不要求保留，不能因此誤報
        ("50% de chance: %s", "50% 機率：%2$s", "uncertain"),
        ("50% de chance: %1$s %2$d", "50% 機率：%1$d %2$s", "mismatch"),
        # %<s 沿用 %s 的編號：兩個引用永遠指同一個參數，譯文指向 1 與 2
        ("50% de chance: %s %<s", "50% 機率：%1$s %2$s", "inconsistent"),
        ("%2$s %s %<s %% %n %d", "%2$s %1$s %1$s %% %n %2$d", "equivalent"),
        ("%1$s %2$s %1$s", "%2$s %1$s", "equivalent"),
        ("%<s", "%<s", "uncertain"),
        # 兩側都有模糊寫法：存在一組相容的解讀
        ("50% de %s", "50% de %1$s", "uncertain"),
        ("50% de %s", "50% de %3$s", "mismatch"),
        # 多個模糊寫法、明確編號穿插與相對參照
        ("5% d 5% d %s %2$d %<d", "%3$s %2$d %2$d", "uncertain"),
        ("5% d 5% d %s %2$d %<d", "%4$s %2$d %2$d", "mismatch"),
        # 每個引用單獨看都可能（%s 是參數 1 或 3），但原文只有一個 %s
        ("5% d 5% d %s %2$d %<d", "%1$s %2$d %3$s", "inconsistent"),
        ("5% d %s %<s %d", "%2$s %2$s %3$d", "uncertain"),
        ("5% d %s %<s %d", "%2$s %1$s %3$d", "inconsistent"),
    ],
)
def test_interpretations_are_checked_as_a_whole(source, target, expected):
    contract = compare_printf_contract(source, target)
    result = analyze_format_diagnostics(source, target, kind="lang")
    if expected == "inconsistent":
        assert contract.status == "mismatch"
        assert contract.inconsistent
        assert [item.identifier for item in result.diagnostics] == ["%?"]
        assert "任何解讀" in result.diagnostics[0].legacy_message
        # AI 重試、最終寫入檢查與品質旗標共用同一個硬錯誤
        assert translation_issues(source, target, kind="lang")
        assert token_issues_for_kind(source, target, kind="lang")
        assert (
            quality_flags.compute("k", source, target, "lang")
            & (quality_flags.BITS["mismatch"])
        )
        assert result.has_advisory("format_uncertain")
        return
    assert not contract.inconsistent
    if expected == "mismatch":
        assert contract.status == "mismatch"
        assert result.has_issues
        return
    assert contract.status == expected
    assert not result.has_issues
    assert not translation_issues(source, target, kind="lang")


def test_inconsistency_marks_every_reference_without_inventing_an_index():
    source, target = "50% de chance: %s %d", "50% 機率：%2$s %2$d"
    result = analyze_format_diagnostics(source, target, kind="lang")
    (issue,) = result.diagnostics
    assert issue.location_confidence == "unknown"
    assert [item.token for item in issue.source_occurrences] == ["%s", "%d"]
    assert [item.token for item in issue.target_occurrences] == ["%2$s", "%2$d"]
    assert issue.location_note == "位置無法可靠判定"
    # 放寬只移除參數寫法的逐一差異，整體錯誤本身不會被放寬掉
    relaxed = relaxed_positional_identifiers(
        source, target, {"%s", "%d", "%2$s", "%2$d", "%?"}
    )
    assert "%?" not in relaxed
    assert relaxed == {"%s", "%d", "%2$s", "%2$d"}


def test_inconsistency_keeps_other_structure_diagnostics():
    # 色碼與字面百分號的差異不受參數放寬影響
    source, target = "§a50% de chance: %s %d %%", "50% 機率：%2$s %2$d"
    identifiers = {
        item.identifier
        for item in analyze_format_diagnostics(source, target, kind="lang").diagnostics
    }
    assert {"%?", "%%", "§a"} <= identifiers


def test_interpretation_budget_falls_back_to_uncertain(monkeypatch):
    from translation_tool.core import printf_contract
    from translation_tool.core.printf_contract import (
        MAX_AMBIGUOUS,
        MAX_INTERPRETATION_PAIRS,
        MAX_SEQUENCE,
    )

    # 每個模糊寫法後都接一般參數：不同解讀數隨模糊寫法數量倍增，超過上限就不判定
    many = "".join(f"5% d %{conversion} " for conversion in "sdfxXeEgGc")
    assert parse_printf(many).interpretations is None
    # 兩側都在單側上限內，但配對數超過上限。%s→%2$s、%d→%2$d 單獨看都可能，
    # 整體不可能（%s 用了參數 2，%d 至少是 3）：放寬上限時可證明，預設上限內只提示
    half = "".join(f"5% d %{conversion} " for conversion in "sdfxXe")
    target = half.replace("%s", "%2$s").replace("%d", "%2$d")
    pairs = len(parse_printf(half).interpretations) * len(
        parse_printf(target).interpretations
    )
    assert pairs > MAX_INTERPRETATION_PAIRS
    contract = compare_printf_contract(half, target)
    assert not contract.inconsistent
    assert contract.status == "uncertain"
    assert not analyze_format_diagnostics(half, target, kind="lang").has_issues
    monkeypatch.setattr(printf_contract, "MAX_INTERPRETATION_PAIRS", pairs)
    assert compare_printf_contract(half, target).inconsistent
    monkeypatch.undo()
    # 參數寫法超過上限、模糊寫法超過上限（saturated）也不列舉
    assert parse_printf("5% d " + "%s " * (MAX_SEQUENCE + 1)).interpretations is None
    saturated = "50% de " * (MAX_AMBIGUOUS + 1) + "%s %d"
    assert parse_printf(saturated).interpretations is None
    # 已能逐一證明的硬錯誤不因超過上限而消失
    assert compare_printf_contract(many, many.replace("%s", "%99$s")).missing
    assert analyze_format_diagnostics(
        many, many.replace("%s", "%99$s"), kind="lang"
    ).has_issues


def test_repeated_ambiguity_merges_states():
    # 相同的模糊寫法連續出現：解讀只差在消耗了幾個，狀態合併後數量是線性的
    text = "5% d " * 12 + "%s %d"
    parsed = parse_printf(text)
    assert parsed.interpretations is not None
    assert len(parsed.interpretations) <= 13
    assert compare_printf_contract(text, "%2$s %2$d").inconsistent
    assert not compare_printf_contract(text, "%13$s %14$d").inconsistent


def test_interpretation_check_worst_case_is_bounded():
    import time

    from translation_tool.core.printf_contract import MAX_SEQUENCE

    worst = []
    # 解讀數接近上限、寫法數接近上限的兩側
    unit = "".join(f"5% d %{conversion} " for conversion in "sdfxX")
    worst.append(unit + "%1$s " * (MAX_SEQUENCE - 12))
    worst.append("5% d " * 12 + "%s " * (MAX_SEQUENCE - 13))
    for text in worst:
        target = text.replace("%s", "%2$s", 1)
        best = float("inf")
        for _ in range(3):
            start = time.perf_counter()
            assert compare_printf_contract(text, target).status
            best = min(best, time.perf_counter() - start)
        assert best < 0.2, (text[:30], best)


# ---------- 方言：純格式器語法與混合文件掃描政策 ----------


def test_strict_java_does_not_mask_urls_or_macros():
    from translation_tool.core.format_tokens import scan_text

    def roles(text, dialect):
        return [(item.role, item.raw) for item in scan_text(text, dialect).percent]

    url = "https://example.com/my%20file"
    assert roles(url, "compatible") == []
    assert roles(url, "java") == [("argument", "%20f")]
    assert roles("https://example.com/%20", "java") == [("malformed", "%")]
    assert roles("https://example.com/%E4%B8%AD", "java") == [
        ("argument", "%E"),
        ("argument", "%B"),
        ("argument", "%A"),
    ]
    macro = "$(l:a%sb)x"
    assert roles(macro, "compatible") == []
    assert roles(macro, "java") == [("argument", "%s")]
    # 巨集仍是受保護的 token
    assert [token for token, *_ in scan_text(macro, "java").tokens] == [
        "$(l:a%sb)",
        "%s",
    ]
    # 非 ASCII 數字編號：compatible 是不透明 token，java 是 Java 會拒絕的寫法
    assert roles("%١$s", "compatible") == [("opaque", "%١$s")]
    (item,) = scan_text("%١$s", "java").percent
    assert (item.role, item.raw) == ("malformed", "%١$s")
    assert item.spec.error == "UnknownFormatConversionException"
    # 一般百分比文字：compatible 是模糊寫法，java 是參數
    assert roles("100% done", "compatible") == [("ambiguous", "% d")]
    assert roles("100% done", "java") == [("argument", "% d")]


def test_compatible_url_handling_is_unchanged():
    from translation_tool.core.format_tokens import format_tokens

    assert not format_tokens("https://example.com/my%20file")
    assert format_tokens("https://example.com/x?id=%10$s") == {"%10$s": 1}
    assert not format_tokens("https://example.com/%E4%B8%AD")
    assert not analyze_format_diagnostics(
        "https://example.com/my%20file %s", "https://example.com/my%20file %s"
    ).has_issues


@pytest.mark.parametrize("order", ["compatible-first", "strict-first"])
def test_scan_cache_keeps_dialects_apart(order):
    from translation_tool.core.format_tokens import scan_text

    scan_text.cache_clear()
    text = "https://example.com/my%20file $(l:%s)"
    dialects = ["compatible", "java", "minecraft"]
    if order == "strict-first":
        dialects.reverse()
    found = {dialect: scan_text(text, dialect) for dialect in dialects}
    assert [item.raw for item in found["compatible"].percent] == []
    assert [item.raw for item in found["java"].percent] == ["%20f", "%s"]
    assert [item.role for item in found["minecraft"].percent] == [
        "malformed",
        "argument",
    ]
    # 診斷也依方言分開（同一文字先後以不同方言分析）
    expected = {"compatible": [], "java": ["%20f", "%s"], "minecraft": ["%s"]}
    for dialect in dialects:
        result = analyze_format_diagnostics(text, text, dialect=dialect)
        assert result.dialect == dialect
        references = result.printf_contract.source.references
        assert [item.token for item in references] == expected[dialect]
        assert not result.has_issues
    scan_text.cache_clear()


def test_minecraft_dialect_supports_only_native_translatable_formats():
    contract = compare_printf_contract(
        "Crafted %s in %s", "已在 %2$s 內合成 %1$s", dialect="minecraft"
    )
    assert contract.status == "equivalent"
    assert contract.reordered
    assert compare_printf_contract("%s %%", "%1$s %%", dialect="minecraft").equivalent
    for unsupported in ("%d", "%n", "%5d", "%<s", "%0$s", "100% done", "x%"):
        parsed = parse_printf(unsupported, "minecraft")
        assert parsed.malformed and not parsed.references, unsupported
    # 原文本身不受支援的寫法照原樣保留：只提示，不是譯文的硬錯誤
    kept = analyze_format_diagnostics("Mined %d", "挖了 %d", dialect="minecraft")
    assert not kept.has_issues
    assert kept.has_advisory("format_uncertain")
    # 譯文弄丟原文的參數是硬錯誤，與 compatible 相同
    lost = analyze_format_diagnostics("Mined %s", "挖了", dialect="minecraft")
    assert lost.has_issues


def test_explicit_dialect_reaches_every_layer():
    # 指定 java：token 計數、參數契約、放寬與手冊範例檢查都用同一方言，不回退 compatible
    source = "Docs: https://example.com/my%20file"
    target = "文件：https://example.com/my%20file"
    compatible = analyze_format_diagnostics(source, target)
    assert compatible.printf_contract.status == "none"
    same = analyze_format_diagnostics(source, target, dialect="java")
    assert same.printf_contract.status == "equivalent"
    assert dict(same.source_counts)["%20f"] == 1
    assert not same.has_issues
    dropped = analyze_format_diagnostics(source, "文件", dialect="java")
    assert dropped.has_issues
    assert translation_issues(source, "文件", kind="lang", dialect="java")
    assert token_issues_for_kind(source, "文件", kind="lang", dialect="java")
    assert not translation_issues(source, "文件", kind="lang")
    # 手冊：指定方言時行內程式碼也交給格式器
    guide = "Use `%s` here"
    assert not analyze_format_diagnostics(
        guide, "在這裡使用 `%s`", kind="guide", dialect="java"
    ).has_issues
    assert (
        analyze_format_diagnostics(
            guide, "在這裡使用 `%s`", kind="guide"
        ).printf_contract.source.references
        == ()
    )
    assert analyze_format_diagnostics(
        guide, "在這裡使用 `%s`", kind="guide", dialect="java"
    ).printf_contract.source.references


def test_custom_analyzer_without_dialect_support_is_not_silently_compatible():
    from translation_tool.core.format_diagnostics import (
        FormatAnalysis,
        FormatKindPolicy,
        register_format_kind,
    )

    def analyzer(source, translated, newline_policy):
        return FormatAnalysis((), (), ())

    register_format_kind(
        FormatKindPolicy("custom_p2", "custom", "custom", analyzer, "hard")
    )
    assert not analyze_format_diagnostics("%s", "%s", kind="custom_p2").has_issues
    with pytest.raises(TypeError):
        analyze_format_diagnostics("%s", "%s", kind="custom_p2", dialect="java")


def test_retry_and_final_gate_share_the_item_dialect():
    source = "Docs: https://example.com/my%20file"
    item = {"text": source, "source_text": source, "_kind": "lang"}
    assert quality_issues(item, "文件") == []
    strict = {**item, "_format_dialect": "java"}
    issues = quality_issues(strict, "文件")
    assert issues and any("%20f" in issue for issue in issues)


def test_cache_and_db_hits_use_the_item_dialect():
    # 快取與資料庫命中走 cache_quality_issues，與 AI 重試、最終寫入檢查讀同一個方言
    from translation_tool.core.lm_translator_shared_cache import cache_quality_issues

    source = "Docs: https://example.com/my%20file"
    item = {"text": source, "source_text": source, "_kind": "lang"}
    assert cache_quality_issues(item, "文件") == []
    strict = {**item, "_format_dialect": "java"}
    assert any("%20f" in issue for issue in cache_quality_issues(strict, "文件"))
    assert quality_issues(strict, "文件")


def test_moddb_write_back_uses_the_item_dialect():
    from app.services_impl.moddb_translate_service import _quality_issues_for_item

    source = "Docs: https://example.com/my%20file"
    item = {"_kind": "lang", "_format_dialect": "java"}
    assert _quality_issues_for_item(item, source, "文件")
    assert not _quality_issues_for_item({"_kind": "lang"}, source, "文件")


def test_minecraft_indexed_percent_is_not_a_literal():
    for text in ("%1$%", "%0$%", "%s %1$%"):
        parsed = parse_printf(text, "minecraft")
        assert [item.raw for item in parsed.malformed][-1].endswith("$%"), text
        assert all(token == "%%" for token, *_ in parsed.literals), text
    assert parse_printf("%%", "minecraft").literals


@pytest.mark.parametrize(
    ("source", "translated", "conversions"),
    [
        ("Rejected %d files", "已拒絕 %s 個檔案", {1}),
        ("%d out of %d: %s", "已從 %2$s 項中選擇第 %1$s 項：%3$s", {1, 2}),
        ("%d %s", "%s %s", {1}),
        ("Lv %1$d", "等級 %<s", set()),  # 相對參照沒有前一個參數，不是同一個參數
    ],
)
def test_plain_integer_to_string_is_an_advisory(source, translated, conversions):
    contract = compare_printf_contract(source, translated)
    assert set(contract.conversions) == conversions
    if conversions:
        assert contract.equivalent
        assert not translation_issues(source, translated, kind="lang")
        result = analyze_format_diagnostics(source, translated, kind="lang")
        assert result.has_advisory("argument_conversion")
        statuses = format_flag_statuses(source, translated, kind="lang")
        assert {"consistent", "argument_conversion"} <= statuses


@pytest.mark.parametrize(
    ("source", "translated"),
    [
        ("%s", "%d"),  # 反向：%d 不接受字串
        ("%,d", "%s"),  # 旗標、寬度、精度改變輸出
        ("%5d", "%s"),
        ("%.2f", "%s"),
        ("%x", "%s"),
        ("%d (%1$05d)", "%s"),  # 同一參數在原文還有其他格式
        ("%d %d", "%s"),  # 第二個參數仍然缺少
    ],
)
def test_other_conversion_changes_stay_hard_errors(source, translated):
    assert translation_issues(source, translated, kind="lang")


def test_conversion_does_not_hide_other_errors_on_the_same_string():
    # 參數 2 只是 %d → %s，參數 1 的型別錯置照常回報
    source, translated = "%s %d", "%d %s"
    contract = compare_printf_contract(source, translated)
    assert contract.conversions == {2}
    assert contract.status == "mismatch"
    assert translation_issues(source, translated, kind="lang")


@pytest.mark.parametrize(
    ("source", "translated", "added"),
    [
        (
            "Percentiles: P50: %sms P95: %sms",
            "百分位數：50%%：%s 毫秒，95%%：%s 毫秒",
            2,
        ),
        ("%s", "%s %%%%", 2),
    ],
)
def test_added_literal_percent_is_an_advisory(source, translated, added):
    result = analyze_format_diagnostics(source, translated, kind="lang")
    assert result.added_literal_percent == added
    assert not result.diagnostics
    assert result.has_advisory("literal_percent")
    assert "literal_percent" in format_flag_statuses(source, translated, kind="lang")


@pytest.mark.parametrize(
    ("source", "translated", "kind"),
    [
        ("50%% off %s", "五折 %s", "lang"),  # 原文的 %% 被刪除
        ("No arguments", "加上 %%", "lang"),  # 原文沒有參數：可能不經格式化
        ("Use %s", "使用 %s 與 `50%%`", "guide"),  # 範例文字中的 %% 差異
    ],
)
def test_other_literal_percent_changes_stay_hard_errors(source, translated, kind):
    result = analyze_format_diagnostics(source, translated, kind=kind)
    assert result.added_literal_percent == 0
    assert result.diagnostics


def test_advisory_projection_matches_advisory_items():
    # 品質旗標的提示類別與畫面上的提示來自同一個分析結果
    from translation_tool.translation_db.quality import printf_advisory_categories

    for source, translated in [
        ("Rejected %d files", "已拒絕 %s 個檔案"),
        ("P50: %sms", "50%%：%s 毫秒"),
        ("Crafted %s in %s", "已在 %2$s 內合成 %1$s"),
        ("%1$s and %1$s", "%1$s 與 %1$s 與 %1$s"),
        ("50% de chance: %s", "50% 機率：%s"),
    ]:
        result = analyze_format_diagnostics(source, translated, kind="lang")
        items = {item.category for item in result.advisory_items} - {"reset"}
        assert printf_advisory_categories(source, translated, kind="lang") == items
