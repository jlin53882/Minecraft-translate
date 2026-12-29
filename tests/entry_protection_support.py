"""資料庫內保護清單測試共用的準備工作。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from tools import protection as tool
from translation_tool.translation_db import entry_protection


def preview(path: Path, ids=None) -> entry_protection.ProtectionPreview:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        return entry_protection.preview(conn, ids)


def protect(path: Path, ids=None, action: str = "enable", *extra: str) -> int:
    """用維護工具啟用或更新清單，回傳結束代碼。"""
    arguments = ["--db", str(path), action, "--reason", "測試", *extra]
    if ids is not None or action == "enable":
        listing = path.with_name("ids.txt")
        listing.write_text("\n".join(map(str, ids or [1])), encoding="utf-8")
        arguments += ["--list", str(listing)]
    return tool.main([*arguments, "--confirm", preview(path, ids).token])


def dump(path: Path) -> dict[str, list[tuple]]:
    """所有資料表的完整內容。"""
    with closing(sqlite3.connect(path)) as conn:
        names = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        return {
            name: sorted(conn.execute(f"SELECT * FROM {name}"), key=repr)
            for name in names
        }


def without_triggers(sql):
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
