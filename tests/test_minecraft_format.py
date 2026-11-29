"""Minecraft 格式碼共用解析、reset 政策、定位與樣式預覽的回歸測試。"""

from __future__ import annotations

from collections import Counter

import pytest

from translation_tool.core.format_diagnostics import analyze_format_diagnostics
from translation_tool.translation_db.models import QualityFilter
from translation_tool.translation_db.quality import (
    format_quality_comparison,
    matches_quality,
    quality_state,
    repair_input_issues_for_kind,
    repair_output_issues_for_kind,
    token_issues_for_kind,
    translation_issues,
)

FTB = "ftb_quest_lang"

CASES: dict[str, tuple[str, str]] = {
    "A": (
        (
            "&5The Eye of Abyss&r will take you to the &5Sunken City&r to fight the "
            "&5Leviathan"
        ),
        "&5深淵眼眸&r會帶你前往&5沉沒之城&r，與&5利維坦&r戰鬥",
    ),
    "B": (
        (
            "&8The Stone Golem &rcan only be summoned with a &6Golem Ritual&r while "
            "being in &4The Nether"
        ),
        "&8石頭魔像&r只能在&4地獄&r中透過&6魔像儀式&r召喚。",
    ),
    "C": (
        (
            "If you cannot find &belectrotine&r in the Nether, you can create it by "
            "mixing electrum and redstone in a &eMixer&r on &aProgram 1"
        ),
        (
            "如果你在地獄找不到&b電磁石&r，可以在&e混合機&r中使用&a程式 1&r"
            "混合金銀合金與紅石來製作"
        ),
    ),
    "D": (
        (
            "An alternative here could be to set up your autocrafting in something "
            "like an &aRFTools Crafter"
        ),
        "另一種方法是使用&aRFTools 合成器&r之類的裝置來設定自動合成",
    ),
    "E": (
        (
            "Filter Casings are necessary to actually filter out bad particulates from "
            "the air and make the room &eclean"
        ),
        "必須使用過濾外殼，才能有效濾除空氣中的有害微粒，使房間保持&e潔淨",
    ),
    "F": (
        (
            "&6Fuel&r is hard to get; it &arequires venturing out&r to the ocean, "
            "looking for &boil spouts&r. The &3Cryo Freezer&r introduces a new way to "
            "obtain a better fuel &3Cryo Fuel&r. &3Cryo Fuel&r is much more efficient "
            "than &arefined fuel&r, allowing you to launch a rocket with just one "
            "&9bucket&r."
        ),
        (
            "&6燃料&r很難取得；你&a必須冒險前往&r海洋，尋找&b石油噴口&r。"
            "&3低溫冷凍機&r提供了一種取得更優質燃料&3低溫燃料&r的新方法。"
            "&3低溫燃料&r比&a精煉燃料&r的效率高得多，只需一&9桶&r就能發射火箭。"
        ),
    ),
}


def _blocking(
    source: str, translated: str, kind: str = FTB
) -> list[tuple[str, str, int]]:
    return [
        (issue.direction, issue.identifier, abs(issue.delta))
        for issue in analyze_format_diagnostics(
            source, translated, kind=kind
        ).diagnostics
    ]


def _advisories(source: str, translated: str, kind: str = FTB) -> tuple[str, ...]:
    return analyze_format_diagnostics(source, translated, kind=kind).advisories


def _section(text: str) -> str:
    return text.replace("&", "§")


# ------------------------------------------------------------------ reset 政策


@pytest.mark.parametrize("name", sorted(CASES))
@pytest.mark.parametrize("kind", ["ftb_quest_lang", "ftb_quests"])
def test_reported_cases_have_no_blocking_mismatch(name, kind):
    source, translated = CASES[name]
    result = analyze_format_diagnostics(source, translated, kind=kind)
    assert result.diagnostics == ()
    assert result.advisories == ()
    assert quality_state(source, translated, kind=kind)[0] == "consistent"


@pytest.mark.parametrize("name", sorted(CASES))
def test_reported_cases_pass_in_reverse_direction(name):
    source, translated = CASES[name]
    assert _blocking(translated, source) == []


@pytest.mark.parametrize("name", sorted(CASES))
@pytest.mark.parametrize("kind", ["lang", "kubejs_lang", FTB])
def test_section_sign_cases_follow_the_same_reset_policy(name, kind):
    source, translated = (_section(text) for text in CASES[name])
    assert _blocking(source, translated, kind) == []


@pytest.mark.parametrize(
    ("source", "translated"),
    [
        ("&aGreen&r tail", "&a綠色&r&r 尾端"),
        ("&aGreen&r tail", "&r&a綠色&r 尾端"),
        ("&aGreen&r tail", "&a綠色&r 尾端&r"),
        ("&aGreen&r&r tail", "&a綠色&r 尾端"),
        ("§aGreen§r tail", "§a綠色§r§r 尾端"),
    ],
)
def test_redundant_resets_do_not_block(source, translated):
    assert _blocking(source, translated) == []


@pytest.mark.parametrize(
    ("source", "translated"),
    [
        # 拿掉 reset 讓樣式蓋住原本沒有樣式的文字
        ("&aGreen&r tail", "&a綠色 尾端"),
        # 多加 reset 切開原本整段套用樣式的內容
        ("&cDo not touch&r", "&c請勿&r觸摸&r"),
        # reset 緊接在格式碼後面，樣式沒有套到任何文字
        ("say &aGreen word", "說&a&r綠色詞"),
        # 原文結尾刻意留著樣式給後面接上的文字
        ("Value: &a", "數值：&a&r"),
        # 同時少了非 reset 格式碼時，reset 差異照舊回報
        ("You &2x &lfoo &r", "你 x foo "),
    ],
)
def test_provable_reset_violations_still_block(source, translated):
    assert any(item[1] == "&r" for item in _blocking(source, translated))


def test_trailing_reset_removal_depends_on_kind():
    source, translated = "Press &aStart&r", "按下&a開始"
    assert _blocking(source, translated, FTB) == []
    assert _advisories(source, translated, FTB)
    assert _blocking(_section(source), _section(translated), "lang") == [
        ("missing", "§r", 1)
    ]


def test_uncertain_reset_changes_are_advisory_not_blocking():
    source = "x &aGreen&r y"
    translated = "甲 &a綠色 乙"
    result = analyze_format_diagnostics(source, translated, kind=FTB)
    assert result.diagnostics == () and not result.has_issues
    assert result.advisories
    assert any("需人工確認" in line for line in result.summary_lines)


def test_ampersand_reset_stays_strict_when_the_field_has_no_ampersand_codes():
    assert _blocking("Hello", "&r你好", "lang") == [("extra", "&r", 1)]


def test_literal_reset_in_url_query_stays_strict():
    source = "&aOpen&r https://example.com/?a=1&r=2 now"
    assert _blocking(source, "&a開啟&r https://example.com/?a=1 現在") == [
        ("missing", "&r", 1)
    ]


@pytest.mark.parametrize(
    ("source", "translated", "expected"),
    [
        ("&aGreen&r tail", "綠色&r 尾端", ("missing", "&a", 1)),
        ("&aGreen&r tail", "&b綠色&r 尾端", ("extra", "&b", 1)),
        ("&lBold&r tail", "粗體&r 尾端", ("missing", "&l", 1)),
        ("§cRed§r tail", "§9紅色§r 尾端", ("missing", "§c", 1)),
    ],
)
def test_color_and_style_codes_keep_the_strict_count_contract(
    source, translated, expected
):
    assert expected in _blocking(source, translated)


# ------------------------------------------------------------------ 各入口一致


@pytest.mark.parametrize("name", sorted(CASES))
@pytest.mark.parametrize("prefix", ["&", "§"])
def test_every_quality_gate_agrees_with_the_shared_diagnostics(name, prefix):
    source, translated = (text.replace("&", prefix) for text in CASES[name])
    assert translation_issues(source, translated, kind=FTB) == []
    assert translation_issues(source, translated, kind=FTB, repair=True) == []
    assert token_issues_for_kind(source, translated, kind=FTB) == []
    assert repair_output_issues_for_kind(source, translated, kind=FTB) == []
    assert repair_input_issues_for_kind(source, translated, kind=FTB) == (
        False,
        (),
        False,
    )
    assert format_quality_comparison(source, translated, translated, kind=FTB) == (
        [],
        [],
        (),
    )
    assert matches_quality(
        source, translated, QualityFilter(status="consistent"), kind=FTB
    )
    assert not matches_quality(
        source, translated, QualityFilter(status="mismatch"), kind=FTB
    )


def test_every_quality_gate_still_rejects_a_bleeding_reset():
    source, translated = "§aGreen§r tail", "§a綠色 尾端"
    assert token_issues_for_kind(source, translated, kind=FTB) == ["少了 1 個「§r」"]
    assert translation_issues(source, translated, kind=FTB) == ["少了 1 個「§r」"]
    assert repair_input_issues_for_kind(source, translated, kind=FTB)[0]


# ------------------------------------------------------------------ 定位


def _spans(text: str, token: str) -> list[tuple[int, int]]:
    found, start = [], text.find(token)
    while start != -1:
        found.append((start, start + len(token)))
        start = text.find(token, start + 1)
    return found


def test_replaced_color_codes_report_exact_source_and_candidate_target_positions():
    source, translated = CASES["F"]
    translated = translated.replace("&a", "&b")
    result = analyze_format_diagnostics(source, translated, kind=FTB)
    by_key = {(i.direction, i.identifier): i for i in result.diagnostics}
    assert Counter((d, t, abs(i.delta)) for (d, t), i in by_key.items()) == Counter(
        [("missing", "&a", 2), ("extra", "&b", 2)]
    )
    missing = by_key[("missing", "&a")]
    assert [(s.start, s.end) for s in missing.source_occurrences] == _spans(
        source, "&a"
    )
    assert missing.location_confidence == "exact"
    extra = by_key[("extra", "&b")]
    assert [(s.start, s.end) for s in extra.target_occurrences] == _spans(
        translated, "&b"
    )
    assert len(extra.target_occurrences) == 3
    assert extra.location_confidence == "unknown"
    assert "候選" in extra.summary


def test_deleted_color_codes_are_located_in_the_source():
    source, translated = CASES["F"]
    translated = translated.replace("&a", "")
    (issue,) = analyze_format_diagnostics(source, translated, kind=FTB).diagnostics
    assert (issue.direction, issue.identifier, issue.delta) == ("missing", "&a", -2)
    assert _advisories(source, translated) == ()  # 不把同一個錯誤再提示一次
    assert [(s.start, s.end) for s in issue.source_occurrences] == _spans(source, "&a")
    assert issue.location_confidence == "exact"


def test_color_positions_use_line_and_column_with_unicode_and_crlf():
    source = "😀甲\r\n乙 &aX"
    (issue,) = analyze_format_diagnostics(source, "😀甲\r\n乙 X", kind=FTB).diagnostics
    (span,) = issue.source_occurrences
    assert source[span.start : span.end] == "&a"
    assert (span.line, span.column) == (2, 3)


def test_markup_tag_differences_are_located():
    source = "Found <item>diamond</item> and <item>gold</item>"
    translated = "找到 <item>鑽石</item> 與黃金"
    result = analyze_format_diagnostics(source, translated, kind="kubejs_script")
    opening = next(i for i in result.diagnostics if i.identifier == "<item>")
    assert [(s.start, s.end) for s in opening.source_occurrences] == _spans(
        source, "<item>"
    )
    assert [(s.start, s.end) for s in opening.target_occurrences] == _spans(
        translated, "<item>"
    )


# ------------------------------------------------------------------ 解析核心


def test_scanner_keeps_prefix_case_and_positions():
    from translation_tool.core.minecraft_format import scan_format_codes

    text = "§AUpper &a低 &Z Q&A &x §z"
    assert [
        (c.raw, c.prefix, c.code, c.category, c.start, c.end)
        for c in scan_format_codes(text)
    ] == [
        ("§A", "§", "a", "color", 0, 2),
        ("&a", "&", "a", "color", 8, 10),
    ]
    assert scan_format_codes(text, ampersand=False)[0].raw == "§A"
    assert len(scan_format_codes(text, ampersand=False)) == 1


@pytest.mark.parametrize(
    ("text", "codes"),
    [
        ("&boil spouts and &arefined", ["&b", "&a"]),
        ("Q&A R&D &x", []),
        (r"literal \&a stays", []),
        ("https://x.test/?q=1&b=2&c=3", []),
        ("see https://x.test&r done", ["&r"]),
        ("https://x.test/?q=1 &aok", ["&a"]),
    ],
)
def test_scanner_context_rules(text, codes):
    from translation_tool.core.minecraft_format import scan_format_codes

    assert [c.raw for c in scan_format_codes(text) if not c.literal] == codes


def test_styled_runs_follow_color_reset_and_style_stacking():
    from translation_tool.core.minecraft_format import styled_runs

    runs = styled_runs("&lA&nB&mC&aD&oE&rF")
    assert [(r.text, r.style.color) for r in runs] == [
        ("A", None),
        ("B", None),
        ("C", None),
        ("D", "a"),
        ("E", "a"),
        ("F", None),
    ]
    assert runs[2].style.bold and runs[2].style.underline
    assert runs[2].style.strikethrough
    assert not runs[3].style.bold
    assert runs[4].style.italic
    assert runs[5].style.is_default


@pytest.mark.parametrize(
    ("kind", "source", "expected"),
    [
        ("ftb_quest_lang", "plain", True),
        ("ftb_quests", "plain", True),
        ("kubejs_lang", "plain", True),
        ("lang", "plain", False),
        ("lang", "Q&A and R&b", False),
        ("lang", "&aGreen", True),
        ("lang", "only &r here", False),
        ("patchouli", "§aGreen", False),
    ],
)
def test_ampersand_profile_uses_kind_then_source(kind, source, expected):
    from translation_tool.core.minecraft_format import ampersand_formatting

    assert ampersand_formatting(kind, source) is expected


# ------------------------------------------------------------------ 樣式預覽


def test_preview_renders_ampersand_codes_for_case_b():
    from app.ui.mc_text import MC_COLORS, parse_mc_text

    segments = parse_mc_text(CASES["B"][1], ampersand=True)
    assert "&" not in "".join(s["text"] for s in segments)
    colored = {s["text"]: s["color"] for s in segments if s["color"]}
    assert colored == {
        "石頭魔像": MC_COLORS["8"],
        "地獄": MC_COLORS["4"],
        "魔像儀式": MC_COLORS["6"],
    }
    assert [s["text"] for s in segments if not s["color"]] == [
        "只能在",
        "中透過",
        "召喚。",
    ]


def test_preview_stays_section_only_by_default():
    from app.ui.mc_text import parse_mc_text

    assert parse_mc_text("&aText") == [
        {
            "text": "&aText",
            "color": None,
            "bold": False,
            "italic": False,
            "underline": False,
            "strike": False,
        }
    ]


def test_preview_combines_underline_and_strikethrough():
    import flet as ft

    from app.ui.mc_text import mc_text_spans

    (span,) = mc_text_spans("&n&mboth", "#123456", ampersand=True)
    assert span.style.decoration_color == "#123456"  # 線條跟文字同色才看得見
    assert span.style.decoration == (
        ft.TextDecoration.UNDERLINE | ft.TextDecoration.LINE_THROUGH
    )


def test_preview_widget_uses_the_selected_entry_kind():
    from app.views.moddb.mc_text_preview import MinecraftTextPreview

    preview = MinecraftTextPreview()
    preview.render("&a綠色", kind=FTB, source="&aGreen")
    assert [s.text for s in preview.text.spans] == ["綠色"]
    preview.render("R&D 部門", kind="lang", source="R&D department")
    assert [s.text for s in preview.text.spans] == ["R&D 部門"]


# ------------------------------------------------------------------ 機翻保護層與重試

SHIELD_SOURCE = "Use the &aMixer&r to blend"


def _shielded_item():
    from translation_tool.plugins.shared.rich_text_shield import shield_text

    shielded = shield_text(SHIELD_SOURCE)
    return {
        "kind": "guide",
        "cache_type": "md",
        "text": shielded.clean,
        "source_text": SHIELD_SOURCE,
        "_shielded": shielded,
    }


def _placeholder(item, original: str) -> str:
    return next(
        p.placeholder for p in item["_shielded"].shields if p.original == original
    )


@pytest.mark.parametrize("use_placeholders", [True, False])
def test_shield_gate_accepts_a_harmless_reset_change_and_restores_text(
    use_placeholders,
):
    from translation_tool.core.lm_format_retry import quality_issues
    from translation_tool.core.lm_translator_shared_cache import (
        cache_quality_issues,
        cache_storage_text,
    )

    item = _shielded_item()
    green, reset = _placeholder(item, "&a"), _placeholder(item, "&r")
    answer = f"使用{green}混合機{reset}來攪拌{reset}"
    restored = "使用&a混合機&r來攪拌&r"
    translated = answer if use_placeholders else restored

    assert quality_issues(item, translated) == []
    assert cache_quality_issues(item, translated) == []
    assert cache_storage_text({**item, "text": translated}) == restored


def test_shield_gate_still_rejects_bleeding_reset_and_lost_color():
    from translation_tool.core.lm_translator_shared_cache import cache_quality_issues

    item = _shielded_item()
    green, reset = _placeholder(item, "&a"), _placeholder(item, "&r")

    assert cache_quality_issues(item, f"使用{green}混合機來攪拌")
    assert cache_quality_issues(item, f"使用混合機{reset}來攪拌")
