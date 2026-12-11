"""測試期間的 SQLite 隔離：只能開啟允許清單內的檔案（pytest 主程序與它啟動的 Python 子程序共用）。

允許清單只有兩種來源：

- pytest 的暫存根目錄（``--basetemp`` 或預設的 ``pytest-of-<user>/pytest-<n>``），由 ``conftest``
  在設定階段加入，並經環境變數 ``MT_TEST_SQLITE_ROOTS`` 傳給子程序；
- 本程序以 ``tempfile.mkdtemp``／``mkstemp``（含 ``TemporaryDirectory``、``NamedTemporaryFile``）
  新建的資料夾或檔案。只在本程序內有效，不寫進環境變數。

整個系統暫存資料夾不在清單內：使用者資料庫即使放在系統暫存資料夾也受保護。路徑一律以
``Path.resolve()`` 解析（相對路徑、符號連結與 Windows junction 都換成實際位置）再比對。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

ENV_ROOTS = "MT_TEST_SQLITE_ROOTS"

_roots: set[Path] = set()
_created: set[Path] = set()
_installed = False


def _resolve(path) -> Path:
    return Path(os.fsdecode(path)).resolve()


def allow_root(path) -> None:
    """加入允許的根目錄，並讓之後啟動的子程序繼承。"""
    _roots.add(_resolve(path))
    os.environ[ENV_ROOTS] = os.pathsep.join(sorted(str(root) for root in _roots))


def sqlite_target(database) -> Path | None:
    """``sqlite3.connect`` 的目標檔案；記憶體資料庫回傳 None。"""
    text = os.fsdecode(database)
    if text in ("", ":memory:"):
        return None
    if text.startswith("file:"):
        parts = urlsplit(text)
        if parse_qs(parts.query).get("mode") == ["memory"]:
            return None
        text = unquote(parts.path)
        if text in ("", ":memory:"):
            return None
        if len(text) > 2 and text[0] == "/" and text[2] == ":":
            text = text[1:]  # file:///C:/… → C:/…
    return _resolve(text)


def allowed(path) -> bool:
    target = _resolve(path)
    return any(target.is_relative_to(root) for root in (*_roots, *_created))


def _audit(event: str, args) -> None:
    if event == "sqlite3.connect":
        target = sqlite_target(args[0]) if args else None
        if target is not None and not allowed(target):
            raise PermissionError(f"測試不可開啟允許範圍以外的 SQLite 檔案：{args[0]}")
    elif event in ("tempfile.mkdtemp", "tempfile.mkstemp") and args:
        _created.add(_resolve(args[0]))


def install(roots=()) -> None:
    """安裝稽核掛鉤（每個程序一次）並加入允許的根目錄。"""
    global _installed
    for root in roots:
        allow_root(root)
    if not _installed:
        sys.addaudithook(_audit)
        _installed = True


def install_from_env() -> None:
    value = os.environ.get(ENV_ROOTS, "")
    install(root for root in value.split(os.pathsep) if root)
