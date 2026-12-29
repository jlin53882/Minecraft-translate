"""「還原這次更新」只還原畫面上看到的那一次：紀錄、條目、資料庫或批次不同時整批不寫入。"""

from __future__ import annotations

import shutil
from contextlib import closing
from dataclasses import replace

import pytest

from app.services_impl import moddb_service
from app.views.moddb import entry_writes
from tests.conftest import mock_page
from tests.entry_protection_support import dump
from tests.history_restore_support import VERSION, save, scan, state
from translation_tool.translation_db import EntryFilter, ScanItem, TranslationDB
from translation_tool.translation_db import history_archive as archive
from translation_tool.translation_db.history_evidence import ABSENT, SourceState
from translation_tool.translation_db.history_revert import RevertChanged
from translation_tool.translation_db.protected_entries import (
    PROTECTED_LIST_NAME,
    ProtectedEntryError,
)
from translation_tool.translation_db.schema import SRC_JAR_TW, SRC_MANUAL
from translation_tool.translation_db.variant_edits import ExpectedState, VariantTarget


@pytest.fixture
def db(tmp_path):
    with closing(TranslationDB(tmp_path / "a.db")) as database:
        yield database


def ticket_of(db, entry_id, text=None):
    """畫面上最新（或寫入 ``text`` 的）那筆記錄的還原憑據。"""
    detail = db.entry_detail(entry_id)
    row = next(
        r
        for r in detail.history
        if r.id in detail.revert_tickets and text in (None, r.new_zh_tw)
    )
    return detail.revert_tickets[row.id]


def refused(db, ticket, match):
    before = dump(db.path)
    with pytest.raises(RevertChanged, match=match):
        db.revert_update(ticket)
    assert dump(db.path) == before


def _delete(db, entry_id):
    with db._tx() as conn:
        conn.execute("DELETE FROM entry WHERE id=?", (entry_id,))


def test_reused_numbers_do_not_revert_another_entry(db):
    entry_id = scan(db)
    save(db, entry_id, "甲", "乙")
    ticket = ticket_of(db, entry_id)
    _delete(db, entry_id)
    other = scan(db, key="b", en="Copper Gear", tw="銅齒輪")
    save(db, other, "一", "二")
    assert db._one("SELECT entry_id FROM history WHERE id=?", (ticket.record.id,)) == (
        other,
    )
    refused(db, ticket, "其他條目|已經刪除")
    assert state(db, other).zh_tw == "二"


def test_same_key_rebuilt_with_the_same_text_is_not_the_old_update(db):
    entry_id = scan(db)
    save(db, entry_id, "甲", "乙")
    ticket = ticket_of(db, entry_id)
    _delete(db, entry_id)
    rebuilt = scan(db)
    save(db, rebuilt, "甲", "乙")
    assert rebuilt == entry_id  # 編號、鍵、原文與譯文都相同，只有批次不同
    refused(db, ticket, "這筆記錄")


def test_missing_entry_and_changed_original_are_refused(db):
    entry_id = scan(db)
    save(db, entry_id, "甲")
    ticket = ticket_of(db, entry_id)
    with db._tx() as conn:
        conn.execute("UPDATE entry SET en_us='Gold Gear' WHERE id=?", (entry_id,))
    refused(db, ticket, "原文已經改變")
    _delete(db, entry_id)
    refused(db, ticket, "已經刪除")


def test_identical_copy_of_the_database_is_another_database(db, tmp_path):
    entry_id = scan(db)
    save(db, entry_id, "甲")
    ticket = ticket_of(db, entry_id)
    db._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    shutil.copyfile(db.path, tmp_path / "copy.db")
    with closing(TranslationDB(tmp_path / "copy.db")) as copy:
        refused(copy, ticket, "資料庫已經切換")
    assert db.revert_update(ticket) == 1


def test_updates_in_the_same_second_are_told_apart(db):
    entry_id = scan(db)
    save(db, entry_id, "甲", "乙")
    with db._tx() as conn:
        conn.execute("UPDATE history SET at='2026-01-01 00:00:00'")
    older, newer = ticket_of(db, entry_id, "甲"), ticket_of(db, entry_id, "乙")
    refused(db, older, "之後又被修改")
    assert db.revert_update(newer) == 1
    assert state(db, entry_id).zh_tw == "甲"
    assert db.revert_update(older) == 1  # 逐步往回還原
    assert state(db, entry_id) == ABSENT
    refused(db, older, "之後又被修改")


def _propagated(db):
    """同一次儲存同步寫入兩個版本。"""
    entry_id = scan(db)
    db.ingest("1.20.1", [ScanItem("lang", "foo", "a", "Iron Gear", "鐵齒輪", "")])
    (sibling,) = db._one("SELECT id FROM entry WHERE mc_version='1.20.1'")
    db.save_manual(entry_id, "甲", propagate=True)
    return entry_id, sibling


def test_whole_batch_is_reverted_together(db):
    entry_id, sibling = _propagated(db)
    ticket = ticket_of(db, sibling)
    assert ticket.batch_size[0] == 2
    assert db.revert_update(ticket) == 2
    assert state(db, entry_id) == state(db, sibling) == ABSENT


def test_one_later_edit_keeps_the_whole_batch(db):
    entry_id, sibling = _propagated(db)
    ticket = ticket_of(db, entry_id)
    save(db, sibling, "之後的修改")
    refused(db, ticket, "共 2 筆，其中 1 筆")
    # 還原之後那次修改，這個批次就又可以還原
    db.revert_update(ticket_of(db, sibling))
    assert db.revert_update(ticket) == 2


@pytest.mark.parametrize("archived", [True, False])
@pytest.mark.parametrize("shown_first", [True, False])
def test_incomplete_batch_is_refused(db, archived, shown_first):
    """同一批次的部分記錄已移出：封存時看得出來，沒有封存時和畫面當時的筆數比對。"""
    with db._tx() as conn:
        archive.enable(conn) if archived else archive.disable(conn)
    entry_id, sibling = _propagated(db)
    ticket = ticket_of(db, entry_id) if shown_first else None
    with db._tx() as conn:
        conn.execute("DELETE FROM history WHERE entry_id=?", (sibling,))
    ticket = ticket or ticket_of(db, entry_id)
    if archived or shown_first:
        refused(db, ticket, "部分記錄已經移到封存或不存在")
    else:  # 沒有任何紀錄能指出原本有兩筆
        assert db.revert_update(ticket) == 1


def _reviewed_jar(db):
    """模組自帶譯文已審核，再存一筆人工譯文：同一批次有儲存與退回審核兩筆紀錄。"""
    entry_id = scan(db)
    db.review_manual(entry_id, expected_zh_tw="鐵齒輪", propagate=False)
    before = state(db, entry_id, SRC_JAR_TW)
    assert before.review_status == "reviewed"
    save(db, entry_id, "人工")
    assert state(db, entry_id, SRC_JAR_TW).review_status != "reviewed"
    return entry_id, before


def test_linked_review_record_is_restored_with_the_text(db):
    entry_id, before = _reviewed_jar(db)
    ticket = ticket_of(db, entry_id, "人工")
    assert ticket.batch_size[0] == 2
    assert db.revert_update(ticket) == 1
    assert state(db, entry_id) == ABSENT
    assert state(db, entry_id, SRC_JAR_TW) == before


def test_linked_review_that_changed_later_blocks_the_revert(db):
    entry_id, _before = _reviewed_jar(db)
    ticket = ticket_of(db, entry_id, "人工")
    with db._tx() as conn:
        conn.execute(
            "UPDATE translation SET zh_tw='鐵製齒輪' WHERE entry_id=? AND source=?",
            (entry_id, SRC_JAR_TW),
        )
    assert state(db, entry_id, SRC_JAR_TW).zh_tw == "鐵製齒輪"
    refused(db, ticket, "其他來源的審核標記")


def test_protected_entry_in_the_batch_blocks_everything(db):
    entry_id, sibling = _propagated(db)
    path = db.path
    db.close()
    path.with_name(PROTECTED_LIST_NAME).write_text(str(sibling), encoding="utf-8")
    with closing(TranslationDB(path)) as reopened:
        ticket = ticket_of(reopened, entry_id)
        before = dump(path)
        with pytest.raises(ProtectedEntryError):
            reopened.revert_update(ticket)
        assert dump(path) == before


def test_batch_replace_is_all_or_nothing(db):
    first = scan(db, "a", tw="鐵齒輪")
    second = scan(db, "b", en="Iron Rod", tw="鐵棒")
    plan = db.preview_batch_replace(EntryFilter(version=VERSION), "鐵", "鋼")
    db.execute_batch_replace(plan)
    ticket = ticket_of(db, first)
    assert ticket.record.action == "batch_replace"
    save(db, second, "之後的修改")
    refused(db, ticket, "共 2 筆，其中 1 筆")
    db.revert_update(ticket_of(db, second))
    assert db.revert_update(ticket) == 2
    actions = db._q("SELECT DISTINCT action FROM history WHERE note LIKE '批次還原 #%'")
    assert actions == [("batch_revert",)]


def test_records_without_a_batch_are_reverted_alone(db):
    """沒有批次編號的舊紀錄彼此無關，不能一起還原。"""
    first, second = scan(db, "a"), scan(db, "b", en="Iron Rod", tw="鐵棒")
    save(db, first, "甲")
    save(db, second, "乙")
    with db._tx() as conn:
        conn.execute("UPDATE history SET batch=''")
    assert db.revert_update(ticket_of(db, first)) == 1
    assert (state(db, first), state(db, second).zh_tw) == (ABSENT, "乙")
    assert db.revert(ticket_of(db, second).record.id) == 1


class _Panel:
    """只有還原動作需要的部分。"""

    def __init__(self, db):
        self._page, self._db, self.history_card = mock_page(), db, None

    def db(self):
        return self._db


def test_stale_screen_explains_and_does_not_write(db, monkeypatch):
    entry_id = scan(db)
    save(db, entry_id, "甲")
    ticket = ticket_of(db, entry_id)
    save(db, entry_id, "別人的修改")
    shown, reloaded = [], []
    monkeypatch.setattr(
        entry_writes, "show_snack", lambda _p, text, _c: shown.append(text)
    )
    monkeypatch.setattr(entry_writes, "update_regions", lambda *_a: None)
    monkeypatch.setattr(entry_writes, "after_data_change", reloaded.append)
    before = dump(db.path)
    entry_writes.revert_update(_Panel(db), ticket)
    assert "整批都沒有還原" in shown[0] and reloaded == [] and dump(db.path) == before
    entry_writes.revert_update(_Panel(db), ticket_of(db, entry_id))
    assert shown[1] == "已還原 1 筆" and len(reloaded) == 1


def test_batch_results_carry_their_own_ticket(db):
    """批次寫入的結果在同一個交易內記下憑據；沒有寫入時沒有憑據。"""
    scan(db)
    plan = db.preview_bulk_review(VERSION, SRC_JAR_TW)
    result = db.execute_bulk_review(plan)
    assert result.ticket.record.batch == result.batch
    assert str(result.ticket) == result.batch  # 摘要與記錄不含譯文與路徑
    assert db.revert_update(result.ticket) == 1
    assert db.apply_same_text_canonical([]).ticket is None
    assert db.apply_cross_version_references([]).ticket is None
    assert moddb_service.RevertChanged is RevertChanged


def _variant(db):
    scan(db)
    db.ingest(VERSION, [ScanItem("lang", "foo", "a", "Steel Gear", "", "")])
    (row,) = db.list_variants(VERSION)[0]
    return VariantTarget(
        row.variant_id, row.mc_version, row.kind, row.mod_id, row.key, row.en_us
    )


def test_variant_record_must_be_the_one_on_screen(db):
    target = _variant(db)
    db.save_variant_translation(target, "鋼齒輪", ExpectedState())
    detail = db.variant_detail(target.variant_id)
    record = detail.history[0]
    before = dump(db.path)
    with pytest.raises(ValueError, match="和畫面上的不同"):
        db.revert_variant_history(target, replace(record, batch="x"), detail.database)
    with pytest.raises(ValueError, match="資料庫已經切換"):
        db.revert_variant_history(target, record, "別的資料庫")
    assert dump(db.path) == before
    assert db.revert_variant_history(target, record, detail.database) == 1


def test_low_level_revert_still_skips_changed_entries(db):
    entry_id, sibling = _propagated(db)
    history_id = ticket_of(db, entry_id).record.id
    save(db, sibling, "之後的修改")
    assert db.revert(history_id) == 1
    assert state(db, entry_id) == ABSENT
    assert state(db, sibling) == SourceState(
        True, "之後的修改", state(db, sibling, SRC_MANUAL).checker, "unreviewed"
    )
