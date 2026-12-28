"""歷史屬於哪一個條目：編號重用、刪除後重建、清理還原、封存中斷與合併後重建。"""

from __future__ import annotations

import json
from contextlib import closing

import pytest

from tests.entry_protection_support import dump
from tests.history_restore_support import (
    VERSION,
    event_of,
    events,
    restore,
    save,
    scan,
    state,
)
from translation_tool.translation_db import ScanItem, TranslationDB
from translation_tool.translation_db import history_archive as archive
from translation_tool.translation_db.entry_identity import EntryIdentityChanged
from translation_tool.translation_db.history_restore import (
    AFTER,
    BEFORE,
    HistoryRestoreChanged,
    HistoryRestoreError,
)

LICENSE = "Permission is hereby granted, free of charge, to any person."
SIDES = (BEFORE, AFTER)


@pytest.fixture
def db(tmp_path):
    database = TranslationDB(tmp_path / "a.db")
    yield database
    database.close()


def _generation(db, tmp_path, english, text, reviewer):
    """建立條目、儲存並審核 ``text``，再用清理功能刪除；回傳清理批次。"""
    db.ingest(VERSION, [ScanItem("guide", "m", "g/b.md#0", english)])
    entry_id = db._one("SELECT id FROM entry")[0]
    save(db, entry_id, text)
    db.review_manual(entry_id, expected_zh_tw=text, actor=reviewer, propagate=False)
    return _clean(db, tmp_path / f"{text}.json")


def _clean(db, report):
    """在檢查檔把所有項目標成刪除，再預覽與確認。"""
    db.export_protected_report(VERSION, report)
    data = json.loads(report.read_text(encoding="utf-8"))
    for item in data["items"]:
        item["delete"] = True
    report.write_text(json.dumps(data), encoding="utf-8")
    batch = db.apply_cleanup(report, db.preview_cleanup(report).token).batch_id
    assert db._q("SELECT id FROM entry") == []
    return batch


def test_restored_generation_cannot_use_a_later_generation(db, tmp_path):
    """甲代清理、乙代重建又清理，再還原甲代：乙代的操作前後都不能寫進甲代。"""
    first = _generation(db, tmp_path, LICENSE, "A", "revA")
    _generation(db, tmp_path, f"{LICENSE} v2", "B", "revB")
    assert db.revert_cleanup(first).complete
    entry_id = db._one("SELECT id FROM entry")[0]
    before = dump(db.path)
    for action in ("manual", "review"):
        event = event_of(db, entry_id, "B", action)
        for side in SIDES:
            assert "舊條目" in event.restore_problem(side)
            with pytest.raises(HistoryRestoreError, match="舊條目"):
                db.preview_history_restore(event, side)
    assert dump(db.path) == before
    restore(db, entry_id, event_of(db, entry_id, "A"), AFTER)  # 自己的紀錄仍可回復
    assert state(db, entry_id).review_status == "unreviewed"


def test_cleaned_and_restored_entry_keeps_its_own_history(db, tmp_path):
    """清理後放回同一個條目：放回的紀錄可以回復，刪除前就封存的只能查看。"""
    db.ingest(VERSION, [ScanItem("guide", "m", "g/b.md#0", LICENSE)])
    entry_id = db._one("SELECT id FROM entry")[0]
    save(db, entry_id, *(f"譯{n}" for n in range(7)))
    assert not event_of(db, entry_id, "譯0").restore_problem(AFTER)
    assert db.revert_cleanup(_clean(db, tmp_path / "r.json")).complete
    problems = {
        e.raw["new_zh_tw"]: e.restore_problem(AFTER) for e in events(db, entry_id)
    }
    assert [text for text, problem in problems.items() if problem] == ["譯1", "譯0"]


def test_cleaned_and_restored_after_preview_is_noticed(db, tmp_path):
    """放回之後修訂序號和預覽時相同，仍要求重新預覽。"""
    db.ingest(VERSION, [ScanItem("guide", "m", "g/b.md#0", LICENSE)])
    entry_id = db._one("SELECT id FROM entry")[0]
    save(db, entry_id, "A", "B")
    preview = db.preview_history_restore(event_of(db, entry_id, "B"), BEFORE)
    db.revert_cleanup(_clean(db, tmp_path / "r.json"))
    with pytest.raises(HistoryRestoreChanged):
        db.apply_history_restore(preview)
    assert state(db, entry_id).zh_tw == "B"


def test_events_archived_before_a_gap_are_view_only(db):
    """封存停用期間的刪除不會留下紀錄，所以中斷以前封存的都不能證明。"""
    entry_id = scan(db)
    save(db, entry_id, *(f"譯{n}" for n in range(7)))
    for action in (archive.disable, archive.enable):
        action(db._conn)
        db._conn.commit()
        assert "封存曾中斷" in event_of(db, entry_id, "譯0").restore_problem(AFTER)
        assert not event_of(db, entry_id, "譯6").restore_problem(AFTER)


def test_reused_numbers_cannot_be_previewed_from_an_old_page(db):
    """歷史頁載入後條目被刪，編號給了其他版本的條目：不能預覽，也不寫入。"""
    entry_id = scan(db)
    save(db, entry_id, "A")
    identity = events(db, entry_id)[0].entry.identity
    seen = event_of(db, entry_id, "A")
    with closing(TranslationDB(db.path)) as other:
        other._conn.execute("DELETE FROM entry")
        other._conn.commit()
        other.ingest("1.20.1", [ScanItem("lang", "other", "other.key", "Iron Gear")])
        save(other, entry_id, "A")
        (new,) = events(other, entry_id)
    assert (new.entry.entry_id, new.row_id) == (seen.entry.entry_id, seen.row_id)
    before = dump(db.path)
    for side in SIDES:
        with pytest.raises(HistoryRestoreChanged, match="重新載入"):
            db.preview_history_restore(seen, side)
    for call in (
        lambda: db.history_page(entry_id, identity=identity),
        lambda: db.check_entry_identity(entry_id, identity, "Iron Gear"),
        lambda: db.save_manual(entry_id, "寫錯", identity=identity),
    ):
        with pytest.raises(EntryIdentityChanged, match="其他條目"):
            call()
    assert dump(db.path) == before


def test_same_key_with_another_source_text_is_refused(db):
    """同一個鍵刪除後重建，編號與身分都相同、原文不同：不能把舊原文的譯文存進去。"""
    entry_id = scan(db)
    save(db, entry_id, "A")
    ref = events(db, entry_id)[0].entry
    old = db.get_entry(entry_id).en_us
    db._conn.execute("DELETE FROM entry")
    db._conn.commit()
    db.ingest(ref.mc_version, [ScanItem(ref.kind, ref.mod_id, ref.key, "Copper Wheel")])
    assert db.get_entry(entry_id).en_us == "Copper Wheel" != old
    before = dump(db.path)
    for call in (
        lambda: db.check_entry_identity(entry_id, ref.identity, old),
        lambda: db.save_manual(entry_id, "寫錯", identity=ref.identity, en_us=old),
    ):
        with pytest.raises(EntryIdentityChanged, match="原文已經改變"):
            call()
    assert dump(db.path) == before


def test_preview_belongs_to_one_database(db, tmp_path):
    """內容相同的另一份資料庫不接受這個預覽。"""
    entry_id = scan(db)
    save(db, entry_id, "A", "B")
    preview = db.preview_history_restore(event_of(db, entry_id, "B"), BEFORE)
    db._conn.execute("VACUUM INTO ?", (str(tmp_path / "copy.db"),))
    with closing(TranslationDB(tmp_path / "copy.db")) as copy:
        with pytest.raises(HistoryRestoreChanged):
            copy.apply_history_restore(preview)
        assert state(copy, entry_id).zh_tw == "B"


def _guide(db, key, english):
    """直接建立條目：掃描會把新舊路徑整理成同一個鍵。"""
    db._conn.execute(
        "INSERT INTO entry (kind, mc_version, mod_id, key, en_us) "
        "VALUES ('guide', ?, 'foo', ?, ?)",
        (VERSION, key, english),
    )
    db._conn.commit()
    return db._one("SELECT id FROM entry WHERE key=?", (key,))[0]


def test_entry_recreated_after_merge_does_not_leak_into_the_survivor(db):
    """被併掉的鍵之後又建成別的條目：它封存的紀錄不屬於保留的條目。"""
    keys = ("lang/foo/_en_us/a.txt#0", "lang/foo/a.txt#0")
    for key in keys:
        save(db, _guide(db, key, "Iron Gear"), "鐵齒輪")
    db.apply_duplicate_cleanup(VERSION, db.preview_duplicate_cleanup(VERSION).token)
    ((survivor_id, survivor),) = db._q("SELECT id, key FROM entry")
    # 把合併時間往前移，讓之後的紀錄不落在同一秒
    db._conn.execute("UPDATE history_archive SET archived_at='2026-01-01 00:00:00'")
    db._conn.execute(
        "UPDATE duplicate_merge_batch SET created_at='2026-01-01T00:00:00+00:00'"
    )
    db._conn.commit()
    merged = len(events(db, survivor_id, merge_copies=False))
    (absorbed,) = set(keys) - {survivor}
    other_id = _guide(db, absorbed, "Spare Motor")
    save(db, other_id, *(f"馬達{n}" for n in range(7)))
    assert len(events(db, survivor_id, merge_copies=False)) == merged
    assert len(events(db, other_id)) >= 7
