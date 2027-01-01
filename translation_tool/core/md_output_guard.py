"""Markdown 完成資料夾的「人工修改保護」。

Step 3 每寫一個完成檔就記下內容雜湊；下次要覆寫同一個檔時，若磁碟上的內容與
上次寫入的雜湊不同，代表使用者手動改過，這次不覆蓋，留給使用者決定
（刪除該檔即可讓它重新產生）。

沒有紀錄的既有檔案（舊版產生的）視為工具產物，照常覆寫並開始記錄。
紀錄檔存在但讀不懂時無法分辨，既有檔案一律當成使用者改過，不覆蓋；這個狀態會存進新的紀錄檔。

同一份紀錄也列出「舊檔」：檔案還在，但最近一次發布沒有可用的譯文、沒有重新產生它。
舊檔不刪除，只供報告與打包時提醒。紀錄同時記下檔案當時的修改時間；之後被任何一次發布
（包括輸出到上層或下層資料夾的發布）或使用者改寫過，就不再算舊檔。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Iterable
from pathlib import Path, PureWindowsPath
from typing import Any

from translation_tool.utils.file_replace import atomic_write_text

MANIFEST_NAME = ".md_output_hashes.json"
_SHA256 = re.compile(r"[0-9a-f]{64}")


# 舊檔與上次寫入內容的關係
STALE_UNCHANGED = "unchanged"
STALE_EDITED = "edited"
STALE_UNKNOWN = "unknown"  # 沒有寫入紀錄，無法確認是不是本工具產生的


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def output_key(out_rel: str) -> str:
    # Windows 路徑不分大小寫：以小寫、正斜線作為紀錄鍵
    # 也消去 ``./`` 與重複的斜線，同一個檔案只有一個鍵
    return PureWindowsPath(out_rel).as_posix().lower()


def _same_text(path: Path, text: str) -> bool:
    """檔案內容與文字相同（不計換行格式）。"""
    try:
        data = path.read_bytes()
    except OSError:
        return False
    return data.replace(b"\r\n", b"\n") == text.encode("utf-8").replace(b"\r\n", b"\n")


def _is_plain_text(value: object) -> bool:
    """可以寫回紀錄檔的字串：損毀的紀錄可能帶有無法編碼的字元。"""
    if not isinstance(value, str) or "\0" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _is_output_path(value: object) -> bool:
    """輸出資料夾內的相對路徑。"""
    if not value or not _is_plain_text(value):
        return False
    path = PureWindowsPath(str(value))
    return bool(path.parts) and not path.anchor and ".." not in path.parts


def _mtime_ns(path: Path) -> int | None:
    """檔案的修改時間；檔案不存在或讀不到時回傳 None。"""
    try:
        info = path.stat()
    except (OSError, ValueError):
        return None
    return info.st_mtime_ns if stat.S_ISREG(info.st_mode) else None


def _stale_items(data: object) -> list[dict[str, Any]]:
    """紀錄檔裡格式正確的舊檔清單；損毀的項目略過，不影響發布與打包。"""
    raw = data.get("stale") if isinstance(data, dict) else None
    return [
        {
            "path": PureWindowsPath(item["path"]).as_posix(),
            "reason": reason if _is_plain_text(reason := item.get("reason")) else "",
            "mtime_ns": mtime if type(mtime := item.get("mtime_ns")) is int else None,
        }
        for item in (raw if isinstance(raw, list) else [])
        if isinstance(item, dict) and _is_output_path(item.get("path"))
    ]


def stale_outputs(folder: Path) -> list[str]:
    """資料夾裡仍存在、列為舊檔之後沒有再被改寫的檔案（相對路徑）。"""
    try:
        data = json.loads((folder / MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return []
    return [
        item["path"]
        for item in _stale_items(data)
        if item["mtime_ns"] is not None
        and _mtime_ns(folder / item["path"]) == item["mtime_ns"]
    ]


def stale_files_message(files: Iterable[str]) -> str:
    """實際要打包的檔案裡有哪些是舊檔；照樣打包，只提醒。沒有時回傳空字串。

    紀錄檔在指南的輸出資料夾最上層，所以從檔案所在的資料夾逐層往上找。
    """
    known: dict[Path, dict[str, str]] = {}

    def stale_below(folder: Path) -> dict[str, str]:
        if folder not in known:
            above = {} if folder == folder.parent else stale_below(folder.parent)
            own = {
                os.path.normcase(str(folder / path)): path
                for path in stale_outputs(folder)
            }
            known[folder] = {**above, **own} if own else above
        return known[folder]

    found: dict[str, str] = {}
    for file in files:
        path = Path(os.path.abspath(file))
        key = os.path.normcase(str(path))
        if name := stale_below(path.parent).get(key):
            found[key] = name
    if not found:
        return ""
    stale = list(found.values())
    more = " 等" if len(stale) > 3 else ""
    return (
        f"警告：{len(stale)} 個指南檔是之前輸出的舊檔（最近一次發布沒有可用的譯文），"
        f"仍會打包：{'、'.join(stale[:3])}{more}；不需要時請先確認並備份，再刪除"
    )


class OutputGuard:
    """記錄並檢查 final 資料夾內由 Step 3 寫出的檔案。"""

    def __init__(self, final_dir: Path) -> None:
        self._path = final_dir / MANIFEST_NAME
        self._hashes: dict[str, str] = {}
        self._stale: dict[str, dict[str, Any]] = {}
        self._dirty = False
        # 紀錄曾經損毀：沒有雜湊的既有檔案無法確認是不是使用者改過的
        self._unverified = False
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError):
            data = None
        raw = data.get("files") if isinstance(data, dict) else None
        if not isinstance(raw, dict):
            self._unverified = self._dirty = True
            raw = {}
        elif data.get("unverified"):
            self._unverified = True
        # 雜湊損毀的項目留空字串：不會與任何內容相符，該檔仍受保護
        self._hashes = {
            output_key(path): digest if _is_digest(digest) else ""
            for path, digest in raw.items()
            if _is_plain_text(path)
        }
        self._stale = {output_key(item["path"]): item for item in _stale_items(data)}

    def _is_unverified(self, out_rel: str) -> bool:
        """沒有可用的雜湊，而且原因是紀錄損毀。"""
        recorded = self._hashes.get(output_key(out_rel))
        return recorded == "" or (recorded is None and self._unverified)

    def is_manually_edited(
        self, out_rel: str, out_path: Path, new_text: str | None = None
    ) -> bool:
        """輸出檔存在，且現在的內容與上次寫入的不同，或紀錄損毀而無法確認。

        無法確認時，內容與這次要寫入的 ``new_text`` 相同就不算改過。
        """
        recorded = self._hashes.get(output_key(out_rel))
        if not out_path.is_file():
            return False
        if self._is_unverified(out_rel):
            return new_text is None or not _same_text(out_path, new_text)
        if recorded is None:
            return False
        try:
            return _digest(out_path.read_bytes()) != recorded
        except OSError:
            return False

    def stale_state(self, out_rel: str, out_path: Path) -> str | None:
        """這次沒有產生的輸出檔若還在，回傳它與上次寫入內容的關係；不存在時回傳 None。"""
        if not out_path.is_file():
            return None
        if not self._hashes.get(output_key(out_rel)):
            return STALE_UNKNOWN
        return (
            STALE_EDITED
            if self.is_manually_edited(out_rel, out_path)
            else STALE_UNCHANGED
        )

    def mark_stale(self, out_rel: str, out_path: Path, reason: str) -> None:
        """記下舊檔，讓之後的打包能提醒；檔案本身不動。"""
        item = {
            "path": PureWindowsPath(out_rel).as_posix(),
            "reason": reason,
            "mtime_ns": _mtime_ns(out_path),
        }
        if self._stale.get(output_key(out_rel)) != item:
            self._stale[output_key(out_rel)] = item
            self._dirty = True

    def clear_stale(self, out_rel: str) -> None:
        """不再是舊檔：檔案已經不在，或已有譯文、只是使用者改過而不覆蓋。

        後者若繼續提醒刪除，會讓人刪掉自己的修改。
        """
        if self._stale.pop(output_key(out_rel), None) is not None:
            self._dirty = True

    def record(self, out_rel: str, out_path: Path) -> None:
        """記錄剛寫完的檔案（讀回實際位元組：換行轉換由平台決定）。"""
        self._hashes[output_key(out_rel)] = _digest(out_path.read_bytes())
        self._stale.pop(output_key(out_rel), None)
        self._dirty = True

    def save(self) -> None:
        if not self._dirty:
            return
        payload = {"schema": "md_output_hashes_v1", "files": self._hashes}
        if self._unverified:
            payload["unverified"] = True
        if self._stale:
            payload["stale"] = [self._stale[key] for key in sorted(self._stale)]
        atomic_write_text(
            self._path,
            json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True),
        )
        self._dirty = False
