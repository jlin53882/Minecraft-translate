"""校對畫面的參數對應與模擬預覽：資料來自共用診斷、按需建立、不改動譯文。"""

from __future__ import annotations

from types import SimpleNamespace

import flet as ft

from app.views.moddb.format_diff_viewer import FormatDiffViewer
from app.views.moddb.printf_mapping_panel import (
    MAX_ARGUMENT_ROWS,
    SIMULATION_NOTICE,
    PrintfMappingPanel,
)
from tests.test_minecraft_format_surfaces import _texts
from translation_tool.core.format_diagnostics import analyze_format_diagnostics


def _open(panel: PrintfMappingPanel) -> None:
    panel.row.value = True
    panel._toggle()


def _fields(panel: PrintfMappingPanel) -> list[ft.TextField]:
    found: list[ft.TextField] = []

    def walk(control) -> None:
        if isinstance(control, ft.TextField):
            found.append(control)
        for child in getattr(control, "controls", None) or []:
            walk(child)
        content = getattr(control, "content", None)
        if content is not None:
            walk(content)

    walk(panel.body)
    return found


def test_reorder_shows_mapping_and_same_simulated_values_on_both_sides():
    result = analyze_format_diagnostics("Crafted %s in %s", "已在 %2$s 內合成 %1$s")
    panel = PrintfMappingPanel()
    panel.update(result)
    assert panel.control.visible and not panel.box.visible
    assert panel.body.controls == []  # 收合時不建立內容
    _open(panel)
    texts = _texts(panel.box)
    assert "參數契約一致" in texts
    assert any(t.startswith("參數順序調換：") for t in texts)
    assert SIMULATION_NOTICE in texts
    assert panel.source_preview.value == "Crafted 參數 1 in 參數 2"
    assert panel.target_preview.value == "已在 參數 2 內合成 參數 1"

    first, second = _fields(panel)
    first.value = "物品 A"
    first.on_change(SimpleNamespace(control=first, page=None))
    second.value = "工作站 B"
    second.on_change(SimpleNamespace(control=second, page=None))
    assert panel.source_preview.value == "Crafted 物品 A in 工作站 B"
    assert panel.target_preview.value == "已在 工作站 B 內合成 物品 A"
    # 預覽不改動診斷結果與文字
    assert result.target_text == "已在 %2$s 內合成 %1$s"


def test_type_swap_is_shown_as_hard_error():
    panel = PrintfMappingPanel()
    panel.update(analyze_format_diagnostics("%s %d", "%d %s"))
    _open(panel)
    texts = _texts(panel.box)
    assert "參數契約不一致（硬錯誤）" in texts
    assert any(t.startswith("硬錯誤：") for t in texts)


def test_numeric_preview_and_invalid_input():
    panel = PrintfMappingPanel()
    panel.update(analyze_format_diagnostics("%5.2f%% of %d", "%2$d 的 %1$5.2f%%"))
    _open(panel)
    assert panel.source_preview.value == "12.34% of 42"
    assert panel.target_preview.value == "42 的 12.34%"
    number = _fields(panel)[1]
    number.value = "abc"  # 不是整數：預覽顯示原文與原因，不拋例外
    number.on_change(SimpleNamespace(control=number, page=None))
    assert "無法模擬" in panel.source_preview.value


def test_unparseable_and_plain_texts():
    panel = PrintfMappingPanel()
    panel.update(analyze_format_diagnostics("50% de chance: %s", "50% 機率：%s"))
    _open(panel)
    assert "無法模擬" in panel.source_preview.value
    panel.update(analyze_format_diagnostics("Plain", "純文字"))
    assert not panel.control.visible and not panel.box.visible


def test_long_text_is_rendered_once_per_result():
    source = "%s " * 300
    result = analyze_format_diagnostics(source, source)
    panel = PrintfMappingPanel()
    panel.update(result)
    _open(panel)
    built = panel.body.controls
    panel.update(result)  # 同一結果不重建
    assert panel.body.controls is built


def test_shared_viewer_hosts_the_panel():
    viewer = FormatDiffViewer()
    viewer.render("Crafted %s in %s", "已在 %2$s 內合成 %1$s")
    assert viewer.printf.control in viewer.control.controls
    assert viewer.printf.control.visible
    assert "【參數順序調換】" in viewer.summary.value


def test_review_component_used_by_entry_screens_hosts_the_panel():
    from app.views.moddb.format_diff_review import FormatDiffReview

    review = FormatDiffReview(context_label="條目校對")
    review.render("Crafted %s in %s", "已在 %2$s 內合成 %1$s")
    controls = review.control.content.controls
    assert review.printf.control in controls
    assert review.printf.control.visible
    review.printf.row.value = True
    review.printf._toggle()  # 未掛上頁面時切換不拋例外
    assert review.printf.source_preview.value == "Crafted 參數 1 in 參數 2"


def test_simulated_value_resets_when_argument_type_changes():
    from app.views.moddb.format_diff_review import FormatDiffReview

    review = FormatDiffReview(context_label="條目校對")
    review.render("Name: %s", "名稱：%s")
    review.printf.row.value = True
    review.printf._toggle()
    review.render("Count: %d", "數量：%d")
    review.printf._toggle()
    assert review.printf.source_preview.value == "Count: 42"


def test_expanding_long_entry_stays_fast():
    import time

    from app.views.moddb.format_diff_review import FormatDiffReview

    text = " ".join(f"%{i}$s" for i in range(1, 3001))
    review = FormatDiffReview(context_label="條目校對")
    review.render(text, text)
    review.printf.row.value = True
    start = time.perf_counter()
    review.printf._toggle()
    assert time.perf_counter() - start < 1.0
    # 只逐一列出前 MAX_ARGUMENT_ROWS 個參數，其餘以預設值模擬並說明
    fields = _fields(review.printf)
    assert len(fields) == MAX_ARGUMENT_ROWS
    texts = _texts(review.printf.box)
    assert (
        f"另有 {3000 - MAX_ARGUMENT_ROWS} 個參數未逐一列出，模擬預覽使用預設值" in texts
    )
    assert review.printf.target_preview.value.startswith("參數 1 參數 2")


def test_sample_value_change_updates_preview_controls_directly(monkeypatch):
    """面板在隔離的編輯卡或對話框內：直接更新預覽控制項，不呼叫 page.update()。"""
    result = analyze_format_diagnostics("Crafted %s in %s", "已在 %2$s 內合成 %1$s")
    panel = PrintfMappingPanel()
    panel.update(result)
    _open(panel)
    updated: list[str] = []
    monkeypatch.setattr(
        type(panel.source_preview),
        "update",
        lambda control: updated.append(control.value),
    )
    page = SimpleNamespace(update=lambda: updated.append("page"))
    first, _second = _fields(panel)
    first.value = "物品 A"
    first.on_change(SimpleNamespace(control=first, page=page))
    assert updated == ["Crafted 物品 A in 參數 2", "已在 參數 2 內合成 物品 A"]
