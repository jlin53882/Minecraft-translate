"""機翻沒有寫入的草稿只能用在產生當時的那個條目：編號重用、原文或語系改變、換資料庫都不能套錯。"""

from __future__ import annotations

from contextlib import closing

import pytest

from app.services_impl import moddb_translate_service
from app.services_impl.moddb_translate_service import (
    TranslateOptions,
    run_moddb_translate_service,
)
from app.tasks.task_session import TaskSession
from app.views.moddb import entry_writes, translate_panel
from app.views.moddb.entries_panel import EntriesPanel
from app.views.moddb.machine_drafts import FOREIGN_DRAFTS_NOTICE, PREFILL_NOTICE
from tests.conftest import mock_page
from tests.test_moddb_translate import _skeleton_one_per_batch
from translation_tool.translation_db import ScanItem, TranslationDB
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
