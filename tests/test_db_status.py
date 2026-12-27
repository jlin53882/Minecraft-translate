"""設定頁的資料庫狀態：只讀取，讀不到時不能顯示成正常或未啟用。"""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing

import pytest

from tests.entry_protection_support import dump, protect
from tools import history_archive as archive_tool
from translation_tool.translation_db import KIND_LANG, ScanItem, TranslationDB
from translation_tool.translation_db.db_status import (
    latest_backup,
    quick_write_problem,
    read_status,
    signature,
)
from translation_tool.translation_db.schema import DEFAULT_PRIORITY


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


@pytest.mark.parametrize("line", ["x", str(2**63), "9" * 5000])
def test_unusable_side_list_is_refused_the_same_way_everywhere(path, line):
    path.with_name("protected_entries.txt").write_text(line, encoding="utf-8")
    status = read_status(path)
    assert status.protection == "blocked" and "第 1 行" in status.protection_problem
    with pytest.raises(ValueError, match="第 1 行"):
        TranslationDB(path)
    conn = sqlite3.connect(path)
    assert "第 1 行" in quick_write_problem(conn, path)
    conn.close()


def test_quick_check_finds_broken_structure(path):
    conn = sqlite3.connect(path)
    assert quick_write_problem(conn, path) == ""
    conn.execute(
        "INSERT INTO meta(key,value) VALUES('history_archive','broken') "
        "ON CONFLICT(key) DO UPDATE SET value='broken'"
    )
    assert "歷史封存異常" in quick_write_problem(conn, path)
    conn.close()
