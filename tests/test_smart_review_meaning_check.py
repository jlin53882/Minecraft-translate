"""歷史裡沒有經過數字／方向檢查的 AI 建議：不沿用，也不能原封不動寫進資料庫。"""

from __future__ import annotations

import pytest

from app.services_impl.moddb_smart_review_service import (
    apply_moddb_smart_review_batch_from_path,
)
from tests.smart_review_history_support import create_store_run, make_result
from translation_tool.translation_db import KIND_LANG, TranslationDB, WriteBackItem
from translation_tool.translation_db.smart_review_planner import plan_new_smart_review
from translation_tool.translation_db.smart_review_status import SmartReviewStatus

SOURCE, CURRENT = "Restores 8 hunger", "恢復 8 點飢餓值"
WRONG, EDITED = "恢復 4 點飢餓值", "恢復 4 點飢餓值（減半）"


@pytest.fixture
def ready(tmp_path):
    """資料庫與一筆 ``ready`` 的舊建議，建議的數字和原文不同。"""
    db = TranslationDB(tmp_path / "meaning.db")
    db.write_back(
        "1.21.1",
        [WriteBackItem(KIND_LANG, "demo", "food", SOURCE, CURRENT)],
        fill_other_versions=False,
    )
    snapshots = db.smart_review_candidates(version="1.21.1", limit=0)
    store, run_id = create_store_run(db.path, 1, chunk_size=None, snapshots=snapshots)
    store.record_results(run_id, [make_result(1, suggestion=WRONG)])
    assert _candidate(db, run_id).status == "ready"
    yield db, store, run_id, snapshots
    db.close()


def _candidate(db, run_id):
    return db.list_smart_review_candidates(run_id)[0]


def _stored(db) -> str:
    return db._one("SELECT zh_tw FROM effective")[0]


def _make_stale(db, run_id) -> None:
    entry_id = _candidate(db, run_id).entry_id
    db.save_manual(entry_id, "回復 8 點飢餓值", propagate=False)
    assert db.apply_smart_review_candidate(run_id, 1, draft_zh_tw=EDITED) == "stale"


@pytest.mark.parametrize("way", ["single", "same_draft", "batch"])
def test_old_conflicting_suggestion_is_not_written(ready, way):
    db, _, run_id, _ = ready
    if way == "batch":
        rows = [_candidate(db, run_id)]
        result = apply_moddb_smart_review_batch_from_path(
            db.path, db.priority, rows, action="apply"
        )
        assert result.count("invalid_format") == 1
    else:
        draft = WRONG if way == "same_draft" else None
        assert (
            db.apply_smart_review_candidate(run_id, 1, draft_zh_tw=draft)
            == "invalid_format"
        )
    assert _stored(db) == CURRENT
    row = _candidate(db, run_id)
    assert (row.status, row.validation_error) == (
        "invalid_format",
        "suggested_zh_tw_meaning_conflict",
    )
    # 人改過的內容以人的判斷為準
    assert db.apply_smart_review_manual_edit(run_id, 1, WRONG) == "invalid_format"
    assert db.apply_smart_review_manual_edit(run_id, 1, EDITED) == "applied"
    assert _stored(db) == EDITED


def test_edited_draft_of_a_ready_candidate_is_written(ready):
    db, _, run_id, _ = ready
    assert db.apply_smart_review_candidate(run_id, 1, draft_zh_tw=EDITED) == "applied"
    assert _stored(db) == EDITED


def test_batch_override_of_a_stale_suggestion_is_not_written(ready):
    db, _, run_id, _ = ready
    _make_stale(db, run_id)
    result = apply_moddb_smart_review_batch_from_path(
        db.path, db.priority, [_candidate(db, run_id)], action="override"
    )
    assert result.count("applied") == 0
    assert _stored(db) == "回復 8 點飢餓值"


@pytest.mark.parametrize("status", ["ready", "stale", "applied", "rejected"])
def test_only_human_decisions_keep_a_conflicting_suggestion(ready, status):
    """規則指紋相同時，衝突的舊建議仍要重新送審；已套用、已拒絕的人工決定保留。"""
    _, store, _, snapshots = ready
    history = store.recent_candidate_payloads()[1]
    for item in history:
        item["ai_status"], item["status"] = "ready", SmartReviewStatus(status)
    plan = plan_new_smart_review(
        snapshots, history, skip_valid_history=True, history_runs_consulted=1
    )
    kept = int(status in {"applied", "rejected"})
    assert (plan.reused_count, plan.actual_ai_count) == (kept, 1 - kept)
    assert plan.rules_changed_count == 1 - kept


def test_old_sqlite_candidate_follows_the_same_rule(ready):
    """只存在 SQLite 的舊批次也不能把衝突的建議寫進資料庫。"""
    db, _, _, (row,) = ready
    with db._tx() as conn:
        conn.execute(
            "INSERT INTO smart_review_run (id, provider, model, requested_limit, "
            "batch_size) VALUES ('old', 'gemini', 'm', 1, 1)"
        )
        conn.execute(
            "INSERT INTO smart_review_candidate (run_id, ordinal, entry_id, kind, "
            "mc_version, mod_id, entry_key, en_us, current_zh_tw, effective_source, "
            "review_status, effective_revision, manual_zh_tw, manual_checker, "
            "manual_review_status, manual_revision, suggested_zh_tw, status) "
            "VALUES ('old', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ready')",
            (
                *(row.entry_id, row.kind, row.mc_version, row.mod_id, row.key),
                *(row.en_us, row.current_zh_tw, row.effective_source),
                *(row.review_status, row.effective_revision, row.manual_zh_tw),
                *(row.manual_checker, row.manual_review_status, row.manual_revision),
                WRONG,
            ),
        )
    assert db.apply_smart_review_candidate("old", 1) == "invalid_format"
    assert _stored(db) == CURRENT
    assert db._one(
        "SELECT status, validation_error FROM smart_review_candidate WHERE run_id='old'"
    ) == ("invalid_format", "suggested_zh_tw_meaning_conflict")
