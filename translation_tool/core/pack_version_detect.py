"""從模組包來源（資料夾或 zip）讀出 Minecraft 遊戲版本，並提供版本選項清單。

支援的模組包描述檔（只讀取、不執行任何內容）：
- ``manifest.json``（CurseForge：``minecraft.version``）
- ``modrinth.index.json``（Modrinth：``dependencies.minecraft``）
- ``mmc-pack.json``（MultiMC／Prism：``net.minecraft`` 元件的 ``version``）
- ``minecraftinstance.json``（CurseForge App：``baseModLoader.minecraftVersion``）
- ``instance.cfg``（Prism／MultiMC：``IntendedVersion``）

偵測只看來源本身與前兩層子資料夾／zip 內的同層檔案，不掃描整個模組包，確保成本有上限。
"""

from __future__ import annotations

import json
import re
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path

from translation_tool.core.pack_format_lookup import load_table

_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+){1,2}$")
_DESCRIPTOR_NAMES = frozenset(
    {
        "manifest.json",
        "modrinth.index.json",
        "mmc-pack.json",
        "minecraftinstance.json",
        "instance.cfg",
    }
)
_GAME_DIRECTORY_NAMES = frozenset({".minecraft", "minecraft"})
_MAX_DEPTH = 2
_MAX_ENTRIES = 5000
_MAX_DESCRIPTOR_BYTES = 5 * 1024 * 1024


def _valid(version: object) -> str | None:
    if isinstance(version, str) and _VERSION_RE.match(version.strip()):
        return version.strip()
    return None


def _nested_value(data: dict[str, object], parent: str, child: str) -> object | None:
    """Read a nested descriptor field only when its parent has object shape."""
    nested = data.get(parent)
    if not isinstance(nested, dict):
        return None
    return nested.get(child)


def _parse_descriptor(name: str, text: str) -> str | None:
    """依描述檔名稱取出版本；格式不符或損毀時回傳 None（不拋出例外）。"""
    try:
        if name == "instance.cfg":
            for line in text.splitlines():
                key, _, value = line.partition("=")
                if key.strip() == "IntendedVersion":
                    return _valid(value)
            return None
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    if name == "manifest.json":
        return _valid(_nested_value(data, "minecraft", "version"))
    if name == "modrinth.index.json":
        return _valid(_nested_value(data, "dependencies", "minecraft"))
    if name == "mmc-pack.json":
        components = data.get("components")
        if not isinstance(components, list):
            return None
        for component in components:
            if isinstance(component, dict) and component.get("uid") == "net.minecraft":
                return _valid(component.get("version"))
        return None
    if name == "minecraftinstance.json":
        base_version = _nested_value(data, "baseModLoader", "minecraftVersion")
        return _valid(base_version or data.get("gameVersion"))
    return None


def _from_directory(root: Path) -> str | None:
    """依序檢查來源資料夾與前兩層子資料夾；先找到的描述檔優先。"""
    frontier = [root]
    scanned = 0
    for _depth in range(_MAX_DEPTH + 1):
        next_frontier: list[Path] = []
        for folder in frontier:
            try:
                children = list(folder.iterdir())
            except OSError:
                continue
            for child in children:
                scanned += 1
                if scanned > _MAX_ENTRIES:
                    return None
                if child.is_file() and child.name in _DESCRIPTOR_NAMES:
                    if child.stat().st_size > _MAX_DESCRIPTOR_BYTES:
                        continue
                    version = _parse_descriptor(
                        child.name, child.read_text(encoding="utf-8", errors="replace")
                    )
                    if version:
                        return version
                elif child.is_dir() and not child.is_symlink():
                    next_frontier.append(child)
        frontier = next_frontier
    return None


def _from_zip(path: Path) -> str | None:
    with zipfile.ZipFile(path) as archive:
        for index, info in enumerate(archive.infolist()):
            if index >= _MAX_ENTRIES:
                break
            parts = info.filename.strip("/").split("/")
            if len(parts) > _MAX_DEPTH + 1 or parts[-1] not in _DESCRIPTOR_NAMES:
                continue
            if info.file_size > _MAX_DESCRIPTOR_BYTES:
                continue
            text = archive.read(info).decode("utf-8", errors="replace")
            version = _parse_descriptor(parts[-1], text)
            if version:
                return version
    return None


def detect_minecraft_version(source: str | None) -> str | None:
    """回傳來源模組包的遊戲版本；無法判斷時回傳 None（由使用者手動輸入）。"""
    if not source or not source.strip():
        return None
    path = Path(source.strip())
    try:
        if path.is_dir():
            return _from_directory(path)
        if path.is_file() and path.suffix.lower() == ".zip":
            return _from_zip(path)
    except (OSError, zipfile.BadZipFile, ValueError):
        return None
    return None


def known_minecraft_versions() -> list[str]:
    """版本下拉選單的選項：對照表中所有區間端點（新版在前），供依輸入前綴過濾。"""
    found: set[tuple[int, ...]] = set()
    for row in load_table():
        found.add(row.low)
        found.add(row.high)
    return [
        ".".join(str(part) for part in parts) for parts in sorted(found, reverse=True)
    ]


@dataclass(frozen=True)
class PackIdentity:
    """模組包描述檔記載的身分；``version`` 是遊戲版本。"""

    name: str
    version: str
    loader: str
    descriptor: str


def _identity_from_file(path: Path) -> PackIdentity | None:
    try:
        if path.stat().st_size > _MAX_DESCRIPTOR_BYTES:
            return None
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    version = _parse_descriptor(path.name, text)
    if version is None:
        return None
    if path.name == "instance.cfg":
        lines = (line.partition("=") for line in text.splitlines())
        data = {key.strip(): value.strip() for key, _, value in lines}
    else:
        data = json.loads(text)  # 能讀出版本，必定是有效的 JSON 物件
    name = data.get("name")
    return PackIdentity(
        name=name.strip() if isinstance(name, str) and name.strip() else "",
        version=version,
        loader=_loader_text(data),
        descriptor=path.name,
    )


# Prism／MultiMC 的載入器元件
_LOADER_COMPONENTS = {
    "net.neoforged": "neoforge",
    "net.minecraftforge": "forge",
    "net.fabricmc.fabric-loader": "fabric-loader",
    "org.quiltmc.quilt-loader": "quilt-loader",
}


def _loader_text(data: dict[str, object]) -> str:
    """CurseForge、Modrinth 與 Prism／MultiMC 描述檔記載的載入器；沒有記載時回傳空字串。"""
    components = data.get("components")
    if isinstance(components, list):
        return "、".join(
            f"{_LOADER_COMPONENTS[item['uid']]} {item.get('version') or ''}".strip()
            for item in components
            if isinstance(item, dict) and str(item.get("uid")) in _LOADER_COMPONENTS
        )
    loaders = _nested_value(data, "minecraft", "modLoaders")
    if isinstance(loaders, list):
        ids = [item.get("id") for item in loaders if isinstance(item, dict)]
        return "、".join(item for item in ids if isinstance(item, str))
    dependencies = data.get("dependencies")
    if isinstance(dependencies, dict):
        return "、".join(
            f"{key} {value}"
            for key, value in dependencies.items()
            if key != "minecraft" and isinstance(value, str)
        )
    return ""


def read_pack_identity(source: str | None) -> PackIdentity | None:
    """讀取掃描來源所屬模組包的身分；選的是 ``mods`` 之類的子資料夾時看上一層。

    選的是單一檔案時，從它所在的資料夾看起。只看所選資料夾與上一層的描述檔，不往下找，避免把放著多個模組包的資料夾當成其中一個。
    Prism／MultiMC 把描述檔放在遊戲目錄（``.minecraft``）的外層，所以上一層是遊戲目錄時
    再看它的上一層。各層描述檔之間版本不一致時視為無法判斷；一致時，名稱與載入器取第一個有
    記載的描述檔。
    """
    if not source or not source.strip():
        return None
    folder = Path(source.strip())
    if folder.is_file():
        folder = folder.parent
    candidates = [folder, folder.parent]
    if folder.parent.name.lower() in _GAME_DIRECTORY_NAMES:
        candidates.append(folder.parent.parent)
    found = [
        identity
        for candidate in candidates
        for name in sorted(_DESCRIPTOR_NAMES)
        if (path := candidate / name).is_file()
        and (identity := _identity_from_file(path)) is not None
    ]
    if not found:
        return None
    same = all(same_minecraft_release(item.version, found[0].version) for item in found)
    if not same:
        return None
    return replace(
        found[0],
        name=next((item.name for item in found if item.name), ""),
        loader=next((item.loader for item in found if item.loader), ""),
    )


def same_minecraft_release(left: str, right: str) -> bool:
    """兩個版本是否屬於同一個發行系列（前兩段相同，例如 1.21 與 1.21.1、26.1 與 26.1.2）。"""
    return left.strip().split(".")[:2] == right.strip().split(".")[:2]


__all__ = [
    "PackIdentity",
    "detect_minecraft_version",
    "known_minecraft_versions",
    "read_pack_identity",
    "same_minecraft_release",
]
