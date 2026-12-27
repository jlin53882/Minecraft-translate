"""條目校對的「完整歷史」視窗：篩選、翻頁、預覽、確認、取消與帶入編輯器。"""

from __future__ import annotations

from types import SimpleNamespace

import flet as ft
import pytest

from app.views.moddb import background_read, entries_panel, history_dialog
from tests.conftest import mock_page
from tests.entry_protection_support import dump
from tests.history_restore_support import VERSION, event_of, save, scan, state
from translation_tool.translation_db import TranslationDB


def walk(control):
    """控制項與它底下的所有控制項。"""
    yield control
    for name in ("title", "content", "controls", "actions"):
        child = getattr(control, name, None)
        for item in child if isinstance(child, list) else [child]:
            if isinstance(item, ft.Control):
                yield from walk(item)


def label_of(button):
    content = button.content
    if isinstance(content, str):
        return content
    return "".join(c.value for c in walk(content) if isinstance(c, ft.Text))


def buttons(root, text):
    return [c for c in walk(root) if isinstance(c, ft.Button) and label_of(c) == text]


def press(panel, root, text, index=0):
    """按下按鈕，並跑完排回畫面執行緒的工作。"""
    button = buttons(root, text)[index]
    assert not button.disabled
    button.on_click(None)
    panel._page._run_all_tasks()


def texts(root):
    found = []
    for control in walk(root):
        if isinstance(control, ft.Text):
            spans = control.spans or []
            found.append((control.value or "") + "".join(s.text or "" for s in spans))
    return "\n".join(found)


@pytest.fixture
def panel(tmp_path, monkeypatch):
    db = TranslationDB(tmp_path / "a.db")
    entry_id = scan(db)
    save(db, entry_id, *(f"譯{n}" for n in range(25)))
    page = mock_page()
    page.run_thread = lambda target: target()
    shown = []
    page.show_dialog = shown.append
    page.pop_dialog = lambda: shown.pop()
    snacks = []
    for module in (history_dialog, history_dialog.entry_writes):
        monkeypatch.setattr(
            module, "show_snack", lambda _p, text, *_a: snacks.append(text)
        )
    made = entries_panel.EntriesPanel(page, lambda: db)
    made._edit_debounce = SimpleNamespace(
        call=lambda fn, *a: fn(*a), cancel=lambda: None
    )
    made.version = VERSION
    made.refresh()
    page._run_all_tasks()
    made.shown, made.snacks = shown, snacks
    yield made
    db.close()


@pytest.fixture
def dialog(panel):
    press(panel, panel.history_col, "查看完整歷史")
    return panel.shown[-1]


def test_pages_and_filters(panel, dialog):
    assert "第 1–20 筆，符合 25 筆" in texts(dialog)
    assert "歷史封存啟用中" in texts(dialog)
    press(panel, dialog, "較舊")
    assert "第 21–25 筆" in texts(dialog) and "超出保留筆數" in texts(dialog)
    assert buttons(dialog, "較舊")[0].disabled
    (batch,) = [
        c for c in walk(dialog) if isinstance(c, ft.TextField) and c.label == "批次"
    ]
    batch.value = event_of(panel.db(), panel.selected.id, "譯3").raw["batch"]
    press(panel, dialog, "查詢")
    assert "符合 1 筆" in texts(dialog)
    start = next(
        c for c in walk(dialog) if isinstance(c, ft.TextField) and c.label == "起始日"
    )
    start.value = "2026/01/01"
    press(panel, dialog, "查詢")
    assert "日期" in panel.snacks[-1]


def test_restore_from_dialog_updates_editor_and_history(panel, dialog):
    db, entry_id = panel.db(), panel.selected.id
    press(panel, dialog, "回到操作前…")
    shown = texts(dialog)
    assert "譯23" in shown and "譯24" in shown and "回復會新增一筆歷史" in shown
    press(panel, dialog, "確認回復")
    assert state(db, entry_id).zh_tw == "譯23"
    assert panel.tw_field.value == "譯23"
    assert "已回復" in panel.snacks[-1]
    assert "符合 26 筆" in texts(dialog)  # 回到清單，看得到新增的這一筆


def test_cancel_writes_nothing(panel, dialog):
    before = dump(panel.db().path)
    press(panel, dialog, "回到操作前…")
    press(panel, dialog, "返回歷史")
    assert "符合 25 筆" in texts(dialog)
    press(panel, dialog, "關閉")
    assert panel.shown == [] and dump(panel.db().path) == before


def test_change_after_preview_is_reported_and_not_written(panel, dialog):
    db, entry_id = panel.db(), panel.selected.id
    press(panel, dialog, "回到操作前…")
    save(db, entry_id, "別人改的", "譯24")
    press(panel, dialog, "確認回復")
    assert state(db, entry_id).zh_tw == "譯24"
    assert "重新預覽" in panel.snacks[-1]
    assert "重新預覽" in texts(dialog)  # 提示會被視窗遮住，視窗內也要看得到
    assert "符合 27 筆" in texts(dialog)


def test_blocked_preview_cannot_be_confirmed(panel, dialog):
    press(panel, dialog, "回到操作後…")
    assert "目前已經是這個內容" in texts(dialog)
    assert buttons(dialog, "確認回復")[0].disabled


def test_view_only_event_explains_why(panel):
    db = panel.db()
    db._conn.execute("UPDATE history SET new_checker=NULL, prev_checker=NULL")
    db._conn.commit()
    press(panel, panel.history_col, "查看完整歷史")
    shown = texts(panel.shown[-1])
    assert "不能回到操作前：紀錄缺少校驗者" in shown
    assert "不能回到操作後：紀錄缺少校驗者" in shown


def test_text_goes_to_the_editor_without_saving(panel, dialog):
    before = dump(panel.db().path)
    press(panel, dialog, "把新譯帶入編輯器", index=2)
    assert panel.shown == [] and panel.tw_field.value == "譯22"
    assert dump(panel.db().path) == before


def test_result_after_closing_is_dropped(panel, monkeypatch):
    """關閉後才回來的讀取結果不再改動畫面。"""
    waiting = []

    def later(_page, work, apply, **_names):
        waiting.append(lambda: apply(work(), None))
        return True

    monkeypatch.setattr(history_dialog, "run_read", later)
    panel_button = buttons(panel.history_col, "查看完整歷史")[0]
    panel_button.on_click(None)
    shown = panel.shown[-1]
    controller = shown.on_dismiss.__self__
    controller._dismissed()
    waiting.pop()()
    assert controller.events.controls == []
    assert background_read.run_read is not later


def test_archive_missing_is_not_presented_as_complete(panel):
    from tests.history_archive_support import drop_history_archive

    drop_history_archive(panel.db()._conn)
    panel.db()._conn.commit()
    press(panel, panel.history_col, "查看完整歷史")
    shown = panel.shown[-1]
    assert "不是完整歷史" in texts(shown)
    press(panel, shown, "回到操作前…")
    assert "沒有啟用歷史封存" in texts(shown)
    assert buttons(shown, "確認回復")[0].disabled
