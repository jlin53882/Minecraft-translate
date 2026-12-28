"""把一個來源回到某次操作前後的內容：證據、預覽、交易內重驗與寫入。"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing

import pytest

from tests.entry_protection_support import dump, protect
from tests.history_archive_support import drop_history_archive
from tests.history_restore_support import (
    VERSION,
    event_of,
    events,
    restore,
    save,
    scan,
    state,
)
from translation_tool.translation_db import KIND_LANG, ScanItem, TranslationDB
from translation_tool.translation_db.history_evidence import ABSENT
from translation_tool.translation_db.history_restore import (
    AFTER,
    BEFORE,
    HistoryRestoreChanged,
    HistoryRestoreError,
)
from translation_tool.translation_db.schema import SRC_JAR_TW, SRC_MANUAL


@pytest.fixture
def db(tmp_path):
    database = TranslationDB(tmp_path / "a.db")
    yield database
    database.close()


def test_restore_each_side_and_keep_every_event(db):
    """A→B→C→B 之後，每次操作前後都能分開回復；原本的紀錄逐欄不變。"""
    entry_id = scan(db)
    save(db, entry_id, "A", "B", "C", "B")
    original = {(e.table, e.row_id): e.raw for e in events(db, entry_id)}
    first_b, second_b = sorted(
        (e for e in events(db, entry_id) if e.raw["new_zh_tw"] == "B"),
        key=lambda e: e.row_id,
    )
    for event, side, expected in (
        (first_b, BEFORE, "A"),
        (second_b, BEFORE, "C"),
        (first_b, AFTER, "B"),
    ):
        preview = restore(db, entry_id, event, side)
        assert state(db, entry_id) == preview.target
        assert preview.target.zh_tw == expected
        assert db._one("SELECT zh_tw FROM effective WHERE entry_id=?", (entry_id,)) == (
            preview.effective_after.zh_tw,
        )
    now = {(e.table, e.row_id): e.raw for e in events(db, entry_id)}
    kept = [
        {k: v for k, v in raw.items() if k in next(iter(original.values()))}
        for raw in now.values()
    ]
    strip = {"id", "history_id"}
    for raw in original.values():
        content = {k: v for k, v in raw.items() if k not in strip}
        assert any(content.items() <= other.items() for other in kept)


def test_twelve_restores_in_a_row_stay_traceable(db):
    """連續回復十二次：每次的操作前後都還查得到，也能再回復「回復」本身。"""
    entry_id = scan(db)
    save(db, entry_id, "A", "B")
    seen = [state(db, entry_id)]
    for number in range(12):
        latest = events(db, entry_id)[0]
        restore(db, entry_id, latest, BEFORE)
        seen.append(state(db, entry_id))
        assert seen[-1].zh_tw == ("A", "B")[number % 2]
    found = events(db, entry_id)
    assert len(found) == 14
    restores = [e for e in reversed(found) if e.raw["action"] == "revert"]
    assert [e.evidence.before for e in restores] == seen[:-1]
    assert [e.evidence.after for e in restores] == seen[1:]
    assert {e.raw["actor"] for e in restores} == {"乙"}


def test_restore_to_absent_deletes_only_that_source(db):
    """證明當時沒有人工列：刪除人工列，模組自帶的譯文接替生效，其他列不變。"""
    entry_id = scan(db)
    save(db, entry_id, "A")
    others = db._q("SELECT * FROM translation WHERE source<>?", (SRC_MANUAL,))
    preview = restore(db, entry_id, event_of(db, entry_id, "A"), BEFORE)
    assert preview.target == ABSENT
    assert preview.effective_before.source == SRC_MANUAL
    assert preview.effective_after.source == SRC_JAR_TW
    assert state(db, entry_id) == ABSENT
    assert db._q("SELECT * FROM translation") == others
    # 刪除本身也能回復
    restore(db, entry_id, events(db, entry_id)[0], BEFORE)
    assert state(db, entry_id).zh_tw == "A"


def test_checker_and_review_status_come_back(db):
    """審核標記與校驗者跟著回到當時的狀態，不只譯文。"""
    entry_id = scan(db)
    save(db, entry_id, "A")
    db.review_manual(entry_id, expected_zh_tw="A", actor="審核者", propagate=False)
    reviewed = state(db, entry_id)
    assert reviewed.review_status == "reviewed"
    save(db, entry_id, "B")
    preview = restore(db, entry_id, event_of(db, entry_id, "B"), BEFORE)
    assert preview.target == reviewed == state(db, entry_id)


@pytest.mark.parametrize("column", ["new_checker", "new_revision"])
def test_incomplete_evidence_is_view_only(db, column):
    entry_id = scan(db)
    save(db, entry_id, "A", "B")
    event = event_of(db, entry_id, "A")
    db._conn.execute(f"UPDATE history SET {column}=NULL WHERE id=?", (event.row_id,))
    db._conn.commit()
    event = event_of(db, entry_id, "A")
    assert "紀錄缺少" in event.restore_problem(AFTER)
    before = dump(db.path)
    with pytest.raises(HistoryRestoreError, match="紀錄缺少"):
        db.preview_history_restore(event, AFTER)
    assert dump(db.path) == before


def test_blank_old_fields_are_not_taken_as_absent(db):
    """舊紀錄沒有修訂序號：欄位空白不等於當時沒有這個來源，不可以刪除。"""
    entry_id = scan(db)
    save(db, entry_id, "A", "B")
    row_id = event_of(db, entry_id, "A").row_id
    db._conn.execute("UPDATE history SET new_revision=NULL WHERE id=?", (row_id,))
    db._conn.commit()
    assert event_of(db, entry_id, "A").evidence.before is None


def test_unregistered_or_renamed_source_code(db):
    """來源代碼不在登錄中只能查看；代碼在預覽後改給別的來源使用就停止。"""
    entry_id = scan(db)
    save(db, entry_id, "A", "B")
    conn = db._conn
    conn.execute("UPDATE history SET source_id=100")
    conn.execute(
        "INSERT INTO translation (entry_id, source, zh_tw) VALUES (?,100,'自訂')",
        (entry_id,),
    )
    conn.commit()
    event = event_of(db, entry_id, "B")
    with pytest.raises(HistoryRestoreError, match="不在登錄中"):
        db.preview_history_restore(event, BEFORE)

    def register(name):
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('custom_sources', ?)",
            (f'{{"{name}": 100}}',),
        )
        conn.commit()

    register("甲來源")
    preview = db.preview_history_restore(event, BEFORE)
    assert not preview.problem
    register("乙來源")
    with pytest.raises(HistoryRestoreChanged):
        db.apply_history_restore(preview)
    assert state(db, entry_id, 100).zh_tw == "自訂"


def test_protected_entry_can_be_previewed_but_not_restored(tmp_path):
    db = TranslationDB(tmp_path / "a.db")
    entry_id = scan(db)
    save(db, entry_id, "A", "B")
    event = event_of(db, entry_id, "B")
    open_preview = db.preview_history_restore(event, BEFORE)
    db.close()
    assert protect(db.path, [entry_id]) == 0
    db = TranslationDB(tmp_path / "a.db")
    preview = db.preview_history_restore(event, BEFORE)
    assert "保護清單" in preview.problem
    before = dump(db.path)
    with pytest.raises(HistoryRestoreError, match="保護清單"):
        db.apply_history_restore(preview)
    with pytest.raises(HistoryRestoreChanged):  # 預覽之後才加入保護清單
        db.apply_history_restore(open_preview)
    assert dump(db.path) == before
    db.close()


@pytest.mark.parametrize(
    "change",
    ["改掉再改回來", "其他來源", "優先序", "原文"],
)
def test_any_change_after_preview_stops_the_restore(db, change):
    """預覽後有變動就不寫入，包含改掉又改回相同文字。"""
    entry_id = scan(db)
    save(db, entry_id, "A", "B")
    event = event_of(db, entry_id, "B")
    preview = db.preview_history_restore(event, BEFORE)
    with closing(TranslationDB(db.path)) as other:
        if change == "改掉再改回來":
            save(other, entry_id, "X", "B")
            assert state(other, entry_id).zh_tw == preview.current.zh_tw
        elif change == "優先序":
            other.set_priority((5, 6, 3, 1, 4, 2, 0))
        else:
            sql = {
                "其他來源": "UPDATE translation SET checker='x' WHERE source=1",
                "原文": "UPDATE entry SET en_us='Iron Cog'",
            }[change]
            assert other._conn.execute(sql).rowcount
            other._conn.commit()
    before = dump(db.path)
    asked = "原文已經改變" if change == "原文" else "重新預覽"
    with pytest.raises(HistoryRestoreChanged, match=asked):
        db.apply_history_restore(preview)
    assert dump(db.path) == before


def test_absent_source_recreated_and_deleted_again_is_noticed(db):
    """目前沒有這個來源列也一樣：中間新增又刪除過就要重新預覽。"""
    entry_id = scan(db)
    save(db, entry_id, "A")
    event = event_of(db, entry_id, "A")
    restore(db, entry_id, event, BEFORE)
    preview = db.preview_history_restore(event, AFTER)
    save(db, entry_id, "A")
    restore(db, entry_id, events(db, entry_id)[0], BEFORE)
    assert state(db, entry_id) == preview.current == ABSENT
    with pytest.raises(HistoryRestoreChanged):
        db.apply_history_restore(preview)


def test_simultaneous_restores_apply_once(db):
    """兩個連線同時套用同一個預覽：只有一個成功，歷史只多一筆。"""
    entry_id = scan(db)
    save(db, entry_id, "A", "B")
    event = event_of(db, entry_id, "B")
    preview = db.preview_history_restore(event, BEFORE)
    results, barrier = [], threading.Barrier(2)

    def work():
        with closing(TranslationDB(db.path)) as other:
            barrier.wait()
            try:
                other.apply_history_restore(preview)
                results.append("ok")
            except HistoryRestoreChanged:
                results.append("changed")

    threads = [threading.Thread(target=work) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert sorted(results) == ["changed", "ok"]
    assert len(events(db, entry_id)) == 3


def test_failed_write_leaves_nothing_behind(db):
    entry_id = scan(db)
    save(db, entry_id, "A", "B")
    event = event_of(db, entry_id, "B")
    preview = db.preview_history_restore(event, BEFORE)
    before = dump(db.path)
    db._conn.execute(
        "CREATE TEMP TRIGGER fail_restore BEFORE INSERT ON main.history "
        "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )
    with pytest.raises(sqlite3.DatabaseError):
        db.apply_history_restore(preview)
    db._conn.execute("DROP TRIGGER fail_restore")
    assert dump(db.path) == before
    db.apply_history_restore(preview)
    assert state(db, entry_id).zh_tw == "A"


def test_preview_does_not_write(db):
    entry_id = scan(db)
    save(db, entry_id, "A", "B")
    before = dump(db.path)
    event = event_of(db, entry_id, "B")
    preview = db.preview_history_restore(event, AFTER)
    assert "目前已經是" in preview.problem
    assert dump(db.path) == before


def test_without_archive_refuses_when_history_would_be_lost(db):
    """沒有封存：保留筆數未滿可以回復，已滿就停下，不擠掉最舊的紀錄。"""
    entry_id = scan(db)
    save(db, entry_id, "A", "B")
    drop_history_archive(db._conn)
    db._conn.commit()
    restore(db, entry_id, event_of(db, entry_id, "B"), BEFORE)
    save(db, entry_id, "C", "D")
    event = event_of(db, entry_id, "D")
    preview = db.preview_history_restore(event, BEFORE)
    assert "沒有啟用歷史封存" in preview.problem
    before = dump(db.path)
    with pytest.raises(HistoryRestoreError, match="沒有啟用歷史封存"):
        db.apply_history_restore(preview)
    assert dump(db.path) == before


def test_changed_list_file_is_noticed(db):
    """還沒啟用資料庫內保護：旁邊的清單檔在預覽後改變也要重新預覽。"""
    entry_id = scan(db)
    save(db, entry_id, "A", "B")
    preview = db.preview_history_restore(event_of(db, entry_id, "B"), BEFORE)
    listing = db.path.with_name("protected_entries.txt")
    listing.write_text(f"{entry_id + 1}\n", encoding="utf-8")
    with pytest.raises(HistoryRestoreChanged):
        db.apply_history_restore(preview)
    assert state(db, entry_id).zh_tw == "B"


@pytest.mark.parametrize("column", ["archived_at", "at", "action", "batch"])
def test_damaged_archive_table_still_shows_recent_history(db, column):
    entry_id = scan(db)
    save(db, entry_id, *(f"譯{n}" for n in range(7)))
    db._conn.execute("DROP TRIGGER history_archive_row")
    db._conn.execute(f"ALTER TABLE history_archive DROP COLUMN {column}")
    db._conn.commit()
    page = db.history_page(entry_id)
    assert page.archive.problem and len(page.events) == 5
    assert "歷史封存異常" in db.preview_history_restore(page.events[0], BEFORE).problem


def test_events_in_the_same_second_keep_their_order(db):
    """刪除人工列的回復沒有新的修訂序號，仍要排在它之前的操作後面。"""
    entry_id = scan(db)
    db.review_manual(entry_id, expected_zh_tw="鐵齒輪", actor="審核者", propagate=False)
    save(db, entry_id, "A")
    restore(db, entry_id, event_of(db, entry_id, "A"), BEFORE)
    db._conn.execute("UPDATE history SET at='2099-01-01 00:00:00'")
    db._conn.commit()
    actions = [e.raw["action"] for e in events(db, entry_id)]
    assert actions == ["revert", "review_clear", "manual", "review"]


def test_review_kept_in_the_live_table_keeps_its_place(db):
    """最近一次審核會越過較新的紀錄留在現行表；同一秒內仍依操作先後排列。"""
    entry_id = scan(db)
    save(db, entry_id, "A")
    db.review_manual(entry_id, expected_zh_tw="A", actor="乙", propagate=False)
    save(db, entry_id, *"BCDEFGHIJ")
    for table in ("history", "history_archive"):
        db._conn.execute(f"UPDATE {table} SET at='2099-01-01 00:00:00'")
    db._conn.commit()
    found = events(db, entry_id)
    assert not next(e for e in found if e.raw["action"] == "review").archived_at
    saved = [e.raw["new_zh_tw"] for e in found if e.raw["action"] != "review_clear"]
    assert saved == [*"JIHGFEDCB", "A", "A"]


def test_broken_archive_blocks_the_restore_in_the_preview(db):
    """封存觸發器不見：預覽就說明不能回復，不等到寫入才失敗。"""
    entry_id = scan(db)
    save(db, entry_id, "A", "B")
    db._conn.execute("DROP TRIGGER history_archive_row")
    db._conn.commit()
    preview = db.preview_history_restore(event_of(db, entry_id, "B"), BEFORE)
    assert "歷史封存異常" in preview.problem


def test_simplified_text_is_never_deleted(db):
    """來源列有簡中內容而歷史沒有保存：不能刪除。"""
    entry_id = scan(db)
    save(db, entry_id, "A")
    db._conn.execute("UPDATE translation SET zh_cn='简' WHERE source=?", (SRC_MANUAL,))
    db._conn.commit()
    event = event_of(db, entry_id, "A")
    preview = db.preview_history_restore(event, BEFORE)
    assert "簡中" in preview.problem


def test_other_versions_and_existing_revert_are_untouched(db):
    """不跨版本同步；回復之後，既有的「還原」不會把舊操作誤認成最新。"""
    db.ingest(VERSION, [ScanItem(KIND_LANG, "foo", "a", "Iron Gear", "鐵齒輪", "")])
    db.ingest("1.20.1", [ScanItem(KIND_LANG, "foo", "a", "Iron Gear", "鐵齒輪", "")])
    ((entry_id,), (other_id,)) = db._q("SELECT id FROM entry ORDER BY id")
    db.save_manual(entry_id, "A")
    db.save_manual(entry_id, "B")
    other = db._q("SELECT * FROM translation WHERE entry_id=?", (other_id,))
    event = event_of(db, entry_id, "B")
    restore(db, entry_id, event, BEFORE)
    restore(db, entry_id, event, AFTER)
    assert db._q("SELECT * FROM translation WHERE entry_id=?", (other_id,)) == other
    assert db.revert(event.row_id, whole_batch=False) == 0
    assert state(db, entry_id).zh_tw == "B"


def test_review_marks_restored_by_revert_are_complete_evidence(db):
    """既有的還原會連帶復原其他來源的審核標記：那筆紀錄也要能證明前後內容。"""
    entry_id = scan(db)
    db.review_manual(entry_id, expected_zh_tw="鐵齒輪", actor="審核者", propagate=False)
    reviewed = state(db, entry_id, SRC_JAR_TW)
    save(db, entry_id, "A")
    cleared = state(db, entry_id, SRC_JAR_TW)
    assert reviewed.review_status == "reviewed" != cleared.review_status
    assert db.revert(event_of(db, entry_id, "A").row_id) == 1
    assert state(db, entry_id, SRC_JAR_TW) == reviewed
    (event,) = [
        e
        for e in events(db, entry_id)
        if e.raw["action"] == "revert" and e.source == SRC_JAR_TW
    ]
    assert (event.evidence.before, event.evidence.after) == (cleared, reviewed)
