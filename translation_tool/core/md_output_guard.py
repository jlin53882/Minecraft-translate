"""Markdown 完成資料夾的「人工修改保護」。

Step 3 每寫一個完成檔就記下內容雜湊；下次要覆寫同一個檔時，若磁碟上的內容與
上次寫入的雜湊不同，代表使用者手動改過，這次不覆蓋，留給使用者決定
（刪除該檔即可讓它重新產生）。

沒有紀錄的既有檔案（舊版產生的）視為工具產物，照常覆寫並開始記錄。

同一份紀錄也列出「舊檔」：檔案還在，但最近一次發布沒有可用的譯文、沒有重新產生它。
舊檔不刪除，只供報告與打包時提醒。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PureWindowsPath

MANIFEST_NAME = ".md_output_hashes.json"


# 舊檔與上次寫入內容的關係
STALE_UNCHANGED = "unchanged"
STALE_EDITED = "edited"
STALE_UNKNOWN = "unknown"  # 沒有寫入紀錄，無法確認是不是本工具產生的


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def output_key(out_rel: str) -> str:
    # Windows 路徑不分大小寫：以小寫、正斜線作為紀錄鍵
    return out_rel.replace("\\", "/").lower()


def _is_plain_text(value: object) -> bool:
    """可以寫回紀錄檔的字串：損毀的紀錄可能帶有無法編碼的字元。"""
    if not isinstance(value, str) or "\0" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _is_output_path(value: object) -> bool:
    """輸出資料夾內的相對路徑。"""
    if not value or not _is_plain_text(value):
        return False
    path = PureWindowsPath(str(value))
    return not path.anchor and ".." not in path.parts


def _stale_items(data: object) -> list[dict[str, str]]:
    """紀錄檔裡格式正確的舊檔清單；損毀的項目略過，不影響發布與打包。"""
    raw = data.get("stale") if isinstance(data, dict) else None
    return [
        {
            "path": item["path"],
            "reason": reason if _is_plain_text(reason := item.get("reason")) else "",
        }
        for item in (raw if isinstance(raw, list) else [])
        if isinstance(item, dict) and _is_output_path(item.get("path"))
    ]


def stale_outputs(folder: Path) -> list[str]:
    """資料夾裡仍存在、但最近一次發布沒有重新產生的檔案（相對路徑）。"""
    try:
        data = json.loads((folder / MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return []
    return [
        item["path"] for item in _stale_items(data) if (folder / item["path"]).is_file()
    ]


class OutputGuard:
    """記錄並檢查 final 資料夾內由 Step 3 寫出的檔案。"""

    def __init__(self, final_dir: Path) -> None:
        self._path = final_dir / MANIFEST_NAME
        self._hashes: dict[str, str] = {}
        self._stale: dict[str, dict[str, str]] = {}
        self._dirty = False
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            raw = data.get("files") if isinstance(data, dict) else None
            if isinstance(raw, dict):
                self._hashes = {str(k): v for k, v in raw.items() if isinstance(v, str)}
            self._stale = {
                output_key(item["path"]): item for item in _stale_items(data)
            }
        except (OSError, ValueError, RecursionError):
            self._hashes = {}  # 紀錄不存在或損毀：全部視為沒有紀錄

    def is_manually_edited(self, out_rel: str, out_path: Path) -> bool:
        """輸出檔存在、有紀錄，且現在的內容與上次寫入的不同。"""
        recorded = self._hashes.get(output_key(out_rel))
        if recorded is None or not out_path.is_file():
            return False
        try:
            return _digest(out_path.read_bytes()) != recorded
        except OSError:
            return False

    def stale_state(self, out_rel: str, out_path: Path) -> str | None:
        """這次沒有產生的輸出檔若還在，回傳它與上次寫入內容的關係；不存在時回傳 None。"""
        if not out_path.is_file():
            return None
        if output_key(out_rel) not in self._hashes:
            return STALE_UNKNOWN
        return (
            STALE_EDITED
            if self.is_manually_edited(out_rel, out_path)
            else STALE_UNCHANGED
        )

    def mark_stale(self, out_rel: str, reason: str) -> None:
        """記下舊檔，讓之後的打包能提醒；檔案本身不動。"""
        item = {"path": out_rel.replace("\\", "/"), "reason": reason}
        if self._stale.get(output_key(out_rel)) != item:
            self._stale[output_key(out_rel)] = item
            self._dirty = True

    def clear_stale(self, out_rel: str) -> None:
        """不再是舊檔：已有譯文，只是使用者改過而不覆蓋；提醒刪除會讓人刪掉自己的修改。"""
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
        if self._stale:
            payload["stale"] = [self._stale[key] for key in sorted(self._stale)]
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True),
            encoding="utf-8",
        )
        os.replace(tmp, self._path)
        self._dirty = False
