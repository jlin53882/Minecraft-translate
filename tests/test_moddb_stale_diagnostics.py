"""條目校對的編輯框、格式診斷與清單必須對應同一份資料。"""

from __future__ import annotations

import pytest

from app.services_impl.moddb_translate_drafts import MachineDraft
from app.views.moddb import entries_panel
from tests.conftest import mock_page
from translation_tool.translation_db import ScanItem, TranslationDB
from translation_tool.translation_db.schema import KIND_FTB_QUEST_LANG

SOURCE = "Use the &aMixer&r now"
WRONG = "使用混合機"
FIXED = "現在使用&a混合機&r"


@pytest.fixture
def panel(tmp_path):
    db = TranslationDB(tmp_path / "stale.db")
    db.ingest(
        "1.21.1",
        [
            ScanItem(KIND_FTB_QUEST_LANG, "quests", "quest.a", SOURCE, WRONG),
            ScanItem(KIND_FTB_QUEST_LANG, "quests", "quest.b", "Other", "其他"),
        ],
    )
    view = entries_panel.EntriesPanel(mock_page(), lambda: db)
    view.refresh()
    view.select(next(row.id for row in view.rows if row.key == "quest.a"))
    view._page._run_all_tasks()
    yield view
    db.close()


def _change_effective_translation(view, text: str) -> None:
    """模擬編輯區以外的寫入（批次取代、智慧校對套用、其他面板）。"""
    view.db().save_manual(view.selected.id, text, actor="test", propagate=False)


def _filter_only_snapshot(view) -> dict:
    detail = view.db().entry_detail(view.selected.id)
    rows = [detail.entry if row.id == detail.entry.id else row for row in view.rows]
    return {
        "filter_only": True,
        "rows": rows,
        "total": view.total,
        "page": 1,
        "detail": detail,
        "smart_review_marks": {},
    }


def _shown_target(view) -> str:
    return view.format_review._result.target_text


def test_filter_refresh_shows_the_new_effective_translation(panel):
    assert panel.format_review._result.has_issues

    _change_effective_translation(panel, FIXED)
    panel.apply_refresh_snapshot(_filter_only_snapshot(panel))

    assert panel.tw_field.value == FIXED
    assert _shown_target(panel) == FIXED
    assert not panel.format_review._result.has_issues
    assert not panel.token_hint.visible


def test_filter_refresh_does_not_turn_the_old_text_into_a_draft(panel):
    entry_id = panel.selected.id
    _change_effective_translation(panel, FIXED)
    panel.apply_refresh_snapshot(_filter_only_snapshot(panel))
    other = next(row.id for row in panel.rows if row.id != entry_id)

    panel.select(other)
    panel._page._run_all_tasks()
    panel.select(entry_id)
    panel._page._run_all_tasks()

    assert panel._editor_drafts.get(panel.selected) is None
    assert panel.tw_field.value == FIXED


def test_filter_refresh_keeps_an_unsaved_edit_and_labels_it(panel):
    panel.tw_field.value = "我正在打的&a內容&r"
    panel._on_text_change()
    panel._page._run_all_tasks()

    _change_effective_translation(panel, FIXED)
    panel.apply_refresh_snapshot(_filter_only_snapshot(panel))

    assert panel.tw_field.value == "我正在打的&a內容&r"
    assert _shown_target(panel) == "我正在打的&a內容&r"
    assert "未儲存" in panel.format_review.target_label
    assert "資料庫" in panel.saved_text.value


def test_retyping_an_earlier_saved_text_is_kept_as_a_draft(panel):
    entry_id = panel.selected.id
    other = next(row.id for row in panel.rows if row.id != entry_id)
    panel._editor_drafts.mark_saved(panel.selected, FIXED)
    _change_effective_translation(panel, FIXED)
    panel.apply_refresh_snapshot(_filter_only_snapshot(panel))
    _change_effective_translation(panel, WRONG)
    panel.apply_refresh_snapshot(_filter_only_snapshot(panel))

    panel.tw_field.value = FIXED
    panel._on_text_change()
    panel.select(other)
    panel._page._run_all_tasks()
    panel.select(entry_id)
    panel._page._run_all_tasks()

    assert panel.tw_field.value == FIXED


def test_target_label_distinguishes_effective_text_and_drafts(panel):
    assert panel.format_review.target_label == "目前譯文・zh_tw"
    panel.tw_field.value = FIXED
    panel._on_text_change()
    panel._page._run_all_tasks()
    assert panel.format_review.target_label == "未儲存草稿・zh_tw"
    panel._reset_input()
    panel._page._run_all_tasks()
    assert panel.format_review.target_label == "目前譯文・zh_tw"


def test_machine_draft_is_not_presented_as_the_current_translation(panel):
    entry_id = panel.selected.id
    db = panel.db()
    db.ingest(
        "1.21.1",
        [ScanItem(KIND_FTB_QUEST_LANG, "quests", "quest.c", "&aNew&r thing")],
    )
    panel.refresh()
    new_id = next(row.id for row in panel.rows if row.key == "quest.c")
    row = next(row for row in panel.rows if row.id == new_id)
    panel.drafts = {
        new_id: MachineDraft(
            "新&b東西&r",
            db._database_identity(),
            row.kind,
            row.mc_version,
            row.mod_id,
            row.key,
            row.en_us,
        )
    }
    panel.select(new_id)
    panel._page._run_all_tasks()

    assert new_id != entry_id
    assert panel.tw_field.value == "新&b東西&r"
    assert panel.format_review.target_label == "機翻 AI 草稿（尚未寫入）"


def test_switching_entries_quickly_shows_only_the_last_selection(panel):
    first = panel.selected.id
    other = next(row.id for row in panel.rows if row.id != first)

    panel.select(other)
    panel.select(first)
    panel._page._run_all_tasks()

    assert panel.selected.id == first
    assert panel.tw_field.value == WRONG
    assert panel.format_review._result.source_text == SOURCE
    assert _shown_target(panel) == WRONG


def test_preview_follows_the_unsaved_input(panel):
    panel.tw_field.value = "&a即時&r預覽"
    panel._on_text_change()
    panel._page._run_all_tasks()

    assert [s.text for s in panel.mc_preview.text.spans] == ["即時", "預覽"]
    assert panel.tw_field.value == "&a即時&r預覽"


def test_reopened_database_recomputes_diagnostics(tmp_path):
    path = tmp_path / "reopen.db"
    db = TranslationDB(path)
    db.ingest(
        "1.21.1",
        [ScanItem(KIND_FTB_QUEST_LANG, "quests", "quest.a", SOURCE, FIXED)],
    )
    db.close()
    reopened = TranslationDB(path)
    view = entries_panel.EntriesPanel(mock_page(), lambda: reopened)
    try:
        view.refresh()
        view._page._run_all_tasks()
        assert view.tw_field.value == FIXED
        assert not view.format_review._result.has_issues
        assert view.rows[0].quality_issues == ()
    finally:
        reopened.close()
