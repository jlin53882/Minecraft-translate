"""歷史封存測試共用的準備工作。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

OLD_SCHEMAS = Path(__file__).parent / "data" / "moddb_schema"


def drop_history_archive(conn: sqlite3.Connection) -> None:
    """移除封存：用目前程式建立的資料庫模擬沒有封存的舊版資料庫。"""
    for kind in ("trigger", "table"):
        for (name,) in conn.execute(
            "SELECT name FROM sqlite_schema WHERE type=? AND (name LIKE "
            "'history_archive%' OR name LIKE 'variant_history_archive%')",
            (kind,),
        ).fetchall():
            conn.execute(f"DROP {kind} {name}")
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='meta'").fetchone():
        conn.execute("DELETE FROM meta WHERE key='history_archive'")


def old_database(path: Path, version: int) -> Path:
    """以該版本當時的程式產生的結構與資料建立資料庫。"""
    script = (OLD_SCHEMAS / f"v{version}.sql").read_text(encoding="utf-8")
    conn = sqlite3.connect(path)
    conn.executescript(script)
    conn.close()
    return path
