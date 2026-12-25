"""記錄並還原本工具寫進模組包 ``kubejs/`` 的內容。

overlay 部署後，模組包裡的檔案就混合了三種來源：模組包作者原有的內容、本工具寫入的譯文，
以及使用者之後的手動修改。本模組在 overlay 內附一份紀錄（``kubejs/.minecraft-translate/``），
部署時會一起進到模組包；之後掃描與輸出都先依紀錄把本工具寫入的部分還原成來源內容，
因此舊譯文不會被當成來源，也不會被帶進下一次輸出。

判斷依據是逐鍵（語系檔）或整檔（腳本）的雜湊：

* 值和紀錄相同：本工具寫入，還原成原始檔的值；原始檔沒有該鍵就移除。
* 本工具寫過、但現值和紀錄不同：使用者手動修改，保留。換回原文也算，不從「內容等於原文」推測意圖。
* 本工具沒寫過的鍵：和原始檔相同就是來源內容，不同則是使用者修改或新增，保留。

部署途中會放一個「部署中」標記；標記還在代表上次部署沒有完成，紀錄和檔案可能對不上，
掃描與輸出都要先停止。沒有紀錄的模組包一律視為來源內容，不猜測哪些是舊輸出。
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

MANAGED_DIR = ".minecraft-translate"
_MANIFEST = "manifest.json"
_ORIGINALS = "originals"
DEPLOYING_MARKER = f"{MANAGED_DIR}/deploying.json"
_SCHEMA = "minecraft_translate.managed_kubejs.v1"


class ManagedKubejsError(RuntimeError):
    """部署紀錄損壞：無法分辨哪些內容由本工具寫入，不可繼續掃描或輸出。"""


@dataclass(frozen=True)
class ManagedFile:
    """一個由本工具寫入的檔案；``keys`` 為 ``None`` 時是腳本，以整檔判斷。"""

    sha256: str
    original: bytes | None  # 寫入前的來源內容；檔案由本工具新建時為 None
    keys: Mapping[str, str] | None = None  # 鍵 → 寫入值的雜湊
    reapply: Mapping[str, str] | None = None  # 使用者同意重新套用的實例與內容


@dataclass(frozen=True)
class RestoredFile:
    """還原後的來源內容；``content`` 為 ``None`` 代表來源原本沒有這個檔案。"""

    content: bytes | None
    current_sha256: str
    manual_keys: frozenset[str] = field(default_factory=frozenset)
    # 整個檔案視為手動修改：腳本和部署內容不同（``content`` 仍是寫入前的原始內容），
    # 或語系檔被改成無法逐鍵比對的內容（``content`` 是現有內容）
    manual_file: bool = False
    # 腳本仍是使用者同意重新套用的那一版；同意不延伸到之後的內容
    reapply_allowed: bool = False


@dataclass(frozen=True)
class ManagedStatus:
    """受管檔案目前的狀態，不受本次有沒有候選譯文影響；路徑相對模組包根目錄。"""

    manual: tuple[str, ...]  # 部署後被手動修改的腳本，或語系檔的 ``檔案:鍵``
    deleted: tuple[str, ...]  # 部署後被刪除的檔案


def content_hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def value_hash(value: Any) -> str:
    return content_hash(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def dump_lang(values: Mapping[str, Any]) -> bytes:
    return (json.dumps(values, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def load_managed_files(
    kubejs_root: Path, *, allow_interrupted: bool = False
) -> dict[str, ManagedFile]:
    """讀取部署紀錄；沒有紀錄時回傳空字典，紀錄損壞、缺少清單或上次部署未完成時拒絕。

    只有回復程式可用 ``allow_interrupted`` 讀取未完成部署的紀錄。
    """
    folder = kubejs_root / MANAGED_DIR
    manifest = folder / _MANIFEST
    if not folder.exists():
        return {}
    marker = kubejs_root / DEPLOYING_MARKER
    if marker.exists() and not allow_interrupted:
        raise ManagedKubejsError(
            "上次部署沒有完成，分不出哪些內容已寫入；請先用該次備份回復，"
            f"或重新套用同一份 overlay。備份位置記在：{marker}"
        )
    try:
        return parse_managed_files(manifest.read_bytes(), folder)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ManagedKubejsError(
            f"部署紀錄無法使用：{manifest}（{exc}）。請從備份或上一份 overlay 還原整個 "
            f"{MANAGED_DIR} 資料夾；確定要放棄紀錄時才刪除它，之後既有內容都會視為來源"
        ) from exc


def parse_managed_files(manifest: bytes, folder: Path) -> dict[str, ManagedFile]:
    """解析紀錄內容，並從 ``folder`` 讀取它引用的原始檔；內容不符時拋出例外。"""
    data = json.loads(manifest.decode("utf-8"))
    if data["schema"] != _SCHEMA:
        raise ValueError(f"不支援的格式：{data['schema']}")
    return {
        _checked_path(relative): ManagedFile(
            entry["sha256"],
            _read_original(folder, entry["original_sha256"]),
            entry.get("keys"),
            entry.get("reapply"),
        )
        for relative, entry in data["files"].items()
    }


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
    """把紀錄與原始檔寫進尚未發布的 overlay；直接覆寫，不可用在模組包。"""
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
        if managed.reapply is not None:
            entries[relative]["reapply"] = dict(managed.reapply)
    (folder / _MANIFEST).write_bytes(_dump_manifest(entries))


def _dump_manifest(entries: Mapping[str, Any]) -> bytes:
    data = {"schema": _SCHEMA, "files": entries}
    return (json.dumps(data, ensure_ascii=False, indent=1) + "\n").encode("utf-8")


def _manifest_entries(manifest: bytes | None) -> dict[str, dict[str, Any]]:
    """紀錄的原始項目；``None`` 代表沒有紀錄。"""
    return {} if manifest is None else json.loads(manifest.decode("utf-8"))["files"]


def manifest_with_reapply(kubejs_root: Path, relatives: Iterable[str]) -> bytes:
    """現有紀錄加上「同意重新套用目前內容」；其他項目原樣保留，不寫入磁碟。"""
    entries = _manifest_entries((kubejs_root / MANAGED_DIR / _MANIFEST).read_bytes())
    for relative in relatives:
        current = content_hash((kubejs_root / relative).read_bytes())
        entries[relative]["reapply"] = _consent(kubejs_root, current)
    return _dump_manifest(entries)


def manifest_keeping(
    before: bytes | None, deployed: bytes, relatives: Iterable[str]
) -> tuple[bytes | None, frozenset[str]]:
    """部署前的紀錄，加上指定檔案在這次部署的項目。

    回傳紀錄內容與它引用的原始檔雜湊；沒有項目要加入時原樣回傳部署前的紀錄。
    """
    added = _manifest_entries(deployed)
    kept = {name: added[name] for name in relatives if name in added}
    if not kept:
        return before, frozenset()
    entries = dict(sorted({**_manifest_entries(before), **kept}.items()))
    originals = {entry["original_sha256"] for entry in entries.values()}
    return _dump_manifest(entries), frozenset(originals - {None})


def same_entries(manifest: bytes, other: bytes) -> set[str]:
    """兩份紀錄裡項目完全相同的檔案。"""
    entries = _manifest_entries(other)
    return {n for n, e in _manifest_entries(manifest).items() if entries.get(n) == e}


def _consent(kubejs_root: Path, current: str) -> dict[str, str]:
    """只認這個實例資料夾裡的這一版內容；複製到別處或再被修改都不算。"""
    instance = os.path.normcase(kubejs_root.resolve())
    return {
        "sha256": current,
        "instance_sha256": content_hash(instance.encode("utf-8", "surrogatepass")),
    }


def managed_status(
    managed: Mapping[str, ManagedFile], restored: Mapping[str, RestoredFile]
) -> ManagedStatus:
    manual: list[str] = []
    for relative, source in restored.items():
        if source.manual_file:
            manual.append(f"kubejs/{relative}")
        manual.extend(f"kubejs/{relative}:{key}" for key in source.manual_keys)
    deleted = (f"kubejs/{relative}" for relative in managed if relative not in restored)
    return ManagedStatus(tuple(sorted(manual)), tuple(sorted(deleted)))


def restore_managed_files(
    kubejs_root: Path, managed: Mapping[str, ManagedFile]
) -> dict[str, RestoredFile]:
    """把模組包現有的受管檔案還原成來源內容（只在記憶體中）；已不存在的檔案不列入。

    檔案存在卻讀不到時拋出 ``ManagedKubejsError``：無法確認有沒有手動修改。
    """
    restored: dict[str, RestoredFile] = {}
    for relative, entry in managed.items():
        path = kubejs_root / relative
        if not path.is_file():
            continue
        try:
            current = path.read_bytes()
        except OSError as exc:
            raise ManagedKubejsError(f"讀不到先前部署的檔案：{path}（{exc}）") from exc
        if entry.keys is None:
            allowed = entry.reapply == _consent(kubejs_root, content_hash(current))
            restored[relative] = _restore_script(current, entry, allowed=allowed)
        else:
            restored[relative] = _restore_lang(current, entry)
    return restored


def _restore_script(
    current: bytes, entry: ManagedFile, *, allowed: bool
) -> RestoredFile:
    """來源一律是寫入前的原始檔，不猜測現有內容是否含譯文。

    改寫過的譯文無法可靠辨認，猜錯會把譯文當成原文並覆蓋手動修改；換回原文也可能是刻意不要
    譯文。所以只要內容不是本工具寫入的，就視為手動修改；例外是使用者同意重新套用的那一版。
    """
    digest = content_hash(current)
    if digest == entry.sha256:
        return RestoredFile(entry.original, digest)
    return RestoredFile(
        entry.original, digest, manual_file=not allowed, reapply_allowed=allowed
    )


def _restore_lang(current: bytes, entry: ManagedFile) -> RestoredFile:
    digest = content_hash(current)
    original = _lang_values(entry.original) if entry.original is not None else {}
    values = _lang_values(current)
    if original is None or values is None:
        # 無法逐鍵比對的內容不動，交給後續讀取流程照常回報
        return RestoredFile(current, digest, manual_file=digest != entry.sha256)
    source: dict[str, Any] = {}
    manual: set[str] = set()
    written = entry.keys or {}
    for key, value in values.items():
        if written.get(key) == value_hash(value):
            if key in original:
                source[key] = original[key]
            continue
        source[key] = value
        if key in written or key not in original or original[key] != value:
            manual.add(key)
    if source == original:
        return RestoredFile(entry.original, digest, frozenset(manual))
    return RestoredFile(dump_lang(source), digest, frozenset(manual))


def _lang_values(content: bytes) -> dict[str, Any] | None:
    try:
        values = json.loads(content.decode("utf-8-sig"))
    except (UnicodeError, ValueError):
        return None
    return values if isinstance(values, dict) else None


__all__ = [
    "DEPLOYING_MARKER",
    "MANAGED_DIR",
    "ManagedFile",
    "ManagedKubejsError",
    "ManagedStatus",
    "RestoredFile",
    "content_hash",
    "dump_lang",
    "load_managed_files",
    "managed_status",
    "manifest_keeping",
    "manifest_with_reapply",
    "parse_managed_files",
    "restore_managed_files",
    "same_entries",
    "value_hash",
    "write_managed_files",
]
