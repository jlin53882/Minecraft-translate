"""設定頁的資料庫狀態：只讀取，讀不到時不能顯示成正常或未啟用。"""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import closing

import pytest

from app.services_impl import moddb_service
from app.views.merge.merge_db_options import MergeDbOptions
from app.views.moddb import lm_db_options
from app.views.moddb.lm_db_options import LmDbOptions
from tests.entry_protection_support import dump, protect, without_triggers
from tools import history_archive as archive_tool
from translation_tool.core.lang_merge_db import open_merge_db_fill
from translation_tool.core.lm_translator_db import open_directory_db
from translation_tool.translation_db import KIND_LANG, ScanItem, TranslationDB
from translation_tool.translation_db.db_status import (
    latest_backup,
    quick_limits,
    read_status,
    signature,
)
from translation_tool.translation_db.resolver import WriteBackBuffer, WriteBackItem
from translation_tool.translation_db.schema import (
    DEFAULT_PRIORITY,
    DatabaseUnavailableError,
)
from translation_tool.translation_db.settings import (
    DbSettings,
    read_stored_priority,
)


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "s.db"
    db = TranslationDB(path)
    db.ingest(
        "1.21.1",
        [
            ScanItem(KIND_LANG, "foo", "a", "Gear", "齒輪"),
            ScanItem(KIND_LANG, "foo", "b", "Axe", ""),
        ],
    )
    db.close()
    return path


def _execute(path, sql):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(sql)


def _names(path):
    return {item.name for item in path.parent.iterdir()}


def test_plain_database_is_read_without_changes(path):
    before, names = dump(path), _names(path)
    status = read_status(path)
    assert (status.entries, status.translated) == (2, 1)
    assert (status.protection, status.archive) == ("off", "enabled")
    assert status.priority.codes == DEFAULT_PRIORITY
    assert status.schema_version and not status.problem and status.backup is None
    assert dump(path) == before
    assert _names(path) - names <= {"s.db-wal", "s.db-shm"}


def test_missing_database_is_not_created(tmp_path):
    status = read_status(tmp_path / "none.db")
    assert not status.exists and status.protection == "unknown"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("content", [b"", b"not a database" * 100])
def test_unreadable_file_is_unknown(tmp_path, content):
    path = tmp_path / "bad.db"
    path.write_bytes(content)
    status = read_status(path)
    assert status.problem and status.protection == "unknown"
    assert (status.archive, status.entries) == ("", None)
    assert path.read_bytes() == content


def test_failed_connection_is_unknown(path, monkeypatch):
    from translation_tool.translation_db import db_status

    def refuse(*_args, **_kwargs):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(db_status, "connect", refuse)
    status = read_status(path)
    assert "unable to open" in status.problem and status.protection == "unknown"


def test_side_list_is_file_protection(path):
    listing = path.with_name("protected_entries.txt")
    listing.write_text("1\n", encoding="utf-8")
    status = read_status(path)
    assert (status.protection, status.protected) == ("file", 1)
    listing.write_text("一\n", encoding="utf-8")
    status = read_status(path)
    assert (
        status.protection == "blocked" and "不是條目編號" in status.protection_problem
    )


def test_database_protection_and_its_damage(path):
    assert protect(path, [1]) == 0
    status = read_status(path)
    assert (status.protection, status.protected) == ("database", 1)
    assert status.backup is not None and "pre-protection-enable" in status.backup[0]

    listing = path.with_name("protected_entries.txt")
    listing.write_text("2\n", encoding="utf-8")
    assert read_status(path).protection == "blocked"
    listing.write_text("二\n", encoding="utf-8")
    assert read_status(path).protection == "blocked"
    listing.unlink()

    _execute(path, "DROP TRIGGER protected_rule_1")
    status = read_status(path)
    assert status.protection == "blocked" and "觸發器" in status.protection_problem


def test_archive_and_priority_problems_are_reported(path):
    assert archive_tool.main(["--db", str(path), "enable"]) == 0
    assert read_status(path).archive == "enabled"
    _execute(path, "DROP TABLE history_archive")
    _execute(path, "DELETE FROM meta WHERE key='priority'")
    status = read_status(path)
    assert status.archive == "broken" and status.archive_problem
    assert status.priority.exists and status.priority.problem


def test_only_backups_made_by_the_program_are_trusted(path):
    now = time.time_ns()
    foreign = path.with_name("foreign.sqlite")
    _execute(foreign, "CREATE TABLE note (id INTEGER)")
    for name, content in (
        (f"s.db.pre-schema-v20-{now - 10**9}.bak", path.read_bytes()),
        (f"s.db.pre-schema-v20-{now}.bak", b"broken"),
        (f"other.db.pre-schema-v20-{now}.bak", path.read_bytes()),
        ("s.db.bak", path.read_bytes()),
        ("s copy.db", path.read_bytes()),
        (f"s.db.manual-{now}.bak", path.read_bytes()),
        (f"s.db.pre-protection-enable-{now}.bak", b"SQLite format 3\x00"),
        (f"s.db.pre-history-archive-enable-{now}.bak", foreign.read_bytes()),
        (f"s.db.pre-history-archive-prune-{now}.bak", path.read_bytes()),
        (f"s.db.pre-protection-repair-{now}.bak", path.read_bytes()),
    ):
        path.with_name(name).write_bytes(content)
    name, created = latest_backup(path)
    assert name.endswith(f"-{now - 10**9}.bak")
    assert abs(created.timestamp() - (now / 1e9 - 1)) < 1


def test_signature_follows_the_database_and_the_side_list(path):
    first = signature(path)
    assert signature(path) == first
    path.with_name("protected_entries.txt").write_text("1", encoding="utf-8")
    assert signature(path) != first


def test_replaced_database_is_not_served_from_the_source_cache(path, tmp_path):
    """同一路徑換成時間與大小都相同的檔案時，來源優先序不能沿用舊檔的。"""
    other = tmp_path / "other.db"
    other.write_bytes(path.read_bytes())
    _execute(other, "UPDATE meta SET value='1,1' WHERE key='priority'")
    for _ in range(2):  # 第一次唯讀查詢會留下空的 WAL，第二次的結果才會一直沿用
        assert not read_stored_priority(path).problem
    stat = path.stat()
    assert other.stat().st_size == stat.st_size
    os.utime(other, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    os.replace(other, path)
    assert read_stored_priority(path).problem


@pytest.mark.parametrize("line", ["x", str(2**63), "9" * 5000])
def test_unusable_side_list_is_refused_the_same_way_everywhere(path, line):
    path.with_name("protected_entries.txt").write_text(line, encoding="utf-8")
    status = read_status(path)
    assert status.protection == "blocked" and "第 1 行" in status.protection_problem
    with pytest.raises(ValueError, match="第 1 行"):
        TranslationDB(path)
    conn = sqlite3.connect(path)
    assert "第 1 行" in quick_limits(conn, path)[1]
    conn.close()


def test_quick_check_finds_broken_structure(path):
    conn = sqlite3.connect(path)
    assert quick_limits(conn, path)[1] == ""
    conn.execute(
        "INSERT INTO meta(key,value) VALUES('history_archive','broken') "
        "ON CONFLICT(key) DO UPDATE SET value='broken'"
    )
    assert "歷史封存異常" in quick_limits(conn, path)[1]
    conn.close()


def test_every_backup_action_is_recognised(path):
    now = time.time_ns()
    actions = [
        *(f"history-archive-{name}" for name in ("enable", "disable", "repair")),
        *(f"protection-{name}" for name in ("enable", "update", "disable")),
    ]
    for offset, action in enumerate(actions):
        name = f"s.db.pre-{action}-{now + offset}.bak"
        path.with_name(name).write_bytes(path.read_bytes())
        assert latest_backup(path)[0] == name


def test_replaced_file_with_the_same_time_and_size_is_a_change(path):
    first, stat = signature(path), path.stat()
    copy = path.with_name("copy.db")
    copy.write_bytes(path.read_bytes())
    os.utime(copy, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    os.replace(copy, path)
    assert path.stat().st_size == stat.st_size
    assert path.stat().st_mtime_ns == stat.st_mtime_ns
    assert signature(path) != first


def test_reading_the_status_does_not_count_as_a_change(path):
    first = signature(path)
    read_status(path)
    assert signature(path) == first


@pytest.mark.parametrize(
    ("value", "refused"),
    [
        ("1,1", True),
        ("6,x,1", True),
        ("", True),
        (None, True),
        ("999", False),  # 沒有登錄名稱的自訂代碼仍然有效
        ("100,1,101,0,102", False),
    ],
)
def test_quick_check_and_writing_agree_on_the_priority(path, value, refused):
    if value is None:
        _execute(path, "DELETE FROM meta WHERE key='priority'")
    else:
        _execute(path, f"UPDATE meta SET value='{value}' WHERE key='priority'")
    before = dump(path)
    status = read_status(path)
    with closing(sqlite3.connect(path)) as conn:
        open_problem, problem = quick_limits(conn, path)
    assert open_problem == ""  # 要能開啟才能修復
    assert bool(problem) is refused and status.write_problem == problem
    assert dump(path) == before  # 顯示狀態不改寫優先序

    with closing(TranslationDB(path)) as db:
        entry = db.list_entries("1.21.1")[0][0]
        if refused:
            with pytest.raises(DatabaseUnavailableError, match="重新套用"):
                db.save_manual(entry.id, "新譯文")
            db.set_priority(DEFAULT_PRIORITY)  # 設定頁的修復途徑
        db.save_manual(entry.id, "新譯文")
    with closing(sqlite3.connect(path)) as conn:
        assert quick_limits(conn, path)[1] == ""
        stored = conn.execute("SELECT value FROM meta WHERE key='priority'").fetchone()
    if not refused:
        assert stored[0].startswith(value)


def test_new_database_can_still_be_initialised(tmp_path):
    path = tmp_path / "new.db"
    TranslationDB(path).close()
    _execute(path, "DELETE FROM meta WHERE key='priority'")
    with closing(sqlite3.connect(path)) as conn:
        assert quick_limits(conn, path)[1] == ""
    assert read_status(path).write_problem == ""
    with closing(TranslationDB(path)) as db:
        db.ingest("1.21.1", [ScanItem(KIND_LANG, "foo", "a", "Gear", "齒輪")])


def _damage_protection(path):
    path.with_name("protected_entries.txt").write_text("x", encoding="utf-8")


def _damage_priority_of_a_protected_database(path):
    assert protect(path, [1]) == 0
    with closing(sqlite3.connect(path)) as conn, conn:
        without_triggers("DELETE FROM meta WHERE key='priority'")(conn)


def _damage_priority(path):
    _execute(path, "UPDATE meta SET value='1,1' WHERE key='priority'")


@pytest.mark.parametrize("damage", [_damage_protection, _damage_priority])
def test_merge_only_reads_so_a_write_problem_does_not_stop_it(
    path, damage, monkeypatch
):
    damage(path)
    settings = DbSettings(path=str(path), merge_enabled=True, version="1.21.1")
    options = MergeDbOptions(lambda: None, settings=settings)
    snapshot = options.snapshot_for_run(settings)
    assert snapshot.blocking_warning == "" and snapshot.version == "1.21.1"
    assert "不能用" not in options.info.value
    fill = open_merge_db_fill(settings_snapshot=snapshot.database_settings)
    assert fill is not None
    fill.close()


def test_merge_is_blocked_when_the_structure_is_damaged(path):
    _execute(path, "DROP TABLE translation")
    settings = DbSettings(path=str(path), merge_enabled=True, version="1.21.1")
    options = MergeDbOptions(lambda: None, settings=settings)
    assert "資料庫不能用" in options.snapshot_for_run(settings).blocking_warning


@pytest.mark.parametrize(
    ("damage", "write_back", "stops"),
    [
        (_damage_priority, True, False),
        (_damage_priority, False, False),
        (_damage_priority_of_a_protected_database, True, True),
        (_damage_priority_of_a_protected_database, False, True),
        (_damage_protection, True, True),
        (_damage_protection, False, True),  # 關閉寫回仍以可寫方式開啟
    ],
)
def test_translation_warning_matches_what_happens(
    path, tmp_path, monkeypatch, damage, write_back, stops
):
    """``stops``：開啟資料庫就停止。只是不能寫入時，到寫回譯文才停止。"""
    damage(path)
    settings = DbSettings(path=str(path), version="1.21.1", write_back=write_back)
    monkeypatch.setattr(
        lm_db_options.moddb_service, "load_db_settings", lambda: settings
    )
    options = LmDbOptions(lambda: None)
    snapshot = options.snapshot_for_run(settings)
    assert ("執行時會停止" in snapshot.warning) is stops
    assert ("寫回譯文時會停止" in snapshot.warning) is (write_back and not stops)
    if not write_back:
        assert ("仍可查詢" in options.info.value) is not stops

    def run():
        context = open_directory_db(
            tmp_path, settings_snapshot=snapshot.database_settings
        )
        with closing(context.db) as db:
            assert db.versions() == ["1.21.1"]
            buffer = WriteBackBuffer(db, "1.21.1", tmp_path)
            buffer.flush()  # 沒有待寫回的譯文時不會停止
            buffer._pending.append(WriteBackItem(KIND_LANG, "foo", "b", "Axe", "斧"))
            with pytest.raises(DatabaseUnavailableError, match="重新套用"):
                buffer.flush()

    if stops:
        with pytest.raises(DatabaseUnavailableError):
            run()
    else:
        run()


def test_dashboard_shows_counts_and_the_write_problem(path, monkeypatch):
    _damage_priority(path)
    info = moddb_service.summarize_database(DbSettings(path=str(path)))
    assert info["entries"] == 2 and "problem" not in info
    assert "重複" in info["write_problem"] and info["open_problem"] == ""
