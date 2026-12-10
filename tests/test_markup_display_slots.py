"""尖括號欄位：可證明是顯示文字的欄位可以翻譯（外部尖括號保留），控制標記照常保護。"""

from __future__ import annotations

import pytest

from translation_tool.core.format_diagnostics import analyze_format_diagnostics

KIND = "kubejs_lang"  # 自訂標記由這類文字使用（ATM10 實際資料的情境）


@pytest.mark.parametrize(
    ("source", "translated"),
    [
        ("<Desligado>", "<關閉>"),  # 單一狀態標籤
        ("<Enabled>", "<已啟用>"),
        ("<Unknown>", "<未知>"),
        ("$(c)/stopbattle <alvo>$()", "$(c)/stopbattle <目標>$()"),  # 指令用法行
        (
            "Ajusta\n/tbalignment <jogador> <show|set> <quantidade>",
            "調整\n/tbalignment <玩家> <show|set> <數值>",
        ),
        ("/tb player [entity] <Targetentity>", "/tb player [entity] <targetEntity>"),
        ("<b>Text</b>", "<b>文字</b>"),  # 已支援的成對標記
    ],
)
def test_display_slots_can_be_translated(source, translated):
    result = analyze_format_diagnostics(source, translated, kind=KIND)
    assert not result.has_issues, result.summary_lines


@pytest.mark.parametrize(
    ("source", "translated"),
    [
        ("<Enabled>", "已啟用"),  # 外部尖括號不見
        ("<br>", "<換行>"),  # 控制標記
        ("<player>", "<玩家>"),  # 小寫識別字：用途不明，不放寬
        ("Hello <player>!", "你好 <玩家>！"),
        (
            "/give <player> <item>",
            "/give <玩家> <物品>",
        ),  # 已知控制名稱即使在指令行也保護
        ("<b>Text</b>", "<b>文字"),  # 成對標記缺少結尾
        ("/cmd <alvo> <x>", "/cmd <目標>"),  # 欄位數量不同
    ],
)
def test_control_tags_and_broken_structure_are_still_reported(source, translated):
    result = analyze_format_diagnostics(source, translated, kind=KIND)
    assert result.has_issues


def test_paired_tags_with_spacing_are_not_command_slots():
    source = "/cmd <widget>text</widget >"
    translated = "/cmd <other>text</widget >"
    assert analyze_format_diagnostics(source, translated, kind=KIND).has_issues
    assert analyze_format_diagnostics(
        "/cmd <slot/>", "/cmd <欄位/>", kind=KIND
    ).has_issues


def test_command_slot_cannot_mask_lost_protected_tag():
    source = "/cmd <dest>\nValue: <widget>"
    translated = "/cmd <widget>\nValue: new"
    assert analyze_format_diagnostics(source, translated, kind=KIND).has_issues


def test_command_slots_cannot_move_between_lines():
    source = "/first <alpha>\n/second <beta>"
    translated = "/first <甲> <乙>\n/second"
    assert analyze_format_diagnostics(source, translated, kind=KIND).has_issues
    assert not analyze_format_diagnostics(
        source, "/first <甲>\n/second <乙>", kind=KIND
    ).has_issues


def test_slot_cannot_move_to_another_command_without_slots():
    source = "/give <destination>\n/time set day"
    translated = "/give\n/time set day <新目的地>"
    assert analyze_format_diagnostics(source, translated, kind=KIND).has_issues


def test_batch_comparison_rechecks_translated_slots():
    from translation_tool.translation_db.quality import format_quality_comparison

    before, after, deltas = format_quality_comparison(
        "<Enabled>", "<關閉>", "關閉", kind=KIND
    )
    assert not before
    assert after
    assert deltas


def test_slots_follow_their_command():
    source = "/give <destination>\n/time set day"
    translated = "/time set day <目標>\n/give"
    assert analyze_format_diagnostics(source, translated, kind=KIND).has_issues


def test_whitespace_only_slot_does_not_replace_argument():
    assert analyze_format_diagnostics(
        "/give <destination>", "/give < >", kind=KIND
    ).has_issues


def test_translated_command_name_restored_keeps_positional_slot_match():
    # 原文的指令名稱是翻譯過的，譯文改回實際指令；欄位仍在同一行
    source = (
        "Телепортировать игрока\n/tbтелепортировать игрока [сущность] <Targetentity>"
    )
    translated = "傳送玩家\n/tbteleport player [entity] <targetEntity>"
    assert not analyze_format_diagnostics(source, translated, kind=KIND).has_issues


def test_renamed_command_does_not_hide_slot_lost_by_unchanged_command():
    source = "/give <recipient>\n/weather <duration>\n/help"
    translated = "/give <目標>\n/other <時間>\n/weather"
    assert analyze_format_diagnostics(source, translated, kind=KIND).has_issues


def test_repeated_command_lines_keep_their_own_slots():
    source = "/team join <equipe>\n/team leave"
    translated = "/team join\n/team leave <隊伍>"
    assert analyze_format_diagnostics(source, translated, kind=KIND).has_issues
