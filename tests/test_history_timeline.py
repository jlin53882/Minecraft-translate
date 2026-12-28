"""完整歷史查詢：現行與封存合併、折疊、篩選，以及條目身分改變後的對應。"""

from __future__ import annotations

import pytest

from tests.history_restore_support import (
    VERSION,
    event_of,
    events,
    restore,
    save,
    scan,
    state,
)
from translation_tool.translation_db import TranslationDB
from translation_tool.translation_db.history_evidence import read_evidence
from translation_tool.translation_db.history_restore import AFTER, BEFORE
from translation_tool.translation_db.history_timeline import HistoryFilter
from translation_tool.translation_db.schema import SRC_MANUAL

BASE = {
    "action": "manual",
    "source_id": None,
    "old_zh_tw": "生效",
    "new_zh_tw": "新",
    "prev_manual": "舊",
    "repair_prev_zh_tw": None,
    "prev_checker": "",
    "prev_review_status": "unreviewed",
    "new_checker": "",
    "new_review_status": "unreviewed",
    "prev_revision": 1,
    "new_revision": 2,
}
MANUAL_UNMARK = {"action": "review_unmark", "source_id": 6}
REVERT_TO_ABSENT = {
    "action": "revert",
    "source_id": 6,
    "new_zh_tw": "",
    "new_checker": None,
    "new_review_status": None,
    "new_revision": None,
}


@pytest.fixture
def db(tmp_path):
    database = TranslationDB(tmp_path / "a.db")
    yield database
    database.close()


def _entry(db, key):
    return db._one("SELECT id FROM entry WHERE key=?", (key,))[0]


@pytest.mark.parametrize(
    ("changes", "before", "after"),
    [
        ({}, "舊", "新"),
        # 人工儲存的 old_zh_tw 是生效譯文，不能當成人工列的舊內容
        ({"prev_manual": None, "prev_checker": None, "prev_revision": None}, "", "新"),
        ({"prev_manual": None}, None, "新"),
        ({"action": "review_clear", "source_id": 3}, "生效", "新"),
        ({"action": "quality_repair", "source_id": 3}, "生效", "新"),
        ({"action": "revert", "source_id": 3}, "生效", "新"),
        (REVERT_TO_ABSENT, "生效", ""),
        # 譯文有值而其他欄位空白是紀錄不完整，不能當成刪除
        (REVERT_TO_ABSENT | {"new_zh_tw": "新"}, "生效", None),
        # 還原特殊字元修復而刪除修正列時，新譯文記的是修復前的文字
        (
            REVERT_TO_ABSENT | {"source_id": 7, "new_zh_tw": "新", "new_checker": ""},
            "生效",
            "",
        ),
        # 直接改寫既有的修正列；AI 重翻的 old_zh_tw 則是原 AI 譯文，不能代替
        ({"action": "quality_repair", "source_id": 7}, "生效", "新"),
        ({"action": "quality_repair_review", "source_id": 7}, "生效", "新"),
        ({"action": "ai_retranslate", "source_id": 7}, None, "新"),
        (
            MANUAL_UNMARK | {"prev_review_status": "legacy_unknown"},
            None,
            "新",
        ),
        (MANUAL_UNMARK | {"prev_review_status": "reviewed"}, "舊", "新"),
        ({"action": "revert"}, None, None),  # 沒有寫明來源
        ({"action": "review_migrate", "source_id": 6}, None, None),
        ({"action": "將來的操作", "source_id": 6}, None, None),
        ({"prev_review_status": "看不懂"}, None, "新"),
        ({"new_checker": None}, "舊", None),
    ],
)
def test_evidence_rules(changes, before, after):
    """``""`` 代表證明當時沒有這個來源，``None`` 代表不能證明。"""
    evidence = read_evidence(BASE | changes)
    for found, problem, expected in (
        (evidence.before, evidence.before_problem, before),
        (evidence.after, evidence.after_problem, after),
    ):
        assert (found is None) == (expected is None) == bool(problem)
        if found is not None:
            assert (found.zh_tw if found.exists else "") == expected


def test_evidence_matches_the_rows_real_operations_wrote(db):
    """逐一執行會寫歷史的操作，歷史推出的前後內容要等於當時譯文列的實際內容。"""
    entry_id = scan(db)
    operations = [
        lambda: save(db, entry_id, "A"),
        lambda: db.review_manual(
            entry_id, expected_zh_tw="A", actor="審", propagate=False
        ),
        lambda: save(db, entry_id, "B"),
        lambda: db.revert(event_of(db, entry_id, "B").row_id, whole_batch=False),
    ]
    for operation in operations:
        old = state(db, entry_id)
        operation()
        latest = next(e for e in events(db, entry_id) if e.source == SRC_MANUAL)
        assert latest.evidence.before == old
        assert latest.evidence.after == state(db, entry_id)


def test_pages_cover_recent_and_archived_events(db):
    entry_id = scan(db)
    save(db, entry_id, *(f"譯{n}" for n in range(12)))
    pages = [db.history_page(entry_id, offset=n, limit=5) for n in (0, 5, 10)]
    texts = [e.raw["new_zh_tw"] for page in pages for e in page.events]
    assert texts == [f"譯{n}" for n in reversed(range(12))]
    assert {page.total for page in pages} == {12}
    assert pages[0].archive.state == "enabled"
    archived = pages[2].events[-1]
    assert archived.table == "history_archive"
    assert archived.archived_at and archived.archive_reason == "retention"
    restore(db, entry_id, archived, AFTER)  # 封存的紀錄一樣可以回復
    assert state(db, entry_id).zh_tw == "譯0"


def test_filters(db):
    entry_id = scan(db)
    save(db, entry_id, "A", "B")
    db._conn.execute("UPDATE history SET at='2026-01-02 03:04:05' WHERE new_zh_tw='A'")
    db._conn.commit()
    first = event_of(db, entry_id, "A")

    def texts(**wanted):
        page = db.history_page(entry_id, HistoryFilter(**wanted))
        return [e.raw["new_zh_tw"] for e in page.events]

    assert texts(until="2026-01-02 03:04:06") == ["A"]
    assert texts(until="2026-01-02 03:04:05") == []
    assert texts(since="2026-01-02 03:04:06") == ["B"]
    assert texts(source=SRC_MANUAL) == ["B", "A"] and texts(source=1) == []
    assert texts(batch=first.raw["batch"][:12]) == ["A"]


def test_same_content_from_different_operations_stays_separate(db):
    """內容完全相同、但沒有修訂序號的舊紀錄不能確定是同一次操作，不折疊。"""
    entry_id = scan(db)
    save(db, entry_id, "A")
    db._conn.execute("UPDATE history SET new_revision=NULL, prev_revision=NULL")
    copy = (
        "INSERT INTO history (entry_id, batch, at, actor, action, old_zh_tw, "
        "new_zh_tw, new_checker, new_review_status) SELECT entry_id, batch, at, "
        "actor, action, old_zh_tw, new_zh_tw, new_checker, new_review_status "
        "FROM history"
    )
    db._conn.execute(copy)
    db._conn.commit()
    assert [e.copies for e in events(db, entry_id)] == [1, 1]


def test_reused_entry_id_does_not_show_the_deleted_entry(db):
    entry_id = scan(db)
    save(db, entry_id, "A")
    db._conn.execute("DELETE FROM entry WHERE id=?", (entry_id,))
    db._conn.commit()
    other = scan(db, key="b")
    assert other == entry_id
    assert events(db, other) == []


def test_recreated_entry_only_views_the_old_history(db):
    """同一個鍵刪除後重建：舊條目的紀錄查得到，但不能拿來回復新條目。"""
    entry_id = scan(db)
    save(db, entry_id, *(f"譯{n}" for n in range(7)))
    db._conn.execute("DELETE FROM entry WHERE id=?", (entry_id,))
    db._conn.commit()
    entry_id = scan(db)
    save(db, entry_id, "新")
    newest, *old = events(db, entry_id)
    assert not newest.restore_problem(BEFORE)
    assert len(old) == 7
    assert all("舊條目" in e.restore_problem(AFTER) for e in old)


def _merge_setup(db):
    """同一份指南的新舊路徑兩筆條目，各改過兩次。"""
    keys = ("lang/foo/_en_us/a.txt#0", "lang/foo/a.txt#0")
    for key in keys:
        db._conn.execute(
            "INSERT INTO entry (kind, mc_version, mod_id, key, en_us) "
            "VALUES ('guide', ?, 'foo', ?, 'Iron Gear')",
            (VERSION, key),
        )
        db._conn.commit()
        save(db, _entry(db, key), f"{key} 初稿", "鐵齒輪")
    return keys


def _summary(db, key):
    """畫面會看到的每一筆：內容、修訂序號、來自哪個條目、能不能回到操作後。"""
    return [
        (e.raw["new_zh_tw"], e.raw["new_revision"], e.origin, e.restore_problem(AFTER))
        for e in events(db, _entry(db, key))
    ]


def _merge(db):
    plan = db.preview_duplicate_cleanup(VERSION)
    assert plan.valid_groups
    return db.apply_duplicate_cleanup(VERSION, plan.token)


def test_merged_and_unmerged_entries_keep_events_apart(db):
    """合併、復原、再合併：併入的紀錄標示原條目且只能查看，同一次操作只顯示一次。"""
    keys = _merge_setup(db)
    before = {key: _summary(db, key) for key in keys}
    for _round in range(2):
        batch = _merge(db).batch_id
        ((survivor,),) = db._q("SELECT key FROM entry")
        merged = _summary(db, survivor)
        assert len(merged) == 4
        own = [item for item in merged if not item[2]]
        foreign = [item for item in merged if item[2]]
        assert len(own) == len(foreign) == 2
        assert all("被合併" in item[3] for item in foreign)
        assert not any(item[3] for item in own)
        raw = events(db, _entry(db, survivor), merge_copies=False)
        assert len(raw) > 4  # 原始紀錄沒有刪除，展開後看得到每一份
        assert db.revert_duplicate_cleanup(batch).complete
        # 復原後各自的紀錄和合併前相同；合併期間併入過的副本仍查得到，並標示原條目
        after = {key: _summary(db, key) for key in keys}
        own = {key: [i for i in items if not i[2]] for key, items in after.items()}
        assert own == before
        assert all("被合併" in i[3] for items in after.values() for i in items if i[2])


def test_event_after_merge_belongs_to_the_survivor(db):
    _merge_setup(db)
    _merge(db)
    ((survivor_id,),) = db._q("SELECT id FROM entry")
    save(db, survivor_id, "合併後")
    event = event_of(db, survivor_id, "合併後")
    restore(db, survivor_id, event, BEFORE)
    assert state(db, survivor_id).zh_tw == "鐵齒輪"
