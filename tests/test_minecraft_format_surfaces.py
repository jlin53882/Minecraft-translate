"""格式政策在各個使用端的表現：差異高亮、草稿標示、舊旗標重算與邊界字元。"""

from __future__ import annotations

import flet as ft
import pytest

from app.ui.design import C
from app.ui.mc_text import parse_mc_text
from app.views.moddb.format_diff_review import FormatDiffReview
from app.views.moddb.format_diff_viewer import FormatDiffViewer
from app.views.moddb.format_issue_rendering import editor_hint_notes
from tests.test_minecraft_format import CASES, FTB
from translation_tool.core.format_diagnostics import analyze_format_diagnostics
from translation_tool.translation_db import ScanItem, TranslationDB, quality_flags
from translation_tool.translation_db.models import EntryFilter, QualityFilter
from translation_tool.translation_db.quality import (
    format_quality_comparison,
    translation_issues,
)
from translation_tool.translation_db.schema import SRC_AI

SOURCE_F = CASES["F"][0]
REPLACED_F = CASES["F"][1].replace("&a", "&b")
DELETED_F = CASES["F"][1].replace("&a", "")


def _walk(control):
    yield control
    for name in ("content", "controls", "label"):
        child = getattr(control, name, None)
        if isinstance(child, list):
            for item in child:
                yield from _walk(item)
        elif isinstance(child, ft.Control):
            yield from _walk(child)


def _texts(control) -> list[str]:
    return [
        item.value
        for item in _walk(control)
        if isinstance(item, ft.Text) and item.value
    ]


def _span_texts(control) -> list[ft.Text]:
    return [item for item in _walk(control) if isinstance(item, ft.Text) and item.spans]


def _joined(text: ft.Text) -> str:
    return "".join(span.text or "" for span in text.spans)


def _marked(text: ft.Text) -> list[tuple[str, str]]:
    return [
        (span.text, span.style.bgcolor)
        for span in text.spans
        if span.style is not None and span.style.bgcolor is not None
    ]


# ------------------------------------------------------------------ 差異高亮


def test_review_panels_highlight_missing_in_source_and_extra_in_target():
    review = FormatDiffReview(context_label="測試")
    review.render(SOURCE_F, REPLACED_F, kind=FTB)
    source, target = _span_texts(review.control)

    assert _joined(source) == SOURCE_F
    assert _joined(target) == REPLACED_F
    assert _marked(source) == [("&a", C.GOLD_BG)] * 2
    assert _marked(target) == [("&b", C.RED_BG)] * 3


def test_review_panels_highlight_deleted_codes_only_in_the_source():
    review = FormatDiffReview(context_label="測試")
    review.render(SOURCE_F, DELETED_F, kind=FTB)
    source, target = _span_texts(review.control)

    assert _marked(source) == [("&a", C.GOLD_BG)] * 2
    assert _marked(target) == []
    assert _joined(target) == DELETED_F


def test_review_does_not_highlight_harmless_resets():
    review = FormatDiffReview(context_label="測試")
    review.render(*CASES["B"], kind=FTB)
    source, target = _span_texts(review.control)

    assert _marked(source) == [] and _marked(target) == []
    assert "格式檢查通過；reset 數量可隨語序增減。" in _texts(review.control)


def test_review_highlights_markup_tags():
    review = FormatDiffReview(context_label="測試")
    source_text = "Found <item>diamond</item>"
    review.render(source_text, "找到鑽石", kind="kubejs_script")
    source, _target = _span_texts(review.control)

    assert _joined(source) == source_text
    assert [text for text, _color in _marked(source)] == ["<item>", "</item>"]


def test_compact_viewer_highlights_both_sides_without_losing_text():
    viewer = FormatDiffViewer()
    viewer.row.value = True
    result = analyze_format_diagnostics(SOURCE_F, REPLACED_F, kind=FTB)
    viewer.render(SOURCE_F, REPLACED_F, result, kind=FTB)

    marks = {
        name: [s.text for s in text.spans if s.style and s.style.bgcolor]
        for name, text in (("source", viewer.src), ("target", viewer.tw))
    }
    assert marks == {"source": ["&a", "&a"], "target": ["&b", "&b", "&b"]}
    # 精簡檢視把換行畫成符號；這兩段沒有換行，文字必須完整
    assert _joined(viewer.src) == SOURCE_F
    assert _joined(viewer.tw) == REPLACED_F


# ------------------------------------------------------------------ 需人工確認


def test_advisories_are_shown_separately_from_blocking_issues():
    source, translated = "x &aGreen&r y", "甲 &a綠色 乙"
    review = FormatDiffReview(context_label="測試")
    result = review.render(source, translated, kind=FTB)

    assert not result.has_issues
    assert any(t.startswith("需人工確認：") for t in _texts(review.control))
    assert any(n.startswith("需人工確認：") for n in editor_hint_notes(result))
    assert all(_marked(text) == [] for text in _span_texts(review.control))


# ------------------------------------------------------------------ 邊界字元


@pytest.mark.parametrize(
    "newline",
    ["\r\n", "\n", r"\n"],
    ids=["crlf", "lf", "literal"],
)
def test_reset_policy_and_preview_survive_line_breaks_and_emoji(newline):
    source = f"😀 &aGreen{newline}&r tail"
    translated = f"😀 &a綠色&r{newline}尾端"

    result = analyze_format_diagnostics(source, translated, kind=FTB)
    assert not any(issue.identifier == "&r" for issue in result.diagnostics)
    visible = "".join(s["text"] for s in parse_mc_text(translated, ampersand=True))
    assert visible == f"😀 綠色{newline}尾端"


@pytest.mark.parametrize(
    "text",
    ["&", "§", "abc&", "<item>開頭沒有結尾", "</> <a <b>", "$(l:x/&a)連結$()", "&r&r"],
)
def test_malformed_input_never_loses_characters(text):
    result = analyze_format_diagnostics(text, text, kind=FTB)
    assert result.diagnostics == ()
    review = FormatDiffReview(context_label="測試")
    review.render(text, text + "&a", kind=FTB)
    source, target = _span_texts(review.control)
    assert (_joined(source), _joined(target)) == (text, text + "&a")


def test_color_code_inside_a_patchouli_macro_is_counted_once():
    source = "$(l:x/&a)link$() &aGreen&r"
    result = analyze_format_diagnostics(
        source, "$(l:x/&a)連結$() 綠&r", kind="patchouli"
    )
    color = [i for i in result.diagnostics if i.identifier == "&a"]
    assert [(i.direction, i.delta) for i in color] == [("missing", -1)]
    spans = [(s.start, s.end) for i in color for s in i.source_occurrences]
    assert len(spans) == len(set(spans))


@pytest.mark.parametrize(
    ("translated", "expected"),
    [
        # § 一律比對數量；原文空白時沒有依據可以放寬
        ("§r你好", [("extra", "§r")]),
        # & 只在原文用到時才比對
        ("&r你好", []),
    ],
)
def test_unknown_source_is_never_relaxed(translated, expected):
    result = analyze_format_diagnostics("", translated, kind=FTB)
    assert result.relaxed_resets == ()
    assert [(i.direction, i.identifier) for i in result.diagnostics] == expected


# ------------------------------------------------------------------ 舊資料庫


def _rows(db, status: str) -> set[str]:
    criteria = EntryFilter(version="1.21.1", quality=QualityFilter(status=status))
    return {row.key for row in db.list_entries(criteria=criteria, limit=None)[0]}


def _user_data(db) -> list[tuple]:
    tables = ("entry", "translation", "effective")
    snapshot = []
    for table in tables:
        columns = [
            r[1] for r in db._q(f"PRAGMA table_info({table})") if r[1] != "qflags"
        ]
        snapshot.extend(
            (table, *row)
            for row in db._q(f"SELECT {', '.join(columns)} FROM {table} ORDER BY 1")
        )
    return snapshot


def test_flags_from_the_strict_reset_rule_are_rebuilt_without_touching_data(
    tmp_path,
):
    path = tmp_path / "strict-reset.db"
    first = TranslationDB(path)
    first.ingest(
        "1.21.1",
        [
            ScanItem(FTB, "quests", "case.a", *CASES["A"], source=SRC_AI),
            ScanItem(
                FTB, "quests", "bleed", "&aGreen&r tail", "&a綠色 尾端", source=SRC_AI
            ),
        ],
    )
    with first._tx() as conn:
        # 舊版把任何 reset 數量差異都算成不一致
        conn.execute("UPDATE entry SET qflags=?", (quality_flags.BITS["mismatch"],))
        conn.execute("UPDATE meta SET value='13' WHERE key='quality_schema_version'")
    before = _user_data(first)
    first.close()

    reader = TranslationDB(path, readonly=True)
    try:
        assert not reader._quality_flags_ready()
        assert _rows(reader, "mismatch") == {"bleed"}
        assert _rows(reader, "consistent") == {"case.a"}
    finally:
        reader.close()

    migrated = TranslationDB(path)
    try:
        assert migrated._quality_flags_ready()
        assert migrated.verify_quality_flags() == []
        assert _rows(migrated, "mismatch") == {"bleed"}
        assert _rows(migrated, "consistent") == {"case.a"}
        repairable = list(migrated.iter_repairable_translation_entries("1.21.1"))
        assert len(repairable) == 1
        assert _user_data(migrated) == before
    finally:
        migrated.close()


@pytest.mark.parametrize("kind", [FTB, "lang"])
@pytest.mark.parametrize("source", ["Hello§r", "§rHello", "A§rB"])
@pytest.mark.parametrize(
    "before, after", [("你好", ""), ("你好", "。"), ("", "你好"), ("你好", "甲")]
)
def test_batch_comparison_judges_each_side_by_its_own_text(kind, source, before, after):
    old, new, _ = format_quality_comparison(source, before, after, kind=kind)

    assert old == translation_issues(source, before, kind=kind)
    assert new == translation_issues(source, after, kind=kind)
