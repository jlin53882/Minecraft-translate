from __future__ import annotations

from datetime import UTC

import pytest

from app.services_impl.moddb_format_diff_service import compare_format_diff
from translation_tool.core.format_diagnostics import (
    FormatAnalysis,
    FormatDiagnostic,
    FormatKindPolicy,
    analyze_format_diagnostics,
    format_kind_policy,
    register_format_kind,
)
from translation_tool.core.format_tokens import format_tokens as core_format_tokens
from translation_tool.core.guide_format import guide_issues
from translation_tool.translation_db.models import BatchReplaceChange, QualityFilter
from translation_tool.translation_db.quality import (
    format_quality_comparison,
    matches_quality,
    quality_state,
)
from translation_tool.translation_db.quality import (
    format_tokens as quality_format_tokens,
)


def test_registered_kinds_keep_cache_and_newline_policies_explicit():
    assert format_kind_policy("lang").cache_type == "lang"
    assert format_kind_policy("kubejs_lang").cache_type == "kubejs"
    assert format_kind_policy("guide").cache_type == "patchouli"
    assert format_kind_policy("patchouli").newline_policy == "soft"
    advancement = format_kind_policy("advancement")
    assert advancement.cache_type == "patchouli"
    assert advancement.analyzer_name == "token"
    assert callable(advancement.analyzer)
    assert advancement.newline_policy == "hard"


def test_kubejs_lang_reuses_lang_token_diagnostics_but_keeps_kind_cache():
    source = "Value %1$s {0} \\n"
    translated = "值 {0} \\n"

    lang = analyze_format_diagnostics(source, translated, kind="lang")
    kubejs = analyze_format_diagnostics(source, translated, kind="kubejs_lang")

    assert [
        (issue.category, issue.identifier, issue.direction) for issue in lang.issues
    ] == [
        (issue.category, issue.identifier, issue.direction) for issue in kubejs.issues
    ]
    assert (
        format_kind_policy("lang").cache_type
        != format_kind_policy("kubejs_lang").cache_type
    )


def test_guide_diagnostics_include_structured_marks_and_exact_spans():
    source = "# Title\nSee <br> [label](target) **bold**"
    translated = "標題\nSee [label](other) **bold**"

    result = analyze_format_diagnostics(source, translated, kind="guide")
    identifiers = {
        (issue.category, issue.identifier, issue.direction) for issue in result.issues
    }

    assert ("guide", "heading:#", "missing") in identifiers
    assert ("guide", "tag:<br>", "missing") in identifiers
    assert ("guide", "link:target", "missing") in identifiers
    assert ("guide", "link:other", "extra") in identifiers
    heading = next(issue for issue in result.issues if issue.identifier == "heading:#")
    assert heading.location_confidence == "exact"
    assert heading.source_occurrences[0].line == 1
    assert heading.source_occurrences[0].column == 1


def test_guide_legacy_wrapper_uses_the_same_structured_contract():
    source = "## Heading\n- item"
    translated = "標題\nitem"
    result = analyze_format_diagnostics(source, translated, kind="guide")
    assert tuple(guide_issues(source, translated)) == result.legacy_messages
    assert quality_state(source, translated, kind="guide")[0] == "mismatch"
    assert matches_quality(
        source,
        translated,
        QualityFilter(status="mismatch"),
        kind="guide",
    )


@pytest.mark.parametrize(
    ("kind", "source", "translated", "category"),
    [
        ("ftb_quest_lang", "&aBronze dust", "Bronze dust", "color"),
        ("kubejs_script", "Found <item>diamond</item>", "Found diamond", "markup"),
        ("guide", "# Title", "Title", "guide"),
    ],
)
def test_quality_category_filter_covers_ftb_kubejs_and_guide_contracts(
    kind, source, translated, category
):
    result = analyze_format_diagnostics(source, translated, kind=kind)
    assert any(issue.category == category for issue in result.issues) or (
        category == "guide" and result.guide_issues
    )
    assert matches_quality(
        source,
        translated,
        QualityFilter(status="mismatch", token_category=category),
        kind=kind,
    )


def test_soft_newlines_are_ignored_for_guide_and_patchouli():
    source = "Paragraph one\nParagraph two"
    translated = "段落一\n段落二"
    assert not analyze_format_diagnostics(source, translated, kind="guide").has_issues
    assert not analyze_format_diagnostics(
        source, translated, kind="patchouli"
    ).has_issues


def test_advancement_uses_token_contract_and_hard_newlines_without_guide_parser():
    newline = analyze_format_diagnostics("A\nB", "AB", kind="advancement")
    assert [(issue.category, issue.identifier) for issue in newline.issues] == [
        ("newline", "\n")
    ]
    assert not analyze_format_diagnostics(
        "# Heading", "Heading", kind="advancement"
    ).has_issues


def test_lang_contract_keeps_literal_newline_distinct_from_actual_newline():
    result = compare_format_diff("A\nB\\n%s", "AB%s")
    assert {(issue.identifier, issue.direction) for issue in result.issues} == {
        ("\\n", "missing"),
        ("\n", "missing"),
    }


def test_batch_comparison_has_stable_guide_and_token_delta_identity():
    before, _after, deltas = format_quality_comparison(
        "## Heading %s",
        "標題",
        "## 標題 %s %s",
        kind="guide",
    )
    assert any("標題前綴" in issue for issue in before)
    assert any("%s" in issue for issue in before)
    assert {
        (delta.category, delta.identifier, delta.direction) for delta in deltas
    } == {
        ("guide", "heading:##", "missing"),
        ("placeholder", "%s", "missing"),
        ("placeholder", "%s", "extra"),
    }
    row = BatchReplaceChange(
        entry_id=1,
        kind="guide",
        mc_version="1.21.1",
        mod_id="test",
        key="key",
        en_us="## Heading %s",
        old_zh_tw="標題",
        new_zh_tw="## 標題 %s %s",
        effective_source=0,
        effective_checker="",
        effective_review_status=None,
        effective_revision=1,
        effective_updated_at=None,
        manual_zh_tw=None,
        manual_checker=None,
        manual_review_status=None,
        manual_revision=None,
        quality_deltas=deltas,
    )
    assert row.quality_change_kind == "mixed"


def test_future_policy_registration_does_not_claim_an_unimplemented_parser():
    register_format_kind(
        FormatKindPolicy(
            "future-format-test",
            "future-cache",
            "future-prompt",
            "unimplemented",
            "hard",
        )
    )
    with pytest.raises(NotImplementedError):
        analyze_format_diagnostics("source", "translation", kind="future-format-test")


def test_custom_analyzer_is_registered_without_a_dispatch_branch():
    def analyze_custom(
        source: str, translated: str, newline_policy: str
    ) -> FormatAnalysis:
        assert (source, translated, newline_policy) == ("source", "translation", "hard")
        return FormatAnalysis(
            source_occurrences=(),
            target_occurrences=(),
            diagnostics=(
                FormatDiagnostic(
                    identifier="custom:marker",
                    category="custom",
                    direction="missing",
                    source_count=1,
                    target_count=0,
                    delta=-1,
                ),
            ),
        )

    register_format_kind(
        FormatKindPolicy(
            "custom-format-test",
            "custom-cache",
            "custom-prompt",
            analyze_custom,
            "hard",
        )
    )
    policy = format_kind_policy("custom-format-test")
    assert policy.analyzer_name == "analyze_custom"
    assert analyze_format_diagnostics(
        "source", "translation", kind="custom-format-test"
    ).has_issues


def test_unknown_kind_is_an_explicit_legacy_fallback_and_scanner_has_one_owner():
    policy = format_kind_policy("legacy-kind-not-in-registry")
    assert policy.is_legacy_fallback
    assert policy.analyzer_name == "token"
    assert core_format_tokens is quality_format_tokens


def test_guide_only_legacy_issue_is_not_duplicated_and_has_guide_category():
    from translation_tool.core.format_diagnostics import analyze_format_diagnostics

    dup = analyze_format_diagnostics("# Title", "Title", kind="guide")
    assert dup.extra_guide_issues == ()
    legacy = analyze_format_diagnostics("A\n\nB", "A\nB", kind="guide")
    assert legacy.issues == () and legacy.extra_guide_issues


def test_quality_issue_summary_is_empty_when_nothing_to_report():
    from app.views.moddb.format_issue_rendering import quality_issue_summary

    assert quality_issue_summary((), "") == ()
    assert quality_issue_summary(("a",), "空白") == ("a", "空白")


def test_comparison_symbols_are_not_guide_tags():
    from translation_tool.core.format_diagnostics import analyze_format_diagnostics

    source = "$(italic)<0°C = 0 redstone, >1000°C = 15 redstone/$"
    translated = "$(italic)<0°C = 0 紅石訊號強度；>1000°C = 15 紅石訊號強度/$"
    result = analyze_format_diagnostics(source, translated, kind="guide")
    assert result.issues == () and result.guide_issues == ()


def test_inline_component_moved_to_own_line_explains_the_cause():
    from translation_tool.core.format_diagnostics import analyze_format_diagnostics

    source = 'The <ItemLink id="a:b" /> adds a cell.\nit works.'
    translated = '<ItemLink id="a:b" />\n新增。\n它運作。'
    result = analyze_format_diagnostics(source, translated, kind="guide")
    assert any("單獨成一行" in m and "ItemLink" in m for m in result.extra_guide_issues)


def test_picked_date_converts_utc_calendar_value_back_to_local_day():
    from datetime import date, datetime, timedelta, timezone

    from app.views.moddb.advanced_filters import picked_date

    local = datetime(2026, 10, 11, tzinfo=timezone(timedelta(hours=8)))
    assert picked_date(local.astimezone(UTC)) in (
        local.astimezone().date(),
        date(2026, 10, 11),
    )
    assert picked_date(datetime(2026, 10, 11, tzinfo=UTC)) == date(2026, 10, 11)
    assert picked_date(datetime(2026, 10, 11)) == date(2026, 10, 11)  # noqa: DTZ001
    assert picked_date(date(2026, 10, 11)) == date(2026, 10, 11)


def test_empty_source_guide_and_patchouli_have_no_structure_diagnostics():
    from translation_tool.core.format_diagnostics import analyze_format_diagnostics
    from translation_tool.translation_db.quality import (
        repair_output_issues_for_kind,
        translation_issues,
    )

    for kind, translated in (("guide", "# Title"), ("patchouli", "<br>")):
        result = analyze_format_diagnostics("", translated, kind=kind)
        assert not result.has_issues
        assert translation_issues("", translated, kind=kind) == []
        assert repair_output_issues_for_kind("", translated, kind=kind) == []


def test_format_quality_comparison_analyzes_each_text_once():
    from unittest import mock

    from translation_tool.translation_db import quality

    with mock.patch.object(
        quality, "analyze_format_diagnostics", wraps=quality.analyze_format_diagnostics
    ) as spy:
        quality.format_quality_comparison(
            "# A\n[l](u)", "A\n[l](u)", "# A\n[l](v)", kind="guide"
        )
    assert spy.call_count == 2


def test_token_occurrence_positions_match_a_line_by_line_count():
    """行號與欄號用換行位置的二分搜尋計算，結果要與逐段計數相同（含換行緊鄰標記）。"""
    from translation_tool.core import format_diagnostics as fd
    from translation_tool.core.format_tokens import format_token_spans

    text = "§aHello %s\n\n$(br)World\n%d §r\n" + "x\n" * 5 + "\n§l tail %1$s"
    spans = fd._token_occurrences(text)
    expected = [
        (
            token,
            start,
            end,
            text.count("\n", 0, start) + 1,
            start - text.rfind("\n", 0, start),
        )
        for token, start, end in format_token_spans(text)
    ]
    assert expected, "測試文字要含格式標記"
    assert [(s.token, s.start, s.end, s.line, s.column) for s in spans] == expected
    assert fd._newline_positions("a\nb\n\nc") == [1, 3, 4]
    assert fd._newline_positions("no newline") == []


@pytest.mark.parametrize(
    ("source", "translated"),
    [
        ("Crafted %s in %s", "已在 %2$s 內合成 %1$s"),
        ("%2$s partiu %1$s em dois", "%s被%s撕成了兩半"),
        ("Removed %s items from %d players", "已從 %2$d 名玩家移除 %1$s 個物品"),
        ("%1$s and %1$s", "%1$s 與 %1$s 與 %1$s"),
    ],
)
def test_positional_rewrite_with_same_arguments_is_not_a_format_issue(
    source, translated
):
    result = analyze_format_diagnostics(source, translated, kind="lang")
    assert not [d for d in result.diagnostics if d.category == "placeholder"]


@pytest.mark.parametrize(
    ("source", "translated"),
    [
        ("%s storage connector", "%1$s%2$s儲存連接器"),  # 多引用一個參數
        ("Crafted %s in %s", "已合成 %1$s"),  # 少引用一個參數
        ("Rejected %,d files", "已拒絕 %1$s 個檔案"),  # 型別不同（純 %d → %s 只是提示）
        ("%1$s died", "%1$s 被 %2$s 殺死了"),
        ("50%% done: %s", "完成 50%：%s"),  # %% 不受放寬影響
    ],
)
def test_positional_rewrite_with_different_arguments_is_still_reported(
    source, translated
):
    result = analyze_format_diagnostics(source, translated, kind="lang")
    assert [d for d in result.diagnostics if d.category == "placeholder"]


def test_width_and_precision_printf_specifiers_are_tokens():
    assert core_format_tokens("%5.2f %1$-10s %,d %%") == {
        "%5.2f": 1,
        "%1$-10s": 1,
        "%,d": 1,
        "%%": 1,
    }
    # 不收空白旗標：一般文字的百分比不是格式符號
    assert not core_format_tokens("50% de chance, 5% off, 100%")


def test_positional_rewrite_with_width_specifiers_is_not_a_format_issue():
    source = "%5.2f%% chance of extra %s per degree below %d°C (cap x%5.2f)"
    translated = "低於 %3$d°C 時每度有 %1$5.2f%% 機率額外獲得 %2$s（上限 x%4$5.2f）"
    result = analyze_format_diagnostics(source, translated, kind="lang")
    assert not [d for d in result.diagnostics if d.category == "placeholder"]
    wrong_type = translated.replace("%4$5.2f", "%4$s")
    result = analyze_format_diagnostics(source, wrong_type, kind="lang")
    assert [d for d in result.diagnostics if d.category == "placeholder"]


@pytest.mark.parametrize(
    ("source", "translated", "expected"),
    [
        ("but also more... contained", "但更\ue908\ue909方便", "U+E908、U+E909"),
        ("**What it does:** x", "**功能：**\x06為", "U+0006"),
        ("No, I think?", "不\u200b，我想？", "U+200B"),
    ],
)
def test_unreadable_characters_in_the_translation_are_pointed_out(
    source, translated, expected
):
    result = analyze_format_diagnostics(source, translated, kind="lang")
    assert result.has_advisory("hidden_character")
    assert expected in "".join(result.summary_lines)
    assert not result.has_issues  # 只提示，不阻擋儲存與輸出


@pytest.mark.parametrize(
    ("source", "translated"),
    [
        ("\ue001 Mana", "\ue001 魔力"),  # 模組自己的圖示字型
        ("One\n\tTwo", "一\n\t二……"),
        ("", "第一頁\f第二頁"),  # 沒有原文，無從判斷
        ("Family 👨\u200d👩", "家庭 👨\u200d👩"),
    ],
)
def test_ordinary_characters_are_not_reported(source, translated):
    result = analyze_format_diagnostics(source, translated, kind="lang")
    assert not result.has_advisory("hidden_character")
