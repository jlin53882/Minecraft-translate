"""translation_tool/core/output_bundler.py 模組。

用途：提供本檔案定義的功能與流程，供專案其他模組呼叫。
維護注意：本檔案的函式 docstring 用於維護說明，不代表行為變更。
"""

# /minecraft_translator_flet/translation_tool/core/output_bundler.py (新檔案)

import hashlib
import json
import os
import re
import stat
import time
import zipfile
from collections.abc import Generator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from translation_tool.core.bundle_sources import (
    RAW_ATTACHMENT_MODE,
    RESOURCE_PACK_MODE,
    ExtraBundleSource,
    normalize_extra_bundle_sources,
)
from translation_tool.core.guide_translation import (
    GUIDE_SUFFIXES,
    is_guideme_default_locale_alias,
    normalize_guideme_default_locale_rel,
    select_guideme_canonical_candidates,
)
from translation_tool.core.locale_path import carries_source_locale
from translation_tool.core.md_output_guard import stale_outputs
from translation_tool.core.pack_mcmeta import (
    DEFAULT_PACK_FORMAT,
    build_pack_mcmeta,
    repair_source_pack_mcmeta,
)
from translation_tool.utils.config_manager import (
    load_config,  # noqa: F401 - 測試以 monkeypatch 取代的 seam
)
from translation_tool.utils.file_replace import replace_with_retry
from translation_tool.utils.log_unit import log_error, log_info, log_warning

# ZIP 壓縮等級（zlib 1~9）。量測（150 個 mod、約 124 MB 的語言檔與貼圖）：
# level 9 耗時 8.4 s、8.72 MB；level 6 耗時 3.7 s、8.70 MB——大小幾乎相同、快 2.3 倍。
# 解壓後的檔案內容與等級無關，Minecraft 載入不受影響（#165）。
ZIP_COMPRESS_LEVEL = 6

# 打包狀態 sidecar（#165 方向 2）：放在 ZIP 旁，記錄「上次成功打包」的輸入指紋與 ZIP 雜湊。
# 絕不會進入資源包；格式版本不符一律視為無效並重建。
BUNDLE_STATE_SUFFIX = ".bundle-state.json"
BUNDLE_STATE_VERSION = 2
_HASH_CHUNK = 1024 * 1024


def _hash_file(path: str) -> str:
    """以 blake2b 串流計算檔案內容雜湊。"""
    h = hashlib.blake2b(digest_size=20)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(_HASH_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


DEFAULT_OUTPUT_ZIP_NAME = "可使用翻譯.zip"
_WINDOWS_ILLEGAL_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_PACK_METADATA_VARIANT = re.compile(r"pack_\d+\.mcmeta$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class _RawAttachmentPlan:
    """原樣附加來源的完整預檢結果。"""

    source: ExtraBundleSource
    entries: tuple[tuple[str, str], ...]
    total_bytes: int


def _archive_key(name: str) -> str:
    """以 ZIP 路徑的大小寫不敏感形式檢查碰撞。"""
    return name.replace("\\", "/").strip("/").casefold()


def _is_reparse_point(path: str) -> bool:
    """判斷 Windows junction／reparse point 與一般符號連結。"""
    if os.path.islink(path):
        return True
    try:
        attributes = getattr(os.lstat(path), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _raise_if_unsafe_source(path: str) -> None:
    if _is_reparse_point(path):
        raise ValueError(f"原樣附加來源不可包含符號連結或 junction：{path}")


def _validate_raw_archive_path(path: str, *, default: str = "") -> str:
    """正規化 raw ZIP 目標，拒絕絕對路徑、磁碟機與穿越。"""
    value = (path or default or "").replace("\\", "/").strip()
    if "\x00" in value:
        raise ValueError("原樣附加 ZIP 路徑不可包含 NUL 字元")
    if value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        raise ValueError(f"原樣附加 ZIP 路徑不可是絕對路徑：{path!r}")
    parts: list[str] = []
    for part in value.split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            raise ValueError(f"原樣附加 ZIP 路徑不可包含 ..：{path!r}")
        parts.append(part)
    return "/".join(parts)


def _raw_source_default_target(source: str) -> str:
    normalized = os.path.normpath(source)
    name = os.path.basename(normalized)
    return name or Path(normalized).name


def _readable_regular_file(path: str) -> int:
    """確認來源是一般檔案且目前可讀，回傳大小。"""
    _raise_if_unsafe_source(path)
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"原樣附加來源不是一般檔案：{path}")
        with open(path, "rb") as stream:
            stream.read(0)
    except OSError as exc:
        raise OSError(f"無法讀取原樣附加檔案 {path!r}：{exc}") from exc
    return info.st_size


def _raw_attachment_entries(
    source: ExtraBundleSource,
    exclude: frozenset[str] | None = None,
) -> tuple[tuple[tuple[str, str], ...], int]:
    """列出 raw source 的 archive path 與實體路徑，且不追蹤 reparse point。"""
    source_path = os.path.abspath(source.source)
    if not os.path.exists(source_path):
        raise FileNotFoundError(f"原樣附加來源不存在：{source.source}")
    _raise_if_unsafe_source(source_path)

    if os.path.isfile(source_path):
        relative_files = [(os.path.basename(source_path), source_path)]
    elif os.path.isdir(source_path):
        relative_files: list[tuple[str, str]] = []

        def on_walk_error(error: OSError) -> None:
            raise OSError(f"無法掃描原樣附加來源 {source.source!r}：{error}") from error

        if source.recursive:
            for root, dirs, files in os.walk(
                source_path,
                topdown=True,
                onerror=on_walk_error,
                followlinks=False,
            ):
                dirs.sort()
                files.sort()
                for directory in dirs:
                    _raise_if_unsafe_source(os.path.join(root, directory))
                for name in files:
                    full = os.path.join(root, name)
                    _raise_if_unsafe_source(full)
                    relative_files.append((os.path.relpath(full, source_path), full))
        else:
            try:
                names = sorted(os.listdir(source_path))
            except OSError as exc:
                raise OSError(f"無法讀取原樣附加來源 {source.source!r}：{exc}") from exc
            for name in names:
                full = os.path.join(source_path, name)
                if os.path.isfile(full):
                    _raise_if_unsafe_source(full)
                    relative_files.append((name, full))
    else:
        raise ValueError(f"原樣附加來源不是檔案或資料夾：{source.source}")

    target = _validate_raw_archive_path(
        source.target,
        default=""
        if os.path.isfile(source_path)
        else _raw_source_default_target(source.source),
    )
    entries: list[tuple[str, str]] = []
    total_bytes = 0
    for relative, full in relative_files:
        if exclude and _norm(full) in exclude:
            continue
        size = _readable_regular_file(full)
        relative_name = _validate_raw_archive_path(relative)
        archive_name = "/".join(part for part in (target, relative_name) if part)
        if not archive_name:
            raise ValueError(f"無法建立原樣附加 ZIP 路徑：{full}")
        entries.append((archive_name, full))
        total_bytes += size
    return tuple(entries), total_bytes


def _plan_raw_attachments(
    values: list[ExtraBundleSource],
    exclude: frozenset[str] | None = None,
) -> list[_RawAttachmentPlan]:
    plans: list[_RawAttachmentPlan] = []
    seen: dict[str, str] = {}
    for index, source in enumerate(values):
        if source.mode != RAW_ATTACHMENT_MODE:
            continue
        entries, total_bytes = _raw_attachment_entries(source, exclude)
        for archive_name, full in entries:
            key = _archive_key(archive_name)
            if key in {"pack.mcmeta", "pack.png"}:
                raise ValueError(
                    f"原樣附加來源不可覆蓋 Resource Pack 保留檔案：{archive_name}"
                )
            if key in seen:
                raise ValueError(
                    "原樣附加來源 ZIP 路徑重複："
                    f"{archive_name}（來源 {seen[key]} 與 {full}）"
                )
            seen[key] = full
        plans.append(_RawAttachmentPlan(source, entries, total_bytes))
        log_info(
            f"原樣附加來源 raw[{index}]：來源={source.source!r}，"
            f"目標={source.target or _raw_source_default_target(source.source)!r}，"
            f"遞迴={source.recursive}，掃描到 {len(entries)} 個檔案、"
            f"{total_bytes} bytes；不翻譯、不解析"
        )
    return plans


def normalize_output_zip_name(value: object) -> str:
    """設定檔的輸出檔名 → 可安全接在資料夾後的 ZIP 檔名。

    空白、不是字串、含路徑分隔字元或 Windows 不允許的字元／保留名稱時用預設；
    缺少 ``.zip`` 副檔名時補上。
    """
    name = value.strip() if isinstance(value, str) else ""
    if not name or _WINDOWS_ILLEGAL_NAME_CHARS.search(name):
        return DEFAULT_OUTPUT_ZIP_NAME
    if not name.lower().endswith(".zip"):
        name += ".zip"
    stem = name[: -len(".zip")]
    if stem.endswith(".") or stem.split(".")[0].upper() in _WINDOWS_RESERVED_NAMES:
        return DEFAULT_OUTPUT_ZIP_NAME
    return name


def _read_custom_pack_mcmeta(
    path: str | None, generated: dict[str, Any]
) -> tuple[str | None, list[str]]:
    """讀取來源資料夾的 pack.mcmeta，回傳 (要寫入 ZIP 的內容, 說明)。

    沒有來源檔：(None, [])。無法讀取、不是有效 JSON 或沒有 pack 物件：(None, [原因])，
    由呼叫端改用 ``generated``（UI 設定產生的內容）。其他情況回傳可用的內容；format 欄位
    寫成字串等問題會被修正，說明列出修正了什麼（見 ``repair_source_pack_mcmeta``）。
    """
    if not path:
        return None, []
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
    except (OSError, UnicodeDecodeError) as ex:
        return None, [f"讀取失敗：{ex}"]
    return repair_source_pack_mcmeta(content, generated)


def _zip_root_files(
    input_root_dir: str, extra_folders: list[object] | None
) -> list[str]:
    """打包時會直接落在 ZIP 根目錄的檔案（依寫入順序，後寫入者優先）。

    包含：名為 ``root`` 的子資料夾內的檔案、根目錄第一層的檔案、直接加入的額外檔案，
    以及額外資料夾第一層與其子資料夾第一層的檔案。
    """

    def entries(folder: str, *, dirs: bool) -> list[str]:
        try:
            paths = [os.path.join(folder, n) for n in sorted(os.listdir(folder))]
        except OSError:
            return []
        return [p for p in paths if os.path.isdir(p) == dirs]

    found: list[str] = []
    if os.path.isdir(input_root_dir):
        for folder in entries(input_root_dir, dirs=True):
            if os.path.basename(folder).lower() == "root":
                found += entries(folder, dirs=False)
        found += entries(input_root_dir, dirs=False)
    for raw_extra in extra_folders or []:
        extra_source = raw_extra
        try:
            extra_spec = normalize_extra_bundle_sources([raw_extra])[0]
            if extra_spec.mode != RESOURCE_PACK_MODE:
                continue
            extra_source = extra_spec.source
        except ValueError:
            # Invalid settings are reported by the bundle generator. Preview helpers
            # should remain best-effort and must not treat a mapping as a filesystem path.
            continue
        extra = extra_source
        if os.path.isfile(extra):
            found.append(extra)
        elif os.path.isdir(extra):
            found += entries(extra, dirs=False)
            for child in entries(extra, dirs=True):
                found += entries(child, dirs=False)
    return found


def find_source_pack_files(
    input_root_dir: str, extra_folders: list[object] | None
) -> tuple[str | None, str | None]:
    """來源裡既有的 (pack.mcmeta, pack.png) 路徑：會落在 ZIP 根目錄的同名檔案；沒有則為 None。

    同名時取最後寫入者（與打包時的覆蓋順序一致）。
    """
    mcmeta = png = None
    for path in _zip_root_files(input_root_dir, extra_folders):
        name = os.path.basename(path).lower()
        if name == "pack.mcmeta":
            mcmeta = path
        elif name == "pack.png":
            png = path
    return mcmeta, png


def _is_pack_file(path: str) -> bool:
    """pack.mcmeta／pack.png 已由專用步驟寫入 ZIP，一般檔案收集不可再加入。"""
    return os.path.basename(path).lower() in ("pack.mcmeta", "pack.png")


def preview_pack_mcmeta(
    input_root_dir: str,
    extra_folders: list[object] | None,
    description: str,
    pack_format: int,
    max_pack_format: int | None = None,
) -> tuple[str, str | None, list[str], bool]:
    """打包後 ZIP 內 ``pack.mcmeta`` 的預覽：(內容文字, 來源檔路徑或 None, 說明, 是否採用來源檔)。

    與打包完全相同的規則：來源有可用的 ``pack.mcmeta`` 就用它（可能經過修正，說明列出
    修正內容）；來源檔不可用時說明給出原因，內容改用 UI 設定產生。版本無效時拋出 ValueError。
    """
    generated = build_pack_mcmeta(description, pack_format, max_pack_format)
    generated_text = json.dumps(generated, ensure_ascii=False, indent=2)
    source, _png = find_source_pack_files(input_root_dir, extra_folders)
    if source is None:
        return generated_text, None, [], False
    content, notes = _read_custom_pack_mcmeta(source, generated)
    if content is None:
        return generated_text, source, notes, False
    return content, source, notes, True


def _output_path_problem(output_zip_path: str) -> str | None:
    """輸出路徑必須是 ZIP「檔案」路徑；是資料夾或空白時回傳原因，否則 None。"""
    if not (output_zip_path or "").strip():
        return "輸出 ZIP 路徑不可空白"
    if output_zip_path.endswith(("/", "\\")) or os.path.isdir(output_zip_path):
        return (
            f"輸出 ZIP 路徑是資料夾而不是檔案: {output_zip_path}"
            f"（請指定檔名，例如 {DEFAULT_OUTPUT_ZIP_NAME}）"
        )
    return None


def _output_artifacts(output_zip_path: str) -> frozenset[str]:
    """打包自己產生的檔案（ZIP、暫存 ZIP、狀態檔與其暫存）。

    輸出 ZIP 放在來源資料夾內時（預設就是），這些檔案不得被當成來源掃描或寫進 ZIP：
    暫存 ZIP 正在被寫入，掃到它會把自己再壓一次（卡住或壞掉），也會讓指紋每次都不同。
    """
    state = _state_path(output_zip_path)
    return frozenset(
        _norm(p)
        for p in (output_zip_path, output_zip_path + ".tmp", state, state + ".tmp")
    )


# 打包留下的暫存／狀態檔，不論屬於哪個輸出 ZIP 都不是來源（例如以前用別的檔名輸出、
# 失敗時殘留的 other.zip.tmp）。
_STRAY_SUFFIXES = (".zip.tmp", BUNDLE_STATE_SUFFIX, BUNDLE_STATE_SUFFIX + ".tmp")


def _is_artifact(path: str, exclude: frozenset[str] | None) -> bool:
    if os.path.basename(path).lower().endswith(_STRAY_SUFFIXES):
        return True
    return bool(exclude) and _norm(path) in exclude


def _walk_files(
    folder: str, exclude: frozenset[str] | None = None
) -> list[tuple[str, str]]:
    """遞迴列出資料夾內的 (相對路徑, 絕對路徑)，排序以確保指紋穩定。"""
    found: list[tuple[str, str]] = []
    for root, dirs, files in os.walk(folder):
        dirs.sort()
        for name in sorted(files):
            full = os.path.join(root, name)
            if _is_artifact(full, exclude):
                continue
            found.append((os.path.relpath(full, folder).replace("\\", "/"), full))
    return found


def _is_invalid_pack_metadata_entry(archive_name: str) -> bool:
    """判斷一般來源檔是否會製造非法的 pack metadata 路徑。"""
    normalized = archive_name.replace("\\", "/").strip("/")
    basename = normalized.rsplit("/", 1)[-1]
    if basename.lower() == "pack.mcmeta":
        return normalized.lower() != "pack.mcmeta"
    return bool(_PACK_METADATA_VARIANT.fullmatch(basename))


def _normalize_archive_name(archive_name: str) -> str:
    """將 Resource Pack ZIP 內的相對路徑正規化。

    一鍵流水線會先建立 staging，但單獨打包與其他頁面可以直接呼叫
    ``bundle_outputs_generator``。最終打包層也必須套用同一個 GuideME
    路徑契約，避免舊輸出繞過 staging 後重新產生 ``guides/_zh_tw``。
    """

    return normalize_guideme_default_locale_rel(Path(archive_name)).as_posix()


def _folder_candidates(
    folder_path: str,
    base_path_in_zip: str,
    exclude: frozenset[str] | None = None,
    source_locale_skipped: list[str] | None = None,
) -> Iterator[tuple[bool, str, str]]:
    """回傳資料夾內的 (是否為 GuideME 舊別名, ZIP 路徑, 實體路徑)。

    路徑仍帶 ``en_us``／``zh_cn`` 語系記號的檔案不屬於繁中資源包，與一鍵流水線的打包暫存
    用同一條規則略過；有傳入 ``source_locale_skipped`` 時把略過的 ZIP 路徑記進去。
    """
    for relative_path, file_path in _walk_files(folder_path, exclude):
        raw_archive_name = os.path.join(base_path_in_zip, relative_path).replace(
            "\\", "/"
        )
        is_legacy_guideme_alias = is_guideme_default_locale_alias(
            Path(raw_archive_name)
        )
        archive_name = _normalize_archive_name(raw_archive_name)
        if _is_invalid_pack_metadata_entry(archive_name):
            continue
        if "/" not in archive_name and _is_pack_file(archive_name):
            continue
        if carries_source_locale(archive_name, GUIDE_SUFFIXES):
            if source_locale_skipped is not None:
                source_locale_skipped.append(archive_name)
            continue
        yield is_legacy_guideme_alias, archive_name, file_path


def _resource_pack_folders(
    input_root_dir: str, extra_folders: list[object] | None
) -> tuple[list[tuple[str, str, str]], list[str]]:
    """選出可寫入 Resource Pack 的 assets 根目錄。

    輸入可能來自 pipeline staging（直接有 ``assets/``），也可能帶有一層
    legacy/extraction wrapper（例如 ``translated/assets/`` 或 ``root/assets/``）。
    wrapper 只在這裡被剝掉；``data/``、``other_output/`` 與任意散落根目錄檔案
    不會被當成資源包內容。
    """
    folders: list[tuple[str, str, str]] = []
    ignored: list[str] = []
    seen: set[str] = set()

    _inspect_resource_pack_container(
        input_root_dir,
        "input",
        include_children=True,
        folders=folders,
        ignored=ignored,
        seen=seen,
    )
    for index, raw_extra in enumerate(extra_folders or []):
        try:
            extra_spec = normalize_extra_bundle_sources([raw_extra])[0]
        except ValueError:
            ignored.append(str(raw_extra))
            continue
        if extra_spec.mode != RESOURCE_PACK_MODE:
            continue
        extra = extra_spec.source
        label = f"extra[{index}]"
        if os.path.isfile(extra):
            if not _is_pack_file(extra) and not _is_artifact(extra, None):
                ignored.append(extra)
        elif os.path.isdir(extra):
            _inspect_resource_pack_container(
                extra,
                label,
                include_children=True,
                folders=folders,
                ignored=ignored,
                seen=seen,
            )
        elif os.path.exists(extra):
            ignored.append(extra)
        else:
            ignored.append(extra)

    return folders, ignored


def _add_resource_pack_folder(
    folders: list[tuple[str, str, str]], seen: set[str], label: str, path: str
) -> None:
    if not os.path.isdir(path):
        return
    key = _norm(path)
    if key in seen:
        return
    seen.add(key)
    folders.append((label, path, "assets"))


def _has_resource_pack_files(path: str) -> bool:
    return any(_walk_files(path))


def _inspect_resource_pack_container(
    container: str,
    label: str,
    *,
    include_children: bool,
    folders: list[tuple[str, str, str]],
    ignored: list[str],
    seen: set[str],
) -> None:
    if not os.path.isdir(container):
        return
    basename = os.path.basename(container.rstrip("/\\")).lower()
    if basename == "assets":
        _add_resource_pack_folder(folders, seen, label, container)
        return
    if basename == "root":
        _add_resource_pack_folder(
            folders, seen, f"{label}/assets", os.path.join(container, "assets")
        )
        return

    _add_resource_pack_folder(
        folders, seen, f"{label}/assets", os.path.join(container, "assets")
    )
    if not include_children:
        return
    try:
        children = sorted(os.listdir(container))
    except OSError:
        return
    for child in children:
        child_path = os.path.join(container, child)
        if not os.path.isdir(child_path):
            continue
        child_lower = child.lower()
        if child_lower in {"assets", "root"}:
            _inspect_resource_pack_container(
                child_path,
                f"{label}/{child}",
                include_children=False,
                folders=folders,
                ignored=ignored,
                seen=seen,
            )
        elif child_lower in {"data", "other_output", "meta-inf", "nested"}:
            if _has_resource_pack_files(child_path):
                ignored.append(child_path)
        elif os.path.isdir(os.path.join(child_path, "assets")):
            _add_resource_pack_folder(
                folders,
                seen,
                f"{label}/{child}/assets",
                os.path.join(child_path, "assets"),
            )
        elif _has_resource_pack_files(child_path):
            ignored.append(child_path)


def _collect_sources(
    input_root_dir: str,
    extra_folders: list[object] | None,
    exclude: frozenset[str] | None = None,
    raw_plans: list[_RawAttachmentPlan] | None = None,
) -> list[tuple[str, str, str]]:
    """列出 Resource Pack 允許進入 ZIP 的來源檔。"""
    folders, _ignored = _resource_pack_folders(input_root_dir, extra_folders)
    sources: list[tuple[str, str, str]] = []
    for label, folder, base in folders:
        for _is_legacy, archive_name, full in _folder_candidates(folder, base, exclude):
            sources.append((label, archive_name, full))

    pack_mcmeta, pack_png = find_source_pack_files(input_root_dir, extra_folders)
    for path in (pack_mcmeta, pack_png):
        if path and not _is_artifact(path, exclude):
            sources.append(("pack-metadata", os.path.basename(path).lower(), path))
    for index, plan in enumerate(raw_plans or []):
        for archive_name, full in plan.entries:
            sources.append((f"raw[{index}]", archive_name, full))
    return sources


def _source_locale_skip_message(skipped: list[str]) -> str:
    """略過原文語系檔的日誌：數量與前幾個路徑，讓使用者知道來源裡還有未整理的檔案。"""

    examples = "、".join(skipped[:3])
    more = " 等" if len(skipped) > 3 else ""
    return (
        f"警告：略過 {len(skipped)} 個路徑仍帶 en_us／zh_cn 語系的檔案"
        f"（繁中資源包不收錄，jar 內原檔不受影響）：{examples}{more}"
    )


def _stale_guide_message(resource_folders: list[tuple[str, str, str]]) -> str:
    """指南輸出裡最近一次發布沒有重新產生的舊檔；照樣打包，只提醒。沒有時回傳空字串。"""
    stale: list[str] = []
    seen: set[str] = set()
    for _label, folder, _base in resource_folders:
        assets = Path(folder)
        # 輸出可能多包一層（``root/assets/``），紀錄檔放在輸出資料夾最上層
        for output in list(assets.parents)[:2]:
            for path in stale_outputs(output):
                target = output / path
                key = _norm(str(target))
                if target.is_relative_to(assets) and key not in seen:
                    seen.add(key)
                    stale.append(path)
    if not stale:
        return ""
    more = " 等" if len(stale) > 3 else ""
    return (
        f"警告：{len(stale)} 個指南檔是之前輸出的舊檔（最近一次發布沒有可用的譯文），"
        f"仍會打包：{'、'.join(stale[:3])}{more}；不需要時請先刪除"
    )


def _plan_resource_pack_writes(
    resource_folders: list[tuple[str, str, str]],
    exclude: frozenset[str] | None = None,
    source_locale_skipped: list[str] | None = None,
) -> dict[str, list[tuple[str, str]]]:
    """建立跨所有來源資料夾共用的 Resource Pack 寫入計畫。

    同一個 canonical ZIP 路徑若同時有 GuideME 新路徑與舊別名，無論來源
    資料夾順序如何，都只保留 canonical 內容。其他真正相同輸出路徑的來源
    仍保留既有的 ``_1`` 衝突策略。
    """
    grouped: dict[str, list[tuple[int, bool, str, str]]] = {}
    sequence = 0
    for _folder_index, (_label, folder, base) in enumerate(resource_folders):
        folder_key = _norm(folder)
        for is_legacy, archive_name, file_path in _folder_candidates(
            folder, base, exclude, source_locale_skipped
        ):
            grouped.setdefault(archive_name, []).append(
                (sequence, is_legacy, file_path, folder_key)
            )
            sequence += 1

    selected: list[tuple[int, str, str, str]] = []
    for archive_name, candidates in grouped.items():
        chosen = select_guideme_canonical_candidates(
            [(candidate[1], candidate) for candidate in candidates]
        )
        selected.extend((item[0], archive_name, item[2], item[3]) for item in chosen)

    selected.sort(key=lambda item: item[0])
    by_folder: dict[str, list[tuple[str, str]]] = {}
    for _sequence, archive_name, file_path, folder_key in selected:
        by_folder.setdefault(folder_key, []).append((archive_name, file_path))
    return by_folder


def inspect_extra_bundle_sources(values: list[object] | None) -> list[dict[str, Any]]:
    """預覽額外來源的實際檔案數、大小與錯誤。

    這個函式供三個 UI 入口共用。Resource Pack 模式只預覽會被既有
    ``assets/`` 規則接受的檔案；raw 模式則預覽全部一般檔案，並套用與正式
    打包相同的路徑／連結安全檢查。
    """
    specs = normalize_extra_bundle_sources(values)
    raw_by_source: dict[int, _RawAttachmentPlan] = {}
    raw_errors: dict[int, str] = {}
    for spec in specs:
        if spec.mode != RAW_ATTACHMENT_MODE:
            continue
        try:
            plan = _plan_raw_attachments([spec])[0]
        except (OSError, ValueError) as exc:
            raw_errors[id(spec)] = str(exc)
        else:
            raw_by_source[id(spec)] = plan
    results: list[dict[str, Any]] = []
    for spec in specs:
        item: dict[str, Any] = {
            "source": spec.source,
            "mode": spec.mode,
            "recursive": spec.recursive,
            "target": spec.target or _raw_source_default_target(spec.source),
            "files": 0,
            "bytes": 0,
            "valid": True,
            "error": None,
        }
        try:
            if spec.mode == RAW_ATTACHMENT_MODE:
                if id(spec) in raw_errors:
                    raise ValueError(raw_errors[id(spec)])
                plan = raw_by_source.get(id(spec))
                if plan is None:
                    entries, total_bytes = _raw_attachment_entries(spec)
                else:
                    entries, total_bytes = plan.entries, plan.total_bytes
                item["files"] = len(entries)
                item["bytes"] = total_bytes
            else:
                if not os.path.exists(spec.source):
                    raise FileNotFoundError(f"額外來源不存在：{spec.source}")
                folders, ignored = _resource_pack_folders("", [spec])
                item["ignored"] = ignored
                candidates = [
                    candidate
                    for _label, folder, base in folders
                    for candidate in _folder_candidates(folder, base)
                ]
                item["files"] = len(candidates)
                item["bytes"] = sum(
                    os.path.getsize(path) for _old, _name, path in candidates
                )
                if not candidates:
                    item["warning"] = (
                        "找不到可加入的 assets/ 檔案；若要保留來源內全部檔案，"
                        "請改用原樣附加"
                    )
                if os.path.isfile(spec.source) and _is_pack_file(spec.source):
                    item["files"] = 1
                    item["bytes"] = os.path.getsize(spec.source)
        except (OSError, ValueError) as exc:
            item["valid"] = False
            item["error"] = str(exc)
        results.append(item)
    return results


def _validate_resource_pack_entries(
    names: list[str], allowed_raw_entries: set[str] | None = None
) -> None:
    """驗證 Resource Pack 與明確 raw 附件的最終 ZIP 路徑。"""
    normalized = [name.replace("\\", "/").strip("/") for name in names]
    if normalized.count("pack.mcmeta") != 1:
        raise ValueError("Resource Pack ZIP 必須恰好包含一個根目錄 pack.mcmeta")

    allowed_raw = {_archive_key(name) for name in (allowed_raw_entries or set())}
    invalid: list[str] = []
    for name in normalized:
        lowered = name.lower()
        top = lowered.split("/", 1)[0]
        if _archive_key(name) in allowed_raw:
            continue
        if (
            _is_invalid_pack_metadata_entry(name)
            or top in {"data", "other_output"}
            or (name not in {"pack.mcmeta", "pack.png"} and top != "assets")
        ):
            invalid.append(name)
    if invalid:
        raise ValueError(
            "Resource Pack ZIP 含不合法的非 assets 路徑: "
            + ", ".join(sorted(set(invalid))[:5])
        )


def _compute_fingerprint(
    sources: list[tuple[str, str, str]],
    description: str,
    pack_format: int,
    max_pack_format: int | None,
    pack_image_path: str | None,
) -> str | None:
    """計算打包輸入指紋；涵蓋內容（非 mtime）、相對路徑、pack 參數與壓縮設定。

    任一來源檔讀取失敗時回傳 None（呼叫端必須重建，且不記錄狀態）。
    """
    h = hashlib.blake2b(digest_size=32)

    def feed(record: object) -> None:
        h.update(json.dumps(record, ensure_ascii=False).encode("utf-8"))
        h.update(b"\n")

    feed(
        [
            "bundle-fingerprint",
            BUNDLE_STATE_VERSION,
            zipfile.ZIP_DEFLATED,
            ZIP_COMPRESS_LEVEL,
            description,
            pack_format,
            max_pack_format,
        ]
    )
    try:
        if pack_image_path and os.path.exists(pack_image_path):
            feed(
                [
                    "pack_image",
                    os.path.splitext(pack_image_path)[1].lower(),
                    _hash_file(pack_image_path),
                ]
            )
        else:
            feed(["pack_image", None])
        for label, rel, full in sources:
            feed([label, rel, os.path.getsize(full), _hash_file(full)])
    except OSError:
        return None
    return h.hexdigest()


def _state_path(output_zip_path: str) -> str:
    return output_zip_path + BUNDLE_STATE_SUFFIX


def _load_reusable_state(output_zip_path: str, fingerprint: str) -> bool:
    """判斷輸出 ZIP 是否可沿用：狀態有效、指紋相同，且 ZIP 內容未被刪除／改動。"""
    try:
        with open(_state_path(output_zip_path), "r", encoding="utf-8") as f:
            state = json.load(f)
        if (
            not isinstance(state, dict)
            or state.get("version") != BUNDLE_STATE_VERSION
            or state.get("fingerprint") != fingerprint
            or not os.path.isfile(output_zip_path)
            or state.get("zip_size") != os.path.getsize(output_zip_path)
        ):
            return False
        # 輸出 ZIP 是使用者成品：每次沿用都以雜湊確認內容未被改動（讀取 + BLAKE2，
        # 遠比重新掃描／壓縮／寫出便宜），即使大小與 mtime 被刻意保持相同也能偵測。
        return state.get("zip_hash") == _hash_file(output_zip_path)
    except (OSError, ValueError):
        return False


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as ex:
        log_warning(f"無法移除 {path}: {ex!r}")


def _commit_state(output_zip_path: str, fingerprint: str) -> None:
    """ZIP 已完整落地後才呼叫：以暫存檔＋原子替換寫入狀態 sidecar。"""
    state = {
        "version": BUNDLE_STATE_VERSION,
        "fingerprint": fingerprint,
        "zip_size": os.path.getsize(output_zip_path),
        "zip_hash": _hash_file(output_zip_path),
    }
    final = _state_path(output_zip_path)
    tmp = final + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    replace_with_retry(tmp, final)


class _ProgressTracker:
    """以「已處理檔案數 / 總檔案數」回報壓縮進度（約每 5% 一則，避免洗版）。"""

    def __init__(self, total: int) -> None:
        self.total = max(total, 1)
        self.done = 0
        self._every = max(1, self.total // 20)

    @property
    def progress(self) -> float:
        """目前進度（0.15~0.85）；所有階段共用，確保單調不倒退。"""
        return 0.15 + 0.7 * min(self.done, self.total) / self.total

    def advance(self) -> None:
        """記錄一個已寫入的檔案（不產生更新；用於已自行 yield 的單檔寫入）。"""
        self.done += 1

    def tick(self) -> dict[str, Any] | None:
        self.advance()
        if self.done % self._every and self.done < self.total:
            return None
        done = min(self.done, self.total)
        return {
            "progress": self.progress,
            "log": f"正在建立資源包：{done} / {self.total} 個檔案（{done * 100 // self.total}%）",
        }

    def run(self, inner: Iterator[Any]) -> Generator[dict[str, Any], None, Any]:
        """逐檔消耗內層 generator 並轉成進度更新；回傳內層的回傳值。"""
        while True:
            try:
                next(inner)
            except StopIteration as stop:
                return stop.value
            update = self.tick()
            if update:
                yield update


def _iter_add_folder_to_zip(
    zip_file: zipfile.ZipFile,
    folder_path: str,
    base_path_in_zip: str,
    seen_files: dict | None = None,
    exclude: frozenset[str] | None = None,
    planned_candidates: list[tuple[str, str]] | None = None,
) -> Generator[None, None, tuple[int, dict]]:
    """逐檔寫入 ZIP 的 generator 版本：每寫完一個檔案 yield 一次，回傳 (檔案數, seen_files)。"""
    added_count = 0
    if seen_files is None:
        seen_files = {}

    if not os.path.exists(folder_path):
        log_warning(f"打包時找不到來源資料夾: {folder_path}，將略過。")
        return 0, seen_files

    if planned_candidates is None:
        candidates = list(_folder_candidates(folder_path, base_path_in_zip, exclude))
        # 單一來源的直接呼叫仍要先寫 canonical，再略過舊別名；跨來源時由
        # _plan_resource_pack_writes 建立全域計畫，避免來源資料夾順序造成差異。
        candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    else:
        candidates = [
            (False, archive_name, file_path)
            for archive_name, file_path in planned_candidates
        ]
    for is_legacy_guideme_alias, archive_name, file_path in candidates:
        if archive_name in seen_files:
            if is_legacy_guideme_alias:
                continue
            base, ext = os.path.splitext(archive_name)
            counter = 1
            while f"{base}_{counter}{ext}" in seen_files:
                counter += 1
            archive_name = f"{base}_{counter}{ext}"

        seen_files[archive_name] = 1
        zip_file.write(file_path, archive_name)
        added_count += 1
        yield

    return added_count, seen_files


def _add_folder_to_zip(
    zip_file: zipfile.ZipFile,
    folder_path: str,
    base_path_in_zip: str,
    seen_files: dict | None = None,
) -> tuple[int, dict]:
    """將資料夾內容寫入 ZIP，並處理檔案名稱衝突。

    Args:
        zip_file: 目標 ZIP 檔案物件。
        folder_path: 要打包的來源資料夾路徑。
        base_path_in_zip: 檔案在 ZIP 內的根路徑（空字串表示直接放在根目錄）。
        seen_files: 已存在於 ZIP 的檔案名稱對照表，用於偵測命名衝突。
            若發生衝突，會自動在檔名後缀 `_1`、`_2`... 進行區分。
            格式為 `{archive_name: 1}`。

    Returns:
        tuple[int, dict]: (新增檔案數量, 更新後的 seen_files)。

    Raises:
        不拋出例外，僅記錄警告。呼叫端負責處理例外的包裝。
    """
    inner = _iter_add_folder_to_zip(zip_file, folder_path, base_path_in_zip, seen_files)
    while True:
        try:
            next(inner)
        except StopIteration as stop:
            return stop.value


def _write_pack_mcmeta(
    zip_file: zipfile.ZipFile,
    description: str,
    pack_format: int,
    max_pack_format: int | None = None,
) -> None:
    """將 pack.mcmeta 寫入 ZIP 檔案根目錄（內容規則見 ``pack_mcmeta``）。"""
    zip_file.writestr(
        "pack.mcmeta",
        json.dumps(
            build_pack_mcmeta(description, pack_format, max_pack_format),
            ensure_ascii=False,
            indent=2,
        ),
    )


def bundle_outputs_generator(
    input_root_dir: str,
    output_zip_path: str,
    description: str = "",
    pack_format: int = DEFAULT_PACK_FORMAT,
    max_pack_format: int | None = None,
    pack_image_path: str | None = None,
    extra_folders: list[object] | None = None,
    force_rebuild: bool = False,
) -> Generator[dict[str, Any], None, None]:
    """Generator that bundles output folders into a ZIP archive.

    Args:
        input_root_dir: Root folder containing source subfolders
        output_zip_path: Output path for ZIP file
        description: pack.mcmeta description field
        pack_format: pack.mcmeta 的 pack_format（整數）；1.20.2 以上另寫 supported_formats
        max_pack_format: 最大使用版本（supported_formats.max_inclusive 或 max_format）；None 用預設
        pack_image_path: Optional path to pack.png to copy into ZIP root
        extra_folders: Optional list of legacy paths or explicit source objects.
            Legacy strings keep ``resource_pack`` behavior; ``raw_attachment``
            copies every ordinary file without parsing or translating it.
        force_rebuild: True 時忽略上次打包狀態，一律重建 ZIP

    輸入（內容、路徑、pack 參數、壓縮設定）與上次成功打包相同、且輸出 ZIP 未被改動時，
    直接沿用既有 ZIP。ZIP 先寫到暫存檔、完整關閉後才原子替換，最後才記錄新狀態。
    """
    start_time = time.time()

    problem = _output_path_problem(output_zip_path)
    if problem:
        yield {"progress": 1.0, "log": f"錯誤：{problem}", "error": True}
        log_error(problem)
        return

    if not os.path.exists(input_root_dir):
        yield {
            "progress": 1.0,
            "log": f"錯誤：輸入目錄不存在: {input_root_dir}",
            "error": True,
        }
        return

    try:
        extra_sources = normalize_extra_bundle_sources(extra_folders)
    except ValueError as exc:
        yield {"progress": 1.0, "log": f"額外來源設定無效：{exc}", "error": True}
        log_error(f"額外來源設定無效：{exc}")
        return

    resource_folders, ignored_sources = _resource_pack_folders(
        input_root_dir, extra_sources
    )
    log_info(
        f"輸入目錄: {input_root_dir}，找到 Resource Pack assets 來源: "
        f"{[label for label, _path, _base in resource_folders]}"
    )

    total_files_added = 0
    raw_files_added = 0
    raw_bytes_added = 0
    yield {"progress": 0.0, "log": f"開始建立 ZIP 檔案於: {output_zip_path}"}
    for index, source in enumerate(extra_sources):
        yield {
            "progress": 0.0,
            "log": (
                f"額外來源[{index}]：來源={source.source!r}｜模式={source.mode}｜"
                f"遞迴={'是' if source.recursive else '否'}｜"
                f"ZIP 目標={source.target or '（來源名稱／檔案根目錄）'}"
            ),
        }

    if stale_message := _stale_guide_message(resource_folders):
        yield {"progress": 0.0, "log": stale_message}
        log_warning(stale_message)

    seen_files: dict = {}
    tmp_zip_path = output_zip_path + ".tmp"
    exclude = _output_artifacts(output_zip_path)
    committed = False

    try:
        raw_plans = _plan_raw_attachments(extra_sources, exclude)
        sources = _collect_sources(
            input_root_dir, extra_sources, exclude, raw_plans=raw_plans
        )
        fingerprint = _compute_fingerprint(
            sources, description, pack_format, max_pack_format, pack_image_path
        )
        if (
            fingerprint is not None
            and not force_rebuild
            and _load_reusable_state(output_zip_path, fingerprint)
        ):
            log_info(f"打包輸入未變動，沿用既有 ZIP: {output_zip_path}")
            yield {
                "progress": 1.0,
                "log": f"--- 來源與設定皆未變動，沿用上次的 ZIP：{output_zip_path} ---",
                "bundle_result": {"reused": True, "files": None},
            }
            return
        # 重建期間不得留下舊的有效狀態：任何中途失敗／取消，下次都必須重建。
        _remove_quietly(_state_path(output_zip_path))
        source_locale_skipped: list[str] = []
        write_plan = _plan_resource_pack_writes(
            resource_folders, exclude, source_locale_skipped
        )
        planned_file_count = sum(len(items) for items in write_plan.values()) + sum(
            len(plan.entries) for plan in raw_plans
        )
        tracker = _ProgressTracker(planned_file_count)

        for ignored in ignored_sources:
            if not os.path.exists(ignored):
                message = f"額外項目不存在: '{ignored}'"
            else:
                message = (
                    f"警告：略過非 Resource Pack 輸出來源 '{ignored}'（只收集 assets/）"
                )
            yield {"progress": tracker.progress, "log": message}
            log_warning(message)
        if source_locale_skipped:
            message = _source_locale_skip_message(source_locale_skipped)
            yield {"progress": tracker.progress, "log": message}
            log_warning(message)

        # Pre-check for pack.png and pack.mcmeta in folders
        skipped_pack_mcmeta = None
        skipped_pack_png = None
        pack_mcmeta_source = None
        pack_png_source = None

        pack_mcmeta_source, pack_png_source = find_source_pack_files(
            input_root_dir, extra_sources
        )

        # If pack.png/pack.mcmeta found in folders, skip UI settings and warn
        if pack_mcmeta_source:
            skipped_pack_mcmeta = pack_mcmeta_source
            yield {
                "progress": 0.01,
                "log": f"警告：pack.mcmeta 已存在於 '{pack_mcmeta_source}'，跳過 UI 設定",
            }
            log_warning(f"pack.mcmeta 已存在於 '{pack_mcmeta_source}'，跳過 UI 設定")

        if pack_png_source:
            skipped_pack_png = pack_png_source
            yield {
                "progress": 0.02,
                "log": f"警告：pack.png 已存在於 '{pack_png_source}'，跳過 UI 設定",
            }
            log_warning(f"pack.png 已存在於 '{pack_png_source}'，跳過 UI 設定")

        with zipfile.ZipFile(
            tmp_zip_path,
            "w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=ZIP_COMPRESS_LEVEL,
        ) as zf:
            # Write pack.mcmeta from folder if exists, otherwise from UI
            custom_content, custom_problems = _read_custom_pack_mcmeta(
                pack_mcmeta_source,
                build_pack_mcmeta(description, pack_format, max_pack_format),
            )
            if custom_content is not None:
                seen_files["pack.mcmeta"] = 1
                zf.writestr("pack.mcmeta", custom_content)
                total_files_added += 1
                tracker.advance()
                yield {"progress": 0.05, "log": "已寫入 pack.mcmeta（來自資料夾）"}
                log_info(f"寫入 pack.mcmeta（來自：{pack_mcmeta_source}）")
            else:
                if custom_problems:
                    yield {
                        "progress": 0.05,
                        "log": f"警告：資料夾內的 pack.mcmeta 無法使用，改用 UI 設定產生（{custom_problems[0]}）",
                    }
                seen_files["pack.mcmeta"] = 1  # 來源的壞檔不能再被當一般檔案加入
                _write_pack_mcmeta(zf, description, pack_format, max_pack_format)
                total_files_added += 1
                yield {"progress": 0.05, "log": "已寫入 pack.mcmeta"}
                log_info("已寫入 pack.mcmeta")
            for problem in custom_problems if custom_content is not None else ():
                yield {
                    "progress": 0.05,
                    "log": f"警告：資料夾內的 pack.mcmeta 已修正：{problem}",
                }

            # Write pack.png from folder if exists, otherwise from UI
            if pack_png_source:
                try:
                    ext = os.path.splitext(pack_png_source)[1].lower()
                    if ext in (".png", ".jpg", ".jpeg"):
                        seen_files["pack.png"] = 1
                        with open(pack_png_source, "rb") as src:
                            zf.writestr("pack.png", src.read())
                        total_files_added += 1
                        tracker.advance()
                        yield {"progress": 0.1, "log": "已寫入 pack.png（來自資料夾）"}
                        log_info(f"寫入 pack.png（來自：{pack_png_source}）")
                except Exception as ex:  # noqa: BLE001 - 錯誤已記錄或回報給呼叫端，不中斷整批流程
                    yield {"progress": 0.1, "log": f"讀取 pack.png 失敗: {ex}"}
            elif pack_image_path and os.path.exists(pack_image_path):
                try:
                    ext = os.path.splitext(pack_image_path)[1].lower()
                    if ext in (".png", ".jpg", ".jpeg"):
                        dest_name = "pack.png"
                        if dest_name in seen_files:
                            dest_name = "pack_1.png"
                        seen_files[dest_name] = 1
                        with open(pack_image_path, "rb") as src:
                            zf.writestr(dest_name, src.read())
                        total_files_added += 1
                        yield {"progress": 0.1, "log": f"已複製資源包圖片: {dest_name}"}
                except Exception as ex:  # noqa: BLE001 - 錯誤已記錄或回報給呼叫端，不中斷整批流程
                    yield {"progress": 0.1, "log": f"複製 pack.png 失敗: {ex}"}

            for label, full_source_path, base in resource_folders:
                yield {
                    "progress": tracker.progress,
                    "log": f"正在掃描 Resource Pack 來源: '{label}'...",
                }
                log_info(f"掃描資料夾: {full_source_path}")

                count, seen_files = yield from tracker.run(
                    _iter_add_folder_to_zip(
                        zf,
                        full_source_path,
                        base,
                        seen_files,
                        exclude,
                        write_plan.get(_norm(full_source_path), []),
                    )
                )

                if count > 0:
                    total_files_added += count
                    yield {
                        "progress": tracker.progress,
                        "log": f"成功從 '{label}' 加入 {count} 個檔案。",
                    }
                    log_info(f"從 '{label}' 加入 {count} 個檔案")
                else:
                    yield {
                        "progress": tracker.progress,
                        "log": f"警告：'{label}' 中沒有可打包的檔案。",
                    }
                    log_warning(f"'{label}' 中沒有可打包的檔案")

            raw_names = {
                archive_name
                for plan in raw_plans
                for archive_name, _full in plan.entries
            }
            for index, plan in enumerate(raw_plans):
                yield {
                    "progress": tracker.progress,
                    "log": (
                        f"正在加入原樣附加來源 raw[{index}]：{plan.source.source}；"
                        f"目標 {plan.source.target or _raw_source_default_target(plan.source.source)}；"
                        f"{len(plan.entries)} 個檔案、{plan.total_bytes} bytes；"
                        "不翻譯、不解析"
                    ),
                }
                for archive_name, file_path in plan.entries:
                    key = _archive_key(archive_name)
                    if any(_archive_key(name) == key for name in seen_files):
                        raise ValueError(
                            f"原樣附加來源 ZIP 路徑與既有輸出重複：{archive_name}"
                        )
                    # Re-read through ZipFile.write so binary data is copied as-is;
                    # the preflight already verified existence and readability.
                    zf.write(file_path, archive_name)
                    seen_files[archive_name] = 1
                    total_files_added += 1
                    raw_files_added += 1
                    raw_bytes_added += os.path.getsize(file_path)
                    update = tracker.tick()
                    if update:
                        yield update
                if plan.entries:
                    yield {
                        "progress": tracker.progress,
                        "log": (
                            f"成功從原樣附加來源 '{plan.source.source}' 加入 "
                            f"{len(plan.entries)} 個檔案。"
                        ),
                    }

        with zipfile.ZipFile(tmp_zip_path) as check:
            _validate_resource_pack_entries(check.namelist(), raw_names)
        replace_with_retry(tmp_zip_path, output_zip_path)
        committed = True
        state_warning = None
        if fingerprint is not None:
            # 狀態只是最佳化用的中繼資料：寫入失敗不得影響已成功的 ZIP，下次僅需重建。
            try:
                _commit_state(output_zip_path, fingerprint)
            except OSError as ex:
                _remove_quietly(_state_path(output_zip_path))
                _remove_quietly(_state_path(output_zip_path) + ".tmp")
                state_warning = f"無法保存打包狀態（下次會重新打包）: {ex}"
                log_warning(state_warning)

        duration = time.time() - start_time
        log_parts = [
            f"打包完成！總共 {total_files_added} 個檔案被加入 ZIP。耗時 {duration:.2f} 秒"
        ]
        if raw_plans:
            log_parts.append(
                f"原樣附加 {raw_files_added} 個檔案／{raw_bytes_added} bytes"
            )
        if skipped_pack_mcmeta:
            log_parts.append(f"跳過 pack.mcmeta（已存在於：{skipped_pack_mcmeta}）")
        if skipped_pack_png:
            log_parts.append(f"跳過 pack.png（已存在於：{skipped_pack_png}）")
        if state_warning:
            log_parts.append(state_warning)
        yield {
            "progress": 1.0,
            "log": "--- " + "；".join(log_parts) + " ---",
            # 畫面顯示用的結構化結果（與上方記錄同一組數字）
            "bundle_result": {
                "reused": False,
                "files": total_files_added,
                "raw_files": raw_files_added,
                "raw_bytes": raw_bytes_added,
                "duration_sec": round(duration, 2),
            },
        }

    except Exception as e:  # noqa: BLE001 - 錯誤已記錄或回報給呼叫端，不中斷整批流程
        log_error(f"打包時發生嚴重錯誤: {e!r}", exc_info=True)
        yield {"progress": 1.0, "log": f"打包時發生嚴重錯誤: {e!r}", "error": True}
        # 失敗時保留既有的有效 ZIP（尚未 os.replace）；僅讓狀態失效，下次必定重建。
        _remove_quietly(_state_path(output_zip_path))
    finally:
        # 取消（GeneratorExit）或例外：暫存檔不得殘留，狀態不得生效。
        if not committed:
            _remove_quietly(tmp_zip_path)
