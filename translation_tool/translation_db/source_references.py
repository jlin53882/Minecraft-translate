"""找出資料庫裡實際引用到的來源代碼。

自訂來源的名稱與代碼只登錄在 ``meta.custom_sources``。登錄移除後代碼會重新配發，所以清除登錄與配發
新代碼前，都要先確認沒有任何資料（譯文、歷史、封存、可還原的批次快照）還在用這個代碼。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from typing import Any

# 資料表 -> 存放來源代碼的欄位；舊版資料庫沒有的資料表會略過
_COLUMNS = {
    "translation": "source",
    "effective": "source",
    "history": "source_id",
    "variant_translation": "source",
    "variant_history": "source",
    "history_archive": "source_id",
    "variant_history_archive": "source",
    "smart_review_candidate": "effective_source",
}
_SNAPSHOT_BATCHES = ("cleanup_batch", "duplicate_merge_batch")
_SNAPSHOT_COLUMNS = frozenset({"source", "source_id"})


def _snapshot_codes(node: Any) -> Iterator[int]:
    """批次快照（巢狀的 ``{資料表: {columns, rows}}``）裡的來源代碼。"""
    if not isinstance(node, dict):
        return
    columns, rows = node.get("columns"), node.get("rows")
    if isinstance(columns, list) and isinstance(rows, list):
        for index, name in enumerate(columns):
            if name in _SNAPSHOT_COLUMNS:
                yield from (row[index] for row in rows if isinstance(row[index], int))
        return
    for child in node.values():
        yield from _snapshot_codes(child)


def referenced_source_codes(conn: sqlite3.Connection) -> set[int]:
    """仍被任何資料引用的來源代碼（含內建來源）。"""
    present = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    used: set[int] = set()
    for table, column in _COLUMNS.items():
        if table not in present or column not in {
            row[1] for row in conn.execute(f"PRAGMA table_info({table})")
        }:
            continue
        used.update(
            int(row[0])
            for row in conn.execute(
                f"SELECT DISTINCT {column} FROM {table} WHERE {column} IS NOT NULL"
            )
        )
    for table in _SNAPSHOT_BATCHES:
        if table in present:
            for (payload,) in conn.execute(f"SELECT payload FROM {table}"):
                used.update(_snapshot_codes(json.loads(payload)))
    return used


__all__ = ["referenced_source_codes"]
