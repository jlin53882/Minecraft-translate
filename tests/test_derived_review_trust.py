"""「同文統一」抄來的譯文可以輸出，但不能當成翻譯其他條目的依據。"""

from __future__ import annotations

import pytest

from app.views.moddb.review_scope_dialog import compute_impact
from translation_tool.translation_db import KIND_LANG, ScanItem, TranslationDB
from translation_tool.translation_db.same_text_review import SameTextApplyItem
from translation_tool.translation_db.schema import (
    SAME_TEXT_CHECKER,
    SRC_CROSS_VERSION,
    SRC_JAR_TW,
    SRC_MANUAL,
)
from translation_tool.translation_db.smart_review_escalation import adjacent_key_context
from translation_tool.translation_db.smart_review_history import SmartReviewHistoryStore

VERSION = "1.21.1"
EN = "Iron Gear"
WRONG = "鋼鐵裝備"
RIGHT = "鐵齒輪"


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "trust.db"


@pytest.fixture
def db(db_path):
    database = TranslationDB(db_path)
    yield database
    database.close()


def _ingest(db, *keys, version=VERSION, en=EN, tw=""):
    db.ingest(version, [ScanItem(KIND_LANG, "foo", k, en, tw, "", None) for k in keys])


def _row(db, key, version=VERSION):
    return next(r for r in db.list_entries(version, limit=None)[0] if r.key == key)


def _review(db, key, text):
    entry_id = _row(db, key).id
    db.save_manual(entry_id, text, propagate=False)
    db.review_manual(entry_id, expected_zh_tw=text, propagate=False)
    return entry_id


def _unify(db, text):
    (group,) = db.list_same_text_groups(VERSION)
    candidate = group.candidate(text)
    items = [
        SameTextApplyItem.from_member(m, candidate, allow_overwrite_reviewed=True)
        for m in group.targets(text)
    ]
    return db.apply_same_text_canonical(items, actor="測試")


def _exact(db, *, database_version=VERSION):
    return {
        row["zh_tw"]
        for row in db.reviewed_exact_glossary(
            "foo", database_version, KIND_LANG, [EN], source_locale="en_us"
        )
    }


def _terms(db):
    return {
        row["zh_tw"]
        for row in db.reviewed_lang_glossary(
            "foo", VERSION, ["Insert the Iron Gear"], source_locale="en_us"
        )
    }


def _smart_review_evidence(db, key):
    row = _row(db, key)
    db._smart_review_context_cache = {}
    context = db._smart_review_context(
        row.id, row.kind, VERSION, row.mod_id, row.key, row.en_us
    )
    return {item.get("zh_tw") for item in context} - {None, ""}


def _copied_wrong_translation(db):
    """一筆審錯的譯文，經「同文統一」抄到另外兩筆。"""
    _ingest(db, "item.foo.a", "item.foo.b", "tooltip.foo.c")
    _review(db, "item.foo.a", WRONG)
    assert _unify(db, WRONG).applied == 2
    _ingest(db, "tooltip.foo.new")


def test_copies_are_still_reviewed_output(db):
    _copied_wrong_translation(db)
    row = _row(db, "item.foo.b")
    assert (row.zh_tw, row.review_status) == (WRONG, "reviewed")


def test_correcting_the_original_is_not_outvoted_by_its_copies(db, db_path):
    _copied_wrong_translation(db)
    assert _exact(db) == _terms(db) == {WRONG}  # 原本的條目仍是依據
    _review(db, "item.foo.a", RIGHT)

    assert _exact(db) == _terms(db) == {RIGHT}
    evidence = _smart_review_evidence(db, "tooltip.foo.new")
    assert RIGHT in evidence and WRONG not in evidence
    # 重新開啟資料庫（清掉記憶體快取）後結果相同
    db.close()
    reopened = TranslationDB(db_path)
    try:
        assert _exact(reopened) == _terms(reopened) == {RIGHT}
    finally:
        reopened.close()


def test_copies_lose_their_evidence_when_the_original_is_unreviewed(db):
    _copied_wrong_translation(db)
    db.clear_manual_review(_row(db, "item.foo.a").id, expected_zh_tw=WRONG)
    assert _exact(db) == _terms(db) == set()
    assert WRONG not in _smart_review_evidence(db, "tooltip.foo.new")


def test_same_text_page_suggests_the_correction_over_more_copies(db):
    _copied_wrong_translation(db)
    _review(db, "item.foo.a", RIGHT)
    (group,) = db.list_same_text_groups(VERSION)
    assert group.default_candidate.zh_tw == RIGHT
    assert _unify(db, RIGHT).applied == 3
    assert {_row(db, k).zh_tw for k in ("item.foo.b", "tooltip.foo.c")} == {RIGHT}


def test_a_copy_reviewed_by_hand_becomes_evidence(db):
    _copied_wrong_translation(db)
    db.clear_manual_review(_row(db, "item.foo.a").id, expected_zh_tw=WRONG)
    _review(db, "item.foo.b", RIGHT)
    assert _exact(db) == {RIGHT}


def test_cross_version_reuse_keeps_the_copied_mark(db):
    _copied_wrong_translation(db)
    ids: set[int] = set()
    db.ingest(
        "26.1",
        [ScanItem(KIND_LANG, "foo", "item.foo.b", EN, "", "", None)],
        entry_ids_out=ids,
    )
    assert db.reuse_reviewed_translations("26.1", entry_ids=ids).applied == 1
    row = _row(db, "item.foo.b", "26.1")
    assert (row.source, row.zh_tw, row.checker) == (
        SRC_CROSS_VERSION,
        WRONG,
        SAME_TEXT_CHECKER,
    )
    assert _exact(db, database_version="26.1") == set()


def test_overwritten_module_translation_is_marked_as_copied(db):
    _ingest(db, "item.foo.a")
    _ingest(db, "item.foo.b", tw="鐵製齒輪")
    _review(db, "item.foo.a", RIGHT)
    with db._lock, db._conn as conn:
        conn.execute(
            "UPDATE translation SET review_status='reviewed' WHERE entry_id=?",
            (_row(db, "item.foo.b").id,),
        )
        db._refresh(conn, [_row(db, "item.foo.b").id])
    assert _unify(db, RIGHT).applied == 1
    row = _row(db, "item.foo.b")
    assert (row.source, row.checker) == (SRC_JAR_TW, SAME_TEXT_CHECKER)


@pytest.mark.parametrize("module_translation", ["", "鐵製齒輪"])
def test_a_copy_confirmed_unchanged_becomes_evidence(db, module_translation):
    """譯文不必改，逐筆確認後就算依據；還原審核後又回到抄本。"""
    _ingest(db, "item.foo.a")
    _ingest(db, "item.foo.b", tw=module_translation)
    _review(db, "item.foo.a", RIGHT)
    assert _unify(db, RIGHT).applied == 1
    db.clear_manual_review(_row(db, "item.foo.a").id, expected_zh_tw=RIGHT)
    copy = _row(db, "item.foo.b")
    assert (copy.review_status, copy.checker) == ("reviewed", SAME_TEXT_CHECKER)
    assert _exact(db) == set()

    impact = compute_impact(db, copy, copy.zh_tw, False)
    assert impact.kind == "ready" and impact.preview[0].included
    assert db.review_manual(copy.id, expected_zh_tw=RIGHT, propagate=False)
    row = _row(db, "item.foo.b")
    assert (row.zh_tw, row.review_status) == (RIGHT, "reviewed")
    assert row.checker != SAME_TEXT_CHECKER
    assert _exact(db) == {RIGHT}
    assert compute_impact(db, row, row.zh_tw, False).kind == "none"

    (history_id,) = db._conn.execute(
        "SELECT MAX(id) FROM history WHERE entry_id=? AND action='review'", (row.id,)
    ).fetchone()
    assert db.revert(history_id) == 1
    assert _row(db, "item.foo.b").checker == SAME_TEXT_CHECKER
    assert _exact(db) == set()


def _review_module_row(db, key):
    """模組自帶譯文逐筆審核（來源不變）。"""
    row = _row(db, key)
    assert row.source == SRC_JAR_TW
    db.review_manual(row.id, expected_zh_tw=row.zh_tw, propagate=False)


def test_reviewed_module_translation_ranks_above_more_copies(db):
    _ingest(db, "item.foo.a", tw=WRONG)
    _ingest(db, "item.foo.b", "tooltip.foo.c")
    _review_module_row(db, "item.foo.a")
    assert _unify(db, WRONG).applied == 2
    db.clear_manual_review(_row(db, "item.foo.a").id, expected_zh_tw=WRONG)
    _ingest(db, "tooltip.foo.d", tw=RIGHT)
    _review_module_row(db, "tooltip.foo.d")

    (group,) = db.list_same_text_groups(VERSION)
    assert [c.zh_tw for c in group.candidates] == [RIGHT, WRONG]
    assert group.default_candidate.zh_tw == RIGHT


def test_translation_run_reuse_keeps_the_copied_mark(db):
    """批次翻譯前的跨版本沿用也不會讓抄本變成依據。"""
    _copied_wrong_translation(db)
    _ingest(db, "item.foo.b", version="26.1")
    assert db.reuse_from_other_versions("26.1") == 1
    row = _row(db, "item.foo.b", "26.1")
    assert (row.zh_tw, row.checker) == (WRONG, SAME_TEXT_CHECKER)
    assert _exact(db, database_version="26.1") == set()


def _reuse_reviewed(db, version):
    return db.reuse_reviewed_translations(
        version, entry_ids=[r.id for r in db.list_entries(version, limit=None)[0]]
    )


def test_reused_copy_with_a_non_manual_source_stays_reviewed(db):
    """抄本蓋在「跨版本沿用」的譯文上時，再沿用到別的版本仍是已審核，不會被自動改掉。"""

    def review_in(version, text):
        _ingest(db, "item.foo.b", version=version)
        entry_id = _row(db, "item.foo.b", version).id
        db.save_manual(entry_id, text, propagate=False)
        db.review_manual(entry_id, expected_zh_tw=text, propagate=False)
        return entry_id

    first = review_in("1.20.1", "舊譯文")
    _ingest(db, "item.foo.a", "item.foo.b")
    assert _reuse_reviewed(db, VERSION).applied == 1
    _review(db, "item.foo.a", WRONG)
    assert _unify(db, WRONG).applied == 1
    copy = _row(db, "item.foo.b")
    assert (copy.source, copy.checker) == (SRC_CROSS_VERSION, SAME_TEXT_CHECKER)
    # 其他版本文字一致才會在批次翻譯前沿用
    db.save_manual(first, WRONG, propagate=False)
    db.set_priority((SRC_CROSS_VERSION, SRC_MANUAL))
    _ingest(db, "item.foo.b", version="26.1")

    assert db.reuse_from_other_versions("26.1") == 1

    row = _row(db, "item.foo.b", "26.1")
    assert (row.source, row.zh_tw) == (SRC_CROSS_VERSION, WRONG)
    assert (row.checker, row.review_status) == (SAME_TEXT_CHECKER, "reviewed")
    # 之後只剩另一個版本有逐筆審核的不同譯文：已審核的目標只計數，不改寫
    db.clear_manual_review(copy.id, expected_zh_tw=WRONG)
    review_in("1.19.2", RIGHT)
    result = _reuse_reviewed(db, "26.1")
    assert (result.applied, result.skipped_reviewed) == (0, 1)
    assert _row(db, "item.foo.b", "26.1").zh_tw == WRONG


def test_second_smart_review_look_does_not_cite_copies(db):
    """智慧校對第二次判斷附上的相鄰鍵也不用抄本；逐筆確認後才附上譯文。"""
    _ingest(db, "item.foo.a", "config.speed")
    _review(db, "item.foo.a", WRONG)
    assert _unify(db, WRONG).applied == 1
    _ingest(db, "config.speed.tooltip", en="How fast the gear turns", tw="齒輪速度")
    snapshot = next(
        s
        for s in db.smart_review_candidates(version=VERSION, limit=0)
        if s.key == "config.speed.tooltip"
    )

    def neighbour():
        items = adjacent_key_context(db, snapshot)
        return next(i for i in items if i["key"] == "config.speed")

    item = neighbour()
    assert (item["en_us"], item["zh_tw"], item["review_status"]) == (
        EN,
        "",
        "no_translation",
    )
    row = _row(db, "config.speed")
    db.review_manual(row.id, expected_zh_tw=WRONG, propagate=False)
    item = neighbour()
    assert (item["zh_tw"], item["review_status"]) == (WRONG, "reviewed")


@pytest.mark.parametrize("copied", [True, False])
def test_resumed_run_drops_copies_saved_as_reviewed_evidence(db, copied):
    """升級前建立、還沒送完的智慧校對，續跑時不再送出當時收進去的抄本。"""
    _ingest(db, "item.foo.a", version="1.20.1")
    entry_id = _row(db, "item.foo.a", "1.20.1").id
    db.save_manual(entry_id, WRONG, propagate=False)
    db.review_manual(entry_id, expected_zh_tw=WRONG, propagate=False)
    _ingest(db, "item.foo.a", tw="鐵製齒輪")
    (snapshot,) = db.smart_review_candidates(version=VERSION, limit=0)
    saved = [i for i in snapshot.context if i.get("entry_id") == entry_id]
    assert [i["zh_tw"] for i in saved] == [WRONG]
    history = SmartReviewHistoryStore(db.path)
    run_id = history.create_run(
        [snapshot],
        provider="gemini",
        model="test-model",
        version=VERSION,
        requested_limit=1,
        batch_size=1,
        scope={"version": VERSION},
    )
    history.mark_pending_cancelled(run_id)
    if copied:
        # 當時的查詢沒有排除抄本，所以快照裡是同一個 revision 的抄本
        with db._tx(keep_review=True) as conn:
            conn.execute(
                "UPDATE translation SET checker=? WHERE entry_id=? AND source=?",
                (SAME_TEXT_CHECKER, entry_id, SRC_MANUAL),
            )
            conn.execute(
                "UPDATE translation SET revision=? WHERE entry_id=? AND source=?",
                (int(saved[0]["id"].rsplit(":", 1)[1]), entry_id, SRC_MANUAL),
            )

    stale = db._stale_resume_context_ordinals(history.list_candidates(run_id))

    assert bool(stale) is copied
