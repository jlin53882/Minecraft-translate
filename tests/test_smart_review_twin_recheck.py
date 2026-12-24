"""智慧校對選取後條目狀態改變：套用時逐筆重核同文條目，不符合的維持原樣。"""

from __future__ import annotations

import pytest

from tests.test_smart_review_dedupe import _entry, _mark_default_origins, _run
from translation_tool.translation_db import KIND_LANG, TranslationDB, WriteBackItem
from translation_tool.translation_db.schema import SRC_MANUAL

REVISED = "使用：Shift 鍵"
ORIGINAL = "使用：Shift"


@pytest.fixture
def db(tmp_path):
    """同文同譯、來源語系都是 en_us 的代表條目與兩筆同文條目。"""
    database = TranslationDB(tmp_path / "twins.db")
    database.write_back(
        "1.20.1",
        [
            WriteBackItem(KIND_LANG, "aether", key, "Use: Shift", ORIGINAL)
            for key in ("a_rep", "b_twin", "c_twin")
        ],
        fill_other_versions=False,
    )
    _mark_default_origins(database)
    yield database
    database.close()


def _entry_id(db, key: str) -> int:
    return _entry(db, "aether", key).entry.id


def _set_locale(db, key: str, locale: str | None) -> None:
    with db._tx() as conn:
        conn.execute(
            "UPDATE entry_origin SET source_locale=? WHERE entry_id=?",
            (locale, _entry_id(db, key)),
        )


def _add_origin(db, key: str, locale: str) -> None:
    with db._tx() as conn:
        conn.execute(
            "INSERT INTO entry_origin "
            "(entry_id, source_kind, source_path, selector, source_locale) "
            "VALUES (?, 'lang', ?, ?, ?)",
            (
                _entry_id(db, key),
                f"assets/aether/lang/{locale}.json",
                f"lang:{key}",
                locale,
            ),
        )


def _apply(db, how: str, run_id: str, ordinal: int):
    if how == "batch":
        return db.apply_smart_review_candidate_batch(run_id, [{"ordinal": ordinal}])
    if how == "manual_edit":
        return db.apply_smart_review_manual_edit(run_id, ordinal, REVISED)
    return db.apply_smart_review_candidate(run_id, ordinal)


def _only_candidate(db, run_id: str):
    (candidate,) = db.list_smart_review_candidates(run_id, limit=50)
    return candidate


def _texts(db) -> dict[str, str]:
    return {
        key: _entry(db, "aether", key).entry.zh_tw
        for key in ("a_rep", "b_twin", "c_twin")
    }


@pytest.mark.parametrize("how", ["single", "batch"])
@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda db: _set_locale(db, "b_twin", "pt_br"), id="en_us→pt_br"),
        pytest.param(lambda db: _set_locale(db, "b_twin", None), id="語系變成未知"),
        pytest.param(lambda db: _add_origin(db, "b_twin", "pt_br"), id="混有兩個語系"),
    ],
)
def test_twin_whose_source_locale_changed_is_left_alone(db, monkeypatch, how, change):
    run_id, _ = _run(db, monkeypatch)
    candidate = _only_candidate(db, run_id)
    change(db)

    _apply(db, how, run_id, candidate.ordinal)

    assert _texts(db) == {"a_rep": REVISED, "b_twin": ORIGINAL, "c_twin": REVISED}
    skipped = _entry(db, "aether", "b_twin")
    assert not [h for h in skipped.history if h.action == "smart_review_apply"]


@pytest.mark.parametrize("how", ["single", "batch"])
def test_representative_whose_source_locale_changed_is_stale(db, monkeypatch, how):
    run_id, _ = _run(db, monkeypatch)
    candidate = _only_candidate(db, run_id)
    _set_locale(db, "a_rep", "pt_br")

    _apply(db, how, run_id, candidate.ordinal)

    assert set(_texts(db).values()) == {ORIGINAL}


def test_locale_changed_and_restored_still_applies(db, monkeypatch):
    run_id, _ = _run(db, monkeypatch)
    candidate = _only_candidate(db, run_id)
    _set_locale(db, "b_twin", "pt_br")
    _set_locale(db, "b_twin", "en_us")

    assert _apply(db, "single", run_id, candidate.ordinal) == "applied"
    assert set(_texts(db).values()) == {REVISED}


def test_reviewed_after_selection_is_not_overwritten(db, monkeypatch):
    run_id, _ = _run(db, monkeypatch)
    candidate = _only_candidate(db, run_id)
    twin_id = _entry_id(db, "b_twin")
    with db._tx() as conn:
        conn.execute(
            "INSERT INTO translation (entry_id, source, zh_tw, checker, review_status) "
            "VALUES (?,?,?,?,?)",
            (twin_id, SRC_MANUAL, ORIGINAL, "tester", "reviewed"),
        )
        db._refresh(conn, [twin_id])

    assert _apply(db, "single", run_id, candidate.ordinal) == "applied"
    assert _texts(db) == {"a_rep": REVISED, "b_twin": ORIGINAL, "c_twin": REVISED}


def test_applying_twice_does_not_write_again(db, monkeypatch):
    run_id, _ = _run(db, monkeypatch)
    candidate = _only_candidate(db, run_id)
    _set_locale(db, "b_twin", "pt_br")
    assert _apply(db, "single", run_id, candidate.ordinal) == "applied"
    _set_locale(db, "b_twin", "en_us")
    assert _apply(db, "single", run_id, candidate.ordinal) != "applied"
    assert _texts(db)["b_twin"] == ORIGINAL
    history = _entry(db, "aether", "c_twin").history
    assert len([h for h in history if h.action == "smart_review_apply"]) == 1
