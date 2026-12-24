"""校對規則指紋：規則改變後只重送 AI 結果，保留人工決定。"""

from __future__ import annotations

import pytest

from tests.test_smart_review_resume_recovery import _snapshot
from translation_tool.translation_db import (
    smart_review_history,
    smart_review_planner,
    smart_review_rules,
)
from translation_tool.translation_db.smart_review_history import SmartReviewHistoryStore
from translation_tool.translation_db.smart_review_planner import (
    SmartReviewPlanMode,
    plan_new_smart_review,
)

_DECISIONS = {
    "no_change": ("no_change", ""),
    "ready": ("suggest_revision", "哈囉"),
    "needs_context": ("needs_context", ""),
}


def _set_rules(monkeypatch, value: str) -> None:
    for module in (smart_review_history, smart_review_planner):
        monkeypatch.setattr(module, "smart_review_rules_fingerprint", lambda: value)


def _run(store: SmartReviewHistoryStore, decision: str, status: str = "completed"):
    run_id = store.create_run(
        [_snapshot()],
        provider="gemini",
        model="test-model",
        version="1.21.1",
        requested_limit=1,
        batch_size=1,
    )
    name, text = _DECISIONS[decision]
    store.record_results(
        run_id,
        [
            {
                "id": "1",
                "decision": name,
                "suggested_zh_tw": text,
                "issue_types": [],
                "evidence_ids": [],
                "confidence": 0.9,
                "reason": "結果",
            }
        ],
    )
    store.finish_run(
        run_id,
        processed_count=1,
        valid_count=1,
        invalid_count=0,
        request_error_count=0,
        metrics={},
        status=status,
    )
    return run_id


def _plan(
    candidates, mode=SmartReviewPlanMode.EXACT_EXECUTION, skip_valid_history=True
):
    return plan_new_smart_review(
        [_snapshot()],
        candidates,
        skip_valid_history=skip_valid_history,
        history_runs_consulted=1,
        mode=mode,
    )


@pytest.mark.parametrize("mode", list(SmartReviewPlanMode))
@pytest.mark.parametrize("decision", list(_DECISIONS))
def test_changed_rules_send_ai_results_again(tmp_path, monkeypatch, decision, mode):
    store = SmartReviewHistoryStore(tmp_path / "r.db")
    _set_rules(monkeypatch, "old")
    _run(store, decision)

    same = _plan(store.recent_candidate_payloads()[1], mode)
    assert (same.reused_count, same.rules_changed_count) == (1, 0)

    _set_rules(monkeypatch, "new")
    changed = _plan(store.recent_candidate_payloads()[1], mode)
    assert (changed.reused_count, changed.actual_ai_count) == (0, 1)
    assert changed.rules_changed_count == 1
    assert changed.summary(batch_size=1).as_dict()["rules_changed_count"] == 1


@pytest.mark.parametrize("status", ["applied", "rejected"])
def test_human_decisions_survive_a_rules_change(tmp_path, monkeypatch, status):
    store = SmartReviewHistoryStore(tmp_path / "r.db")
    _set_rules(monkeypatch, "old")
    _run(store, "ready")
    candidates = store.recent_candidate_payloads()[1]
    for item in candidates:
        item["ai_status"], item["status"] = "ready", status

    _set_rules(monkeypatch, "new")
    plan = _plan(candidates)
    assert (plan.reused_count, plan.rules_changed_count) == (1, 0)


def test_history_without_fingerprint_is_sent_again(tmp_path):
    store = SmartReviewHistoryStore(tmp_path / "r.db")
    _run(store, "no_change")
    candidates = store.recent_candidate_payloads()[1]
    assert _plan(candidates).reused_count == 1
    for item in candidates:
        item["_history_rules"] = None
    assert _plan(candidates).rules_changed_count == 1


def test_unfinished_history_is_not_counted_as_rules_changed(tmp_path, monkeypatch):
    store = SmartReviewHistoryStore(tmp_path / "r.db")
    _set_rules(monkeypatch, "old")
    store.create_run(
        [_snapshot()],
        provider="gemini",
        model="test-model",
        version="1.21.1",
        requested_limit=1,
        batch_size=1,
    )
    _set_rules(monkeypatch, "new")
    plan = _plan(store.recent_candidate_payloads()[1])
    assert (plan.actual_ai_count, plan.rules_changed_count) == (1, 0)


def test_resume_under_new_rules_clears_the_fingerprint(tmp_path, monkeypatch):
    store = SmartReviewHistoryStore(tmp_path / "r.db")
    _set_rules(monkeypatch, "old")
    run_id = _run(store, "no_change", status="partial")
    store.prepare_resume(run_id, {})
    assert store.repository.read_unlocked(run_id)["rules_fingerprint"] == "old"
    store.finish_run(
        run_id,
        processed_count=1,
        valid_count=1,
        invalid_count=0,
        request_error_count=0,
        metrics={},
        status="partial",
    )
    _set_rules(monkeypatch, "new")
    store.prepare_resume(run_id, {})
    assert store.repository.read_unlocked(run_id)["rules_fingerprint"] is None


def test_fingerprint_follows_the_prompt_text(monkeypatch):
    compute = smart_review_rules.smart_review_rules_fingerprint.__wrapped__
    before = compute()
    assert before == compute() and len(before) == 64
    monkeypatch.setattr(smart_review_rules, "SMART_REVIEW_SYSTEM_PROMPT", "改版")
    assert compute() != before


def test_results_resent_by_choice_are_not_counted_as_rules_changed(
    tmp_path, monkeypatch
):
    """關閉「略過已校對」時，沒有建議的歷史本來就會重送，不是規則改變造成的。"""
    store = SmartReviewHistoryStore(tmp_path / "r.db")
    _set_rules(monkeypatch, "old")
    _run(store, "no_change")
    _set_rules(monkeypatch, "new")
    candidates = store.recent_candidate_payloads()[1]
    assert _plan(candidates).rules_changed_count == 1
    plan = _plan(candidates, skip_valid_history=False)
    assert (plan.actual_ai_count, plan.rules_changed_count) == (1, 0)


@pytest.mark.parametrize("newest", ["ready", "no_change"])
def test_newer_outdated_result_is_not_replaced_by_an_older_one(
    tmp_path, monkeypatch, newest
):
    """最新結論出自舊規則時要重新送審，不可退回更舊、但規則相同的結論。"""
    store = SmartReviewHistoryStore(tmp_path / "r.db")
    _set_rules(monkeypatch, "current")
    _run(store, "no_change")
    older = store.recent_candidate_payloads()[1]
    _set_rules(monkeypatch, "other")
    _run(store, newest)
    recent = store.recent_candidate_payloads()[1]
    newer = [item for item in recent if item["_history_rules"] == "other"]
    _set_rules(monkeypatch, "current")
    plan = _plan([*newer, *older])
    assert (plan.actual_ai_count, plan.rules_changed_count) == (1, 1)
