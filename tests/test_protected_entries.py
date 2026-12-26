"""資料庫旁的禁止改寫清單：任何寫入入口都不能改到清單內的條目。"""

from __future__ import annotations

import pytest

from translation_tool.translation_db import (
    KIND_LANG,
    ScanItem,
    TranslationDB,
    WriteBackItem,
)
from translation_tool.translation_db.protected_entries import (
    PROTECTED_LIST_NAME,
    ProtectedEntryError,
)
from translation_tool.translation_db.same_text_review import SameTextApplyItem

VERSION = "1.21.1"


def _scan(db, texts, en="Iron Gear"):
    db.ingest(
        VERSION, [ScanItem(KIND_LANG, "foo", k, en, t, "", None) for k, t in texts]
    )


def _rows(db):
    return {r.key: r for r in db.list_entries(VERSION, limit=None)[0]}


def _state(db):
    """清單條目相關資料表的完整內容。"""
    return [
        db._q(f"SELECT * FROM {table} ORDER BY id")
        for table in ("entry", "translation", "history")
    ]


@pytest.fixture
def db(tmp_path):
    """兩筆同文條目：``a`` 受保護，``b`` 沒有。"""
    path = tmp_path / "guard.db"
    first = TranslationDB(path)
    _scan(first, [("a", "鐵齒輪"), ("b", "鐵輪")])
    protected = _rows(first)["a"].id
    first.review_manual(_rows(first)["b"].id, expected_zh_tw="鐵輪", propagate=False)
    first.close()
    (tmp_path / PROTECTED_LIST_NAME).write_text(
        f"# 清單\n{protected}  # a\n\n", encoding="utf-8"
    )
    database = TranslationDB(path)
    yield database
    database.close()


def _same_text(db):
    (group,) = db.list_same_text_groups(VERSION)
    candidate = group.candidate("鐵輪")
    items = [SameTextApplyItem.from_member(m, candidate) for m in group.targets("鐵輪")]
    return db.apply_same_text_canonical(items, actor="測試")


@pytest.mark.parametrize(
    "write",
    [
        lambda db, i: db.save_manual(i, "錯", propagate=False),
        lambda db, i: db.review_manual(i, expected_zh_tw="鐵齒輪", propagate=False),
        lambda db, i: _scan(db, [("b", "新的"), ("a", "新的")], en="Gear"),
        lambda db, i: db.write_back(
            VERSION,
            [WriteBackItem(KIND_LANG, "foo", k, "Iron Gear", "機翻") for k in "ba"],
        ),
        lambda db, i: _same_text(db),
    ],
    ids=["save", "review", "scan", "write_back", "same_text"],
)
def test_no_entry_point_changes_a_protected_entry(db, write):
    before = _state(db)

    with pytest.raises(ProtectedEntryError, match=str(_rows(db)["a"].id)):
        write(db, _rows(db)["a"].id)

    assert _state(db) == before
    assert not db._conn.in_transaction


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE entry SET mc_version='26.1' WHERE id=?",
        "DELETE FROM entry WHERE id=?",
        "DELETE FROM translation WHERE entry_id=?",
        "UPDATE OR IGNORE translation SET review_status='reviewed' WHERE entry_id=?",
    ],
)
def test_moving_or_deleting_is_blocked_inside_the_write_transaction(db, sql):
    before = _state(db)
    with pytest.raises(ProtectedEntryError), db._tx() as conn:
        conn.execute(sql, (_rows(db)["a"].id,))
    assert _state(db) == before


def test_translated_other_originals_of_a_protected_entry_cannot_be_deleted(db):
    protected, other = (_rows(db)[key].id for key in "ab")
    path = db.path
    listing = path.with_name(PROTECTED_LIST_NAME)
    db.close()
    text = listing.read_text(encoding="utf-8")
    listing.unlink()
    plain = TranslationDB(path)
    with plain._tx() as conn:
        for vid, entry_id in ((1, protected), (2, other)):
            conn.execute(
                "INSERT INTO entry_variant (id, entry_id, en_us) VALUES (?,?,'Cog')",
                (vid, entry_id),
            )
            conn.execute(
                "INSERT INTO variant_translation (variant_id, source, zh_tw) "
                "VALUES (?,3,'齒輪')",
                (vid,),
            )
    plain.close()
    listing.write_text(text, encoding="utf-8")
    guarded = TranslationDB(path)
    try:
        with pytest.raises(ProtectedEntryError), guarded._tx() as conn:
            conn.execute("DELETE FROM entry_variant WHERE id=1")
        with guarded._tx() as conn:
            conn.execute("DELETE FROM entry_variant WHERE id=2")
        assert guarded._q("SELECT variant_id FROM variant_translation") == [(1,)]
    finally:
        guarded.close()


def test_other_entries_and_identical_rescans_still_work(db):
    _scan(db, [("a", "鐵齒輪"), ("b", "鐵輪"), ("c", "鐵齒輪")])
    db.save_manual(_rows(db)["b"].id, "鐵製齒輪", propagate=False)

    assert _rows(db)["b"].zh_tw == "鐵製齒輪"
    assert "c" in _rows(db)


def test_database_file_keeps_no_trace_of_the_list(db, tmp_path):
    db.close()
    (tmp_path / PROTECTED_LIST_NAME).unlink()
    reopened = TranslationDB(tmp_path / "guard.db")
    try:
        assert not reopened._q(
            "SELECT 1 FROM sqlite_schema WHERE name GLOB 'protected_*'"
        )
        reopened.save_manual(_rows(reopened)["a"].id, "改寫", propagate=False)
        assert _rows(reopened)["a"].zh_tw == "改寫"
    finally:
        reopened.close()


def test_unreadable_line_refuses_to_open_for_writing(db, tmp_path):
    db.close()
    (tmp_path / PROTECTED_LIST_NAME).write_text("12\nabc\n", encoding="utf-8")
    with pytest.raises(ValueError, match="第 2 行"):
        TranslationDB(tmp_path / "guard.db")
    TranslationDB(tmp_path / "guard.db", readonly=True).close()
