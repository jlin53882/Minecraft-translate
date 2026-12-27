"""資料庫內的保護清單：直接寫入、結構損壞、清單更新與來源優先序都不能改到清單內的條目。"""

from __future__ import annotations

import json
import random
import sqlite3
from contextlib import closing

import pytest

from tests.entry_protection_support import dump, preview, protect
from tools import protection as tool
from translation_tool.translation_db import KIND_LANG, ScanItem, TranslationDB
from translation_tool.translation_db import entry_protection as ep
from translation_tool.translation_db.protected_entries import (
    PROTECTED_LIST_NAME,
    ProtectedEntryError,
)
from translation_tool.translation_db.schema import (
    SRC_AI,
    SRC_JAR_TW,
    SRC_MANUAL,
    DatabaseUnavailableError,
    rank_sql,
)
from translation_tool.translation_db.settings import (
    ensure_custom_sources,
    prune_unused_custom_sources,
)

VERSION = "1.21.1"
CUSTOM = 100


@pytest.fixture
def path(tmp_path):
    """1 兩個來源、2 只有空白譯文、3 沒有譯文、4 有其他原文、5 自訂來源；6 不受保護。"""
    path = tmp_path / "guard.db"
    db = TranslationDB(path)
    db.ingest(
        VERSION,
        [
            ScanItem(KIND_LANG, "foo", key, f"Text {key}", "", "", "")
            for key in "abcdef"
        ],
    )
    db.close()
    assert ensure_custom_sources(path, ["甲包"]) == {"甲包": CUSTOM}
    db = TranslationDB(path)
    with db._tx() as conn:
        conn.executemany(
            "INSERT INTO translation (entry_id, source, zh_tw) VALUES (?,?,?)",
            [
                (1, SRC_JAR_TW, "自帶"),
                (1, SRC_AI, "機翻"),
                (2, SRC_AI, ""),
                (4, SRC_AI, "主要"),
                (5, CUSTOM, "自訂"),
                (6, SRC_AI, "可改"),
            ],
        )
        conn.execute("INSERT INTO entry_variant (id, entry_id, en_us) VALUES (1,4,'X')")
        conn.executemany(
            "INSERT INTO variant_translation (variant_id, source, zh_tw) VALUES (1,?,?)",
            [(SRC_JAR_TW, "另一自帶"), (SRC_AI, "另一機翻")],
        )
        db._refresh(conn, range(1, 7))
    db.close()
    return path


@pytest.fixture
def guarded(path):
    assert protect(path, [1, 2, 3, 4, 5]) == 0
    return path


def _status(path):
    with closing(sqlite3.connect(path)) as conn:
        return ep.status(conn)


def test_list_records_identity_content_and_source(guarded):
    with closing(sqlite3.connect(guarded)) as conn:
        rows = conn.execute(
            "SELECT entry_id, key, content, zh_tw, source, source_name "
            "FROM protected_entry ORDER BY entry_id"
        ).fetchall()
        variants = conn.execute(
            "SELECT variant_id, entry_id, zh_tw, source FROM protected_variant"
        ).fetchall()
    assert rows == [
        (1, "a", "effective", "自帶", SRC_JAR_TW, "模組自帶繁中"),
        (2, "b", "blank", None, None, None),
        (3, "c", "none", None, None, None),
        (4, "d", "effective", "主要", SRC_AI, "AI 機翻"),
        (5, "e", "effective", "自訂", CUSTOM, "甲包"),
    ]
    assert variants == [(1, 4, "另一自帶", SRC_JAR_TW)]
    status = _status(guarded)
    assert (status.state, status.count, status.problem) == ("enabled", 5, "")


# 不經過應用程式、也沒有開啟 recursive_triggers 的連線：同結構版本的舊程式就是這樣寫入
_OUTSIDE_WRITES = [
    "UPDATE translation SET zh_tw='改' WHERE entry_id=1",
    "UPDATE translation SET review_status='reviewed' WHERE entry_id=1 AND source=1",
    "DELETE FROM translation WHERE entry_id=1",
    "INSERT INTO translation (entry_id, source, zh_tw) VALUES (3, 0, '新')",
    "INSERT OR REPLACE INTO translation (entry_id, source, zh_tw) VALUES (1, 1, '新')",
    "UPDATE translation SET zh_tw='改' WHERE entry_id IN (6, 1)",
    "UPDATE entry SET key='z' WHERE id=1",
    "UPDATE entry SET en_us='Z' WHERE id=3",
    "DELETE FROM entry WHERE id=3",
    (
        "INSERT OR REPLACE INTO entry (id, kind, mc_version, mod_id, key, en_us) "
        "VALUES (1, 'lang', '1.21.1', 'foo', 'other', 'Z')"
    ),
    (
        "INSERT OR REPLACE INTO entry (id, kind, mc_version, mod_id, key, en_us) "
        "SELECT 99, kind, mc_version, mod_id, key, 'Z' FROM entry WHERE id=1"
    ),
    # 用相同編號取代別人的舊列：新列屬於沒有保護的條目，也不能移走清單條目的內容
    "INSERT OR REPLACE INTO translation (id, entry_id, source, zh_tw) VALUES (1,6,0,'新')",
    "UPDATE OR REPLACE translation SET id=1 WHERE entry_id=6",
    "INSERT OR REPLACE INTO entry_variant (id, entry_id, en_us) VALUES (1, 6, 'Y')",
    (
        "UPDATE OR REPLACE entry SET mod_id='foo', key='a', "
        "kind='lang', mc_version='1.21.1' WHERE id=6"
    ),
    "UPDATE OR REPLACE entry SET id=3 WHERE id=6",
    "INSERT INTO entry_variant (entry_id, en_us) VALUES (1, 'Y')",
    "UPDATE entry_variant SET en_us='Y' WHERE id=1",
    "DELETE FROM entry_variant WHERE id=1",
    "UPDATE variant_translation SET zh_tw='改' WHERE variant_id=1",
    "UPDATE effective SET zh_tw='改' WHERE entry_id=1",
    "UPDATE effective SET source=0 WHERE entry_id=1",
    "UPDATE effective SET review_status='reviewed' WHERE entry_id=1",
    "INSERT INTO effective (entry_id, zh_tw, source) VALUES (3, '新', 0)",
    "INSERT OR REPLACE INTO effective (entry_id, zh_tw, source) VALUES (1, '新', 0)",
    "UPDATE meta SET value='0,1,2,3,4,5,6,100' WHERE key='priority'",
    "INSERT OR REPLACE INTO meta VALUES ('priority', '0,1,2,3,4,5,6,100')",
    (
        "INSERT INTO meta VALUES ('priority', '0,1') "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
    ),
    "UPDATE meta SET value='' WHERE key='priority'",
    "UPDATE meta SET value='6, 1, 0' WHERE key='priority'",
    "UPDATE meta SET key='old_priority' WHERE key='priority'",
    "DELETE FROM meta WHERE key='priority'",
    "UPDATE meta SET value='{}' WHERE key='custom_sources'",
    "UPDATE meta SET value='{\"甲包\": 101}' WHERE key='custom_sources'",
    "INSERT OR REPLACE INTO meta VALUES ('custom_sources', '{\"乙包\": 100}')",
    "DELETE FROM meta WHERE key='custom_sources'",
    "DELETE FROM meta",
    "DELETE FROM meta WHERE key='entry_protection'",
    "UPDATE meta SET value='{}' WHERE key='entry_protection'",
    "INSERT OR REPLACE INTO meta VALUES ('entry_protection', '{}')",
    "DELETE FROM protected_entry",
    "UPDATE protected_entry SET zh_tw='改'",
    (
        "INSERT INTO protected_entry SELECT 6, kind, mc_version, mod_id, 'f', en_us, "
        "content, zh_tw, source, source_name, review_status FROM protected_entry LIMIT 1"
    ),
    "DELETE FROM protected_variant",
    "DELETE FROM protected_entry_log",
    "UPDATE protected_entry_log SET reason='改'",
]


@pytest.mark.parametrize("sql", _OUTSIDE_WRITES)
def test_direct_sql_is_blocked(guarded, sql):
    before = dump(guarded)
    with closing(sqlite3.connect(guarded)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        with pytest.raises(sqlite3.IntegrityError, match="protected_entry_blocked"):
            conn.execute(sql)
        conn.rollback()
    assert dump(guarded) == before


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE translation SET zh_tw='改' WHERE entry_id=6",
        "UPDATE translation SET zh_tw=zh_tw, updated_at='2030-01-01' WHERE entry_id=1",
        (
            "INSERT OR IGNORE INTO entry (kind, mc_version, mod_id, key, en_us) "
            "SELECT kind, mc_version, mod_id, key, en_us FROM entry"
        ),
        "UPDATE meta SET value='6,5,1,3,4,2,0,100' WHERE key='priority'",
        "UPDATE meta SET value='{\"甲包\": 100, \"乙包\": 101}' WHERE key='custom_sources'",
        "INSERT INTO meta VALUES ('note', '1')",
    ],
)
def test_unrelated_writes_still_work(guarded, sql):
    with closing(sqlite3.connect(guarded)) as conn, conn:
        conn.execute(sql)
    assert _status(guarded).problem == ""
    TranslationDB(guarded).close()


def _drop(name, kind="TRIGGER"):
    return lambda conn: conn.execute(f"DROP {kind} {name}")


def _without_triggers(sql):
    """先移除所有保護觸發器再破壞內容，最後原樣裝回，只留下內容不符。"""

    def damage(conn):
        saved = conn.execute(
            "SELECT name, sql FROM sqlite_schema WHERE type='trigger' "
            "AND name LIKE 'protected%'"
        ).fetchall()
        for name, _ in saved:
            conn.execute(f"DROP TRIGGER {name}")
        conn.execute(sql)
        for _, statement in saved:
            conn.execute(statement)

    return damage


_DAMAGE = {
    "rule_trigger": _drop("protected_rule_1"),
    "effective_trigger": _drop("protected_effective_update"),
    "priority_trigger": _drop("protected_priority_update"),
    "changed_trigger": lambda conn: (
        conn.execute("DROP TRIGGER protected_rule_1"),
        conn.execute(
            "CREATE TRIGGER protected_rule_1 BEFORE UPDATE ON translation "
            "WHEN 0 BEGIN SELECT 1; END"
        ),
    ),
    "variant_table": _drop("protected_variant", "TABLE"),
    "list_table": _drop("protected_entry", "TABLE"),
    "only_marker_lost": _without_triggers(
        "DELETE FROM meta WHERE key='entry_protection'"
    ),
    "marker_unreadable": _without_triggers(
        "UPDATE meta SET value='[1]' WHERE key='entry_protection'"
    ),
    "row_lost": _without_triggers("DELETE FROM protected_entry WHERE entry_id=3"),
    "same_count_other_content": _without_triggers(
        "UPDATE protected_entry SET zh_tw='' WHERE entry_id=3"
    ),
    "identity": _without_triggers("UPDATE entry SET key='z' WHERE id=2"),
    "effective": _without_triggers("DELETE FROM effective WHERE entry_id=1"),
    "blank_removed": _without_triggers("DELETE FROM translation WHERE entry_id=2"),
    "variant_content": _without_triggers("UPDATE variant_translation SET zh_tw='改'"),
    "new_variant": _without_triggers(
        "INSERT INTO entry_variant (entry_id, en_us) VALUES (1, 'Y')"
    ),
    "priority_lost": _without_triggers("DELETE FROM meta WHERE key='priority'"),
    "source_renamed": _without_triggers(
        "UPDATE meta SET value='{\"乙包\": 100}' WHERE key='custom_sources'"
    ),
}


@pytest.mark.parametrize("name", _DAMAGE)
def test_damage_blocks_every_writer_but_not_reading(guarded, name):
    with closing(sqlite3.connect(guarded)) as conn, conn:
        _DAMAGE[name](conn)
    before = dump(guarded)

    assert _status(guarded).state == "broken"
    with pytest.raises(DatabaseUnavailableError, match="保護清單異常"):
        TranslationDB(guarded)
    ensure_custom_sources(guarded, ["乙包"])
    assert prune_unused_custom_sources(guarded) == ([], [])
    assert dump(guarded) == before
    db = TranslationDB(guarded, readonly=True)
    assert db.count_entries() == 6
    db.close()


def test_replacing_a_protected_variant_translation_is_blocked(guarded):
    with closing(sqlite3.connect(guarded)) as conn:
        conn.execute("INSERT INTO entry_variant (id,entry_id,en_us) VALUES (2,6,'Z')")
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError, match="protected_entry_blocked"):
            conn.execute(
                "INSERT OR REPLACE INTO variant_translation "
                "(id, variant_id, source, zh_tw) VALUES (1, 2, 0, '新')"
            )


def test_list_changed_during_the_preview_makes_it_stale(guarded, monkeypatch):
    """預覽讀完舊清單後有人更新清單：顯示的新增與移除不能配上可用的預覽碼。"""
    real = ep._recorded

    def recorded(conn):
        monkeypatch.setattr(ep, "_recorded", real)
        result = real(conn)
        assert protect(guarded, [2], "update") == 0
        return result

    monkeypatch.setattr(ep, "_recorded", recorded)
    shown = preview(guarded, [1, 2, 3])
    assert (shown.added, shown.removed) == ((), (4, 5))
    with closing(sqlite3.connect(guarded, isolation_level=None)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(ep.ProtectionError, match="重新預覽"):
            ep.apply(conn, "update", [1, 2, 3], reason="測試", token=shown.token)
        conn.execute("ROLLBACK")


def test_lost_effective_row_is_recalculated_after_disabling(guarded):
    """直接刪掉生效譯文會停止寫入；停用、開啟重算、再啟用就能恢復，不需要備份。"""
    before = dump(guarded)["effective"]
    with closing(sqlite3.connect(guarded)) as conn, conn:
        conn.execute("DELETE FROM effective WHERE entry_id=1")
    assert _status(guarded).state == "broken"
    with pytest.raises(DatabaseUnavailableError, match="保護清單異常"):
        TranslationDB(guarded)
    assert tool.main(["--db", str(guarded), "disable", "--reason", "重算"]) == 0
    TranslationDB(guarded).close()
    assert dump(guarded)["effective"] == before
    assert protect(guarded, [1, 2, 3, 4, 5]) == 0


def test_identity_that_moved_to_another_id_is_reported(guarded):
    """停用後刪除再加回同一條目會換編號；重新啟用前的預覽要列出來。"""
    assert tool.main(["--db", str(guarded), "disable", "--reason", "測試"]) == 0
    with closing(sqlite3.connect(guarded)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "CREATE TEMP TABLE kept AS SELECT kind, mc_version, mod_id, key, en_us "
            "FROM entry WHERE id=3"
        )
        conn.execute("DELETE FROM entry WHERE id=3")
        conn.execute(
            "INSERT INTO entry (id, kind, mc_version, mod_id, key, en_us) "
            "SELECT 50, * FROM kept"
        )
    result = preview(guarded, [1, 2, 3, 4, 5])
    assert result.missing == (3,)


def test_broken_status_shows_the_recorded_and_the_actual_list(guarded, capsys):
    with closing(sqlite3.connect(guarded)) as conn, conn:
        _DAMAGE["row_lost"](conn)
    status = _status(guarded)
    assert (status.count, status.actual_count) == (5, 4)
    assert status.digest != status.actual_digest
    assert tool.main(["--db", str(guarded), "status"]) == 1
    shown = capsys.readouterr().out
    assert "紀錄筆數：5" in shown and "目前清單實際筆數：4" in shown
    with closing(sqlite3.connect(guarded)) as conn, conn:
        _DAMAGE["list_table"](conn)
    assert _status(guarded).actual_count is None
    assert tool.main(["--db", str(guarded), "status"]) == 1
    assert "目前清單實際筆數：無法計算" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["rule_trigger", "changed_trigger"])
def test_update_without_a_list_restores_triggers(guarded, name):
    with closing(sqlite3.connect(guarded)) as conn, conn:
        _DAMAGE[name](conn)
    assert protect(guarded, None, "enable") == 2
    assert protect(guarded, None, "update") == 0
    assert _status(guarded).state == "enabled"
    with closing(sqlite3.connect(guarded)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM protected_entry_log").fetchone() == (
            2,
        )


@pytest.mark.parametrize(
    "name", ["row_lost", "same_count_other_content", "list_table", "variant_table"]
)
def test_incomplete_list_is_never_reused_silently(guarded, name, capsys):
    """清單少了一筆時，沿用剩下的編號等於默默放掉它。"""
    with closing(sqlite3.connect(guarded)) as conn, conn:
        _DAMAGE[name](conn)
    before = dump(guarded)
    assert tool.main(["--db", str(guarded), "preview"]) == 2
    assert "--list" in capsys.readouterr().err
    listed = [1, 2, 3, 4, 5]
    if name == "list_table":  # 內容和最後的紀錄完全相同，可以直接修復
        assert not preview(guarded, listed).unverified
    assert protect(guarded, listed[:4], "update") == 2  # 連同內容一起確認不了
    assert dump(guarded) == before
    assert protect(guarded, listed, "update", "--accept-changed") == 0
    assert (_status(guarded).state, _status(guarded).count) == ("enabled", 5)


@pytest.mark.parametrize("name", ["only_marker_lost", "marker_unreadable"])
def test_lost_marker_is_restored_from_the_change_log(guarded, name):
    with closing(sqlite3.connect(guarded)) as conn, conn:
        _DAMAGE[name](conn)
    assert protect(guarded, None, "update") == 0
    assert (_status(guarded).state, _status(guarded).count) == ("enabled", 5)


def test_changed_content_needs_explicit_acceptance(guarded, capsys):
    with closing(sqlite3.connect(guarded)) as conn, conn:
        _without_triggers("UPDATE variant_translation SET zh_tw='改'")(conn)
    before = dump(guarded)
    assert preview(guarded).changed == (4,)
    assert protect(guarded, None, "update") == 2
    assert "內容和清單記錄的不同" in capsys.readouterr().err
    assert dump(guarded) == before
    assert protect(guarded, None, "update", "--accept-changed") == 0
    assert _status(guarded).state == "enabled"


def test_open_connections_stop_after_the_list_changes(guarded):
    """筆數相同、只換了一個編號，也不能沿用開啟時的清單。"""
    db = TranslationDB(guarded)
    try:
        assert protect(guarded, [1, 2, 3, 4, 6], "update") == 0
        with pytest.raises(DatabaseUnavailableError, match="重新開啟"):
            db.save_manual(5, "新", propagate=False)
        assert not db._conn.in_transaction
    finally:
        db.close()
    reopened = TranslationDB(guarded)
    reopened.save_manual(5, "新", propagate=False)
    with pytest.raises(ProtectedEntryError, match="條目 6 "):
        reopened.save_manual(6, "新", propagate=False)
    reopened.close()


@pytest.mark.parametrize("enabled_later", [True, False])
def test_open_connection_notices_enable_and_lost_trigger(path, enabled_later):
    if not enabled_later:
        assert protect(path, [1]) == 0
    db = TranslationDB(path)
    try:
        if enabled_later:
            assert protect(path, [1]) == 0
        else:
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("DROP TRIGGER protected_rule_1")
        with pytest.raises(DatabaseUnavailableError):
            db.save_manual(6, "新", propagate=False)
        with pytest.raises(DatabaseUnavailableError):  # 再試一次也不會放行
            db.save_manual(6, "新", propagate=False)
    finally:
        db.close()


def test_stale_preview_and_bad_lists_change_nothing(path, capsys):
    stale = preview(path, [1, 6]).token
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE effective SET zh_tw='改過' WHERE entry_id=6")
    before = dump(path)
    listing = path.with_name("ids.txt")

    def enable(text, token):
        listing.write_text(text, encoding="utf-8")
        return tool.main(
            [
                *("--db", str(path), "enable", "--reason", "測試"),
                *("--list", str(listing), "--confirm", token),
            ]
        )

    assert enable("1\n6\n", stale) == 2
    assert "重新預覽" in capsys.readouterr().err
    assert enable("1\n1\n", stale) == 2
    assert "重複" in capsys.readouterr().err
    assert enable("1\nabc\n", stale) == 2
    assert enable("1\n99\n", preview(path, [1, 99]).token) == 2
    assert "沒有 1 個編號" in capsys.readouterr().err
    assert enable("# 空的\n", stale) == 2
    assert dump(path) == before


@pytest.mark.parametrize("action", ["enable", "update", "disable"])
def test_failure_midway_leaves_everything_unchanged(path, monkeypatch, action):
    if action != "enable":
        assert protect(path, [1]) == 0
    before = dump(path)
    monkeypatch.setattr(
        ep,
        "_write_record",
        lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError()),
    )
    if action == "disable":
        code = tool.main(["--db", str(path), "disable", "--reason", "測試"])
    else:
        code = protect(path, [1, 6], action)
    assert code == 2
    assert dump(path) == before
    TranslationDB(path).close()


def test_side_file_must_match_the_list_in_the_database(guarded, capsys):
    side = guarded.with_name(PROTECTED_LIST_NAME)
    side.write_text("5\n4\n3\n2\n1\n", encoding="utf-8")
    TranslationDB(guarded).close()

    side.write_text("1\n2\n3\n4\n6\n", encoding="utf-8")
    before = dump(guarded)
    with pytest.raises(DatabaseUnavailableError, match="檔案多 1 筆、少 1 筆"):
        TranslationDB(guarded)
    ensure_custom_sources(guarded, ["乙包"])
    assert dump(guarded) == before
    assert tool.main(["--db", str(guarded), "status"]) == 1

    side.unlink()  # 檔案不在，保護仍然有效
    db = TranslationDB(guarded)
    with pytest.raises(ProtectedEntryError, match="條目 1 "):
        db.save_manual(1, "新", propagate=False)
    db.close()


def test_disable_keeps_the_record_and_falls_back_to_the_side_file(guarded, capsys):
    assert tool.main(["--db", str(guarded), "disable", "--reason", "換清單"]) == 0
    assert "沒有任何條目受保護" in capsys.readouterr().out
    assert _status(guarded).state == "disabled"
    db = TranslationDB(guarded)
    db.save_manual(1, "新", propagate=False)
    db.close()
    guarded.with_name(PROTECTED_LIST_NAME).write_text("6\n", encoding="utf-8")
    db = TranslationDB(guarded)
    with pytest.raises(ProtectedEntryError, match=PROTECTED_LIST_NAME):
        db.save_manual(6, "新", propagate=False)
    db.close()

    plan = preview(guarded, [1, 6])
    assert (plan.added, plan.removed, plan.changed) == ((6,), (2, 3, 4, 5), (1,))
    guarded.with_name(PROTECTED_LIST_NAME).unlink()
    assert protect(guarded, [1, 6], "enable", "--accept-changed") == 0
    with closing(sqlite3.connect(guarded)) as conn:
        log = conn.execute(
            "SELECT action, reason, count_before, count_after, added, removed "
            "FROM protected_entry_log ORDER BY id"
        ).fetchall()
    assert log == [
        ("enable", "測試", 0, 5, 5, 0),
        ("disable", "換清單", 5, 0, 0, 5),
        ("enable", "測試", 5, 2, 1, 4),
    ]


def test_status_and_preview_do_not_write(guarded, capsys):
    before = guarded.read_bytes()
    assert tool.main(["--db", str(guarded), "status"]) == 0
    assert tool.main(["--db", str(guarded), "preview"]) == 0
    assert guarded.read_bytes() == before
    assert "資料庫內保護中" in capsys.readouterr().out


def test_priority_change_that_only_swaps_the_source_is_refused(path):
    """譯文相同、來源不同也算改變。"""
    db = TranslationDB(path)
    with db._tx() as conn:
        conn.execute("UPDATE translation SET zh_tw='同文' WHERE entry_id=1")
        db._refresh(conn, [1])
    db.close()
    assert protect(path, [1]) == 0
    before = dump(path)
    db = TranslationDB(path)
    with pytest.raises(ProtectedEntryError, match="條目 1 "):
        db.set_priority((SRC_AI, SRC_JAR_TW, SRC_MANUAL))
    assert db.priority == tuple(
        int(code) for code in dict(before["meta"])["priority"].split(",")
    )
    db.close()
    assert dump(path) == before


def test_refreshing_protected_entries_with_the_same_result_is_allowed(guarded):
    db = TranslationDB(guarded)
    with db._tx() as conn:
        db._refresh(conn, range(1, 7))
        db._rebuild_effective(conn)
    db.close()
    assert _status(guarded).problem == ""


def test_opening_does_not_purge_a_protected_original(path):
    """啟動時的例行清理也不能刪掉清單條目的其他原文，否則會開不起來。"""
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executemany(
            "INSERT INTO entry_variant (id, entry_id, en_us) VALUES (?,?,?)",
            [(7, 1, "TEXT A"), (8, 6, "TEXT F")],
        )
    assert protect(path, [1]) == 0
    db = TranslationDB(path)
    assert db._q("SELECT id FROM entry_variant ORDER BY id") == [(1,), (7,)]
    db.close()


def test_registering_and_pruning_sources_respects_the_list(guarded):
    assert ensure_custom_sources(guarded, ["乙包"]) == {"甲包": 100, "乙包": 101}
    assert prune_unused_custom_sources(guarded) == (["乙包"], ["甲包"])
    assert _status(guarded).problem == ""


def test_trigger_ranking_matches_rank_sql():
    """優先序觸發器和程式的 ``rank_sql`` 必須選出同一個來源。"""
    rng = random.Random(20261227)
    codes = [0, 1, 2, 3, 6, 7, 10, 100, 101, 1000]
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE translation (entry_id INTEGER, source INTEGER, zh_tw TEXT, "
        "checker TEXT, review_status TEXT)"
    )
    group = ep._REVIEW_GROUP
    seen = set()
    for _ in range(1500):
        conn.execute("DELETE FROM translation")
        conn.executemany(
            "INSERT INTO translation VALUES (1,?,?,?,?)",
            [
                (
                    code,
                    rng.choice(["甲", "甲", "乙", ""]),
                    rng.choice(["", "", "校"]),
                    rng.choice([None, "unreviewed", "unreviewed", "reviewed"]),
                )
                for code in rng.sample(codes, rng.randint(1, 5))
            ],
        )
        priority = tuple(rng.sample(codes, rng.randint(1, len(codes))))
        expected = conn.execute(
            "SELECT t.source FROM translation t WHERE t.zh_tw<>'' "
            f"ORDER BY {group}, {rank_sql(priority, 't.source')} LIMIT 1"
        ).fetchone()
        actual = conn.execute(
            f"SELECT {ep._choice('?1', 'translation', 'entry_id', '1')}",
            (",".join(map(str, priority)),),
        ).fetchone()[0]
        assert actual == (expected[0] if expected else None), priority
        seen.add(actual)
    assert seen == {None, *codes}
    conn.close()


def test_review_group_matches_the_application(path):
    db = TranslationDB(path)
    assert db._priority_parts()[0] == ep._REVIEW_GROUP
    db.close()


def test_marker_uses_plain_fields(guarded):
    with closing(sqlite3.connect(guarded)) as conn:
        record = json.loads(ep.marker(conn))
    assert set(record) == {"state", "version", "since", "count", "digest"}
