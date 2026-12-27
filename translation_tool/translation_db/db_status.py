"""設定頁顯示用的資料庫狀態：全程唯讀，不初始化、不升級，也不登錄來源。"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from translation_tool.translation_db import (
    entry_protection,
    history_archive,
    protected_entries,
    source_priority,
)
from translation_tool.translation_db.schema import (
    DB_VALID,
    connect,
    inspect_database,
)

PROTECTION_OFF = "off"
PROTECTION_FILE = "file"
PROTECTION_DATABASE = "database"
PROTECTION_BLOCKED = "blocked"  # 異常，可寫開啟會被拒絕
PROTECTION_UNKNOWN = "unknown"  # 讀不到資料庫，不能當成未啟用

_SQLITE_HEADER = b"SQLite format 3\x00"


@dataclass(frozen=True)
class DatabaseStatus:
    """一次查詢的結果；讀不到的項目維持 ``None`` 或「無法判定」。"""

    path: Path
    exists: bool = True
    problem: str = ""  # 讀不到資料庫的原因
    schema_version: str = ""
    entries: int | None = None
    translated: int | None = None
    archive: str = ""  # history_archive.STATE_*；空字串為無法判定
    archive_problem: str = ""
    protection: str = PROTECTION_UNKNOWN
    protection_problem: str = ""
    protected: int | None = None
    priority: source_priority.StoredPriority = field(
        default_factory=lambda: source_priority.StoredPriority(exists=False)
    )
    backup: tuple[str, datetime] | None = None


def signature(path: Path) -> tuple:
    """會影響查詢結果的檔案；沒有變動就不必重新查詢。"""
    result = []
    for name in (path.name, f"{path.name}-wal", protected_entries.PROTECTED_LIST_NAME):
        try:
            stat = path.with_name(name).stat()
            result.append((stat.st_mtime_ns, stat.st_size))
        except OSError:
            result.append(None)
    return (path, *result)


def read_status(path: Path) -> DatabaseStatus:
    """讀取狀態。清單會完整核對，大型資料庫需要數秒，不要在介面執行緒呼叫。"""
    if not path.is_file():
        return DatabaseStatus(path, exists=False)
    backup = latest_backup(path)
    check = inspect_database(path)
    if check.kind != DB_VALID:
        reason = check.reason or "不是可以使用的 Mod 翻譯資料庫"
        return DatabaseStatus(path, problem=reason, backup=backup)
    try:
        conn = connect(path, readonly=True)
        try:
            conn.execute("BEGIN")  # 所有項目讀同一個時間點
            return _read(conn, path, backup)
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        return DatabaseStatus(path, problem=f"讀取失敗：{exc}", backup=backup)


def _read(
    conn: sqlite3.Connection, path: Path, backup: tuple[str, datetime] | None
) -> DatabaseStatus:
    def one(sql: str):
        row = conn.execute(sql).fetchone()
        return row[0] if row else None

    archive = history_archive.status(conn)
    protection, problem, protected = _protection(conn, path)
    return DatabaseStatus(
        path,
        schema_version=str(
            one("SELECT value FROM meta WHERE key='schema_version'") or ""
        ),
        entries=one("SELECT COUNT(*) FROM entry"),
        translated=one("SELECT COUNT(*) FROM effective"),
        archive=archive.state,
        archive_problem=archive.problem,
        protection=protection,
        protection_problem=problem,
        protected=protected,
        priority=source_priority.read(conn),
        backup=backup,
    )


def _protection(conn: sqlite3.Connection, path: Path) -> tuple[str, str, int | None]:
    """``(狀態, 問題, 條目數)``；和可寫開啟使用同一套檢查。"""
    listing = path.with_name(protected_entries.PROTECTED_LIST_NAME)
    try:
        problem = protected_entries.refusal(conn, path)
        if problem:
            return PROTECTION_BLOCKED, problem, None
        if entry_protection.is_enabled(conn):
            return PROTECTION_DATABASE, "", entry_protection.entry_count(conn)
        count = len(protected_entries.read_list_file(listing))
    except (OSError, ValueError) as exc:  # 清單檔讀不到或有看不懂的內容
        return PROTECTION_BLOCKED, str(exc), None
    return (PROTECTION_FILE if count else PROTECTION_OFF), "", count


def latest_backup(path: Path) -> tuple[str, datetime] | None:
    """本程式在資料庫旁建立的最近一份備份（檔名含建立時間）；其他備份無法判定，不猜測。"""
    pattern = re.compile(re.escape(path.name) + r"\.[\w-]+-(\d{19})\.bak")
    found = []
    try:
        for item in path.parent.iterdir():
            matched = pattern.fullmatch(item.name)
            if matched:
                found.append((int(matched[1]), item))
        for stamp, item in sorted(found, reverse=True):
            with item.open("rb") as stream:
                if stream.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER:
                    return item.name, datetime.fromtimestamp(stamp / 1e9).astimezone()
    except OSError:
        return None
    return None


__all__ = [
    "PROTECTION_BLOCKED",
    "PROTECTION_DATABASE",
    "PROTECTION_FILE",
    "PROTECTION_OFF",
    "PROTECTION_UNKNOWN",
    "DatabaseStatus",
    "latest_backup",
    "read_status",
    "signature",
]
