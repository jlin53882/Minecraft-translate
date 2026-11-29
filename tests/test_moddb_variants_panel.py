"""「其他原文」頁籤：背景載入、篩選、並排檢視、沿用目前譯文、頁籤接線與過期結果。"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import flet as ft
import pytest

from app.services_impl import moddb_service
from app.tasks.operation_registry import OperationRegistry
from app.views import moddb_view
from app.views.moddb import variant_actions, variants_panel
from app.views.moddb.variant_editor import target_of
from app.views.moddb.variants_panel import ALL_MODS, VariantsPanel
from tests.conftest import mock_filepicker, mock_page
from translation_tool.translation_db import (
    KIND_LANG,
    DbSettings,
    ScanItem,
    TranslationDB,
)
from translation_tool.translation_db.schema import KIND_FTB_QUEST_LANG, SRC_MANUAL
from translation_tool.translation_db.variant_edits import ExpectedState
from translation_tool.translation_db.variant_listing import (
    STATUS_ALL,
    STATUS_TRANSLATED,
    STATUS_UNTRANSLATED,
)

VERSION = "1.21.1"


def _item(mod, key, en, tw=""):
    return ScanItem(KIND_LANG, mod, key, en, tw, "")


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "variants.db"
    monkeypatch.setattr(
        moddb_service,
        "load_db_settings",
        lambda: DbSettings(path=str(path), version=VERSION),
    )
    db = TranslationDB(path)
    db.ingest(VERSION, [_item("foo", "item.foo.a", "Show Background", "顯示背景")])
    db.ingest(VERSION, [_item("bar", "item.bar.b", "Old Bar")])
    db.ingest(VERSION, [_item("foo", "item.foo.a", "Background Style", "背景樣式")])
    db.ingest(VERSION, [_item("foo", "item.foo.a", "Draw Layer")])
    db.ingest(VERSION, [_item("bar", "item.bar.b", "New Bar Text")])
    db.close()
    return path


@pytest.fixture
def db(db_path):
    d = TranslationDB(db_path)
    yield d
    d.close()


def _panel(db, **kwargs) -> VariantsPanel:
    return VariantsPanel(SimpleNamespace(), lambda: db, **kwargs)


def _texts(control) -> list[str]:
    """控制項樹裡所有文字（含 TextSpan）。"""
    found: list[str] = []

    def walk(node) -> None:
        if node is None:
            return
        if isinstance(node, ft.Text):
            if node.value:
                found.append(node.value)
            found.extend(span.text for span in node.spans or [] if span.text)
        for name in ("content", "controls"):
            child = getattr(node, name, None)
            if isinstance(child, list):
                for item in child:
                    walk(item)
            elif child is not None:
                walk(child)

    walk(control)
    return found


def _buttons(control, label: str) -> list[ft.Button]:
    found: list[ft.Button] = []

    def walk(node) -> None:
        if node is None:
            return
        if isinstance(node, ft.Button) and node.content == label:
            found.append(node)
        for name in ("content", "controls"):
            child = getattr(node, name, None)
            if isinstance(child, list):
                for item in child:
                    walk(item)
            elif child is not None:
                walk(child)

    walk(control)
    return found


def test_activate_loads_the_first_version_newest_first_and_selects_the_first_row(db):
    panel = _panel(db)
    panel.activate()
    assert panel.version == VERSION
    assert [r.en_us for r in panel.rows] == [
        "New Bar Text",
        "Draw Layer",
        "Background Style",
    ]
    assert panel.selected_id == panel.rows[0].variant_id
    assert panel.pager.total_items == 3
    assert "共 3 份" in panel.summary.value
    assert len(panel.list_col.controls) == 3
    assert not panel._stale
    # 模組與版本選單
    assert [o.key for o in panel.mod_dd.options] == [ALL_MODS, "bar", "foo"]
    assert panel.version_dd.value == VERSION


def test_status_mod_and_search_filters_reload_the_list(db):
    panel = _panel(db)
    panel.activate()
    panel.status_dd.value = STATUS_UNTRANSLATED
    panel._on_filter()
    assert sorted(r.en_us for r in panel.rows) == ["Draw Layer", "New Bar Text"]
    panel.status_dd.value = STATUS_TRANSLATED
    panel._on_filter()
    assert [r.en_us for r in panel.rows] == ["Background Style"]
    panel.status_dd.value = "all"
    panel.mod_dd.value = "bar"
    panel._on_filter()
    assert [r.en_us for r in panel.rows] == ["New Bar Text"]
    panel.mod_dd.value = ALL_MODS
    panel.search_field.value = "draw"
    panel._on_filter()
    assert [r.en_us for r in panel.rows] == ["Draw Layer"]
    panel.search_field.value = "沒有這個"
    panel._on_filter()
    assert panel.rows == [] and panel.selected_id is None
    assert panel.pager.total_items == 0


def test_detail_shows_full_main_and_other_text_side_by_side(db):
    panel = _panel(db)
    panel.activate()
    shown = _texts(panel.detail_host.content)
    assert "item.bar.b" in shown
    assert "Old Bar" in "".join(shown) and "New Bar Text" in "".join(shown)
    panel._select(
        next(r.variant_id for r in panel.rows if r.en_us == "Background Style")
    )
    shown = "".join(_texts(panel.detail_host.content))
    assert "Show Background" in shown and "顯示背景" in shown
    assert "背景樣式" in shown  # 這份原文的譯文


def test_adopt_button_only_for_untranslated_variants_with_a_main_translation(db):
    panel = _panel(db)
    panel.activate()
    by_en = {r.en_us: r for r in panel.rows}
    panel._select(by_en["Draw Layer"].variant_id)  # 沒有譯文、主條目有譯文
    assert len(_buttons(panel.detail_host.content, "沿用目前譯文")) == 1
    panel._select(by_en["Background Style"].variant_id)  # 已有譯文
    assert _buttons(panel.detail_host.content, "沿用目前譯文") == []
    panel._select(by_en["New Bar Text"].variant_id)  # 主條目也沒有譯文
    assert _buttons(panel.detail_host.content, "沿用目前譯文") == []


def test_adopting_writes_the_translation_and_notifies_the_view(db, monkeypatch):
    notified: list[int] = []
    panel = _panel(db, on_database_changed=lambda: notified.append(1))
    panel.activate()
    row = next(r for r in panel.rows if r.en_us == "Draw Layer")
    panel._select(row.variant_id)
    [button] = _buttons(panel.detail_host.content, "沿用目前譯文")
    button.on_click(None)
    assert db._q(
        "SELECT t.zh_tw, t.source FROM variant_translation t "
        "JOIN entry_variant v ON v.id = t.variant_id WHERE v.en_us='Draw Layer'"
    ) == [("顯示背景", SRC_MANUAL)]
    assert notified == [1] and panel._stale  # 通知上層，並標成需要重新載入
    panel.activate()
    assert next(r for r in panel.rows if r.en_us == "Draw Layer").zh_tw == "顯示背景"
    assert panel.rows[0].variant_id  # 清單仍在
    assert _buttons(panel.detail_host.content, "沿用目前譯文") == []


def test_adopt_refusal_is_reported_and_nothing_is_written(db, monkeypatch):
    snacks: list[str] = []
    monkeypatch.setattr(
        variants_panel.entry_variant_actions,
        "show_snack",
        lambda _p, text, *_a: snacks.append(text),
    )
    panel = _panel(db)
    panel.activate()
    row = next(r for r in panel.rows if r.en_us == "Draw Layer")
    # 畫面上的譯文已過期（別處改過條目譯文）
    stale = SimpleNamespace(**{**row.__dict__, "main_zh": "過期的譯文"})
    panel._adopt(stale)
    assert snacks and "目前譯文已變更" in snacks[-1]
    assert (
        db._one("SELECT COUNT(*) FROM variant_translation WHERE zh_tw='過期的譯文'")[0]
        == 0
    )


def test_empty_database_and_missing_database_show_explanations(tmp_path):
    empty = TranslationDB(tmp_path / "empty.db")
    try:
        panel = _panel(empty)
        panel.activate()
        assert panel.rows == []
        assert "目前沒有其他原文" in "".join(_texts(panel.detail_host.content))
    finally:
        empty.close()
    missing = VariantsPanel(SimpleNamespace(), lambda: None)
    missing.activate()
    assert "尚未建立 Mod 資料庫" in "".join(_texts(missing.detail_host.content))


def test_load_failure_is_shown_and_does_not_raise(db, monkeypatch):
    panel = _panel(db)

    def boom(*_a, **_k):
        raise RuntimeError("壞掉了")

    monkeypatch.setattr(db, "variant_versions", boom)
    panel.activate()
    assert "載入失敗" in "".join(_texts(panel.detail_host.content))
    assert panel._stale  # 下次顯示會再試


def test_a_failed_reload_after_a_success_retries_on_the_next_activation(
    db, monkeypatch
):
    panel = _panel(db)
    panel.activate()
    real = db.variant_versions

    def boom(*_a, **_k):
        raise RuntimeError("壞掉了")

    monkeypatch.setattr(db, "variant_versions", boom)
    panel.reload()
    assert panel._stale
    monkeypatch.setattr(db, "variant_versions", real)
    panel.activate()
    assert not panel._stale
    assert "載入失敗" not in "".join(_texts(panel.detail_host.content))


def test_a_reload_that_cannot_start_is_retried_on_the_next_activation(db, monkeypatch):
    panel = _panel(db)
    panel.activate()
    monkeypatch.setattr(variants_panel, "run_read", lambda *_a, **_k: False)
    panel.reload()
    assert panel._stale and not panel._loading


def test_retry_after_a_failed_filter_change_starts_at_the_first_page(db, monkeypatch):
    monkeypatch.setattr(variants_panel, "PAGE_SIZE", 1)
    panel = _panel(db)
    panel.pager.page_size = 1
    panel.activate()
    panel.reload(page=2)
    assert panel.pager.current_page == 2
    real = db.variant_versions

    def boom(*_a, **_k):
        raise RuntimeError("壞掉了")

    monkeypatch.setattr(db, "variant_versions", boom)
    panel.status_dd.value = STATUS_UNTRANSLATED
    panel._on_filter()
    monkeypatch.setattr(db, "variant_versions", real)
    panel.activate()
    assert panel.pager.current_page == 1
    assert [r.en_us for r in panel.rows] == ["New Bar Text"]


def test_a_module_missing_from_the_new_version_resets_the_module_filter(db):
    other = "1.20.1"
    db.ingest(other, [_item("foo", "item.foo.a", "Show Background", "顯示背景")])
    db.ingest(other, [_item("foo", "item.foo.a", "Older Background")])
    panel = _panel(db)
    panel.activate()
    panel.version_dd.value = VERSION
    panel.mod_dd.value = "bar"
    panel._on_filter()
    assert panel.mod_id == "bar"
    panel.version_dd.value = other  # 這個版本沒有 bar 的其他原文
    panel._on_filter()
    assert panel.mod_id == "" and panel.mod_dd.value == ALL_MODS
    assert [r.en_us for r in panel.rows] == ["Older Background"]
    panel.version_dd.value = VERSION
    panel._on_filter()  # 切回來不會默默恢復舊的模組篩選
    assert panel.mod_id == "" and panel.pager.total_items == 3


def test_older_load_results_are_dropped(db, monkeypatch):
    """兩次載入的結果以相反順序回來時，只套用最新的一次。"""
    pending: list = []
    monkeypatch.setattr(
        variants_panel,
        "run_read",
        lambda _page, work, apply, **_k: pending.append((work, apply)) or True,
    )
    panel = _panel(db)
    panel.reload()
    panel.status = STATUS_UNTRANSLATED
    panel.reload(page=1)
    (work_old, apply_old), (work_new, apply_new) = pending
    apply_new(work_new(), None)
    assert sorted(r.en_us for r in panel.rows) == ["Draw Layer", "New Bar Text"]
    apply_old(work_old(), None)  # 舊結果（沒有篩選）不能蓋掉新的
    assert sorted(r.en_us for r in panel.rows) == ["Draw Layer", "New Bar Text"]


def test_leaving_the_tab_while_loading_reloads_on_return(db, monkeypatch):
    pending: list = []
    monkeypatch.setattr(
        variants_panel,
        "run_read",
        lambda _page, work, apply, **_k: pending.append((work, apply)) or True,
    )
    panel = _panel(db)
    panel.activate()
    panel.will_unmount()
    work, apply = pending[0]
    apply(work(), None)  # 離開後才回來的結果被丟棄
    assert panel.rows == [] and panel._stale
    panel.activate()
    assert len(pending) == 2


def test_page_clamps_to_the_last_page_when_data_shrinks(db, monkeypatch):
    monkeypatch.setattr(variants_panel, "PAGE_SIZE", 2)
    panel = _panel(db)
    panel.pager.page_size = 2
    panel.activate()
    panel.reload(page=2)
    assert panel.pager.current_page == 2 and len(panel.rows) == 1
    panel.reload(page=9)  # 超出：回到最後一頁
    assert panel.pager.current_page == 2 and len(panel.rows) == 1


# ------------------------------------------------------------------ 編輯
def _editor_panel(db, en="Draw Layer", **kwargs):
    panel = _panel(db, **kwargs)
    panel.activate()
    panel._select(next(r.variant_id for r in panel.rows if r.en_us == en))
    return panel


def _current(panel, en="Draw Layer"):
    return next(r for r in panel.rows if r.en_us == en)


@pytest.fixture
def snacks(monkeypatch):
    shown: list[str] = []
    for module in (variant_actions, variants_panel.entry_variant_actions):
        monkeypatch.setattr(
            module, "show_snack", lambda _p, text, *_a: shown.append(text)
        )
    return shown


def test_typing_enables_save_and_saving_reloads_with_the_new_translation(db, snacks):
    panel = _editor_panel(db)
    editor = panel.editor
    assert editor.save_btn.disabled and editor.review_btn.disabled
    editor.tw_field.value = "繪製圖層"
    editor.tw_field.on_change(None)
    assert not editor.save_btn.disabled
    assert editor.review_btn.disabled  # 要先儲存才能審核
    editor.save_btn.on_click(None)
    assert snacks[-1] == variant_actions.SAVED_MESSAGE
    assert _current(panel).zh_tw == "繪製圖層"
    assert editor.tw_field.value == "繪製圖層"
    assert editor.save_btn.disabled and not editor.review_btn.disabled
    assert not editor.has_draft(_current(panel)) and not editor.busy


def test_review_unreview_and_revert_from_the_editor(db, snacks):
    panel = _editor_panel(db)
    editor = panel.editor
    editor.replace_text("繪製圖層")
    editor.save_btn.on_click(None)
    editor.review_btn.on_click(None)
    assert _current(panel).review_status == "reviewed"
    assert editor.unreview_btn.visible and not editor.review_btn.visible
    editor.unreview_btn.on_click(None)
    assert _current(panel).review_status == "unreviewed"
    editor.side_tabs.select("history")
    editor._render_side()
    [revert] = _buttons(editor.side_col, "還原這次更新")
    revert.on_click(None)  # 還原「解除審核」
    assert _current(panel).review_status == "reviewed"
    assert snacks[-1] == variant_actions.REVERTED_MESSAGE
    # 繼續往回退：先還原審核，再還原儲存
    for expected in ("unreviewed", None):
        [revert] = _buttons(editor.side_col, "還原這次更新")
        revert.on_click(None)
        assert _current(panel).review_status == expected
    assert _current(panel).zh_tw == ""
    assert _buttons(editor.side_col, "還原這次更新") == []


def test_drafts_survive_switching_rows_and_reloads(db):
    panel = _editor_panel(db)
    editor = panel.editor
    first = panel.selected_id
    editor.tw_field.value = "還沒存"
    editor.tw_field.on_change(None)
    editor.next_btn.on_click(None)
    assert panel.selected_id != first and editor.tw_field.value != "還沒存"
    panel.mark_stale()
    panel.activate()
    editor.prev_btn.on_click(None)
    assert panel.selected_id == first and editor.tw_field.value == "還沒存"
    assert "未儲存" in "".join(_texts(panel.list_col))
    editor.reset_btn.on_click(None)
    assert editor.tw_field.value == "" and not editor.has_draft(editor.row)


def test_stale_save_is_refused_keeps_the_draft_and_warns(db, snacks):
    panel = _editor_panel(db)
    editor = panel.editor
    editor.replace_text("我的譯文")
    row = editor.row
    db.save_variant_translation(target_of(row), "別人的譯文", ExpectedState())
    editor.save_btn.on_click(None)
    assert "已被其他操作更新" in snacks[-1]
    assert _current(panel).zh_tw == "別人的譯文"
    assert editor.tw_field.value == "我的譯文"
    assert "在你編輯期間已被更新" in editor.token_hint.value


def test_database_error_is_reported_and_buttons_recover(db, snacks, monkeypatch):
    panel = _editor_panel(db)
    editor = panel.editor
    editor.replace_text("甲")

    def boom(*_a, **_k):
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(db, "save_variant_translation", boom)
    editor.save_btn.on_click(None)
    assert "資料庫錯誤" in snacks[-1]
    assert not editor.busy and not editor.save_btn.disabled
    assert editor.tw_field.value == "甲"


def test_saving_under_the_untranslated_filter_moves_to_the_same_position(db, snacks):
    panel = _panel(db)
    panel.activate()
    panel.status_dd.value = STATUS_UNTRANSLATED
    panel._on_filter()
    second = panel.rows[1].variant_id
    panel.editor.replace_text("甲")
    panel.editor.save_btn.on_click(None)
    assert [r.variant_id for r in panel.rows] == [second]
    assert panel.selected_id == second and panel.editor.row.variant_id == second
    assert panel.editor.tw_field.value == ""


def test_format_mismatch_is_hinted_while_typing(db):
    db.ingest(VERSION, [_item("foo", "item.foo.a", "Layer %s")])
    panel = _editor_panel(db, "Layer %s")
    panel.editor.replace_text("圖層")
    assert "流水線不會採用" in panel.editor.token_hint.value
    panel.editor.copy_src_btn.on_click(None)
    assert panel.editor.tw_field.value == "Layer %s"
    assert not panel.editor.token_hint.visible


def test_copy_main_translation_and_apply_suggestion_do_not_save(db):
    db.ingest(VERSION, [_item("baz", "item.baz.c", "Draw Layer", "畫出圖層")])
    panel = _editor_panel(db)
    editor = panel.editor
    editor.copy_main_btn.on_click(None)
    assert editor.tw_field.value == "顯示背景"
    [apply] = [b for b in _buttons(editor.side_col, "套用") if not b.disabled][-1:]
    apply.on_click(None)
    assert editor.tw_field.value == "畫出圖層"
    assert (
        db._one("SELECT COUNT(*) FROM variant_translation WHERE zh_tw='畫出圖層'")[0]
        == 0
    )


def test_delete_asks_first_and_removes_only_after_confirmation(db, snacks):
    dialogs: list = []
    page = SimpleNamespace(show_dialog=dialogs.append, pop_dialog=lambda: dialogs.pop())
    panel = VariantsPanel(page, lambda: db)
    panel.activate()
    victim = panel.editor.row
    panel.editor.delete_btn.on_click(None)
    cancel = dialogs[-1].actions[0]
    cancel.on_click(None)
    assert dialogs == [] and panel.pager.total_items == 3
    panel.editor.delete_btn.on_click(None)
    dialogs[-1].actions[1].on_click(None)
    assert panel.pager.total_items == 2
    assert victim.variant_id not in {r.variant_id for r in panel.rows}
    assert snacks[-1] == variant_actions.DELETED_MESSAGE


def test_switching_database_drops_drafts(db, tmp_path):
    current = [db]
    panel = VariantsPanel(SimpleNamespace(), lambda: current[0])
    panel.activate()
    panel.editor.replace_text("舊庫草稿")
    other = TranslationDB(tmp_path / "other.db")
    try:
        other.ingest(VERSION, [_item("bar", "item.bar.b", "Old Bar")])
        other.ingest(VERSION, [_item("bar", "item.bar.b", "New Bar Text")])
        current[0] = other
        panel.reload()
        assert panel.editor.tw_field.value == ""
        assert not panel.editor.has_draft(panel.editor.row)
    finally:
        other.close()


def test_input_is_locked_while_a_save_is_in_flight(db, snacks, monkeypatch):
    pending: list = []

    def hold(_page, work, apply, **_kwargs):
        pending.append(lambda: apply(work(), None))
        return True

    monkeypatch.setattr(variant_actions.entry_writes, "run_write", hold)
    panel = _editor_panel(db)
    editor = panel.editor
    editor.replace_text("送出的內容")
    editor.save_btn.on_click(None)
    assert editor.tw_field.read_only
    assert editor.copy_src_btn.disabled and editor.reset_btn.disabled
    editor.replace_text("寫入中又改")  # 複製、帶入、套用建議都走這裡
    editor.reset_btn.on_click(None)
    editor.next_btn.on_click(None)
    editor.prev_btn.on_click(None)
    assert editor.tw_field.read_only and editor.tw_field.value == "送出的內容"
    pending.pop()()
    assert not editor.tw_field.read_only and not editor.copy_src_btn.disabled
    assert editor.tw_field.value == "送出的內容"
    assert _current(panel).zh_tw == "送出的內容"


def test_detail_read_dropped_by_leaving_is_retried_on_return(db, monkeypatch):
    held: list = []
    real = variants_panel.run_read

    def hold_detail(page, work, apply, **kwargs):
        if kwargs["name"] == "Mod DB 其他原文記錄載入":
            held.append(lambda: apply(work(), None))
            return True
        return real(page, work, apply, **kwargs)

    monkeypatch.setattr(variants_panel, "run_read", hold_detail)
    panel = _panel(db)
    panel.activate()
    panel.will_unmount()
    held.pop(0)()  # 離開後才回來的結果被丟棄
    assert "載入中…" in _texts(panel.editor.side_col)
    panel.activate()
    held.pop()()
    assert "載入中…" not in _texts(panel.editor.side_col)


def test_leaving_after_details_arrived_does_not_reload(db, monkeypatch):
    panel = _panel(db)
    panel.activate()
    panel.will_unmount()
    calls: list = []
    monkeypatch.setattr(panel, "reload", lambda **_k: calls.append(1))
    panel.activate()
    assert calls == []


# ------------------------------------------------------------------ 總覽卡片
def test_overview_counts_variants_and_untranslated_after_each_write(db):
    before = db.overview()
    assert (before["variants"], before["variants_untranslated"]) == (3, 2)
    row = next(r for r in db.list_variants(VERSION)[0] if r.en_us == "Draw Layer")
    db.save_variant_translation(target_of(row), "繪製圖層", ExpectedState())
    assert db.overview()["variants_untranslated"] == 1
    db.delete_variant(target_of(row))
    after = db.overview()
    assert (after["variants"], after["variants_untranslated"]) == (2, 1)


def test_overview_card_shows_total_and_untranslated(db):
    panel = moddb_view.OverviewPanel(mock_page(), lambda: db)
    panel.refresh()
    assert "3" in _texts(panel.stat_variants)
    assert "各版本合計・2 份尚無譯文" in _texts(panel.stat_variants)


def test_reset_filters_shows_everything_again_and_keeps_drafts(db):
    panel = _panel(db)
    panel.activate()
    panel.status_dd.value = STATUS_UNTRANSLATED
    panel.search_field.value = "Draw"
    panel._on_filter()
    panel.editor.replace_text("草稿")
    drafted = panel.editor.row
    panel.reset_filters()
    panel.activate()
    assert (panel.status, panel.mod_id, panel.search) == (STATUS_ALL, "", "")
    assert panel.search_field.value == "" and panel.pager.total_items == 3
    assert panel.editor.has_draft(drafted)


# ------------------------------------------------------------------ 頁籤接線
def _scheduled_page():
    page = mock_page()
    page.operation_registry = OperationRegistry()
    page.run_thread = lambda _target: None
    return page


def _settle(page) -> None:
    for _ in range(5):
        assert page.operation_registry.wait_for_idle(timeout=5)
        page._run_all_tasks()


@pytest.fixture
def view(db_path):
    page = _scheduled_page()
    view = moddb_view.ModDbView(page, mock_filepicker())
    yield view, page
    page.operation_registry.begin_shutdown()
    page.operation_registry.wait_for_idle(timeout=5)
    if view._db is not None:
        view._db.close()


def test_the_tab_sits_after_entries_and_loads_in_a_worker(view):
    mod_view, page = view
    keys = [key for key, _label in moddb_view.TABS]
    assert keys.index("variants") == keys.index("entries") + 1
    assert dict(moddb_view.TABS)["variants"] == "其他原文"
    mod_view.show_tab("variants")
    assert mod_view._shown_tab == "variants"  # 載入完成前就先切到這個頁籤
    _settle(page)
    assert mod_view.variants.pager.total_items == 3
    assert mod_view.tab == "variants" and not mod_view.variants._stale
    assert "variants" not in mod_view._panel_refresh_needed  # 不走共用快照流程


def test_database_changes_mark_the_tab_stale_and_reload_when_visible(view):
    mod_view, page = view
    mod_view.show_tab("variants")
    _settle(page)
    mod_view._on_database_changed()  # 目前就在這個頁籤：重新載入
    assert mod_view.variants._loading or mod_view.variants._stale
    _settle(page)
    assert not mod_view.variants._stale
    mod_view.show_tab("entries")
    mod_view._invalidate_database_snapshots()
    assert mod_view.variants._stale  # 在別的頁籤：只標記，回來時才載入


def test_unmounting_the_view_discards_in_flight_variant_loads(view):
    mod_view, page = view
    mod_view.show_tab("variants")
    generation = mod_view.variants._generation
    mod_view.will_unmount()
    assert mod_view.variants._generation > generation
    _settle(page)


def test_editor_previews_ampersand_codes_and_shows_advisories_for_drafts(db):
    def quest(source, translated=""):
        return ScanItem(KIND_FTB_QUEST_LANG, "quests", "quest.a", source, translated)

    db.ingest(VERSION, [quest("Old text", "舊文字")])
    db.ingest(VERSION, [quest("x &aGreen&r y")])
    panel = _panel(db)
    panel.activate()
    panel.mod_dd.value = "quests"
    panel._on_filter()
    editor = panel.editor
    assert editor.review_panel.target_label == "目前譯文・zh_tw"

    editor.replace_text("甲 &a綠色 乙")

    shown = "".join(span.text or "" for span in editor.preview.text.spans)
    assert shown == "甲 綠色 乙"
    assert "需人工確認" in editor.token_hint.value
    assert "流水線不會採用" not in editor.token_hint.value
    assert editor.review_panel.target_label == "未儲存草稿・zh_tw"
