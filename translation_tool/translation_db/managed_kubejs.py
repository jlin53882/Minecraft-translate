"""記錄並還原本工具寫進模組包 ``kubejs/`` 的內容。

overlay 部署後，模組包裡的檔案就混合了三種來源：模組包作者原有的內容、本工具寫入的譯文，
以及使用者之後的手動修改。本模組在 overlay 內附一份紀錄（``kubejs/.minecraft-translate/``），
部署時會一起進到模組包；之後掃描與輸出都先依紀錄把本工具寫入的部分還原成來源內容，
因此舊譯文不會被當成來源，也不會被帶進下一次輸出。

判斷依據是逐鍵（語系檔）或整檔（腳本）的雜湊：

* 值和紀錄相同：本工具寫入，還原成原始檔的值；原始檔沒有該鍵就移除。
* 值和原始檔相同：尚未部署或已被還原，視為來源內容。
* 其他：使用者手動修改或新增，保留。

沒有紀錄的模組包一律視為來源內容，不猜測哪些是舊輸出。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

MANAGED_DIR = ".minecraft-translate"
_MANIFEST = "manifest.json"
_ORIGINALS = "originals"
_SCHEMA = "minecraft_translate.managed_kubejs.v1"


class ManagedKubejsError(RuntimeError):
    """部署紀錄損壞：無法分辨哪些內容由本工具寫入，不可繼續掃描或輸出。"""


@dataclass(frozen=True)
class ManagedFile:
    """一個由本工具寫入的檔案；``keys`` 為 ``None`` 時是腳本，以整檔判斷。"""

    sha256: str
    original: bytes | None  # 寫入前的來源內容；檔案由本工具新建時為 None
    keys: Mapping[str, str] | None = None  # 鍵 → 寫入值的雜湊
    # 腳本：本工具寫入的行，以及被它們取代的原文行（去除頭尾空白）的雜湊
    injected: tuple[str, ...] = ()
    replaced: tuple[str, ...] = ()


@dataclass(frozen=True)
class RestoredFile:
    """還原後的來源內容；``content`` 為 ``None`` 代表來源原本沒有這個檔案。"""

    content: bytes | None
    current_sha256: str
    manual_keys: frozenset[str] = field(default_factory=frozenset)
    # 部署後的腳本被手動修改，不能確定不含譯文；``content`` 是寫入前的原始內容
    manual_script: bool = False


def content_hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def value_hash(value: Any) -> str:
    return content_hash(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def managed_script(deployed: bytes, original: bytes) -> ManagedFile:
    """記錄一個已寫入譯文的腳本。"""
    after, before = _line_hashes(deployed), _line_hashes(original)
    return ManagedFile(
        content_hash(deployed),
        original,
        injected=tuple(sorted(after - before)),
        replaced=tuple(sorted(before - after)),
    )


def _line_hashes(content: bytes) -> set[str]:
    return {content_hash(line.strip()) for line in content.splitlines() if line.strip()}


def dump_lang(values: Mapping[str, Any]) -> bytes:
    return (json.dumps(values, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def load_managed_files(kubejs_root: Path) -> dict[str, ManagedFile]:
    """讀取部署紀錄；沒有紀錄時回傳空字典，紀錄損壞或缺少清單時拒絕。"""
    folder = kubejs_root / MANAGED_DIR
    manifest = folder / _MANIFEST
    if not folder.exists():
        return {}
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if data["schema"] != _SCHEMA:
            raise ValueError(f"不支援的格式：{data['schema']}")
        return {
            _checked_path(relative): ManagedFile(
                entry["sha256"],
                _read_original(folder, entry["original_sha256"]),
                entry.get("keys"),
                tuple(entry.get("injected", ())),
                tuple(entry.get("replaced", ())),
            )
            for relative, entry in data["files"].items()
        }
    except (
        OSError,
        UnicodeError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ) as exc:
        raise ManagedKubejsError(
            f"部署紀錄無法使用：{manifest}（{exc}）。請從備份或上一份 overlay 還原整個 "
            f"{MANAGED_DIR} 資料夾；確定要放棄紀錄時才刪除它，之後既有內容都會視為來源"
        ) from exc


def _checked_path(relative: str) -> str:
    path = PurePosixPath(relative)
    if path.is_absolute() or ".." in path.parts or "\\" in relative or ":" in relative:
        raise ValueError(f"非法路徑：{relative}")
    return relative


def _read_original(folder: Path, digest: str | None) -> bytes | None:
    if digest is None:
        return None
    content = (folder / _ORIGINALS / _checked_path(digest)).read_bytes()
    if content_hash(content) != digest:
        raise ValueError(f"原始檔內容不符：{digest}")
    return content


def write_managed_files(kubejs_root: Path, files: Mapping[str, ManagedFile]) -> None:
    """把紀錄與原始檔寫進 overlay 的 ``kubejs/``。"""
    folder = kubejs_root / MANAGED_DIR
    originals = folder / _ORIGINALS
    originals.mkdir(parents=True, exist_ok=True)
    entries: dict[str, dict[str, Any]] = {}
    for relative, managed in sorted(files.items()):
        digest = None
        if managed.original is not None:
            digest = content_hash(managed.original)
            (originals / digest).write_bytes(managed.original)
        entries[relative] = {"sha256": managed.sha256, "original_sha256": digest}
        if managed.keys is not None:
            entries[relative]["keys"] = dict(managed.keys)
        else:
            entries[relative]["injected"] = list(managed.injected)
            entries[relative]["replaced"] = list(managed.replaced)
    (folder / _MANIFEST).write_text(
        json.dumps({"schema": _SCHEMA, "files": entries}, ensure_ascii=False, indent=1)
        + "\n",
        encoding="utf-8",
    )


def restore_managed_files(
    kubejs_root: Path, managed: Mapping[str, ManagedFile]
) -> dict[str, RestoredFile]:
    """把模組包現有的受管檔案還原成來源內容（只在記憶體中）；已不存在的檔案不列入。"""
    restored: dict[str, RestoredFile] = {}
    for relative, entry in managed.items():
        path = kubejs_root / relative
        if not path.is_file():
            continue
        current = path.read_bytes()
        restore = _restore_script if entry.keys is None else _restore_lang
        restored[relative] = restore(current, entry)
    return restored


def _restore_script(current: bytes, entry: ManagedFile) -> RestoredFile:
    """還原成原始檔；只有確定內容不含譯文（譯文行都不在、原文行都在）時才以現有內容為來源。

    譯文行本身被手改時雜湊也會不同，所以還要確認被取代的原文行都回來了。
    """
    digest = content_hash(current)
    if digest == entry.sha256:
        return RestoredFile(entry.original, digest)
    lines = _line_hashes(current)
    if lines.isdisjoint(entry.injected) and lines.issuperset(entry.replaced):
        return RestoredFile(current, digest)
    return RestoredFile(entry.original, digest, manual_script=True)


def _restore_lang(current: bytes, entry: ManagedFile) -> RestoredFile:
    digest = content_hash(current)
    original = _lang_values(entry.original) if entry.original is not None else {}
    values = _lang_values(current)
    if original is None or values is None:
        # 無法逐鍵比對的內容不動，交給後續讀取流程照常回報
        return RestoredFile(current, digest)
    source: dict[str, Any] = {}
    manual: set[str] = set()
    for key, value in values.items():
        if (entry.keys or {}).get(key) == value_hash(value):
            if key in original:
                source[key] = original[key]
            continue
        source[key] = value
        if key not in original or original[key] != value:
            manual.add(key)
    if source == original:
        return RestoredFile(entry.original, digest)
    return RestoredFile(dump_lang(source), digest, frozenset(manual))


def _lang_values(content: bytes) -> dict[str, Any] | None:
    try:
        values = json.loads(content.decode("utf-8-sig"))
    except (UnicodeError, ValueError):
        return None
    return values if isinstance(values, dict) else None


__all__ = [
    "MANAGED_DIR",
    "ManagedFile",
    "ManagedKubejsError",
    "RestoredFile",
    "content_hash",
    "dump_lang",
    "load_managed_files",
    "managed_script",
    "restore_managed_files",
    "value_hash",
    "write_managed_files",
]
