"""機翻沒有寫入的草稿只能用在產生當時的那個條目：編號重用、原文或語系改變、換資料庫都不能套錯。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import flet as ft
import pytest

from app.services_impl import (
    md_pipeline_service,
    moddb_service,
    moddb_translate_service,
    pack_pipeline_service,
)
from app.services_impl.moddb_translate_drafts import MachineDraft
from app.services_impl.moddb_translate_service import (
    TranslateOptions,
    run_moddb_translate_service,
)
from app.tasks.operation_registry import OperationRegistry
from app.tasks.task_session import TaskSession
from app.views import moddb_view
from app.views.moddb import entry_writes, translate_panel
from app.views.moddb.entries_panel import EntriesPanel
from app.views.moddb.entry_filters import refresh_entry_filter
from app.views.moddb.machine_draft_dialog import open_machine_drafts
from app.views.moddb.machine_drafts import FOREIGN_DRAFTS_NOTICE, PREFILL_NOTICE
from tests.conftest import mock_filepicker, mock_page
from tests.test_moddb_translate import _skeleton_one_per_batch
from translation_tool.translation_db import DbSettings, ScanItem, TranslationDB
from translation_tool.translation_db.entry_identity import EntryIdentityChanged
from translation_tool.translation_db.schema import KIND_LANG

VERSION = "1.21.1"
DRAFT = "§a注入合金"
KEPT = "item.foo.a"
TARGET = "item.foo.b"


def _item(key, en_us, zh_tw="", locale="en_us"):
    return ScanItem(
        KIND_LANG,
        "foo",
        key,
        en_us,
        zh_tw,
        source_path=f"assets/foo/lang/{locale}.json",
        source_selector=f"lang:{key}",
        source_locale=locale,
    )


def _translate(db, monkeypatch, *, session=None):
    """執行一次機翻；每段譯文都多一個色碼，全部留給人工確認。"""

    def fake_batch(batch, total=None, dry_run=False):
        return [{**item, "text": DRAFT} for item in batch], "DONE"

    monkeypatch.setattr(moddb_translate_service, "translate_batch_smart", fake_batch)
    return run_moddb_translate_service(
        TranslateOptions(version=VERSION), session or TaskSession(), db_override=db
    )


class _Screen:
    """條目校對面板與它目前使用的資料庫。"""

    def __init__(self, path):
        self.db = TranslationDB(path)
        self.resolved = []
        self.panel = EntriesPanel(
            mock_page(),
            lambda: self.db,
            on_flagged_resolved=lambda *args: self.resolved.append(args),
        )

    def show(self, summary) -> bool:
        drafts = summary["flagged_entries"]
        shown = self.panel.show_flagged(list(drafts), drafts, VERSION)
        self.refresh()
        return shown

    def refresh(self) -> None:
        self.panel.refresh()
        self.run()

    def select(self, key) -> None:
        self.panel.select(next(r.id for r in self.panel.rows if r.key == key))
        self.run()

    def type(self, text) -> None:
        self.panel.tw_field.value = text
        self.panel._on_text_change()
        self.run()

    def save(self) -> None:
        for _ in range(2):  # 第一次只提醒特殊字元不一致
            entry_writes.save_entry(self.panel)
            self.run()

    def run(self) -> None:
        self.panel._page._run_all_tasks()

    def switch(self, path) -> None:
        self.db.close()
        self.db = TranslationDB(path)

    @property
    def text(self) -> str:
        return self.panel.tw_field.value or ""

    @property
    def notice(self) -> str:
        return self.panel.saved_text.value or ""

    def written(self, key) -> str:
        row = self.db._one(
            "SELECT t.zh_tw FROM effective t JOIN entry e ON e.id=t.entry_id "
            "WHERE e.key=?",
            (key,),
        )
        return row[0] if row else ""


def _seed(path):
    with closing(TranslationDB(path)) as db:
        db.ingest(
            VERSION, [_item(KEPT, "Steel Casing"), _item(TARGET, "Infused Alloy")]
        )


@pytest.fixture
def screen(tmp_path):
    path = tmp_path / "a.db"
    _seed(path)
    view = _Screen(path)
    yield view
    view.db.close()


def _replace_target(db, item) -> None:
    """刪掉最後一個條目再掃描進別的條目：新條目會拿到同一個編號。"""
    number = db._one("SELECT id FROM entry WHERE key=?", (TARGET,))[0]
    with db._conn:
        db._conn.execute("DELETE FROM entry WHERE id=?", (number,))
    db.ingest(VERSION, [item])
    assert db._one("SELECT id FROM entry WHERE key=?", (item.key,))[0] == number


def test_each_draft_records_where_it_came_from(screen, monkeypatch):
    summary = _translate(screen.db, monkeypatch)
    drafts = {draft.key: draft for draft in summary["flagged_entries"].values()}
    assert set(drafts) == {KEPT, TARGET}
    draft = drafts[TARGET]
    assert draft.text == DRAFT
    assert draft.database == screen.db._database_identity()
    assert (draft.kind, draft.mc_version, draft.mod_id) == (KIND_LANG, VERSION, "foo")
    assert (draft.en_us, draft.source_locale) == ("Infused Alloy", "en_us")
    assert str(screen.db.path.parent) not in repr(draft)  # 摘要會寫進記錄


def test_reused_number_does_not_receive_the_draft(screen, monkeypatch):
    summary = _translate(screen.db, monkeypatch)
    _replace_target(screen.db, _item("item.foo.other", "Copper Wheel"))
    screen.show(summary)
    screen.select("item.foo.other")

    assert screen.text == ""
    assert "不適用" in screen.notice and TARGET in screen.notice
    assert DRAFT in screen.notice  # 當時的譯文仍可查閱
    screen.type("銅輪")
    screen.save()
    assert screen.written("item.foo.other") == "銅輪"
    assert screen.resolved == []  # 機翻的那一筆沒有被處理


@pytest.mark.parametrize(
    "changed",
    [_item(TARGET, "Infused Steel"), _item(TARGET, "Infused Alloy", "", "de_de")],
)
def test_changed_source_text_or_locale_is_not_prefilled(screen, monkeypatch, changed):
    summary = _translate(screen.db, monkeypatch)
    _replace_target(screen.db, changed)
    screen.show(summary)
    screen.select(TARGET)
    assert screen.text == ""
    assert "不適用" in screen.notice


def test_source_changing_while_the_draft_is_on_screen_blocks_saving(
    screen, monkeypatch
):
    screen.show(_translate(screen.db, monkeypatch))
    screen.select(TARGET)
    _replace_target(screen.db, _item(TARGET, "Infused Steel"))
    screen.save()
    assert screen.written(TARGET) == ""
    assert screen.text == DRAFT


def test_locale_changing_while_the_draft_is_on_screen_blocks_saving(
    screen, monkeypatch
):
    screen.show(_translate(screen.db, monkeypatch))
    screen.select(TARGET)
    _replace_target(screen.db, _item(TARGET, "Infused Alloy", "", "de_de"))
    screen.type("注入合金")
    screen.save()
    assert screen.written(TARGET) == ""
    assert screen.text == "注入合金"


def test_identical_second_database_rejects_the_draft(screen, monkeypatch, tmp_path):
    summary = _translate(screen.db, monkeypatch)
    first, second = tmp_path / "a.db", tmp_path / "b.db"
    _seed(second)
    screen.switch(second)
    assert screen.show(summary) is False  # 舊結果晚到
    assert screen.panel.entry_ids is None and screen.panel.drafts == {}
    assert screen.panel._page.overlay[-1].content.value == FOREIGN_DRAFTS_NOTICE

    screen.switch(first)
    assert screen.show(summary) is True  # 切回來仍可檢視
    screen.select(TARGET)
    assert screen.text == DRAFT


def test_switching_databases_does_not_save_the_visible_draft(
    screen, monkeypatch, tmp_path
):
    screen.show(_translate(screen.db, monkeypatch))
    screen.select(TARGET)
    _seed(tmp_path / "b.db")
    screen.switch(tmp_path / "b.db")
    screen.save()
    assert screen.written(TARGET) == ""
    assert "另一個檔案" in screen.notice and screen.text == DRAFT


def test_untouched_prefill_never_becomes_a_manual_draft(screen, monkeypatch):
    screen.show(_translate(screen.db, monkeypatch))
    screen.select(TARGET)
    assert (screen.text, screen.notice) == (DRAFT, PREFILL_NOTICE)
    screen.select(KEPT)
    screen.select(TARGET)
    assert (screen.text, screen.notice) == (DRAFT, PREFILL_NOTICE)
    assert screen.panel._editor_drafts._values == {}

    screen.panel.clear_flagged()  # 離開檢視後不留下草稿
    screen.run()
    screen.select(KEPT)
    screen.select(TARGET)
    assert screen.text == ""
    assert screen.panel._editor_drafts._values == {}


@pytest.mark.parametrize("typed", ["注入合金", ""])
def test_manual_edit_survives_switching_and_source_change(screen, monkeypatch, typed):
    screen.show(_translate(screen.db, monkeypatch))
    screen.select(TARGET)
    screen.type(typed)
    screen.select(KEPT)
    screen.select(TARGET)
    assert screen.text == typed

    screen.panel._reset_input()  # 還原輸入回到機翻草稿
    assert screen.text == DRAFT
    screen.type(typed)
    _replace_target(screen.db, _item(TARGET, "Infused Steel"))
    screen.refresh()
    screen.select(KEPT)
    screen.select(TARGET)
    assert screen.text == typed
    assert "不適用" in screen.notice


def test_saving_the_corrected_draft_writes_and_resolves_it(screen, monkeypatch):
    summary = _translate(screen.db, monkeypatch)
    screen.show(summary)
    screen.select(TARGET)
    number = screen.panel.selected.id
    screen.type("注入合金")
    screen.save()
    assert screen.written(TARGET) == "注入合金"
    assert screen.resolved == [(number, summary["flagged_entries"][number])]
    assert number not in screen.panel.drafts


def test_grouped_entries_keep_their_own_identity(tmp_path, monkeypatch):
    path = tmp_path / "group.db"
    with closing(TranslationDB(path)) as db:
        db.ingest(
            VERSION,
            [
                _item("item.foo.gear", "Gear"),
                _item("block.foo.gear", "Gear"),
                _item("gui.foo.gear.min", "Gear"),  # 用途不同，另外送 AI
            ],
        )
        drafts = _translate(db, monkeypatch)["flagged_entries"]
        keys = {row[0]: row[1] for row in db._q("SELECT id, key FROM entry")}
    assert {number: draft.key for number, draft in drafts.items()} == keys


def test_cancelled_run_keeps_only_drafts_it_produced(screen, monkeypatch):
    session = TaskSession()

    def stop_after_first(batch, total=None, dry_run=False):
        session.request_cancel()
        return [{**item, "text": DRAFT} for item in batch], "DONE"

    monkeypatch.setattr(
        moddb_translate_service, "translate_batch_smart", stop_after_first
    )
    monkeypatch.setattr(
        moddb_translate_service, "_get_default_batch_size", lambda *_: 1
    )
    monkeypatch.setattr(
        moddb_translate_service,
        "run_translator_skeleton",
        _skeleton_one_per_batch(None),
    )
    summary = run_moddb_translate_service(
        TranslateOptions(version=VERSION), session, db_override=screen.db
    )
    (draft,) = summary["flagged_entries"].values()
    assert screen.show(summary) is True
    screen.select(draft.key)
    assert screen.text == DRAFT


def test_result_from_an_older_list_does_not_resolve_a_newer_run(screen, monkeypatch):
    older = _translate(screen.db, monkeypatch)["flagged_entries"]
    _replace_target(screen.db, _item("item.foo.other", "Copper Wheel"))
    newer = _translate(screen.db, monkeypatch)
    number = next(n for n, d in newer["flagged_entries"].items() if d.key != KEPT)
    panel = translate_panel.TranslatePanel(mock_page(), lambda: None)
    panel._apply_summary(newer)
    panel.resolve_flagged(number, older[number])
    assert number in panel.result_inspector.normal_entries
    panel.resolve_flagged(number, newer["flagged_entries"][number])
    assert number not in panel.result_inspector.normal_entries


def test_database_switching_during_show_cannot_mix_the_two(
    screen, monkeypatch, tmp_path
):
    """核對與套用必須看同一個資料庫：第一次取得 A、之後都取得 B。"""
    summary = _translate(screen.db, monkeypatch)
    _seed(tmp_path / "b.db")
    with closing(TranslationDB(tmp_path / "b.db")) as second:
        answers = [screen.db]
        screen.panel._get_db = lambda: answers.pop() if answers else second
        drafts = summary["flagged_entries"]
        screen.panel.show_flagged(list(drafts), drafts, VERSION)
        screen.refresh()
        screen.select(TARGET)
        assert screen.text == ""
        screen.save()
        assert second._one("SELECT COUNT(*) FROM translation")[0] == 0


def test_draft_from_another_database_is_neither_prefilled_nor_saved(
    screen, monkeypatch
):
    drafts = _translate(screen.db, monkeypatch)["flagged_entries"]
    screen.refresh()
    foreign = {n: replace(d, database="別的檔案|1|2") for n, d in drafts.items()}
    screen.panel.drafts = foreign
    screen.select(TARGET)
    assert screen.text == "" and "不適用" in screen.notice

    screen.panel._prefill = foreign[screen.panel.selected.id]
    screen.type("注入合金")
    screen.save()
    assert screen.written(TARGET) == ""
    assert "另一個檔案" in screen.notice


def test_locale_is_checked_inside_the_write_transaction(screen, monkeypatch):
    """核對之後、取得寫入鎖之前，另一條連線改了來源語系。"""
    screen.show(_translate(screen.db, monkeypatch))
    screen.select(TARGET)
    screen.type("注入合金")
    original = TranslationDB._tx

    def racing(self, *args, **kwargs):
        monkeypatch.setattr(TranslationDB, "_tx", original)
        with sqlite3.connect(self.path) as other:
            other.execute(
                "UPDATE entry_origin SET source_locale='de_de' WHERE entry_id=?",
                (screen.panel.selected.id,),
            )
        other.close()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(TranslationDB, "_tx", racing)
    screen.save()
    assert screen.db._one("SELECT COUNT(*) FROM translation")[0] == 0
    assert screen.text == "注入合金"


def test_unknown_locale_is_a_value_to_check(screen):
    number = screen.db._one("SELECT id FROM entry WHERE key=?", (TARGET,))[0]
    with pytest.raises(EntryIdentityChanged, match="來源語系"):
        screen.db.save_manual(number, "合金", source_locale=None)
    assert screen.db.save_manual(number, "合金", source_locale="en_us")
    assert screen.db.save_manual(number, "合金二")  # 沒有指定就不核對


@pytest.mark.parametrize("runner", ["pack", "md"])
def test_pipeline_report_with_rejected_drafts_is_json(screen, monkeypatch, runner):
    """流水線把機翻摘要寫進 JSON 報告：保留編號與譯文，不含資料庫路徑。"""
    monkeypatch.setattr(
        moddb_translate_service,
        "translate_batch_smart",
        lambda batch, total=None, dry_run=False: (
            [{**item, "text": DRAFT} for item in batch],
            "DONE",
        ),
    )
    options = SimpleNamespace(dry_run=False)
    if runner == "pack":
        run = pack_pipeline_service._pack_translation_runner(VERSION, True)
        scan = SimpleNamespace(items=[SimpleNamespace(mod_id="foo")])
    else:
        monkeypatch.setattr(md_pipeline_service, "KIND_GUIDE", KIND_LANG)
        run = md_pipeline_service._translation_runner(VERSION, True)
        scan = SimpleNamespace(mod_ids=("foo",))
    summary = run(screen.db, scan, options, TaskSession())
    assert list(summary["flagged_entries"].values()) == [DRAFT, DRAFT]
    text = json.dumps(summary, ensure_ascii=False)
    assert screen.db.path.name not in text


@pytest.fixture
def view(tmp_path, monkeypatch):
    """有背景排程的完整頁面：篩選改變後以背景快照更新，同一筆保持選取。"""
    path = tmp_path / "view.db"
    _seed(path)
    monkeypatch.setattr(
        moddb_service,
        "load_db_settings",
        lambda: DbSettings(path=str(path), version=VERSION),
    )
    page = mock_page()
    page.operation_registry = OperationRegistry()
    page.run_thread = lambda _target: None
    view = moddb_view.ModDbView(page, mock_filepicker())
    view.path = path
    view.show_tab("entries")
    _settle(view)
    yield view
    page.operation_registry.begin_shutdown()
    page.operation_registry.wait_for_idle(timeout=5)
    view.reload_db()  # 關閉連線


def _settle(view) -> None:
    for _ in range(5):
        assert view._page.operation_registry.wait_for_idle(timeout=5)
        view._page._run_all_tasks()


def _open_draft(view, monkeypatch):
    with closing(TranslationDB(view.path)) as db:
        drafts = _translate(db, monkeypatch)["flagged_entries"]
    view.open_flagged(list(drafts), drafts, VERSION)
    _settle(view)
    entries = view.entries
    entries.select(next(r.id for r in entries.rows if r.key == TARGET))
    _settle(view)
    assert entries.tw_field.value == DRAFT
    return entries


@pytest.mark.parametrize("typed", [None, "注入合金"])
def test_background_reload_of_the_same_entry_drops_a_cleared_prefill(
    view, monkeypatch, typed
):
    entries = _open_draft(view, monkeypatch)
    if typed:
        entries._apply_suggestion(typed)
    number = entries.selected.id
    entries.clear_flagged()
    _settle(view)
    assert entries.selected.id == number
    assert entries._prefill is None
    assert entries.tw_field.value == (typed or "")
    entries._reset_input()
    assert entries.tw_field.value == ""


def test_background_reload_notices_a_changed_locale(view, monkeypatch):
    entries = _open_draft(view, monkeypatch)
    with closing(sqlite3.connect(view.path)) as other, other:
        other.execute("UPDATE entry_origin SET source_locale='de_de'")
    refresh_entry_filter(entries)
    _settle(view)
    assert entries._prefill is None and entries.tw_field.value == ""
    assert "不適用" in entries.saved_text.value


@pytest.mark.parametrize("typed", [DRAFT, ""])
def test_manual_text_equal_to_a_fallback_value_is_still_manual(
    screen, monkeypatch, typed
):
    """先有人工草稿、後來的機翻剛好相同；或刻意清空後機翻草稿失效：都不能丟掉。"""
    if typed:
        screen.refresh()
        screen.select(TARGET)
        screen.type(typed)
    summary = _translate(screen.db, monkeypatch)
    screen.show(summary)
    screen.select(TARGET)
    if not typed:
        screen.type("")
    for _ in range(2):
        screen.select(KEPT)
        screen.select(TARGET)
    screen.panel.clear_flagged()
    screen.run()
    for _ in range(2):
        screen.select(KEPT)
        screen.select(TARGET)
    assert screen.text == typed
    assert screen.panel._editor_drafts.get(screen.panel.selected) == typed
    screen.panel._reset_input()
    assert screen.panel._editor_drafts.get(screen.panel.selected) is None


@pytest.mark.parametrize("changed", [{"key": KEPT}, {"en_us": "Steel Casing"}])
def test_prefill_of_another_entry_is_not_saved(screen, monkeypatch, changed):
    """編輯框還留著別筆的預填、選取卻已經換掉時，不能把譯文寫進目前的條目。"""
    screen.show(_translate(screen.db, monkeypatch))
    screen.select(TARGET)
    screen.panel._prefill = replace(screen.panel._prefill, **changed)
    screen.save()
    assert screen.db._one("SELECT COUNT(*) FROM translation")[0] == 0
    assert "另一個條目" in screen.notice and screen.text == DRAFT


def test_background_switch_keeps_the_old_prefill_out_of_the_new_entry(
    view, monkeypatch
):
    entries = _open_draft(view, monkeypatch)
    number = next(r.id for r in entries.rows if r.key == KEPT)
    seen = []
    render = entries._render_list

    def saving_during_reload(**kwargs):
        if entries.selected is not None and entries.selected.key == KEPT:
            seen.append(entries.tw_field.value)
            for _ in range(2):
                entry_writes.save_entry(entries)
        render(**kwargs)

    monkeypatch.setattr(entries, "_render_list", saving_during_reload)
    snapshot = {"rows": entries.rows, "total": entries.total, "filter_only": True}
    with closing(TranslationDB(view.path)) as db:
        entries.apply_refresh_snapshot({**snapshot, "detail": db.entry_detail(number)})
        _settle(view)
        assert seen == [DRAFT]
        assert db._one("SELECT COUNT(*) FROM translation")[0] == 0


def _dialog_text(control) -> str:
    parts = [getattr(control, "value", None) or ""]
    for name in ("content", "controls"):
        child = getattr(control, name, None)
        for item in child if isinstance(child, list) else [child]:
            if isinstance(item, ft.Control):
                parts.append(_dialog_text(item))
    return "\n".join(str(p) for p in parts)


def test_every_unwritten_draft_stays_readable_in_full(screen, monkeypatch):
    """條目刪除、已有譯文、超過 200 字、同組條目失效：都能查閱當時的完整譯文。"""
    drafts = _translate(screen.db, monkeypatch)["flagged_entries"]
    long = "很長的譯文" * 80
    drafts = {
        n: replace(d, text=f"{d.key}{long}結尾", key=d.key) for n, d in drafts.items()
    }
    panel = translate_panel.TranslatePanel(mock_page(), lambda: None)
    inspector = panel.result_inspector
    assert inspector.list_button.visible is False
    panel._apply_summary({"flagged": 2, "flagged_entries": drafts})
    assert inspector.list_button.visible is True
    with screen.db._conn:
        screen.db._conn.execute("DELETE FROM entry WHERE key=?", (TARGET,))
    shown = []
    panel._page.show_dialog = shown.append
    inspector.list_button.on_click(None)
    text = _dialog_text(shown[0].content)
    for key in (KEPT, TARGET):
        assert f"{key}{long}結尾" in text
    assert "Infused Alloy" in text


def test_draft_list_draws_one_page_at_a_time(monkeypatch):
    draft = MachineDraft("譯文", "db", KIND_LANG, VERSION, "foo", "k", "Text")
    page, shown = mock_page(), []
    page.show_dialog = shown.append
    open_machine_drafts(page, [replace(draft, key=f"k{n}") for n in range(120)])
    _note, cards, pager = shown[0].content.content.controls
    assert len(cards.controls) == 50
    pager.goto(3)
    assert len(cards.controls) == 20 and "k119" in _dialog_text(cards)
