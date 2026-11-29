"""其他原文的人工儲存、審核、還原、刪除、建議，以及記錄隨清理還原。"""

from __future__ import annotations

from dataclasses import replace

import pytest

from translation_tool.translation_db import KIND_LANG, ScanItem, TranslationDB
from translation_tool.translation_db.schema import SRC_AI, SRC_MANUAL
from translation_tool.translation_db.variant_edits import (
    ACTION_MANUAL,
    ACTION_REVERT,
    ACTION_REVIEW,
    ACTION_REVIEW_CLEAR,
    SUGGESTION_LIMIT,
    ExpectedState,
    VariantTarget,
)

VERSION = "1.21.1"


def _item(mod, key, en, tw=""):
    return ScanItem(KIND_LANG, mod, key, en, tw, "")


@pytest.fixture
def db(tmp_path):
    d = TranslationDB(tmp_path / "edits.db")
    d.ingest(VERSION, [_item("foo", "item.foo.a", "Show Background", "顯示背景")])
    d.ingest(VERSION, [_item("foo", "item.foo.a", "Draw Layer")])
    d.ingest(VERSION, [_item("bar", "item.bar.b", "Draw Layer", "繪製圖層")])
    yield d
    d.close()


def _row(db):
    rows, _total = db.list_variants(VERSION)
    return rows[0]


def _target(db, row=None) -> VariantTarget:
    row = row or _row(db)
    return VariantTarget(
        row.variant_id, row.mc_version, row.kind, row.mod_id, row.key, row.en_us
    )


def _state(db) -> ExpectedState:
    row = _row(db)
    return ExpectedState(row.source, row.zh_tw, row.review_status)


def _add_ai(db, text, status=None):
    with db._tx() as conn:
        conn.execute(
            "INSERT INTO variant_translation (variant_id, source, zh_tw, review_status) "
            "VALUES (?,?,?,?)",
            (_row(db).variant_id, SRC_AI, text, status),
        )


def test_save_writes_an_unreviewed_manual_translation_verbatim(db):
    vid = _row(db).variant_id
    outcome = db.save_variant_translation(_target(db), " 圖層\n", ExpectedState())
    assert outcome.changed and outcome.effective
    assert _state(db) == ExpectedState(SRC_MANUAL, " 圖層\n", "unreviewed")
    assert [h.action for h in db.variant_detail(vid).history] == [ACTION_MANUAL]
    # 主條目不受影響
    assert db._q("SELECT zh_tw FROM effective ORDER BY entry_id") == [
        ("顯示背景",),
        ("繪製圖層",),
    ]


def test_save_rejects_blank_stale_and_missing(db):
    with pytest.raises(ValueError, match="不可為空"):
        db.save_variant_translation(_target(db), "  \n", ExpectedState())
    db.save_variant_translation(_target(db), "甲", ExpectedState())
    with pytest.raises(ValueError, match="已被其他操作更新"):
        db.save_variant_translation(_target(db), "乙", ExpectedState())
    with pytest.raises(ValueError, match="已不存在"):
        db.save_variant_translation(
            replace(_target(db), variant_id=999), "乙", ExpectedState()
        )
    assert _state(db).zh_tw == "甲"


def test_unchanged_save_keeps_the_review_status(db):
    db.save_variant_translation(_target(db), "甲", ExpectedState())
    db.review_variant_translation(_target(db), _state(db))
    outcome = db.save_variant_translation(_target(db), "甲", _state(db))
    assert not outcome.changed
    assert _state(db).review_status == "reviewed"


def test_save_over_a_reviewed_source_clears_its_review_so_it_takes_effect(db):
    vid = _row(db).variant_id
    _add_ai(db, "機翻", "reviewed")
    outcome = db.save_variant_translation(_target(db), "人工", _state(db))
    assert outcome.effective and _state(db).zh_tw == "人工"
    history = db.variant_detail(vid).history
    assert {h.action for h in history} == {ACTION_MANUAL, ACTION_REVIEW_CLEAR}
    # 還原這次儲存：審核標記一起回來
    manual = next(h for h in history if h.action == ACTION_MANUAL)
    assert db.revert_variant_history(_target(db), manual.id) == 2
    assert _state(db) == ExpectedState(SRC_AI, "機翻", "reviewed")


def test_save_reports_when_a_higher_priority_source_stays_effective(db):
    _add_ai(db, "機翻", "reviewed")
    db.set_priority((SRC_AI, SRC_MANUAL))
    outcome = db.save_variant_translation(_target(db), "人工", _state(db))
    assert outcome.changed and not outcome.effective
    assert _state(db) == ExpectedState(SRC_AI, "機翻", "reviewed")


def test_review_and_unreview(db):
    with pytest.raises(ValueError, match="沒有可審核"):
        db.review_variant_translation(_target(db), ExpectedState())
    db.save_variant_translation(_target(db), "甲", ExpectedState())
    db.review_variant_translation(_target(db), _state(db))
    assert _state(db).review_status == "reviewed"
    with pytest.raises(ValueError, match="已經審核過"):
        db.review_variant_translation(_target(db), _state(db))
    db.review_variant_translation(_target(db), _state(db), reviewed=False)
    assert _state(db).review_status == "unreviewed"


def test_revert_walks_back_step_by_step_and_refuses_overtaken_records(db):
    vid = _row(db).variant_id
    db.save_variant_translation(_target(db), "甲", ExpectedState())
    db.save_variant_translation(_target(db), "乙", _state(db))
    detail = db.variant_detail(vid)
    newest, oldest = detail.history
    assert detail.revertible == {newest.id}
    with pytest.raises(ValueError, match="之後又有變更"):
        db.revert_variant_history(_target(db), oldest.id)
    db.revert_variant_history(_target(db), newest.id)
    assert _state(db).zh_tw == "甲"
    assert oldest.id in db.variant_detail(vid).revertible
    db.revert_variant_history(_target(db), oldest.id)
    assert _state(db) == ExpectedState()
    # 還原成空字串：仍算沒有譯文，AI 寫回可以補上
    assert db.count_untranslated_variants(VERSION) == 1
    actions = [h.action for h in db.variant_detail(vid).history]
    assert actions[:2] == [ACTION_REVERT, ACTION_REVERT]
    with pytest.raises(ValueError, match="無法還原"):
        db.revert_variant_history(_target(db), db.variant_detail(vid).history[0].id)


def test_review_record_can_be_reverted(db):
    vid = _row(db).variant_id
    db.save_variant_translation(_target(db), "甲", ExpectedState())
    db.review_variant_translation(_target(db), _state(db))
    review = db.variant_detail(vid).history[0]
    assert review.action == ACTION_REVIEW
    db.revert_variant_history(_target(db), review.id)
    assert _state(db).review_status == "unreviewed"


def test_adopting_after_a_revert_fills_the_empty_row_and_is_recorded(db):
    row = _row(db)
    db.save_variant_translation(_target(db, row), "甲", ExpectedState())
    db.revert_variant_history(
        _target(db), db.variant_detail(row.variant_id).history[0].id
    )
    done, reason = db.adopt_current_translation_for_variant(
        row.entry_id, row.en_us, "顯示背景"
    )
    assert done, reason
    assert _state(db).zh_tw == "顯示背景"
    assert db.variant_detail(row.variant_id).history[0].action == "adopt"


def test_delete_removes_the_variant_translations_and_history(db):
    row = _row(db)
    db.save_variant_translation(_target(db, row), "甲", ExpectedState())
    with pytest.raises(ValueError, match="已不存在"):
        db.delete_variant(replace(_target(db, row), en_us="別的原文"))
    db.delete_variant(_target(db, row))
    for table in ("entry_variant", "variant_translation", "variant_history"):
        assert db._one(f"SELECT COUNT(*) FROM {table}")[0] == 0
    assert db._one("SELECT COUNT(*) FROM entry")[0] == 2


def test_suggestions_list_main_translation_and_same_original_elsewhere(db):
    vid = _row(db).variant_id
    db.ingest(VERSION, [_item("baz", "item.baz.c", "Old Baz")])
    db.ingest(VERSION, [_item("baz", "item.baz.c", "Draw Layer", "畫出圖層")])
    ids = {r.mod_id: r.variant_id for r in db.list_variants(VERSION)[0]}
    found = db.variant_detail(ids["foo"]).suggestions
    assert vid in ids.values()
    assert [(s.origin, s.mod_id, s.zh_tw) for s in found] == [
        ("main", "foo", "顯示背景"),
        ("entry", "bar", "繪製圖層"),
        ("variant", "baz", "畫出圖層"),
    ]


@pytest.mark.parametrize("write", ["save", "review", "revert", "delete"])
def test_writes_refuse_a_reused_variant_id(db, write):
    """刪除後新登記的其他原文會拿到同一個編號；過期畫面的寫入不可落在它身上。"""
    db.save_variant_translation(_target(db), "甲", ExpectedState())
    old, state = _target(db), _state(db)
    record = db.variant_detail(old.variant_id).history[0].id
    db.delete_variant(old)
    db.ingest(VERSION, [_item("bar", "item.bar.b", "Another Original")])
    assert _row(db).variant_id == old.variant_id
    if write != "save":  # 新原文有自己的人工譯文與記錄，生效狀態和舊畫面一樣
        db.save_variant_translation(_target(db), "甲", ExpectedState())
    before = db._q("SELECT * FROM variant_translation")
    actions = {
        "save": lambda: db.save_variant_translation(old, "乙", ExpectedState()),
        "review": lambda: db.review_variant_translation(old, state),
        "revert": lambda: db.revert_variant_history(old, record),
        "delete": lambda: db.delete_variant(old),
    }
    with pytest.raises(ValueError, match="已不存在"):
        actions[write]()
    assert db._q("SELECT * FROM variant_translation") == before
    assert _row(db).en_us == "Another Original"


def test_revert_refuses_a_record_of_another_variant(db):
    db.save_variant_translation(_target(db), "甲", ExpectedState())
    record = db.variant_detail(_row(db).variant_id).history[0].id
    db.ingest(VERSION, [_item("bar", "item.bar.b", "Another Original")])
    with pytest.raises(ValueError, match="無法還原"):
        db.revert_variant_history(_target(db), record)


def test_untranslated_variants_do_not_crowd_out_a_translated_suggestion(db):
    for index in range(SUGGESTION_LIMIT + 2):
        mod = f"m{index}"
        db.ingest(VERSION, [_item(mod, "item.x", f"Old {index}")])
        zh = "最後一份的譯文" if index == SUGGESTION_LIMIT + 1 else ""
        db.ingest(VERSION, [_item(mod, "item.x", "Draw Layer", zh)])
    first = next(
        r for r in db.list_variants(VERSION, limit=200)[0] if r.mod_id == "foo"
    )
    found = db.variant_detail(first.variant_id).suggestions
    assert "最後一份的譯文" in [s.zh_tw for s in found if s.origin == "variant"]


def test_cleanup_snapshot_restores_variant_history(db):
    row = _row(db)
    db.save_variant_translation(_target(db, row), "甲", ExpectedState())
    snapshot = db._snapshot_entries([row.entry_id])
    assert len(snapshot["variant_history"]["rows"]) == 1
    with db._tx() as conn:
        conn.execute("DELETE FROM entry WHERE id=?", (row.entry_id,))
    from translation_tool.translation_db import variants

    entry = snapshot["entry"]
    with db._tx() as conn:
        db._insert_rows("entry", entry["columns"], [list(r) for r in entry["rows"]])
        variants.restore(conn, snapshot, {row.entry_id: row.entry_id})
        variants.restore(conn, snapshot, {row.entry_id: row.entry_id})  # 不重複寫
    restored = _row(db)
    assert restored.zh_tw == "甲"
    assert len(db.variant_detail(restored.variant_id).history) == 1
