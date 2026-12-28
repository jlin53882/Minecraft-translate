"""條目校對的「完整歷史」視窗：篩選、翻頁、預覽、確認、取消與帶入編輯器。"""

from __future__ import annotations

from contextlib import closing
from types import SimpleNamespace

import flet as ft
import pytest

from app.services_impl.moddb_source_service import REVIEW_BADGE_LABELS
from app.views.moddb import background_read, entries_panel, history_dialog
from tests.conftest import mock_page
from tests.entry_protection_support import dump
from tests.history_restore_support import VERSION, event_of, save, scan, state
from translation_tool.translation_db import KIND_LANG, ScanItem, TranslationDB
from translation_tool.translation_db.variant_edits import ExpectedState, VariantTarget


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


def _dialog_stack(page):
    """和 Flet 相同：提示訊息與對話框共用一個堆疊，``pop_dialog`` 只關最上層。回傳開過的視窗。"""
    stack, shown = [], []

    def show(control):
        control.open = True
        stack.append(control)
        if isinstance(control, ft.AlertDialog):
            shown.append(control)

    def pop():
        top = next(c for c in reversed(stack) if c.open)
        top.open = False
        return top

    page.show_dialog, page.pop_dialog = show, pop
    return shown


@pytest.fixture
def panel(tmp_path, monkeypatch):
    db = TranslationDB(tmp_path / "a.db")
    entry_id = scan(db)
    save(db, entry_id, *(f"譯{n}" for n in range(25)))
    page = mock_page()
    page.run_thread = lambda target: target()
    shown = _dialog_stack(page)
    snacks = []
    for module in (history_dialog, history_dialog.entry_writes):

        def record(target, text, *args, show=module.show_snack):
            snacks.append(text)
            show(target, text, *args)

        monkeypatch.setattr(module, "show_snack", record)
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
    assert not dialog.open and dump(panel.db().path) == before


@pytest.mark.parametrize("notice", ["已回復", "日期"])
def test_close_while_a_notice_is_showing(panel, dialog, notice):
    """提示訊息還在畫面上時，關閉的是視窗本身。"""
    if notice == "已回復":
        press(panel, dialog, "回到操作前…")
        press(panel, dialog, "確認回復")
    else:
        start = next(
            c
            for c in walk(dialog)
            if isinstance(c, ft.TextField) and c.label == "起始日"
        )
        start.value = "不是日期"
        press(panel, dialog, "查詢")
    assert notice in panel.snacks[-1] and dialog.open
    press(panel, dialog, "關閉")
    assert not dialog.open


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
    assert not dialog.open and panel.tw_field.value == "譯22"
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


def _save_other_text(db):
    """同一個條目多一份其他原文，並各留一筆現行歷史。"""
    db.ingest(VERSION, [ScanItem(KIND_LANG, "foo", "a", "Draw Layer")])
    ((row,), _total) = db.list_variants(VERSION)
    target = VariantTarget(
        row.variant_id, row.mc_version, row.kind, row.mod_id, row.key, row.en_us
    )
    db.save_variant_translation(target, "圖層", ExpectedState())
    for table in ("history", "history_archive"):  # 讓其他原文的紀錄排在第一頁
        db._conn.execute(f"UPDATE {table} SET at='2026-01-01 00:00:00'")
    db._conn.commit()


@pytest.mark.parametrize("deleted", [False, True])
def test_other_texts_are_listed_with_the_entry_history(panel, deleted):
    """其他原文的歷史欄位不同；現行與封存的都要和主條目的紀錄一起顯示，而且只能查看。"""
    db = panel.db()
    _save_other_text(db)
    if deleted:
        db._conn.execute("DELETE FROM entry_variant")
        db._conn.commit()
    press(panel, panel.history_col, "查看完整歷史")
    shown = panel.shown[-1]
    content = texts(shown)
    assert "符合 26 筆" in content and "圖層" in content and "譯24" in content
    assert "其他原文的歷史只提供查看" in content
    assert ("其他原文被刪除" in content) == deleted
    press(panel, shown, "關閉")
    assert not shown.open


def test_damaged_archive_of_other_texts_is_skipped(panel):
    db = panel.db()
    _save_other_text(db)
    db._conn.execute("DELETE FROM entry_variant")
    db._conn.execute("DROP TRIGGER variant_history_archive_row")
    db._conn.execute("ALTER TABLE variant_history_archive DROP COLUMN variant_en_us")
    db._conn.commit()
    press(panel, panel.history_col, "查看完整歷史")
    content = texts(panel.shown[-1])
    assert "符合 25 筆" in content and "variant_en_us" in content


def test_dialog_stays_usable_when_a_page_cannot_be_drawn(panel, dialog, monkeypatch):
    def broken(*_args):
        raise KeyError("壞掉的紀錄")

    monkeypatch.setattr(history_dialog, "event_card", broken)
    with pytest.raises(KeyError):
        press(panel, dialog, "查詢")
    assert not buttons(dialog, "關閉")[0].disabled


def test_reused_entry_number_is_refused(panel, dialog):
    """視窗開著時條目被刪、編號給了別的條目：不預覽、不寫入，也不顯示別人的歷史。"""
    db, entry_id = panel.db(), panel.selected.id
    db._conn.execute("DELETE FROM entry")
    db._conn.commit()
    db.ingest("1.20.1", [ScanItem(KIND_LANG, "other", "other.key", "Iron Gear")])
    save(db, entry_id, "譯0")
    before = dump(db.path)
    press(panel, dialog, "回到操作前…")
    assert "重新載入歷史" in texts(dialog)
    assert not buttons(dialog, "確認回復")[0].visible
    press(panel, dialog, "把新譯帶入編輯器")
    assert "其他條目" in texts(dialog) and dialog.open
    press(panel, dialog, "查詢")
    assert "其他條目" in texts(dialog)
    # 帶入之後、儲存之前才被重用：儲存時再核對一次
    panel.tw_field.value = "寫錯"
    panel._flush_editor()
    panel.save_btn.disabled = False
    history_dialog.entry_writes.save_entry(panel)
    panel._page._run_all_tasks()
    assert dump(db.path) == before


def _rebuild(panel, key, english):
    """條目被清理後重新匯入，沿用原編號。"""
    db, entry = panel.db(), panel.selected
    db._conn.execute("DELETE FROM entry")
    db._conn.commit()
    db.ingest(VERSION, [ScanItem(KIND_LANG, "foo", key, english)])
    assert db.get_entry(entry.id).key == key


def _refresh(panel, background):
    if not background:
        panel.refresh()
    else:
        detail = panel.db().entry_detail(panel.selected.id)
        rows = {"rows": [detail.entry], "total": 1, "detail": detail}
        panel.apply_refresh_snapshot({"filter_only": True, **rows})
    panel._page._run_all_tasks()


def _press_save(panel):
    history_dialog.entry_writes.save_entry(panel)
    panel._page._run_all_tasks()


def test_same_key_with_another_source_text_is_refused(panel, dialog):
    """編號與鍵都相同但原文不同：舊譯文不能帶入，也不能從舊畫面存進去。"""
    _rebuild(panel, "a", "Copper Wheel")
    before = dump(panel.db().path)
    press(panel, dialog, "把新譯帶入編輯器")
    assert "原文已經改變" in texts(dialog) and dialog.open
    panel.tw_field.value = "寫錯"
    panel._on_text_change()
    _press_save(panel)
    assert "原文已經改變" in panel.snacks[-1]
    assert dump(panel.db().path) == before


@pytest.mark.parametrize("background", [False, True])
def test_draft_does_not_follow_a_reused_number(panel, dialog, background):
    """帶入之後編號給了別的鍵：重新整理不能把舊草稿放進新條目。"""
    press(panel, dialog, "把原譯帶入編輯器")
    assert panel.tw_field.value == "譯23"
    _rebuild(panel, "b", "Copper Wheel")
    _refresh(panel, background)
    before = dump(panel.db().path)
    assert panel.selected.key == "b"
    assert (panel.tw_field.value or "") == ""
    assert not background or "另一個條目" in panel.saved_text.value
    _press_save(panel)
    assert dump(panel.db().path) == before


@pytest.mark.parametrize("background", [False, True])
def test_draft_for_a_changed_source_text_needs_a_second_press(
    panel, dialog, background
):
    """同一個條目的原文換掉：草稿保留，但儲存前要對照新原文再確認一次。"""
    press(panel, dialog, "把原譯帶入編輯器")
    _rebuild(panel, "a", "Copper Wheel")
    _refresh(panel, background)
    before = dump(panel.db().path)
    assert panel.src_text.value == "Copper Wheel"
    assert panel.tw_field.value == "譯23"
    _press_save(panel)
    assert "再按一次" in panel.saved_text.value
    assert dump(panel.db().path) == before
    _press_save(panel)
    assert state(panel.db(), panel.selected.id).zh_tw == "譯23"


@pytest.mark.parametrize("background", [False, True])
def test_draft_survives_an_ordinary_refresh(panel, dialog, background):
    press(panel, dialog, "把原譯帶入編輯器")
    _refresh(panel, background)
    assert panel.tw_field.value == "譯23"
    _press_save(panel)
    assert state(panel.db(), panel.selected.id).zh_tw == "譯23"


@pytest.mark.parametrize("stage", ["opened", "loaded", "previewed"])
def test_source_text_change_stops_the_restore(tmp_path, panel, stage):
    """另一個連線的匯入補上原文：不論在哪一步，都不能把舊譯文與審核狀態寫回。"""
    db = panel.db()
    db.ingest(VERSION, [ScanItem(KIND_LANG, "foo", "b", "", "齒輪")])
    panel.refresh()
    panel.select(next(row.id for row in panel.rows if row.key == "b"))
    panel._page._run_all_tasks()
    entry_id = panel.selected.id
    save(db, entry_id, "鐵齒輪")
    db.review_manual(entry_id, expected_zh_tw="鐵齒輪", actor="甲", propagate=False)
    save(db, entry_id, "銅輪")

    def adopt():
        with closing(TranslationDB(db.path)) as other:
            other.ingest(VERSION, [ScanItem(KIND_LANG, "foo", "b", "Copper Wheel")])
        assert db.get_entry(entry_id).en_us == "Copper Wheel"

    if stage == "opened":
        adopt()
    press(panel, panel.history_col, "查看完整歷史")
    shown = panel.shown[-1]
    if stage == "opened":
        assert "原文已經改變" in texts(shown)
        assert not buttons(shown, "回到操作前…")
        return
    if stage == "loaded":
        adopt()
    press(panel, shown, "回到操作前…")
    if stage == "previewed":
        assert "目前原文" in texts(shown)
        adopt()
    before = dump(db.path)
    if stage == "loaded":
        assert "原文已經改變" in texts(shown)
        assert not buttons(shown, "確認回復")[0].visible
    else:
        press(panel, shown, "確認回復")
        assert panel.snacks
    assert dump(db.path) == before
    assert state(db, entry_id).zh_tw == "銅輪"


def test_confirm_after_closing_does_nothing(panel, dialog):
    before = dump(panel.db().path)
    press(panel, dialog, "回到操作前…")
    confirm = buttons(dialog, "確認回復")[0]
    press(panel, dialog, "關閉")
    confirm.on_click(None)
    panel._page._run_all_tasks()
    assert dump(panel.db().path) == before


def test_manual_text_without_a_mark_is_shown_as_reviewed(panel):
    """舊版人工譯文沒有審核標記，系統視為已審核；預覽要寫一樣的狀態。"""
    db, entry_id = panel.db(), panel.selected.id
    db._conn.execute("UPDATE translation SET review_status=NULL")
    db._conn.commit()
    save(db, entry_id, "新譯")
    press(panel, panel.history_col, "查看完整歷史")
    shown = panel.shown[-1]
    press(panel, shown, "回到操作前…")
    label = REVIEW_BADGE_LABELS["legacy_unknown"]
    assert f"審核：{label}" in texts(shown) and "沒有審核狀態" not in texts(shown)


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
