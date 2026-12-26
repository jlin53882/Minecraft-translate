"""校對畫面的參數對應與模擬預覽：資料來自共用診斷、按需建立、不改動譯文。"""

from __future__ import annotations

from types import SimpleNamespace

import flet as ft

from app.views.moddb.format_diff_viewer import FormatDiffViewer
from app.views.moddb.printf_mapping_panel import (
    MAX_ARGUMENT_ROWS,
    MAX_GRADE_LINES,
    MAX_ORDER_SPANS,
    MAX_PREVIEW_CHARS,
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
    from statistics import median

    from app.views.moddb.format_diff_review import FormatDiffReview

    text = " ".join(f"%{i}$s" for i in range(1, 3001))
    # 每次都量新面板的第一次展開，避免單次排程或 GC 停頓主導結果。
    durations = []
    for _ in range(3):
        review = FormatDiffReview(context_label="條目校對")
        review.render(text, text)
        assert review.printf.body.controls == []
        review.printf.row.value = True
        start = time.perf_counter()
        review.printf._toggle()
        durations.append(time.perf_counter() - start)
        # 只逐一列出前 MAX_ARGUMENT_ROWS 個參數，其餘以預設值模擬並說明
        fields = _fields(review.printf)
        assert len(fields) == MAX_ARGUMENT_ROWS
        texts = _texts(review.printf.box)
        assert (
            f"另有 {3000 - MAX_ARGUMENT_ROWS} 個參數未逐一列出，模擬預覽使用預設值"
            in texts
        )
        assert review.printf.target_preview.value.startswith("參數 1 參數 2")
    assert median(durations) < 1.0, f"首次展開耗時（秒）{durations}"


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


def _walk(control, found: list) -> list:
    found.append(control)
    for child in getattr(control, "controls", None) or []:
        _walk(child, found)
    content = getattr(control, "content", None)
    if content is not None:
        _walk(content, found)
    return found


def _span_count(panel: PrintfMappingPanel) -> int:
    return sum(
        len(getattr(item, "spans", None) or []) for item in _walk(panel.body, [])
    )


def _button(panel: PrintfMappingPanel, prefix: str) -> ft.TextButton:
    return next(
        item
        for item in _walk(panel.body, [])
        if isinstance(item, ft.TextButton) and prefix in str(item.content)
    )


def test_huge_reference_list_caps_spans_grade_lines_and_preview():
    # 2,400 個引用、上百項提示：控制項與 span 數量都有上限，完整資訊可展開成單一文字
    source = " ".join(f"%{n}$s" for n in range(1, 1201)) * 2
    target = " ".join(f"%{n}$s" for n in range(1200, 0, -1)) + " %1$s" * 300
    panel = PrintfMappingPanel()
    panel.update(analyze_format_diagnostics(source, target))
    _open(panel)
    controls = _walk(panel.body, [])
    assert len(controls) < MAX_ARGUMENT_ROWS * 12 + 80
    assert _span_count(panel) <= 2 * (MAX_ORDER_SPANS + 1)
    # 狀態列之後、「參數對應」標題之前是逐行的硬錯誤與提示
    body = panel.body.controls
    section = next(
        number
        for number, item in enumerate(body)
        if "參數對應" in " ".join(str(getattr(c, "value", "")) for c in _walk(item, []))
    )
    grade_texts = [item for item in body[1:section] if isinstance(item, ft.Text)]
    assert 0 < len(grade_texts) <= MAX_GRADE_LINES
    assert len(panel.target_preview.value) <= MAX_PREVIEW_CHARS + 80
    assert "預覽已截斷" in panel.target_preview.value

    hidden = 2400 - MAX_ORDER_SPANS
    button = _button(panel, "個引用")
    assert f"{hidden:,}" in str(button.content)
    button.on_click(None)
    expanded = [
        item
        for item in _walk(panel.body, [])
        if isinstance(item, ft.Text)
        and item.selectable
        and "%1200$s" in str(item.value)
    ]
    assert expanded, "展開後完整順序以可選取文字顯示"
    assert _span_count(panel) <= 2 * (MAX_ORDER_SPANS + 1)  # 展開不增加 span
    _button(panel, "收合").on_click(None)
    assert not any(
        isinstance(item, ft.Text) and "%1200$s" in str(item.value)
        for item in _walk(panel.body, [])
    )


def test_order_line_marks_uncertain_index():
    # 「50% de」之後的 %s 編號不確定：順序列顯示 [?]，不假裝是第 1 個參數
    panel = PrintfMappingPanel()
    panel.update(analyze_format_diagnostics("50% de chance: %s", "50% 機率：%1$s"))
    _open(panel)
    spans = [
        span.text
        for item in _walk(panel.body, [])
        for span in getattr(item, "spans", None) or []
    ]
    assert "[?]%s " in spans
    assert "[1]%1$s " in spans


def test_switching_entry_resets_simulated_values_but_editing_keeps_them():
    panel = PrintfMappingPanel()
    panel.update(analyze_format_diagnostics("Sword %s", "劍 %s"))
    _open(panel)
    (field,) = _fields(panel)
    field.value = "DIAMOND"
    field.on_change(SimpleNamespace(control=field, page=None))
    # 同一條目改譯文：保留輸入
    panel.update(analyze_format_diagnostics("Sword %s", "%s 之劍"))
    assert panel.target_preview.value == "DIAMOND 之劍"
    # 換了條目（原文不同）：不沿用上一條目的模擬值
    panel.update(analyze_format_diagnostics("Biome %s", "生態域 %s"))
    assert "DIAMOND" not in panel.source_preview.value
    assert panel.source_preview.value == "Biome 參數 1"


def test_newline_only_text_can_open_the_panel():
    panel = PrintfMappingPanel()
    panel.update(analyze_format_diagnostics("a%n b", "甲%n 乙"))
    assert panel.control.visible
    _open(panel)
    assert panel.source_preview.value == "a\n b"
    # 譯文刪掉 %n：硬錯誤時也能開啟面板查看
    result = analyze_format_diagnostics("a%n b", "甲 乙")
    assert result.has_issues
    panel.update(result)
    assert panel.control.visible
