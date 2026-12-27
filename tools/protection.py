"""資料庫內保護清單的維護工具：查看狀態、預覽、啟用、更新與停用。

用法（從 repository root 執行，請先關閉應用程式）：

    python tools/protection.py --db data/mod_translation.db status
    python tools/protection.py --db data/mod_translation.db preview --list ids.txt
    python tools/protection.py --db data/mod_translation.db enable --list ids.txt \
        --reason "首次啟用" --confirm <預覽碼>
    python tools/protection.py --db data/mod_translation.db update --list ids.txt \
        --reason "新增審核完成的條目" --confirm <預覽碼>
    python tools/protection.py --db data/mod_translation.db disable --reason "改用新清單"

清單檔一行一個條目編號，``#`` 之後是註解。``status`` 與 ``preview`` 只讀取。其他命令會先在資料庫旁建立
完整備份，再於同一筆交易完成變更；任何一步失敗都維持原狀。``update`` 省略 ``--list`` 時沿用資料庫內的
編號，可用來修復遺失的觸發器。狀態與處理方式見 ``docs/user-guide/mod-translation-db.md`` 的「保護清單」。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.cli_encoding import configure_utf8_stdio  # noqa: E402
from translation_tool.translation_db import (  # noqa: E402
    entry_protection,
    history_archive,
    protected_entries,
)
from translation_tool.translation_db.schema import (  # noqa: E402
    DB_VALID,
    connect,
    inspect_database,
    side_backup,
    stored_schema_version,
)

_STATE_LABELS = {
    entry_protection.STATE_NEVER: "尚未啟用",
    entry_protection.STATE_ENABLED: "資料庫內保護中",
    entry_protection.STATE_DISABLED: "已停用",
    entry_protection.STATE_BROKEN: "異常（已停止寫入）",
}
_SHOWN = 20


def _require_database(path: Path) -> None:
    if not path.is_file():
        raise entry_protection.ProtectionError(f"找不到資料庫：{path}")
    check = inspect_database(path)
    if check.kind != DB_VALID:
        raise entry_protection.ProtectionError(check.reason or "資料庫尚未初始化")


def _read_ids(path: Path | None) -> list[int] | None:
    if path is None:
        return None
    ids = protected_entries.read_id_list(path)
    repeated = [str(i) for i, count in Counter(ids).items() if count > 1]
    if repeated:
        raise entry_protection.ProtectionError(
            f"清單有 {len(repeated)} 個重複的編號：{'、'.join(repeated[:_SHOWN])}"
        )
    return ids


def _show_status(conn: sqlite3.Connection, path: Path) -> int:
    current = entry_protection.status(conn)
    print(f"狀態：{_STATE_LABELS[current.state]}")
    if current.state != entry_protection.STATE_NEVER:
        print(f"紀錄筆數：{current.count}")
        print(f"紀錄摘要：{current.digest or '無'}")
        print(f"首次啟用：{current.since}（UTC）")
    if current.problem:
        actual = current.actual_count
        print(f"目前清單實際筆數：{'無法計算' if actual is None else actual}")
        print(f"目前清單實際摘要：{current.actual_digest or '無法計算'}")
        print(f"問題：{current.problem}")
        return 1
    listing = path.with_name(protected_entries.PROTECTED_LIST_NAME)
    if current.state == entry_protection.STATE_ENABLED:
        reason = protected_entries.refusal(conn, path)
        if reason:
            print(f"問題：{reason}")
            return 1
    elif listing.is_file():
        count = len(protected_entries.read_list_file(listing))
        print(f"檔案保護：{listing.name}，{count} 筆")
    return 0


def _show_plan(plan: entry_protection.ProtectionPreview) -> None:
    print(f"筆數：{plan.count_before} → {plan.count_after}")
    contents = plan.contents
    print(
        f"有生效譯文 {contents.get(entry_protection.CONTENT_EFFECTIVE, 0)}、"
        f"譯文為空白 {contents.get(entry_protection.CONTENT_BLANK, 0)}、"
        f"沒有譯文 {contents.get(entry_protection.CONTENT_NONE, 0)}"
    )
    for label, ids in (
        ("新增", plan.added),
        ("移除", plan.removed),
        ("內容和清單記錄不同", plan.changed),
        ("資料庫沒有這個編號", plan.missing),
    ):
        shown = "、".join(map(str, ids[:_SHOWN])) + ("…" if len(ids) > _SHOWN else "")
        print(f"{label}：{len(ids)} 筆{f'（{shown}）' if ids else ''}")
    if plan.unverified:
        print("注意：資料庫內原本的清單不完整，無法確認條目是否被改過")
    print(f"內容摘要：{plan.digest_before or '無'} → {plan.digest_after}")
    print(f"預覽碼：{plan.token}")


def _check_action(action: str, state: str) -> None:
    broken = state == entry_protection.STATE_BROKEN
    if action == "enable" and (broken or state == entry_protection.STATE_ENABLED):
        raise entry_protection.ProtectionError(
            "保護清單異常，請改用 update 修復" if broken else "已經啟用，請改用 update"
        )
    if action == "update" and state in (
        entry_protection.STATE_NEVER,
        entry_protection.STATE_DISABLED,
    ):
        raise entry_protection.ProtectionError("尚未啟用，請改用 enable")


def _change(args: argparse.Namespace, ids: list[int] | None) -> int:
    with closing(connect(args.db)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if stored_schema_version(conn) < entry_protection.MIN_SCHEMA_VERSION:
                raise entry_protection.ProtectionError(
                    "資料庫結構太舊，請先用應用程式開啟一次完成升級"
                )
            blocked = history_archive.refusal(conn)
            if blocked:
                raise entry_protection.ProtectionError(blocked)
            state = entry_protection.status(conn).state
            _check_action(args.action, state)
            backup = side_backup(conn, f"pre-protection-{args.action}")
            if args.action == "disable":
                entry_protection.disable(conn, reason=args.reason or "")
            else:
                plan = entry_protection.apply(
                    conn,
                    args.action,
                    ids,
                    reason=args.reason or "",
                    token=args.confirm or "",
                    accept_changed=args.accept_changed,
                )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        print(f"備份：{backup}")
        if args.action != "disable":
            _show_plan(plan)
        elif not args.db.with_name(protected_entries.PROTECTED_LIST_NAME).is_file():
            print("注意：旁邊沒有清單檔，現在沒有任何條目受保護")
        return _show_status(conn, args.db)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="資料庫內保護清單維護工具")
    parser.add_argument("--db", type=Path, required=True, help="翻譯資料庫檔案")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("status", help="查看狀態並完整核對（只讀取）")
    listing = {"type": Path, "help": "條目編號清單檔"}
    preview = commands.add_parser("preview", help="顯示新增、移除與衝突（只讀取）")
    preview.add_argument("--list", dest="ids", **listing)
    for name in ("enable", "update"):
        command = commands.add_parser(name)
        command.add_argument("--list", dest="ids", required=name == "enable", **listing)
        command.add_argument("--reason", required=True, help="變更原因")
        command.add_argument("--confirm", required=True, help="preview 顯示的預覽碼")
        command.add_argument(
            "--accept-changed",
            action="store_true",
            help="內容和清單記錄不同的條目，改以目前內容為準",
        )
    commands.add_parser("disable").add_argument(
        "--reason", required=True, help="變更原因"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        _require_database(args.db)
        ids = _read_ids(getattr(args, "ids", None))
        if args.action in ("status", "preview"):
            with closing(connect(args.db, readonly=True)) as conn:
                if args.action == "status":
                    return _show_status(conn, args.db)
                _show_plan(entry_protection.preview(conn, ids))
                return 0
        return _change(args, ids)
    except (ValueError, sqlite3.Error, OSError) as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    configure_utf8_stdio()
    raise SystemExit(main())
