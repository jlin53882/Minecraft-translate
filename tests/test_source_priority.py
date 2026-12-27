"""資料庫共用的來源優先序：只有明確的入口可以改變，開啟資料庫不會。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from tests.entry_protection_support import dump
from translation_tool.translation_db import (
    KIND_LANG,
    ScanItem,
    TranslationDB,
    source_priority,
)
from translation_tool.translation_db.protected_entries import ProtectedEntryError
from translation_tool.translation_db.schema import (
    DEFAULT_PRIORITY,
    SRC_AI,
    SRC_JAR_TW,
    SRC_MANUAL,
    DatabaseUnavailableError,
)
from translation_tool.translation_db.settings import (
    DbSettings,
    ensure_custom_sources,
    load_db_settings,
    open_db,
    prune_unused_custom_sources,
    read_stored_priority,
)
from translation_tool.translation_db.source_priority import (
    PriorityChangedError,
    read_log,
    unknown_codes,
)

VERSION = "1.21.1"
NAMES = ["甲包", "乙包", "丙包"]
STORED = (6, 3, 5, 1, 4, 2, 0, 101, 100, 102)


@pytest.fixture
def path(tmp_path):
    """三個自訂來源（只有前兩個有資料），優先序和預設不同。"""
    path = tmp_path / "p.db"
    db = TranslationDB(path)
    db.ingest(
        VERSION, [ScanItem(KIND_LANG, "foo", k, f"T{k}", "", "", "") for k in "abc"]
    )
    db.close()
    ensure_custom_sources(path, NAMES)
    db = TranslationDB(path)
    with db._tx() as conn:
        conn.executemany(
            "INSERT INTO translation (entry_id, source, zh_tw) VALUES (?,?,?)",
            [
                *((1, SRC_JAR_TW, "自帶"), (1, SRC_AI, "機翻")),
                *((2, 100, "甲"), (2, 101, "乙")),
                *((3, SRC_JAR_TW, "同文"), (3, SRC_AI, "同文")),
            ],
        )
        db._refresh(conn, [1, 2, 3])
    db.set_priority(STORED)
    db.version_stats()
    with db._tx() as conn:  # 歸零的統計列：重建生效譯文會清掉，單純開啟不可以
        conn.execute("INSERT INTO stat_src VALUES ('0','gone','lang',1,'',0)")
    db.close()
    return path


def _priority(path):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT value FROM meta WHERE key='priority'").fetchone()[0]


def _set_raw(path, value):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DELETE FROM meta WHERE key='priority'")
        if value is not None:
            conn.execute("INSERT INTO meta VALUES ('priority', ?)", (value,))


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"priority": DEFAULT_PRIORITY},
        {"priority": (SRC_AI, SRC_JAR_TW)},
        {"priority": DEFAULT_PRIORITY, "sync_priority": False},
        {"readonly": True},
    ],
)
def test_opening_an_existing_database_changes_nothing(path, arguments):
    before = dump(path)
    TranslationDB(path, create=False, **arguments).close()
    assert dump(path) == before


def test_connection_follows_the_stored_priority(path):
    for arguments in ({}, {"priority": DEFAULT_PRIORITY}, {"readonly": True}):
        db = TranslationDB(path, **arguments)
        assert db.priority == STORED
        db.close()
    snapshot = TranslationDB(path, priority=(SRC_AI,), sync_priority=False)
    assert snapshot.priority == (SRC_AI,)
    snapshot.close()


def test_loading_settings_and_opening_from_config_change_nothing(path):
    before = dump(path)
    config = {"translation_db": {"path": str(path), "priority": ["AI 機翻", "新來源"]}}
    settings = load_db_settings(config)
    assert settings.priority == STORED
    assert settings.configured_priority[0] == SRC_AI
    assert set(settings.configured_priority) >= {100, 101, 102}
    open_db(settings).close()
    assert dump(path) == before


def test_writes_use_the_shared_priority_not_the_snapshot(path):
    db = TranslationDB(path, priority=(SRC_AI, SRC_JAR_TW), sync_priority=False)
    with db._tx() as conn:
        db._refresh(conn, [1, 2])
    assert db._q("SELECT source FROM effective ORDER BY entry_id") == [
        (1,),
        (101,),
        (1,),
    ]
    db.close()


def test_open_connection_adopts_a_change_before_writing(path):
    first, second = TranslationDB(path), TranslationDB(path)
    second.set_priority((SRC_AI, SRC_JAR_TW, SRC_MANUAL))
    with first._tx() as conn:
        first._refresh(conn, [1])
    assert first.priority == second.priority
    assert first._q("SELECT source FROM effective WHERE entry_id=1") == [(SRC_AI,)]
    first.close()
    second.close()


def test_set_priority_keeps_custom_sources_and_logs_the_change(path):
    db = TranslationDB(path)
    db.set_priority((SRC_AI, SRC_JAR_TW, SRC_MANUAL), reason="測試")
    assert db.priority == (SRC_AI, SRC_JAR_TW, SRC_MANUAL, 100, 101, 102)
    entry = read_log(db._conn)[-1]
    assert entry["from"] == ",".join(map(str, STORED))
    assert entry["to"] == _priority(path) == "0,1,6,100,101,102"
    assert (entry["reason"], entry["changes"]) == ("測試", 3)
    count = len(read_log(db._conn))
    db.set_priority((SRC_AI, SRC_JAR_TW, SRC_MANUAL))
    assert len(read_log(db._conn)) == count  # 沒有改變就不留紀錄
    db.close()


def test_preview_counts_text_source_and_review_changes(path):
    db = TranslationDB(path)
    before = dump(path)
    preview = db.preview_priority((SRC_AI, SRC_JAR_TW, SRC_MANUAL))
    assert dump(path) == before
    assert (preview.text_changes, preview.source_changes) == (2, 3)
    assert preview.review_changes == 0
    assert {e.entry_id for e in preview.examples} == {1, 2}
    db.set_priority(preview.proposed, expected_token=preview.token)
    assert db.priority == preview.proposed
    db.close()


@pytest.mark.parametrize("change", ["data", "priority"])
def test_stale_preview_is_refused(path, change):
    db, other = TranslationDB(path), TranslationDB(path)
    preview = db.preview_priority((SRC_AI, SRC_JAR_TW, SRC_MANUAL))
    if change == "data":
        other.save_manual(1, "新", propagate=False)
    else:
        other.set_priority((SRC_JAR_TW, SRC_AI, SRC_MANUAL))
    before = dump(path)
    with pytest.raises(PriorityChangedError):
        db.set_priority(preview.proposed, expected_token=preview.token)
    assert db.priority == STORED
    assert dump(path) == before
    db.close()
    other.close()


@pytest.mark.parametrize("value", ["6,x,1", "6,,1", "6,1,6"])
def test_unreadable_priority_blocks_writing_until_applied_again(path, value):
    _set_raw(path, value)
    before = dump(path)
    db = TranslationDB(path)
    assert set(db.priority) >= {100, 101, 102}
    with pytest.raises(DatabaseUnavailableError, match="來源優先順序"):
        db.save_manual(1, "新", propagate=False)
    assert dump(path) == before
    db.set_priority(STORED)
    db.save_manual(1, "新", propagate=False)
    db.close()
    assert _priority(path) == ",".join(map(str, STORED))


def test_write_during_the_preview_makes_it_stale(path, monkeypatch):
    """預覽掃描時其他連線提交的寫入，不能算進版本碼卻沒算進差異。"""
    real = source_priority.swaps
    order = (SRC_AI, *(code for code in STORED if code != SRC_AI))

    def swaps(*arguments):
        result = real(*arguments)
        other = TranslationDB(path)
        with other._tx() as conn:
            conn.execute(
                "INSERT INTO translation (entry_id, source, zh_tw) VALUES (2,?,'新')",
                (SRC_AI,),
            )
            other._refresh(conn, [2])
        other.close()
        return result

    db = TranslationDB(path)
    monkeypatch.setattr(source_priority, "swaps", swaps)
    preview = db.preview_priority(order)
    monkeypatch.undo()
    before = dump(path)
    with pytest.raises(PriorityChangedError):
        db.set_priority(order, expected_token=preview.token)
    db.close()
    assert dump(path) == before


def test_unknown_codes_are_kept_and_reported(path):
    unknown = (9, 999)  # 自訂來源代碼的範圍內外都要保留
    assert unknown_codes((*STORED, *unknown), (100, 101, 102)) == unknown
    value = ",".join(map(str, (*STORED, *unknown)))
    _set_raw(path, value)
    db = TranslationDB(path)
    assert _priority(path) == value
    db.set_priority(DEFAULT_PRIORITY)
    db.close()
    assert read_stored_priority(path).codes == (
        *DEFAULT_PRIORITY,
        9,
        100,
        101,
        102,
        999,
    )


@pytest.mark.parametrize("value", [None, "", "6,x", "1,1"])
@pytest.mark.parametrize("listed", [False, True])
def test_lost_priority_is_compared_with_the_effective_content(path, value, listed):
    """紀錄不可用時不能猜原本的順序：預覽和清單檔保護都看目前實際生效的內容。"""
    if listed:
        path.with_name("protected_entries.txt").write_text("1", encoding="utf-8")
    _set_raw(path, value)
    order = (SRC_AI, *(code for code in DEFAULT_PRIORITY if code != SRC_AI))
    db = TranslationDB(path, priority=order)
    preview = db.preview_priority(order)
    assert (preview.text_changes, preview.source_changes) == (2, 3)
    assert ("自帶", "機翻") in {(e.old_zh_tw, e.new_zh_tw) for e in preview.examples}
    before = dump(path)
    if listed:
        with pytest.raises(ProtectedEntryError, match="條目 1 "):
            db.set_priority(order, expected_token=preview.token)
        assert dump(path) == before
        same = (SRC_JAR_TW, SRC_AI, 101, 100)
        db.set_priority(same, expected_token=db.preview_priority(same).token)
    else:
        db.set_priority(order, expected_token=preview.token)
        assert db._q("SELECT zh_tw FROM effective WHERE entry_id=1")[0][0] == "機翻"
    db.close()


def test_lost_priority_cannot_vouch_for_a_protected_variant(path):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("INSERT INTO entry_variant (id,entry_id,en_us) VALUES (1,1,'X')")
        conn.executemany(
            "INSERT INTO variant_translation (variant_id, source, zh_tw) VALUES (1,?,?)",
            [(SRC_JAR_TW, "另一自帶"), (SRC_AI, "另一機翻")],
        )
    path.with_name("protected_entries.txt").write_text("1", encoding="utf-8")
    _set_raw(path, None)
    before = dump(path)
    db = TranslationDB(path)
    preview = db.preview_priority(STORED)
    assert (preview.text_changes, preview.uncertain) == (0, 1)
    with pytest.raises(ProtectedEntryError, match="無法確認條目 1 "):
        db.set_priority(STORED, expected_token=preview.token)
    db.close()
    assert dump(path) == before


def test_sources_are_not_managed_while_the_priority_is_lost(path):
    _set_raw(path, None)
    before = dump(path)
    assert "丁包" not in ensure_custom_sources(path, ["丁包"])
    assert prune_unused_custom_sources(path) == ([], [])
    assert dump(path) == before


def test_missing_priority_stops_writing_until_applied_again(path):
    _set_raw(path, None)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DELETE FROM meta WHERE key='custom_sources'")
    before = dump(path)
    db = TranslationDB(path)
    with pytest.raises(DatabaseUnavailableError, match="沒有紀錄"), db._tx():
        pass
    assert dump(path) == before
    # 登錄也不見了：仍被資料引用的代碼不能消失
    preview = db.preview_priority(DEFAULT_PRIORITY)
    assert preview.proposed == (*DEFAULT_PRIORITY, 100, 101)
    db.set_priority(DEFAULT_PRIORITY, expected_token=preview.token)
    assert db.priority == (*DEFAULT_PRIORITY, 100, 101)
    assert read_log(db._conn)[-1]["from"] is None
    db.close()


def test_registering_and_pruning_update_the_stored_priority(path):
    ensure_custom_sources(path, ["丁包"])
    assert _priority(path) == ",".join(map(str, (*STORED, 103)))
    assert prune_unused_custom_sources(path)[0] == ["丙包", "丁包"]
    assert _priority(path) == ",".join(map(str, STORED[:-1]))
    before = dump(path)
    TranslationDB(path).close()
    assert dump(path) == before


def test_new_database_starts_with_the_requested_priority(tmp_path):
    db = TranslationDB(tmp_path / "n.db", priority=(SRC_AI, SRC_MANUAL))
    assert db.priority == (SRC_AI, SRC_MANUAL)
    log = db._q("SELECT value FROM meta WHERE key='priority_log'")
    assert json.loads(log[0][0])[0]["reason"] == "初始化"
    db.close()
    settings = DbSettings(path=str(tmp_path / "n.db"))
    assert read_stored_priority(settings.resolved_path()).codes == (SRC_AI, SRC_MANUAL)


def test_unlisted_sources_are_ordered_by_code(path):
    """沒列在優先序裡的來源名次相同時，每次都要選出同一個。"""
    db = TranslationDB(path)
    db.set_priority((SRC_MANUAL,))
    _set_raw(path, "6")
    db.set_priority((SRC_MANUAL,))
    with db._tx() as conn:
        db._refresh(conn, [1, 2, 3])
    assert db._q("SELECT source FROM effective ORDER BY entry_id") == [
        (0,),
        (100,),
        (0,),
    ]
    db.close()
