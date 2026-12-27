"""歷史封存的維護工具：查看狀態、檢查、啟用、停用與修復。

用法（從 repository root 執行，請先關閉應用程式）：

    python tools/history_archive.py --db data/mod_translation.db status
    python tools/history_archive.py --db data/mod_translation.db check
    python tools/history_archive.py --db data/mod_translation.db enable
    python tools/history_archive.py --db data/mod_translation.db disable
    python tools/history_archive.py --db data/mod_translation.db repair

``status`` 與 ``check`` 只讀取。其他命令會先在資料庫旁建立完整備份，再於同一筆交易完成變更；
任何一步失敗都維持原狀。狀態的意義見 ``docs/user-guide/mod-translation-db.md`` 的「歷史封存」。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.cli_encoding import configure_utf8_stdio  # noqa: E402
from translation_tool.translation_db import history_archive  # noqa: E402
from translation_tool.translation_db.schema import (  # noqa: E402
    DB_VALID,
    connect,
    inspect_database,
    side_backup,
    stored_schema_version,
)

_STATE_LABELS = {
    history_archive.STATE_NEVER: "尚未啟用",
    history_archive.STATE_ENABLED: "啟用中",
    history_archive.STATE_DISABLED: "已停用",
    history_archive.STATE_BROKEN: "異常（已停止寫入）",
}
_TABLES = ("history_archive", "variant_history_archive")


def _require_database(path: Path) -> None:
    if not path.is_file():
        raise history_archive.HistoryArchiveError(f"找不到資料庫：{path}")
    check = inspect_database(path)
    if check.kind != DB_VALID:
        raise history_archive.HistoryArchiveError(check.reason or "資料庫尚未初始化")


def _describe(conn: sqlite3.Connection) -> list[str]:
    current = history_archive.status(conn)
    lines = [f"狀態：{_STATE_LABELS[current.state]}"]
    if current.problem:
        lines.append(f"問題：{current.problem}")
    if current.since:
        lines.append(f"首次啟用：{current.since}（UTC）")
    for gap in current.gaps:
        lines.append(
            f"可能缺漏：{gap.get('from') or '無法確定'} 到 {gap.get('to')}"
            f"（{gap.get('reason')}）"
        )
    return lines


def _count_lines(conn: sqlite3.Connection) -> tuple[list[str], bool]:
    """封存筆數與內容檢查；第二項為是否通過。"""
    lines, healthy = [], True
    present = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    for table in _TABLES:
        if table not in present:
            continue
        total, unknown = conn.execute(
            f"SELECT COUNT(*), COALESCE(SUM(key IS NULL), 0) FROM {table}"
        ).fetchone()
        result = conn.execute(f"PRAGMA quick_check({table})").fetchone()[0]
        healthy = healthy and result == "ok"
        lines.append(f"{table}：{total} 筆，條目身分不明 {unknown} 筆，完整性 {result}")
    return lines, healthy


def _inspect(path: Path, *, contents: bool) -> int:
    with closing(connect(path, readonly=True)) as conn:
        print("\n".join(_describe(conn)))
        healthy = history_archive.status(conn).state != history_archive.STATE_BROKEN
        if contents:
            lines, sound = _count_lines(conn)
            print("\n".join(lines) or "沒有封存內容")
            healthy = healthy and sound
    return 0 if healthy else 1


def _check_action(action: str, state: str) -> None:
    broken = state == history_archive.STATE_BROKEN
    if action == "enable" and broken:
        raise history_archive.HistoryArchiveError("封存異常，請改用 repair")
    if action == "repair" and not broken:
        raise history_archive.HistoryArchiveError("封存沒有異常，不需要修復")


def _change(path: Path, action: str) -> int:
    with closing(connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if stored_schema_version(conn) < history_archive.MIN_SCHEMA_VERSION:
                raise history_archive.HistoryArchiveError(
                    "資料庫結構太舊，請先用應用程式開啟一次完成升級"
                )
            _check_action(action, history_archive.status(conn).state)
            backup = side_backup(conn, f"pre-history-archive-{action}")
            operation = (
                history_archive.disable
                if action == "disable"
                else history_archive.enable
            )
            message = operation(conn)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        print(f"備份：{backup}")
        print(message)
        print("\n".join(_describe(conn)))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="歷史封存維護工具")
    parser.add_argument("--db", type=Path, required=True, help="翻譯資料庫檔案")
    parser.add_argument(
        "action", choices=("status", "check", "enable", "disable", "repair")
    )
    args = parser.parse_args(argv)
    try:
        _require_database(args.db)
        if args.action in ("status", "check"):
            return _inspect(args.db, contents=args.action == "check")
        return _change(args.db, args.action)
    except (history_archive.HistoryArchiveError, sqlite3.Error, OSError) as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    configure_utf8_stdio()
    raise SystemExit(main())
