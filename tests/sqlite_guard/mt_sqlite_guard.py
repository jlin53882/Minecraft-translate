"""測試期間的 SQLite 隔離：只能開啟允許清單內的檔案（pytest 主程序與它啟動的 Python 子程序共用）。

允許清單只有兩種來源：

- pytest 的暫存根目錄（``--basetemp`` 或預設的 ``pytest-of-<user>/pytest-<n>``），由 ``conftest``
  在設定階段加入，並經環境變數 ``MT_TEST_SQLITE_ROOTS`` 傳給子程序；
- 本程序以 ``tempfile.mkdtemp``／``mkstemp``（含 ``TemporaryDirectory``、``NamedTemporaryFile``）
  新建的資料夾或檔案。只在本程序內有效，不寫進環境變數。

整個系統暫存資料夾不在清單內：使用者資料庫即使放在系統暫存資料夾也受保護。路徑一律以
``Path.resolve()`` 解析（相對路徑、符號連結與 Windows junction 都換成實際位置）再比對。
``sqlite3.connect`` 之外，每個連線另設 authorizer 拒絕 ``ATTACH`` 允許範圍外的檔案。

防護對象是測試意外開到使用者資料，不是刻意繞過的測試程式碼。已知範圍外：以 ``-I``、``-S``
或清空環境啟動的 Python 子程序不會載入 ``sitecustomize``；pytest 外掛與 conftest 匯入本模組
之前的程式碼也不受保護。
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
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


def _refuse(database) -> None:
    target = sqlite_target(database)
    if target is not None and not allowed(target):
        raise PermissionError(f"測試不可開啟允許範圍以外的 SQLite 檔案：{database}")


def _authorize(action, arg1, _arg2, _db_name, _trigger):
    if action != sqlite3.SQLITE_ATTACH:
        return sqlite3.SQLITE_OK
    if arg1 is None:
        # 檔名以參數或運算式給定時，準備階段看不到實際路徑：無法確認就拒絕
        return sqlite3.SQLITE_DENY
    try:
        _refuse(arg1)
    except PermissionError:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _audit(event: str, args) -> None:
    if event == "sqlite3.connect":
        if args:
            _refuse(args[0])
    elif event == "tempfile.mkdtemp" and args:
        # 這個事件在建立資料夾之前發出：已存在的名稱（建立會失敗重試）不是本程序建立的
        path = _resolve(args[0])
        if not path.exists():
            _created.add(path)
    elif event == "tempfile.mkstemp" and args:
        _created.add(_resolve(args[0]))  # 檔案已以 O_EXCL 建立成功後才發出


def _connect_with_attach_guard(connect):
    """包住 ``sqlite3.connect``：連線建立後設定拒絕範圍外 ``ATTACH`` 的 authorizer。

    ``sqlite3.connect/handle`` 稽核事件發出時連線尚未初始化，不能在那裡設定 authorizer。
    """

    def guarded(*args, **kwargs):
        conn = connect(*args, **kwargs)
        if isinstance(conn, sqlite3.Connection):
            conn.set_authorizer(_authorize)
        return conn

    guarded.__wrapped__ = connect
    return guarded


def install(roots=()) -> None:
    """安裝稽核掛鉤與 ``ATTACH`` 防護（每個程序一次）並加入允許的根目錄。"""
    global _installed
    for root in roots:
        allow_root(root)
    if not _installed:
        sys.addaudithook(_audit)
        sqlite3.connect = _connect_with_attach_guard(sqlite3.connect)
        _installed = True


def _acceptable_root(root: str) -> bool:
    """子程序只接受存在、且不是磁碟根目錄或系統暫存資料夾本身（含其上層）的根目錄。"""
    path = _resolve(root)
    system_temp = _resolve(tempfile.gettempdir())
    return (
        path.is_dir() and path.parent != path and not system_temp.is_relative_to(path)
    )


def install_from_env() -> None:
    value = os.environ.get(ENV_ROOTS, "")
    install(root for root in value.split(os.pathsep) if root and _acceptable_root(root))
