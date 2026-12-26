"""translation_tool/utils/cache_overview.py 模組。

用途：提供本檔案定義的功能與流程，供專案其他模組呼叫。
維護注意：本檔案的函式 docstring 用於維護說明，不代表行為變更。
"""

from __future__ import annotations

import datetime
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from translation_tool.utils import json_bytes
from translation_tool.utils.log_unit import log_warning

log = logging.getLogger(__name__)


def get_active_shard_id(
    cache_file_path: dict[str, Path], cache_type: str, active_shard_file: str
) -> str:
    """取得指定快取類型的作用中分片 ID"""
    try:
        type_dir = cache_file_path.get(cache_type, Path(".")).parent
        active_file = type_dir / active_shard_file
        if active_file.exists():
            return active_file.read_text(encoding="utf-8").strip()
    except Exception:
        log.warning("讀取作用中分片失敗 cache_type=%s", cache_type, exc_info=True)
    return ""


def count_shard_files(cache_file_path: dict[str, Path], cache_type: str) -> int:
    """某類型資料夾內的分片檔數（不含 ``<type>_cache_main.json``）。"""
    type_dir = cache_file_path.get(cache_type, Path(".")).parent
    skip = f"{cache_type.lower()}_cache_main.json"
    try:
        return sum(1 for fp in type_dir.glob("*.json") if fp.name.lower() != skip)
    except OSError:
        return 0


def build_cache_overview(
    *,
    cache_types: list[str],
    translation_cache: dict[str, dict[str, Any]],
    is_dirty: dict[str, bool],
    session_new_entries: dict[str, dict[str, Any]],
    cache_file_path: dict[str, Path],
    rolling_shard_size: int,
    active_shard_file: str,
    get_active_shard_path: Callable[[str], Path],
    load_config: Callable[[], dict],
    cache_dir_name: str,
    resolve_project_path: Callable[[str], Path],
) -> dict[str, Any]:
    """建立所有快取類型及其狀態的完整概覽"""
    out_types: dict[str, Any] = {}
    total_entries = 0
    dirty_type_count = 0

    for cache_type in cache_types:
        entries = len(translation_cache.get(cache_type, {}))
        dirty = bool(is_dirty.get(cache_type, False))
        session_new = len(session_new_entries.get(cache_type, {}))
        active_id = get_active_shard_id(cache_file_path, cache_type, active_shard_file)

        active_entries = 0
        active_exists = False
        try:
            active_path = get_active_shard_path(cache_type)
            active_exists = active_path.exists()
            if active_exists:
                active_data = json_bytes.loads(active_path.read_bytes())
                if isinstance(active_data, dict):
                    active_entries = len(active_data)
        except Exception as exc:  # noqa: BLE001 - 讀取失敗不中斷總覽，但要留下紀錄
            log_warning(f"[CacheOverview] 讀取 {cache_type} 作用中分片失敗：{exc!r}")
            active_entries = 0

        if dirty:
            dirty_type_count += 1
        total_entries += entries

        out_types[cache_type] = {
            "entries_count": entries,
            "session_new_count": session_new,
            "is_dirty": dirty,
            "active_shard_id": active_id,
            "active_shard_entries": active_entries,
            "active_shard_exists": active_exists,
            "shard_count": count_shard_files(cache_file_path, cache_type),
            "shard_capacity": rolling_shard_size,
        }

    try:
        translation_config = load_config().get("translator", {})
        cache_root = str(
            resolve_project_path(
                translation_config.get("cache_directory", cache_dir_name)
            ).resolve()
        )
    except Exception as exc:  # noqa: BLE001 - 讀取失敗不中斷總覽，但要留下紀錄
        log_warning(f"[CacheOverview] 解析快取根目錄失敗：{exc!r}")
        cache_root = ""

    return {
        "cache_root": cache_root,
        "total_entries": total_entries,
        "dirty_type_count": dirty_type_count,
        "types": out_types,
        "last_reload_at": datetime.datetime.now().astimezone().strftime("%H:%M:%S"),
        "last_save_at": None,
    }
