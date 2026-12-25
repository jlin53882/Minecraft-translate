"""寫入、審核、還原審核之後，仍要能還原那次寫入；無法證明狀態相同時拒絕。"""

from __future__ import annotations

from pathlib import Path

import pytest

from translation_tool.translation_db import ScanItem, TranslationDB
from translation_tool.translation_db.schema import KIND_LANG, SRC_AI, SRC_MANUAL


@pytest.fixture
def db(tmp_path: Path):
    database = TranslationDB(tmp_path / "t.db")
    database.ingest(
        "1.21.1", [ScanItem(KIND_LANG, "demo", "k.a", "Orange", "橙子", source=SRC_AI)]
    )
    yield database
    database.close()


def _entry(db: TranslationDB) -> int:
    return db._one("SELECT id FROM entry")[0]


def _rows(db: TranslationDB) -> list[tuple]:
    return db._q(
        "SELECT source, zh_tw, checker, COALESCE(review_status, '') FROM translation"
    )


def _review(db: TranslationDB, entry: int) -> None:
    row = db._one(
        "SELECT zh_tw, source, review_status, checker FROM effective WHERE entry_id=?",
        (entry,),
    )
    db.review_manual(
        entry,
        expected_zh_tw=row[0],
        expected_source=row[1],
        expected_review_status=row[2],
        expected_checker=row[3],
        actor="tester",
    )


def _last(db: TranslationDB, action: str) -> int:
    return db._one("SELECT MAX(id) FROM history WHERE action=?", (action,))[0]


def _effective(db: TranslationDB) -> tuple:
    return db._one("SELECT zh_tw, source, review_status FROM effective")


@pytest.mark.parametrize("rounds", [1, 2])
def test_write_can_be_reverted_after_its_review_was_reverted(db, rounds):
    entry = _entry(db)
    before = _rows(db), _effective(db)
    db.save_manual(entry, "柳橙")
    write = _last(db, "manual")
    if rounds == 1:
        _review(db, entry)
        assert db.revert(_last(db, "review")) == 1
    else:  # 再改一次又還原，也是逐步回到寫入後的狀態
        db.save_manual(entry, "香橙")
        assert db.revert(_last(db, "manual")) == 1
    assert _effective(db)[0] == "柳橙"
    assert db.revert(write) == 1
    assert (_rows(db), _effective(db)) == before


def test_cleared_review_comes_back_and_can_itself_be_reverted(db):
    """原譯文審核過 → 人工改寫 → 還原改寫 → 還原原本的審核。"""
    entry = _entry(db)
    before = _rows(db)
    _review(db, entry)
    reviewed = _rows(db)
    review = _last(db, "review")
    db.save_manual(entry, "柳橙")
    assert db.revert(_last(db, "manual")) == 1
    assert _rows(db) == reviewed
    assert db.revert(review) == 1
    assert _rows(db) == before


def test_change_away_and_back_is_not_treated_as_the_same_state(db):
    entry = _entry(db)
    db.save_manual(entry, "柳橙")
    write = _last(db, "manual")
    db.save_manual(entry, "香橙")
    db.save_manual(entry, "柳橙")
    assert db.revert(write) == 0
    assert _effective(db)[0] == "柳橙"


def test_missing_link_is_refused(db):
    entry = _entry(db)
    db.save_manual(entry, "柳橙")
    write = _last(db, "manual")
    _review(db, entry)
    review = _last(db, "review")
    assert db.revert(review) == 1
    db._conn.execute("DELETE FROM history WHERE id=?", (review,))
    db._conn.commit()
    assert db.revert(write) == 0
    assert _effective(db)[0] == "柳橙"


def test_external_edit_after_the_revert_is_kept(db):
    entry = _entry(db)
    db.save_manual(entry, "柳橙")
    write = _last(db, "manual")
    _review(db, entry)
    assert db.revert(_last(db, "review")) == 1
    db._conn.execute(
        "UPDATE translation SET updated_at=CURRENT_TIMESTAMP "
        "WHERE entry_id=? AND source=?",
        (entry, SRC_MANUAL),
    )
    db._conn.commit()
    assert db.revert(write) == 0


def test_latest_human_review_survives_later_history(db):
    entry = _entry(db)
    _review(db, entry)
    first = _last(db, "review")
    for number in range(7):
        db.save_manual(entry, f"柳橙{number}")
    ids = [row[0] for row in db._q("SELECT id FROM history ORDER BY id")]
    assert first in ids and len(ids) == 6
    assert db.entry_detail(entry).history[-1].id == first
    # 有新的審核後只留最近一次
    _review(db, entry)
    for number in range(7):
        db.save_manual(entry, f"香橙{number}")
    ids = [row[0] for row in db._q("SELECT id FROM history ORDER BY id")]
    assert first not in ids and _last(db, "review") in ids and len(ids) == 6
