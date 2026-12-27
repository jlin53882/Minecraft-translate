"""設定頁「程式與資料庫狀態」的資料來源；只讀取，不建立也不修改任何檔案。"""

from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from pathlib import Path

from app.services_impl.moddb_source_service import priority_label
from translation_tool.translation_db import db_status
from translation_tool.translation_db.db_status import (
    PROTECTION_BLOCKED,
    PROTECTION_DATABASE,
    PROTECTION_FILE,
    PROTECTION_OFF,
    PROTECTION_UNKNOWN,
    DatabaseStatus,
)
from translation_tool.translation_db.history_archive import (
    STATE_BROKEN as ARCHIVE_BROKEN,
)
from translation_tool.translation_db.history_archive import (
    STATE_DISABLED as ARCHIVE_DISABLED,
)
from translation_tool.translation_db.history_archive import (
    STATE_ENABLED as ARCHIVE_ENABLED,
)
from translation_tool.translation_db.history_archive import (
    STATE_NEVER as ARCHIVE_NEVER,
)
from translation_tool.translation_db.settings import load_db_settings
from translation_tool.utils.app_paths import get_data_root, get_resource_root
from translation_tool.utils.build_info import (
    KIND_PACKAGED,
    KIND_SOURCE,
    BuildInfo,
    read_build_info,
)
from translation_tool.utils.cache_registry import register_cache


@dataclass(frozen=True)
class ProgramStatus:
    build: BuildInfo
    program_dir: Path
    data_dir: Path


_cache_lock = threading.Lock()
_cached: tuple[tuple, DatabaseStatus] | None = None


def clear_status_cache() -> None:
    """下次查詢時重新核對資料庫。"""
    global _cached
    with _cache_lock:
        _cached = None


register_cache("services.app_status", clear_status_cache)


def program_status() -> ProgramStatus:
    return ProgramStatus(read_build_info(), get_resource_root(), get_data_root())


def database_signature() -> tuple:
    """已儲存的設定所指的資料庫與其檔案時間；只查檔案資訊，介面執行緒可以呼叫。"""
    return db_status.signature(load_db_settings().resolved_path())


def database_status(*, force: bool = False) -> tuple[tuple, DatabaseStatus]:
    """``(簽章, 狀態)``。檔案沒有變動就沿用上次結果，不重新掃描；``force`` 一律重查。

    備份檔不影響資料庫的檔案時間，所以每次都重新尋找。
    """
    global _cached
    key = database_signature()
    with _cache_lock:
        if not force and _cached is not None and _cached[0] == key:
            return key, replace(_cached[1], backup=db_status.latest_backup(key[0]))
    status = db_status.read_status(key[0])
    with _cache_lock:
        _cached = (key, status)
    return key, status


__all__ = [
    "ARCHIVE_BROKEN",
    "ARCHIVE_DISABLED",
    "ARCHIVE_ENABLED",
    "ARCHIVE_NEVER",
    "KIND_PACKAGED",
    "KIND_SOURCE",
    "PROTECTION_BLOCKED",
    "PROTECTION_DATABASE",
    "PROTECTION_FILE",
    "PROTECTION_OFF",
    "PROTECTION_UNKNOWN",
    "BuildInfo",
    "DatabaseStatus",
    "ProgramStatus",
    "clear_status_cache",
    "database_signature",
    "database_status",
    "priority_label",
    "program_status",
]
