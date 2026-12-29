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
    inspect_structure,
)

PROTECTION_OFF = "off"
PROTECTION_FILE = "file"
PROTECTION_DATABASE = "database"
PROTECTION_BLOCKED = "blocked"  # 異常，可寫開啟會被拒絕
PROTECTION_UNKNOWN = "unknown"  # 讀不到資料庫，不能當成未啟用

# 本程式建立備份時使用的名稱（見 ``schema.side_backup`` 的呼叫端）
_BACKUP_KINDS = (
    r"pre-(?:schema-v\d+|history-archive-(?:enable|disable|repair)"
    r"|protection-(?:enable|update|disable))"
)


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
    write_problem: str = ""  # 可以讀取、但不能寫入的原因


def signature(path: Path) -> tuple:
    """會影響查詢結果的檔案；沒有變動就不必重新查詢。

    包含檔案本身的編號：同一個路徑換成時間與大小都相同的另一個檔案也算變動。
    空的 WAL 沒有內容，唯讀查詢就會建立它，不算變動。
    """
    wal = f"{path.name}-wal"
    result = []
    for name in (path.name, wal, protected_entries.PROTECTED_LIST_NAME):
        try:
            stat = path.with_name(name).stat()
        except OSError:
            result.append(None)
            continue
        if name == wal and not stat.st_size:
            result.append(None)
        else:
            result.append((stat.st_mtime_ns, stat.st_size, stat.st_dev, stat.st_ino))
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
    priority = source_priority.read(conn)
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
        priority=priority,
        backup=backup,
        write_problem=history_archive.refusal(conn)
        or problem
        or source_priority.refusal(priority),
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
    """本程式在資料庫旁建立的最近一份可讀備份（檔名含建立時間）；其他備份無法判定，不猜測。"""
    pattern = re.compile(re.escape(path.name) + rf"\.{_BACKUP_KINDS}-(\d{{19}})\.bak")
    found = []
    try:
        for item in path.parent.iterdir():
            matched = pattern.fullmatch(item.name)
            if matched:
                found.append((int(matched[1]), item))
        for stamp, item in sorted(found, reverse=True):
            if _is_our_database(item):
                return item.name, datetime.fromtimestamp(stamp / 1e9).astimezone()
    except OSError:
        return None
    return None


def _is_our_database(backup: Path) -> bool:
    """備份是不是結構完整的 Mod 資料庫；``immutable`` 開啟，不會在旁邊留下 WAL 檔。"""
    try:
        conn = sqlite3.connect(
            f"{backup.resolve().as_uri()}?mode=ro&immutable=1", uri=True
        )
        try:
            return inspect_structure(conn).kind == DB_VALID
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def quick_write_problem(conn: sqlite3.Connection, path: Path) -> str:
    """不能寫入的原因，和實際寫入前的判定相同；清單內容由可寫開啟時完整核對。"""
    return quick_open_problem(conn, path) or source_priority.refusal(
        source_priority.read(conn)
    )


def quick_open_problem(conn: sqlite3.Connection, path: Path) -> str:
    """不能以可寫方式開啟的原因，只做介面執行緒可以負擔的檢查。

    來源優先序異常不在內：那時仍可開啟讀取，也要能開啟才能重新套用優先序。
    """
    problem = history_archive.refusal(conn) or entry_protection.refusal(
        conn, contents=False
    )
    if problem:
        return problem
    try:
        protected_entries.read_list_file(
            path.with_name(protected_entries.PROTECTED_LIST_NAME)
        )
    except (OSError, ValueError) as exc:
        return f"保護清單檔無法使用，已停止寫入：{exc}"
    return ""


__all__ = [
    "PROTECTION_BLOCKED",
    "PROTECTION_DATABASE",
    "PROTECTION_FILE",
    "PROTECTION_OFF",
    "PROTECTION_UNKNOWN",
    "DatabaseStatus",
    "latest_backup",
    "quick_open_problem",
    "quick_write_problem",
    "read_status",
    "signature",
]
