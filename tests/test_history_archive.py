"""歷史封存：任何刪除歷史的路徑都要留下完整紀錄，異常時停止寫入。"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tests.history_archive_support import drop_history_archive, old_database
from tools import history_archive as tool
from translation_tool.translation_db import (
    KIND_LANG,
    ScanItem,
    TranslationDB,
    history_archive,
    schema,
)
from translation_tool.translation_db.schema import DatabaseUnavailableError

VERSION = "1.21.1"
IDENTITY = (KIND_LANG, VERSION, "foo", "a")


def _scan(db, key="a", en="Iron Gear", tw="鐵齒輪"):
    db.ingest(VERSION, [ScanItem(KIND_LANG, "foo", key, en, tw, "")])
    return db._one("SELECT id FROM entry WHERE key=?", (key,))[0]


def _save(db, entry_id, *texts):
    for text in texts:
        db.save_manual(entry_id, text, actor="甲", propagate=False)


def _rows(conn, sql):
    cursor = conn.execute(sql)
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def _history(conn, table="history"):
    return {row["id"]: row for row in _rows(conn, f"SELECT * FROM {table}")}


def _archive(conn, table="history_archive"):
    return _rows(conn, f"SELECT * FROM {table} ORDER BY archive_id")


def _same_event(archived, original):
    """封存列逐欄等於被刪除的歷史列。"""
    expected = {k: v for k, v in original.items() if k != "id"}
    assert {k: archived[k] for k in expected} == expected
    assert archived["history_id"] == original["id"]


@pytest.fixture
def db(tmp_path):
    database = TranslationDB(tmp_path / "a.db")
    yield database
    database.close()


# ---------------------------------------------------------------- 各種刪除路徑


def test_new_database_archives_every_pruned_row(db):
    """連續修改超過五次：近期與封存合起來等於每一次修改，逐欄相同。"""
    entry_id = _scan(db)
    seen = {}
    for number in range(12):
        _save(db, entry_id, f"譯文{number}")
        seen.update(_history(db._conn))
    archived = _archive(db._conn)
    recent = _history(db._conn)
    assert len(seen) == 12 and len(recent) == 5 and len(archived) == 7
    for row in archived:
        _same_event(row, seen[row["history_id"]])
        assert tuple(row[k] for k in ("kind", "mc_version", "mod_id", "key")) == (
            IDENTITY
        )
        assert row["reason"] == "retention" and row["archived_at"]
    assert set(recent) | {row["history_id"] for row in archived} == set(seen)


def test_review_and_pending_rows_stay_in_history(db):
    """最近一次人工審核與尚未對帳的智慧校對不受影響，也不會提早進封存。"""
    entry_id = _scan(db)
    db.review_manual(entry_id, expected_zh_tw="鐵齒輪", propagate=False)
    with db._tx() as conn:
        conn.execute(
            "INSERT INTO history (entry_id, batch, action, note, projection_state) "
            "VALUES (?, 'run', 'smart_review_apply', '', 'pending')",
            (entry_id,),
        )
    _save(db, entry_id, *(f"譯{n}" for n in range(9)))
    actions = [row["action"] for row in _history(db._conn).values()]
    assert actions.count("review") == 1 and actions.count("smart_review_apply") == 1
    assert not {"review", "smart_review_apply"} & {
        row["action"] for row in _archive(db._conn)
    }


def test_deleting_entry_keeps_identity_and_reused_ids_do_not_collide(db):
    """條目刪除後編號被重用、內容也相同：兩次刪除各自留下事件。"""
    originals = []
    for _ in range(2):
        entry_id = _scan(db)
        _save(db, entry_id, "同樣的譯文")
        originals += _history(db._conn).values()
        with db._tx() as conn:
            conn.execute("DELETE FROM entry WHERE id=?", (entry_id,))
        assert db._one("SELECT COUNT(*) FROM history") == (0,)
    archived = _archive(db._conn)
    assert len({row["id"] for row in originals}) == 1  # 編號真的被重用
    assert len(archived) == len(originals) == 2
    for row, original in zip(archived, originals, strict=True):
        _same_event(row, original)
        assert row["reason"] == "entry_deleted" and row["key"] == "a"


def _with_variant(db):
    entry_id = _scan(db)
    _scan(db, en="Iron Cog", tw="鐵嵌齒")
    variant_id = db._one("SELECT id FROM entry_variant WHERE en_us='Iron Cog'")[0]
    db._conn.execute(
        "INSERT INTO variant_history (variant_id, batch, actor, action, source, "
        "old_zh_tw, new_zh_tw) VALUES (?, 'b', '乙', 'manual', 6, '舊', '新')",
        (variant_id,),
    )
    db._conn.commit()
    return entry_id, variant_id


@pytest.mark.parametrize(
    ("table", "reason"),
    [("entry", "entry_deleted"), ("entry_variant", "variant_deleted")],
)
def test_variant_history_keeps_its_original_text(db, table, reason):
    entry_id, variant_id = _with_variant(db)
    (original,) = _history(db._conn, "variant_history").values()
    target = entry_id if table == "entry" else variant_id
    with db._tx() as conn:
        conn.execute(f"DELETE FROM {table} WHERE id=?", (target,))
    (row,) = _archive(db._conn, "variant_history_archive")
    _same_event(row, original)
    assert (row["entry_id"], row["variant_en_us"], row["key"], row["reason"]) == (
        entry_id,
        "Iron Cog",
        "a",
        reason,
    )
    assert db._one("SELECT COUNT(*) FROM variant_history") == (0,)


def test_direct_sql_delete_is_archived_with_unknown_reason(db):
    _save(db, _scan(db), "新")
    db._conn.execute("DELETE FROM history")
    db._conn.commit()
    (row,) = _archive(db._conn)
    assert row["reason"] == "unknown" and row["new_zh_tw"] == "新"


def test_no_leftover_flags_after_deletes(db):
    _save(db, _scan(db), "新")
    with db._tx() as conn:
        conn.execute("DELETE FROM entry")
    keys = {key for (key,) in db._q("SELECT key FROM meta")}
    assert not {"tx_active", history_archive.REASON_FLAG} & keys


# ---------------------------------------------------------------- 失敗與中斷


def test_archive_failure_rolls_back_the_write(db):
    """封存寫不進去：修改與刪除一起回復，歷史一列都不少。"""
    entry_id = _scan(db)
    _save(db, entry_id, *(f"譯{n}" for n in range(5)))
    db._conn.execute(
        "CREATE TEMP TRIGGER fail_archive BEFORE INSERT ON main.history_archive "
        "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )
    before = _history(db._conn), db._q("SELECT * FROM translation")
    with pytest.raises(sqlite3.IntegrityError, match="disk full"):
        _save(db, entry_id, "第六次")
    with pytest.raises(sqlite3.IntegrityError, match="disk full"), db._tx() as conn:
        conn.execute("DELETE FROM entry")
    assert (_history(db._conn), db._q("SELECT * FROM translation")) == before
    assert _archive(db._conn) == []


def test_killed_process_never_loses_rows(tmp_path):
    """在提交前強制結束程序：重新開啟後，刪除與封存都沒有發生。"""
    path = tmp_path / "kill.db"
    db = TranslationDB(path)
    entry_id = _scan(db)
    _save(db, entry_id, *(f"譯{n}" for n in range(5)))
    before = _history(db._conn)
    db.close()
    script = textwrap.dedent(
        """
        import os, sys
        from translation_tool.translation_db import TranslationDB
        db = TranslationDB(sys.argv[1])
        db._conn.execute("PRAGMA cache_size=1")
        with db._tx() as conn:
            conn.execute("DELETE FROM entry")
            assert conn.execute("SELECT COUNT(*) FROM history_archive").fetchone()[0]
            print("deleted", flush=True)
            os._exit(9)
        """
    )
    done = subprocess.run(
        [sys.executable, "-c", script, str(path)],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 9 and "deleted" in done.stdout, done.stderr
    reopened = TranslationDB(path)
    assert _history(reopened._conn) == before and _archive(reopened._conn) == []
    reopened.close()


# ---------------------------------------------------------------- 合併與清理


def _merge_pair(db):
    """同一份指南的新舊路徑兩筆條目，各有歷史與原文變動紀錄。"""
    aliases = ("lang/foo/_en_us/a.txt#0", "lang/foo/a.txt#0")
    with db._tx() as conn:
        for key in aliases:
            entry_id = conn.execute(
                "INSERT INTO entry (kind, mc_version, mod_id, key, en_us) "
                "VALUES ('guide', ?, 'foo', ?, 'Iron Gear')",
                (VERSION, key),
            ).lastrowid
            conn.execute(
                "INSERT INTO src_change (kind, mc_version, mod_id, key, old_en, new_en) "
                "VALUES ('guide', ?, 'foo', ?, 'Iron Gear', 'Iron Cog')",
                (VERSION, key),
            )
            db._refresh(conn, [entry_id])
    for (entry_id,) in db._q("SELECT id FROM entry"):
        _save(db, entry_id, "鐵齒輪")


def test_merge_and_revert_keep_history_and_source_changes_traceable(db):
    """合併時被刪的條目：歷史留在封存，原文變動併入保留條目，還原後回到原條目。"""
    _merge_pair(db)
    changes = db._q("SELECT key, old_en, new_en FROM src_change ORDER BY key")
    history = _history(db._conn)
    owners = dict(db._q("SELECT id, key FROM entry"))
    plan = db.preview_duplicate_cleanup(VERSION)
    assert len(plan.valid_groups) == 1 and len(changes) == 2
    result = db.apply_duplicate_cleanup(VERSION, plan.token)

    ((survivor_key,),) = db._q("SELECT key FROM entry")
    (archived,) = _archive(db._conn)
    _same_event(archived, history[archived["history_id"]])
    assert archived["key"] == owners[archived["entry_id"]] != survivor_key
    assert db._q("SELECT key, old_en, new_en FROM src_change") == [
        (survivor_key, "Iron Gear", "Iron Cog")
    ]
    ((payload,),) = db._q("SELECT payload FROM duplicate_merge_batch")
    assert archived["key"] in payload

    db.revert_duplicate_cleanup(result.batch_id)
    assert db._q("SELECT key, old_en, new_en FROM src_change ORDER BY key") == changes
    by_key = {
        (owners[row["entry_id"]], row["new_zh_tw"], row["at"])
        for row in history.values()
    }
    assert by_key == set(
        db._q(
            "SELECT e.key, h.new_zh_tw, h.at FROM history h "
            "JOIN entry e ON e.id=h.entry_id"
        )
    )
    # 還原也會刪除保留條目的歷史，同樣是獨立事件
    assert len(_archive(db._conn)) > 1


def test_merge_with_long_history_can_still_be_reverted(db):
    """合併後的歷史超過保留筆數：多出的列進封存，還原不會誤判成條目已被改動。"""
    _merge_pair(db)
    for (entry_id,) in db._q("SELECT id FROM entry"):
        _save(db, entry_id, "甲", "乙", "丙", "鐵齒輪")
    before = db._q("SELECT id, new_zh_tw, at FROM history ORDER BY id")
    plan = db.preview_duplicate_cleanup(VERSION)
    batch_id = db.apply_duplicate_cleanup(VERSION, plan.token).batch_id
    assert db._one("SELECT COUNT(*) FROM history") == (5,)
    result = db.revert_duplicate_cleanup(batch_id)
    assert result.complete and not result.conflicts
    assert db._q("SELECT id, new_zh_tw, at FROM history ORDER BY id") == before


# ---------------------------------------------------------------- 啟用與狀態


def _legacy(tmp_path, name="legacy.db"):
    """已有歷史、還沒有封存的 v20 資料庫。"""
    path = tmp_path / name
    db = TranslationDB(path)
    _save(db, _scan(db), *(f"譯{n}" for n in range(5)))
    drop_history_archive(db._conn)
    db._conn.commit()
    db.close()
    return path


def _state(path):
    conn = schema.connect(path, readonly=True)
    try:
        return history_archive.status(conn)
    finally:
        conn.close()


def _edit(path, *statements):
    conn = sqlite3.connect(path)
    for sql in statements:
        conn.execute(sql)
    conn.commit()
    conn.close()


def test_existing_database_is_not_enabled_automatically(tmp_path):
    path = _legacy(tmp_path)
    db = TranslationDB(path)
    _save(db, 1, "第六次")
    assert db._one("SELECT COUNT(*) FROM history") == (5,)
    db.close()
    assert _state(path).state == history_archive.STATE_NEVER


def test_tool_enable_disable_cycle_keeps_content_and_records_gap(tmp_path, capsys):
    path = _legacy(tmp_path)
    assert tool.main(["--db", str(path), "enable"]) == 0
    assert len(list(tmp_path.glob("legacy.db.pre-history-archive-enable-*.bak"))) == 1
    db = TranslationDB(path)
    _save(db, 1, "第六次")
    db.close()
    assert tool.main(["--db", str(path), "disable"]) == 0
    db = TranslationDB(path)
    _save(db, 1, "第七次")
    assert [row["new_zh_tw"] for row in _archive(db._conn)] == ["譯0"]
    db.close()
    assert _state(path).state == history_archive.STATE_DISABLED
    assert tool.main(["--db", str(path), "enable"]) == 0
    current = _state(path)
    assert current.state == history_archive.STATE_ENABLED
    assert [gap["reason"] for gap in current.gaps] == ["停用期間"]
    assert all(gap["from"] and gap["to"] for gap in current.gaps)
    capsys.readouterr()
    assert tool.main(["--db", str(path), "check"]) == 0
    out = capsys.readouterr().out
    assert "狀態：啟用中" in out and "history_archive：1 筆" in out


BREAKAGES = {
    "觸發器遺失": ("DROP TRIGGER history_archive_entry",),
    "觸發器被改": (
        "DROP TRIGGER history_archive_row",
        (
            "CREATE TRIGGER history_archive_row BEFORE DELETE ON history "
            "BEGIN SELECT 1; END"
        ),
    ),
    "紀錄遺失": ("DELETE FROM meta WHERE key='history_archive'",),
    "紀錄損壞": ("UPDATE meta SET value='x' WHERE key='history_archive'",),
    "停用後仍有觸發器": (
        """UPDATE meta SET value='{"state": "disabled"}' WHERE key='history_archive'""",
    ),
}
LOSSES = {
    "資料表遺失": ("DROP TABLE variant_history_archive",),
    "欄位遺失": (
        "DROP TRIGGER history_archive_row",
        "ALTER TABLE history_archive DROP COLUMN note",
    ),
}


@pytest.mark.parametrize("name", [*BREAKAGES, *LOSSES])
def test_broken_archive_blocks_writable_open_but_not_reading(tmp_path, name):
    path = tmp_path / "broken.db"
    db = TranslationDB(path)
    _save(db, _scan(db), "新")
    db.close()
    _edit(path, *{**BREAKAGES, **LOSSES}[name])
    before = path.read_bytes()
    with pytest.raises(DatabaseUnavailableError, match="歷史封存異常"):
        TranslationDB(path)
    readonly = TranslationDB(path, readonly=True)
    assert len(readonly.entry_detail(1).history) == 1
    readonly.close()
    assert _state(path).state == history_archive.STATE_BROKEN
    assert path.read_bytes() == before


@pytest.mark.parametrize("name", BREAKAGES)
def test_repair_restores_triggers_and_marks_possible_gap(tmp_path, name):
    path = tmp_path / "broken.db"
    db = TranslationDB(path)
    _save(db, _scan(db), *(f"譯{n}" for n in range(6)))
    db.close()
    _edit(path, *BREAKAGES[name])
    assert tool.main(["--db", str(path), "enable"]) == 2  # 異常時要明確用 repair
    assert tool.main(["--db", str(path), "repair"]) == 0
    current = _state(path)
    assert current.state == history_archive.STATE_ENABLED and current.gaps
    reopened = TranslationDB(path)
    _save(reopened, 1, "再改")
    assert len(_archive(reopened._conn)) == 2
    reopened.close()


@pytest.mark.parametrize("name", LOSSES)
def test_lost_archive_content_is_never_silently_recreated(tmp_path, name):
    path = tmp_path / "lost.db"
    TranslationDB(path).close()
    _edit(path, *LOSSES[name])
    before = path.read_bytes()
    assert tool.main(["--db", str(path), "repair"]) == 2
    assert path.read_bytes() == before
    # 明確放棄遺失的內容：停用後重新啟用，並留下缺漏紀錄
    assert tool.main(["--db", str(path), "disable"]) == 0
    assert tool.main(["--db", str(path), "enable"]) == 0
    assert any("已遺失" in gap["reason"] for gap in _state(path).gaps)
    TranslationDB(path).close()


@pytest.mark.parametrize("column", ["archived_at", "reason"])
def test_lost_archive_metadata_can_only_be_restored_from_backup(
    tmp_path, capsys, column
):
    path = tmp_path / "head.db"
    TranslationDB(path).close()
    _edit(
        path,
        "DROP TRIGGER history_archive_row",
        f"ALTER TABLE history_archive DROP COLUMN {column}",
    )
    assert tool.main(["--db", str(path), "disable"]) == 0
    before = path.read_bytes()
    assert tool.main(["--db", str(path), "enable"]) == 2
    assert f"欄位 history_archive.{column}" in capsys.readouterr().err
    assert path.read_bytes() == before


@pytest.mark.parametrize("gaps", ['"x"', "[1]", '{"a": 1}'])
def test_malformed_gap_record_is_reported_as_broken(tmp_path, gaps):
    path = tmp_path / "gaps.db"
    TranslationDB(path).close()
    _edit(
        path,
        "UPDATE meta SET value=json_set(value, '$.gaps', json('" + gaps + "')) "
        "WHERE key='history_archive'",
    )
    assert _state(path).state == history_archive.STATE_BROKEN
    assert tool.main(["--db", str(path), "status"]) in (0, 1)
    assert tool.main(["--db", str(path), "repair"]) in (0, 2)
    if _state(path).state == history_archive.STATE_BROKEN:
        with pytest.raises(DatabaseUnavailableError, match="歷史封存異常"):
            TranslationDB(path)


@pytest.mark.parametrize(
    "damage",
    [
        "DROP TRIGGER history_archive_row",
        "DELETE FROM meta WHERE key='history_archive'",
        "UPDATE meta SET value='x' WHERE key='history_archive'",
    ],
)
def test_open_connection_notices_archive_broken_by_another_program(db, damage):
    entry_id = _scan(db)
    _save(db, entry_id, *(f"譯{n}" for n in range(5)))
    _edit(db.path, damage)
    before = _history(db._conn)
    with pytest.raises(DatabaseUnavailableError, match="歷史封存異常"):
        _save(db, entry_id, "第六次")
    assert _history(db._conn) == before


def test_failed_enable_leaves_database_unchanged(tmp_path, monkeypatch):
    path = _legacy(tmp_path)
    before = path.read_bytes()

    def fail(*_args):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(history_archive, "_write_record", fail)
    assert tool.main(["--db", str(path), "enable"]) == 2
    monkeypatch.undo()
    assert _state(path).state == history_archive.STATE_NEVER
    assert path.read_bytes() == before


# ---------------------------------------------------------------- 結構與升級


@pytest.mark.parametrize("version", [1, 8, 19])
def test_real_old_database_upgrades_without_enabling(tmp_path, version):
    path = old_database(tmp_path / f"v{version}.db", version)
    readonly = TranslationDB(path, readonly=True)
    before = readonly._q("SELECT id, new_zh_tw FROM history ORDER BY id")
    readonly.close()
    db = TranslationDB(path)
    assert db._one("SELECT value FROM meta WHERE key='schema_version'") == ("20",)
    assert db._q("SELECT id, new_zh_tw FROM history ORDER BY id") == before[-5:]
    assert db._one("SELECT zh_tw FROM effective WHERE entry_id=1") == ("鐵齒輪6",)
    assert history_archive.status(db._conn).state == history_archive.STATE_NEVER
    db.close()
    # 升級途中清掉的舊歷史不在封存內，但升級前的備份仍有完整內容
    first = min(tmp_path.glob("*.bak"), key=lambda p: int(p.name.split("-")[-1][:-4]))
    conn = sqlite3.connect(first)
    assert conn.execute("SELECT id, new_zh_tw FROM history ORDER BY id").fetchall() == (
        before
    )
    conn.close()
    assert tool.main(["--db", str(path), "enable"]) == 0
    TranslationDB(path).close()


def test_archive_covers_every_history_column(db):
    """歷史表日後加欄位而封存沒有跟上時，這裡會失敗。"""
    for table, source in (
        ("history_archive", "history"),
        ("variant_history_archive", "variant_history"),
    ):
        columns = {row[1] for row in db._q(f"PRAGMA table_info({source})")} - {"id"}
        assert columns <= {row[1] for row in db._q(f"PRAGMA table_info({table})")}


@pytest.mark.parametrize("rebuild", [False, True])
def test_schema_change_of_history_carries_archive_along(tmp_path, monkeypatch, rebuild):
    """升級加欄位或重建 history 之後，封存跟著更新並繼續運作。"""
    path = tmp_path / "next.db"
    db = TranslationDB(path)
    _save(db, _scan(db), *(f"譯{n}" for n in range(6)))
    db.close()

    def migrate(conn, _version):
        if rebuild:
            history_archive.suspend(conn)
            sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE name='history'"
            ).fetchone()[0]
            conn.execute(sql.replace("history", "history_new", 1))
            conn.execute("INSERT INTO history_new SELECT * FROM history")
            conn.execute("DROP TABLE history")
            conn.execute("ALTER TABLE history_new RENAME TO history")
        conn.execute("ALTER TABLE history ADD COLUMN extra TEXT")

    monkeypatch.setattr(schema, "SCHEMA_VERSION", 21)
    monkeypatch.setattr(schema, "_migrate_to", migrate)
    reopened = TranslationDB(path)
    assert history_archive.status(reopened._conn).state == history_archive.STATE_ENABLED
    reopened._conn.execute("UPDATE history SET extra='x'")
    reopened._conn.commit()
    _save(reopened, 1, "再改")
    assert [row["extra"] for row in _archive(reopened._conn)] == [None, "x"]
    reopened.close()


def test_identity_lookup_uses_the_index(db):
    for table in ("history_archive", "variant_history_archive"):
        plan = db._q(
            f"EXPLAIN QUERY PLAN SELECT * FROM {table} WHERE mod_id=? AND key=? "
            "AND mc_version=? AND kind=? ORDER BY archive_id DESC LIMIT 50",
            ("foo", "a", VERSION, KIND_LANG),
        )
        text = " ".join(str(row[-1]) for row in plan)
        assert f"idx_{table}_identity" in text and "TEMP B-TREE" not in text


# ---------------------------------------------------------------- 開啟與未開啟一致


def _content(db):
    skip = {"history_archive", "variant_history_archive"}
    tables = [
        name
        for (name,) in db._q(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE "
            "'sqlite_%' ORDER BY name"
        )
        if name not in skip
    ]
    clock = {"at", "created_at", "updated_at", "upd", "last_at", "batch"}
    clock |= {"detected_at", "first_seen", "last_seen"}
    content = {}
    for table in tables:
        rows = _rows(db._conn, f"SELECT * FROM {table}")
        for row in rows:
            # 優先序紀錄的時間存在 JSON 裡；不排除的話兩份資料庫跨過一秒就不同
            if table == "meta" and row["key"] == "priority_log":
                log = json.loads(row["value"])
                row["value"] = [{k: v for k, v in e.items() if k != "at"} for e in log]
        content[table] = sorted(
            json.dumps({k: v for k, v in row.items() if k not in clock}, default=str)
            for row in rows
            if row.get("key") != "history_archive"
        )
    return content


def test_archive_does_not_change_any_other_result(tmp_path):
    results = []
    for enabled in (True, False):
        path = tmp_path / f"{enabled}.db"
        db = TranslationDB(path)
        if not enabled:
            drop_history_archive(db._conn)
            db._conn.commit()
        entry_id, _variant = _with_variant(db)
        other = _scan(db, key="b")
        _save(db, entry_id, *(f"譯{n}" for n in range(8)))
        db.review_manual(entry_id, expected_zh_tw="譯7", propagate=False)
        with db._tx() as conn:
            conn.execute("DELETE FROM entry WHERE id=?", (other,))
        results.append(_content(db))
        db.close()
    assert results[0] == results[1]
