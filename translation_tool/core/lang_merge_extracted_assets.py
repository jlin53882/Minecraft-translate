"""merge_extracted_assets 工具,解析 README。

目的 (2026-08-02):
    lang_merger.py 的階段 1 (zh_cn → zh_tw 翻譯) 處理完後,
    input_dir 內 XX_extracted/{modid}/lang/{xx_yy}.json 並未推到 minecraft 認得的
    `assets/{modid}/lang/{xx_yy}.json`。本 module 負責這個局勢:
    掃描 output_dir/lang_output/{XX_extracted,...}/ 內所有 lang 檔,
    用 Stage 1 的 merge_lang_dicts 邏輯產出 zh_tw.json,
    寫到 output_dir/lang_output/assets/{modid}/lang/zh_tw.json。

設計:
    - 抽共用 SRP:階段 1 只翻譯,階段 2 只搬 zh_tw 結果到 assets
    - user-asset priority 一律 (assets wins):zh_tw 用 merge_lang_dicts 的規則,
      人工翻譯的 zh_tw 不被覆寫
    - 失敗隔離:階段 2 錯誤不中断階段 1 結果 (語言翻譯已完成在硬碟)
    - 寬掃 _extracted/ 跟 待翻譯/ 兩個位置:en_us-only mod 的檔案
      會被 Stage 1 搬到 待翻譯/,寬掃確保全部 modid 都進 assets
"""

from __future__ import annotations

import json
import os
import re
import shutil  # 用於 pending 資產搬移
import traceback
from collections import defaultdict
from collections.abc import Generator, Iterable
from pathlib import Path
from typing import Any

from translation_tool.core.lang_codec import dump_lang_text, parse_lang_text
from translation_tool.core.lang_merge_db import merge_db_fill
from translation_tool.core.lang_merge_dict import (
    contains_cjk as stage2_contains_cjk,
)
from translation_tool.core.lang_merge_dict import (
    is_pure_english as stage2_is_pure_english,
)
from translation_tool.core.lang_merge_dict import (
    keep_fragment_padding,
    merge_lang_dicts,
)
from translation_tool.core.lang_merge_provenance import (
    provenance_batch,
    write_translation_provenance,
)
from translation_tool.core.lang_merge_quality import warn_format_mismatches
from translation_tool.core.official_locale import official_exact_translation
from translation_tool.translation_db import DbSettings
from translation_tool.utils.log_unit import log_debug, log_info, log_warning
from translation_tool.utils.safe_json_loader import load_json_auto_encoding
from translation_tool.utils.text_processor import (
    apply_replace_rules,
    recursive_translate_dict,
)

# 任何 *_extracted 結尾 (含可選版本後綴) 算會被這個 pattern 挑到
# re.match(r".*_extracted(_\w+)?$", name) 接受:
#   ae2ct_extracted
#   ae2ct_extracted_v2
#   Cobblemon-1.7.3+1.21.1_extracted
#   _cache_ae2ct_extracted
# 拒絕:
#   random
#   extracted (沒前綴)
_EXTRACTED_NAME_RE = re.compile(r".*_extracted(_\w+)?$")
_LANG_FILE_SUFFIXES = frozenset({".json", ".lang"})
_LANG_CODE_STEM = re.compile(r"^[A-Za-z_]+$")  # en_us, zh_cn, zh_tw, ru_ru ...
_STAGE2_MERGED_LANG_CODES = frozenset({"zh_cn", "zh_tw", "en_us"})


def _infer_modid_from_lang_file(lang_file: Path) -> str | None:
    """從 lang_file 路徑推導出 modid。

    規則:
      1. 若路徑含 assets/{modid}/lang/ → modid = {modid}。
      2. 否则 取 lang/ parent 的名稱 ── 包含兜底情形「{modid}/lang/」。

    Returns:
        推導出的 modid,path 推不出來則 None。
    """
    path_parts = lang_file.parts
    # 找 'lang' 這個 part 的 index
    try:
        lang_idx = len(path_parts) - 1 - path_parts[::-1].index("lang")
    except ValueError:
        return None

    if lang_idx < 1:
        return None

    modid_dir = path_parts[lang_idx - 1]  # .../{modid}/lang
    # 若是 .../assets/{modid}/lang/ → 用 {modid} (其實都同)
    return modid_dir


def _scan_extracted_lang_files(
    lang_output_dir: Path,
) -> dict[str, dict[str, list[Path]]]:
    """掃描 lang_output_dir 內 XX_extracted 子資料夾的 lang 檔案。

    退出 assets/ 子資料夾 (存為是階段 2 目標,不是來源)。

    2026-08-02 user 修正:
        寬掃兩個位置:
        1. lang_output_dir/{XX_extracted}/{modid}/lang/*.json
           - zh_tw.json 從 stage 1 寫的 (zh_cn → zh_tw 翻譯完成)
        2. lang_output_dir/待翻譯/{XX_extracted}/{modid}/lang/*.json
           - en_us.json 從 stage 1 寫的 (en_us-only mod 的原文)
        因為 stage 1 將 en_us-only mod 的 en_us 搬到 待翻譯/,而不是 _extracted/。

    Returns:
        {modid: {lang_code: [source_paths]}}
        `assets` 不會是 modid (它是被寫目標)。
    """
    result: dict[str, dict[str, list[Path]]] = defaultdict(lambda: defaultdict(list))

    if not lang_output_dir.exists():
        return dict(result)

    # 2026-08-02 user 確認:寬掃兩個位置
    scan_roots = [lang_output_dir, lang_output_dir / "待翻譯"]
    scanned_dirs: list[str] = []  # 2026-08-02 user 確認:加 log 確認掃到哪些 _extracted
    skipped_dirs = []

    for scan_root in scan_roots:
        if not scan_root.exists():
            continue
        for entry in sorted(scan_root.iterdir(), key=lambda path: path.name.casefold()):
            if not entry.is_dir():
                continue
            # 跳過 assets/ (目標資料夾)與 待翻譯整理/待翻譯 (待翻譯 已在 scan_root handle)
            if entry.name in ("assets", "待翻譯整理", "待翻譯"):
                continue
            # 只處理符合 *_extracted 結尾 (含可選版本後綴) 的子資料夾
            if not _EXTRACTED_NAME_RE.match(entry.name):
                continue

            lang_files = sorted(
                (
                    path
                    for path in entry.rglob("*")
                    if path.is_file()
                    and path.parent.name.lower() == "lang"
                    and path.suffix.lower() in _LANG_FILE_SUFFIXES
                ),
                key=lambda path: path.as_posix().casefold(),
            )
            file_count = len(lang_files)
            if file_count == 0:
                # 2026-08-02:log 哪些 _extracted 沒找到 lang 檔案(為什麼沒處理)
                log_warning(
                    f"[MergeExt→Assets] {entry.name}/* 內找不到 lang/*.json 或 lang/*.lang, 跳過"
                )
                skipped_dirs.append(entry.name)
                continue

            scanned_dirs.append(entry.name)
            for lang_file in lang_files:
                modid = _infer_modid_from_lang_file(lang_file)
                if not modid:
                    log_warning(f"[MergeExt→Assets] 推不出 modid: {lang_file}, 跳過")
                    continue
                lang_code = lang_file.stem
                if not _LANG_CODE_STEM.match(lang_code):
                    log_warning(
                        f"[MergeExt→Assets] 推不出 lang_code: {lang_file}, 跳過"
                    )
                    continue
                result[modid][lang_code].append(lang_file)

    # 2026-08-02:加彙總 log 讓 user 知道實際掃到的 _extracted dirs
    if scanned_dirs:
        log_info(
            f"[MergeExt→Assets] 掃描 _extracted dirs: {len(scanned_dirs)} 個"
            f" ({', '.join(scanned_dirs)})"
        )
    if skipped_dirs:
        log_info(
            f"[MergeExt→Assets] 跳過 (沒找到 lang/*.json 或 lang/*.lang): {len(skipped_dirs)} 個"
            f" ({', '.join(skipped_dirs)})"
        )

    return dict(result)


def _load_stage2_lang_source(
    path: Path, lang_code: str = "", *, keep_value_padding: bool = False
) -> dict[str, Any]:
    """Read one extracted language source in JSON or legacy ``.lang`` form.

    英文 ``.lang`` 與第一階段相同：短字串補回的原文保留前後空白。繁中 ``.lang`` 是第一階段
    寫出的譯文（或模組自帶的譯文），值的前後空白原樣保留（Minecraft 1.12 不修剪值）；
    ``keep_value_padding`` 讀出全部值的前後空白（英文原文查資料庫用）。
    """

    if path.suffix.lower() == ".lang":
        text = path.read_text(encoding="utf-8-sig")
        if keep_value_padding or lang_code.lower() == "zh_tw":
            data = parse_lang_text(text, keep_value_padding=True)
        elif lang_code.lower() == "en_us":
            from ..translation_db.lang_short_text_rescue import parse_english_lang

            data = parse_english_lang(text)
        else:
            data = parse_lang_text(text)
    else:
        data = load_json_auto_encoding(path)
    if not isinstance(data, dict):
        raise TypeError("語言來源無法讀取或不是 dict 格式")
    return data


def _merge_stage2_sources(
    modid: str,
    lang_code: str,
    source_paths: Iterable[Path],
    *,
    keep_value_padding: bool = False,
) -> dict[str, Any]:
    """Union all sources while keeping the deterministic first conflict winner.

    ``keep_value_padding`` 用於第二次讀英文的原始值，衝突已在第一次讀取時記錄，不再重複；
    只回傳勝出來源是 ``.lang`` 的鍵。
    """

    merged: dict[str, Any] = {}
    first_sources: dict[str, Path] = {}
    ordered_paths = sorted(source_paths, key=lambda path: path.as_posix().casefold())
    log_conflicts = not keep_value_padding
    if len(ordered_paths) > 1 and log_conflicts:
        log_warning(
            f"[MergeExt→Assets] {modid}/{lang_code}: 多個來源 {len(ordered_paths)} 個,"
            f" 採第一個 ({ordered_paths[0].as_posix()})"
        )
    for source_path in ordered_paths:
        data = _load_stage2_lang_source(
            source_path, lang_code, keep_value_padding=keep_value_padding
        )
        for key, value in data.items():
            if key in merged:
                if merged[key] != value and log_conflicts:
                    log_warning(
                        f"[MergeExt→Assets] {modid}/{lang_code}: key {key!r} "
                        f"衝突，保留先出現來源 {first_sources[key].as_posix()}"
                    )
                continue
            first_sources[key] = source_path
            merged[key] = value
    if keep_value_padding:
        # 保留前後空白的寫法只對舊版 .lang 有意義；JSON 的值本來就原樣保留，不另外查
        return {
            key: value
            for key, value in merged.items()
            if first_sources[key].suffix.lower() == ".lang"
        }
    return merged


class _LazyExistingAssets:
    """2026-08-04 B1: lazy load assets/{modid}/lang/{xx_yy}.json on-demand。

    避免 Stage 2 開始時就把幾百個 mod 的 assets 全載入記憶體。
    """

    def __init__(self, assets_dir: Path):
        self._assets_dir = assets_dir
        self._cache: dict[tuple[str, str], dict[str, Any]] = {}

    def get(self, key: tuple[str, str], default=None) -> dict[str, Any]:
        if key not in self._cache:
            modid, lang_code = key
            lang_file = self._assets_dir / modid / "lang" / f"{lang_code}.json"
            if lang_file.exists():
                data = load_json_auto_encoding(lang_file)
                self._cache[key] = dict(data) if data else {}
            else:
                self._cache[key] = {}
        return self._cache[key]

    def __contains__(self, key):
        modid, lang_code = key
        return (self._assets_dir / modid / "lang" / f"{lang_code}.json").exists()

    def __len__(self):
        return len(self._cache)


def _load_existing_assets(assets_dir: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """讀取 assets/{modid}/lang/{xx_yy}.json 全部現有資料。

    Returns:
        {(modid, lang_code): {key: value}}
    """
    result: dict[tuple[str, str], dict[str, Any]] = {}
    if not assets_dir.exists():
        return result

    for modid_dir in assets_dir.iterdir():
        if not modid_dir.is_dir():
            continue
        modid = modid_dir.name
        lang_dir = modid_dir / "lang"
        if not lang_dir.exists() or not lang_dir.is_dir():
            continue
        for lang_file in lang_dir.iterdir():
            if lang_file.suffix.lower() != ".json":
                continue
            lang_code = lang_file.stem
            data = load_json_auto_encoding(lang_file)
            if data is None:
                data = {}
            result[(modid, lang_code)] = dict(data)
    return result


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    """原子寫入 JSON dict 到 path。

    使用 UTF-8 + ensure_ascii=False + indent=4 + \n 換行符號,
    跟階段 1 lang_merger 的 dump_json_bytes 對齊。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
            f.write("\n")
        os.replace(tmp_path, path)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError as cleanup_error:
            log_warning(
                f"[MergeExt→Assets] 無法清理暫存檔 {tmp_path}: {cleanup_error!r}"
            )


def _prune_empty_extracted_parents(lang_output_dir: Path, start: Path) -> None:
    """只向上移除空目錄，且不能越過本次合併輸出根目錄。"""
    root = lang_output_dir.absolute()
    current = start.absolute()
    try:
        current.relative_to(root)
    except ValueError:
        return
    while current != root and current.exists():
        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


def _remove_extracted_language_source(
    lang_output_dir: Path, modid: str, source_path: Path
) -> bool:
    """刪除一個已成功合併的語言檔，保留其餘同來源資產。"""
    if not source_path.is_file():
        return False
    try:
        source_path.unlink()
        _prune_empty_extracted_parents(lang_output_dir, source_path.parent)
        return True
    except OSError as exc:
        log_warning(f"[MergeExt→Assets] cleanup 失敗 ({modid}): {exc!r}")
        return False


def _iter_extracted_language_sources(
    lang_output_dir: Path, modid: str
) -> Generator[Path, None, None]:
    """找出舊版呼叫者指定 mod 的語言來源檔。"""
    if not lang_output_dir.is_dir():
        return
    for entry in lang_output_dir.iterdir():
        if not entry.is_dir() or not _EXTRACTED_NAME_RE.match(entry.name):
            continue
        mod_dir = entry / modid
        if not mod_dir.is_dir():
            continue
        yield from sorted(
            path
            for path in mod_dir.rglob("*")
            if path.is_file()
            and path.parent.name.casefold() == "lang"
            and path.suffix.casefold() in _LANG_FILE_SUFFIXES
            and path.stem in _STAGE2_MERGED_LANG_CODES
        )


def _cleanup_extracted_language_sources(
    lang_output_dir: Path, modid: str, source_paths: Iterable[Path]
) -> bool:
    """清理一批已成功合併的語言來源，回傳是否至少清理一個檔案。"""
    cleaned = False
    for source_path in source_paths:
        source_path = Path(source_path)
        if source_path.stem not in _STAGE2_MERGED_LANG_CODES:
            continue
        cleaned = (
            _remove_extracted_language_source(lang_output_dir, modid, source_path)
            or cleaned
        )
    return cleaned


def _cleanup_single_mod_extracted(
    lang_output_dir: Path,
    modid: str,
    source_paths: Iterable[Path] | None = None,
) -> bool:
    """清理成功合併的語言來源，但保留同一 mod 的支援資產。

    只有該 mod 寫入成功後才呼叫，避免寫失敗時 source 已被刪。
    ``*_extracted`` 下面可能同時有 ``lang/*.json``、SNBT、圖片或其他
    支援檔；清理只能刪除本次成功合併的語言檔，不能用整個 mod 目錄
    ``rmtree``，否則會把後續輸出仍需要的非語言資產一起刪掉。
    """
    lang_output_dir = Path(lang_output_dir)
    if source_paths is not None:
        # Prefer exact files discovered by the scanner; deep JAR wrappers are
        # not necessarily ``*_extracted/<modid>/...``.
        return _cleanup_extracted_language_sources(lang_output_dir, modid, source_paths)

    # Backward-compatible fallback for callers/tests that only provide modid.
    return _cleanup_extracted_language_sources(
        lang_output_dir,
        modid,
        _iter_extracted_language_sources(lang_output_dir, modid),
    )


def _stage2_cleanup_sources(
    lang_files: dict[str, list[Path]],
) -> list[Path]:
    """只回傳本次 Stage 2 實際合併的語言來源。"""
    return [
        source_path
        for lang_code, source_paths in lang_files.items()
        if lang_code in _STAGE2_MERGED_LANG_CODES
        for source_path in source_paths
        if "待翻譯" not in source_path.parts
    ]


def _safe_session_log(session, message: str) -> None:
    """寫入 UI session 日誌；UI 日誌失敗不可中斷合併（只留 debug 紀錄）。"""
    try:
        session.add_log(message)
    except Exception:  # noqa: BLE001
        log_debug("[MergeExt→Assets] session.add_log 失敗", exc_info=True)


def normalize_pending_extracted_wrappers(
    lang_output_dir: str | Path,
    folder_names: Iterable[str] = ("待翻譯", "待翻譯整理需翻譯"),
) -> int:
    """把 pending 語言檔正規化成 ``assets/<modid>/lang`` 結構。

    pending 內容本身必須保留給後續翻譯；這裡只把
    ``待翻譯/**/lang/<lang>`` 搬成
    ``待翻譯/assets/<modid>/lang/<lang>``，避免 ``data``、``packs``、
    ``*_extracted`` 等暫存或 JAR 包裝路徑變成最終輸出結構的一部分。
    階段 2 掃描完成後才可呼叫此函式。
    """
    lang_output_dir = Path(lang_output_dir)
    moved = 0

    for folder_name in folder_names:
        root = lang_output_dir / folder_name
        if not root.is_dir():
            continue
        lang_files = [
            path
            for path in root.rglob("*")
            if path.is_file()
            and path.parent.name == "lang"
            and path.suffix.lower() in {".json", ".lang"}
        ]
        for source in lang_files:
            modid = _infer_modid_from_lang_file(source)
            if not modid:
                log_warning(
                    f"[MergeExt→Assets] pending 推不出 modid，保留來源: {source}"
                )
                continue
            destination = root / "assets" / modid / "lang" / source.name
            if source == destination:
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                try:
                    if source.suffix.lower() == ".json":
                        source_data = load_json_auto_encoding(source) or {}
                        destination_data = load_json_auto_encoding(destination) or {}
                        if not isinstance(source_data, dict) or not isinstance(
                            destination_data, dict
                        ):
                            raise ValueError("pending JSON 不是 object")
                        added = {
                            key: value
                            for key, value in source_data.items()
                            if key not in destination_data
                        }
                        if added:
                            _write_json_atomic(
                                destination,
                                {**destination_data, **added},
                            )
                    else:
                        source_data = parse_lang_text(
                            source.read_text(encoding="utf-8-sig")
                        )
                        destination_data = parse_lang_text(
                            destination.read_text(encoding="utf-8-sig")
                        )
                        added = {
                            key: value
                            for key, value in source_data.items()
                            if key not in destination_data
                        }
                        if added:
                            destination.write_text(
                                dump_lang_text({**destination_data, **added}),
                                encoding="utf-8",
                            )
                    source.unlink()
                    moved += 1
                except (OSError, TypeError, ValueError) as exc:
                    log_warning(
                        f"[MergeExt→Assets] pending 合併失敗，保留來源: {source}: {exc!r}"
                    )
                continue
            shutil.move(str(source), str(destination))
            moved += 1

        # 只移除搬移後剩下的空包裝目錄；任何未處理的非語言檔仍會保留。
        for directory in sorted(
            (path for path in root.rglob("*") if path.is_dir()),
            key=lambda path: len(path.parts),
            reverse=True,
        ):
            try:
                directory.rmdir()
            except OSError:
                pass
    return moved


def _cleanup_extracted_dirs(lang_output_dir: Path, session: Any = None) -> int:
    """Stage 2 完成後，只移除已經變空的 ``*_extracted`` 子資料夾。

    目的 (2026-08-02 user 確認):
        防止下次 merge 時,_scan_extracted_lang_files 又掃到這些已合併的 ext 目錄,
        造成重複處理或不預期的 side effect。這個相容 helper 不會刪除
        非語言資產；只要目錄內仍有 SNBT、圖片或其他檔案，就保留整棵目錄。

    Args:
        lang_output_dir: 通常是 `{output_dir}/lang_output`。
        session: 任意有 add_log() 介面的物件 (可選)。

    Returns:
        刪除的子資料夾數量。
    """
    if not lang_output_dir.exists():
        return 0

    cleaned = 0
    for entry in list(lang_output_dir.iterdir()):
        if not entry.is_dir():
            continue
        if not _EXTRACTED_NAME_RE.match(entry.name):
            continue
        try:
            # 只移除空目錄；不可用 rmtree，否則會刪除尚未進入 assets/
            # 的 SNBT、圖片與其他支援檔。
            for directory in sorted(
                (path for path in entry.rglob("*") if path.is_dir()),
                key=lambda path: len(path.parts),
                reverse=True,
            ):
                try:
                    directory.rmdir()
                except OSError:
                    pass
            entry.rmdir()
        except OSError:
            continue
        cleaned += 1
        log_info(f"[MergeExt→Assets] 已清理空的 _extracted 子資料夾: {entry.name}")
        if session is not None:
            _safe_session_log(
                session, f"[清理] 已刪除空的 {entry.name}/ (內容已併入 assets/)"
            )
    return cleaned


def merge_extracted_to_assets(
    lang_output_dir: str | Path,
    session: Any = None,
    pending_folder_names: Iterable[str] | None = None,
    use_translation_db: bool | None = None,
    translation_db_version: str | None = None,
    translation_db_settings_snapshot: DbSettings | None = None,
) -> Generator[dict[str, Any], None, None]:
    """合併階段 2（純英文條目會先向 Mod 資料庫補譯；其餘見 ``_merge_extracted_to_assets``）。"""
    with (
        provenance_batch(lang_output_dir),
        merge_db_fill(
            use_translation_db,
            translation_db_version,
            settings_snapshot=translation_db_settings_snapshot,
        ) as db_fill,
    ):
        yield from _merge_extracted_to_assets(
            lang_output_dir, session, pending_folder_names, db_fill=db_fill
        )


def _merge_extracted_to_assets(
    lang_output_dir: str | Path,
    session: Any = None,
    pending_folder_names: Iterable[str] | None = None,
    db_fill: Any = None,
) -> Generator[dict[str, Any], None, None]:
    """合併階段 2:把 lang_output_dir 內 XX_extracted 的 lang 檔 key-by-key 進 assets/。

    Args:
        lang_output_dir: 通常是 `{output_dir}/lang_output`。
            函式會同時讀它下面的 XX_extracted/*/lang/*.json
            以及下面的 assets/{modid}/lang/*.json (既有最終結果)。
        session: 任意的有 add_log()/set_progress() 介面的物件 (可選)。
        pending_folder_names: 待翻譯與整理待翻譯資料夾名稱；未提供時使用預設名稱。

    Yields:
        {"progress": float, "log": str | None, "error": bool}
        pipeline UI poller 直接讀。

    進度計算 (2026-08-02):
        階段 1 結束時 progress 通常已達 1.0 (折疊去看 session.progress)。
        階段 2 接手 (1.0 → 1.0) 但保留了空間顯示階段 2 進度。
        變更:階段 2 進度鏡像 50%-100% 讓 UI 進度條不跳 (Fake)。
        真實下 session.progress 會是 0.8 / 1.0 這範圍。
    """
    lang_output_dir = Path(lang_output_dir)
    assets_dir = lang_output_dir / "assets"

    log_info(f"[MergeExt→Assets] 開始,掃描 {lang_output_dir}")
    if session is not None:
        _safe_session_log(session, "[MergeExt→Assets] 開始掃描 XX_extracted/")

    if not lang_output_dir.exists():
        log_warning(f"[MergeExt→Assets] 不存在: {lang_output_dir}")
        yield {"progress": 1.0, "log": None, "error": False}
        return

    try:
        # 2026-08-04 B1: lazy load 取代全量 _load_existing_assets
        existing = _LazyExistingAssets(assets_dir)
        extracted = _scan_extracted_lang_files(lang_output_dir)

        if not extracted:
            log_info("[MergeExt→Assets] 沒找到 XX_extracted/*, 跳過 (無源可合併)")
            normalize_pending_extracted_wrappers(
                lang_output_dir,
                folder_names=pending_folder_names or ("待翻譯", "待翻譯整理需翻譯"),
            )
            yield {"progress": 1.0, "log": None, "error": False}
            return

        total_modids = len(extracted)
        total_added = 0
        total_files_written = 0
        total_warnings = 0
        had_errors = False
        error_details: list[str] = []

        for idx, (modid, lang_files) in enumerate(extracted.items(), start=1):
            # 2026-08-02 重構:Stage 2 不再走 self-written key-by-key merge,
            # 改用 Stage 1 拆出來的 merge_lang_dicts helper (reused),
            # 但 output 寫 assets/{modid}/lang/zh_tw.json (跟 Stage 1 不同)。

            # 收集 3 個來源 (zh_cn, zh_tw, en_us) 從寬掃結果
            cn_data: dict = {}
            tw_src_data: dict = {}
            en_data: dict = {}
            raw_english: dict = {}
            raw_simplified: dict = {}
            mod_error = None

            # 多 source 時保留所有不重複 key；同 key 衝突時採穩定排序後的第一個。
            for lang_code, source_paths in lang_files.items():
                if not source_paths or lang_code not in _STAGE2_MERGED_LANG_CODES:
                    continue
                try:
                    data = _merge_stage2_sources(modid, lang_code, source_paths)
                    if lang_code == "en_us" and any(
                        path.suffix.lower() == ".lang" for path in source_paths
                    ):
                        raw_english = _merge_stage2_sources(
                            modid, lang_code, source_paths, keep_value_padding=True
                        )
                    elif lang_code == "zh_cn" and any(
                        path.suffix.lower() == ".lang" for path in source_paths
                    ):
                        raw_simplified = _merge_stage2_sources(
                            modid, lang_code, source_paths, keep_value_padding=True
                        )
                except Exception as exc:  # noqa: BLE001 - 失敗已記錄，不中斷批次流程
                    mod_error = f"{modid}/{lang_code}: read failed ({len(source_paths)} sources): {exc}"
                    log_warning(f"[MergeExt→Assets] {mod_error}")
                    total_warnings += 1
                    break
                if lang_code == "zh_cn":
                    cn_data = data
                elif lang_code == "zh_tw":
                    tw_src_data = data
                elif lang_code == "en_us":
                    en_data = data

            if mod_error:
                had_errors = True
                error_details.append(mod_error)
                continue
            if raw_simplified:
                # 簡中 .lang 與第一階段相同：英文是拼句片段時保留作者寫的前後空白
                cn_data = keep_fragment_padding(
                    cn_data, raw_simplified, {**en_data, **raw_english}
                )

            # 跑 Stage 1 拆出來的 merge 邏輯 - 行為 1:1 一致
            try:
                source_provenance_by_key: dict[str, dict[str, Any]] = {}
                # 既有 assets/{modid}/lang/zh_tw.json (人工翻譯保護)
                existing_tw = existing.get((modid, "zh_tw"), {})
            except Exception as exc:  # noqa: BLE001 - 失敗已記錄，不中斷批次流程
                mod_error = f"{modid}: read failed (existing assets): {exc}"
                log_warning(f"[MergeExt→Assets] {mod_error}")
                total_warnings += 1
                had_errors = True
                error_details.append(mod_error)
                continue

            try:
                db_lookup = (
                    db_fill.merge_lookup(
                        modid, source_provenance_by_key, raw_english=raw_english
                    )
                    if db_fill is not None
                    else None
                )
                final_tw, pending = merge_lang_dicts(
                    cn_data=cn_data,
                    tw_src_data=tw_src_data,
                    en_data=en_data,
                    existing_tw=existing_tw,
                    rules=[],  # Stage 2 不套 replace rules,這些是 Stage 1 翻譯階段用
                    apply_replace_rules=apply_replace_rules,
                    recursive_translate_dict=recursive_translate_dict,
                    contains_cjk=stage2_contains_cjk,
                    is_pure_english=stage2_is_pure_english,
                    is_from_output_dir=bool(existing_tw),
                    db_lookup=db_lookup,
                    official_lookup=official_exact_translation,
                )
                warn_format_mismatches(final_tw, en_data, f"[MergeExt→Assets] {modid} ")
            except Exception as exc:  # noqa: BLE001 - 失敗已記錄，不中斷批次流程
                mod_error = f"{modid}: merge failed: {exc}"
                log_warning(f"[MergeExt→Assets] {mod_error}")
                total_warnings += 1
                had_errors = True
                error_details.append(mod_error)
                continue

            # 寫 assets/{modid}/lang/zh_tw.json (翻譯完成的結果)
            target_path = assets_dir / modid / "lang" / "zh_tw.json"
            mod_added_count = 0
            try:
                # 只寫有內容的 zh_tw.json (沒資料的 mod 不寫空檔案)
                if final_tw:
                    _write_json_atomic(target_path, final_tw)
                    total_files_written += 1
                    # 2026-08-04 B3: 寫成功才刪該 mod 的 _extracted source
                    # (per-mod commit).  Use the exact scanned source paths so
                    # deep wrapper layouts are cleaned as well.
                    try:
                        scanned_sources = _stage2_cleanup_sources(lang_files)
                        _cleanup_single_mod_extracted(
                            lang_output_dir, modid, scanned_sources
                        )
                    except Exception as exc:  # noqa: BLE001 - 失敗已記錄，不中斷批次流程
                        log_warning(
                            f"[MergeExt→Assets] cleanup 失敗 ({modid}): {exc!r}"
                        )
                    mod_added_count = len(set(final_tw) - set(existing_tw))
                    if mod_added_count > 0:
                        total_added += mod_added_count
                    if session is not None:
                        _safe_session_log(
                            session,
                            f"  ✓ {modid}/zh_tw.json: {len(final_tw)} keys"
                            + (
                                f" (+{mod_added_count} 新)"
                                if mod_added_count > 0
                                else ""
                            ),
                        )
                        if mod_added_count == 0:
                            _safe_session_log(
                                session,
                                f"  - {modid}: 相同 key 已存在於 assets，略過新增",
                            )
                else:
                    # 沒 zh_tw 內容,不寫空檔案(避免污染 assets/)
                    if session is not None:
                        _safe_session_log(
                            session, f"  - {modid}: 沒 zh_tw 內容,跳過寫 assets/"
                        )
                write_translation_provenance(
                    lang_output_dir,
                    target_path.relative_to(lang_output_dir).as_posix(),
                    source_provenance_by_key,
                    final_tw,
                )
            except Exception as exc:  # noqa: BLE001 - 失敗已記錄，不中斷批次流程
                mod_error = f"{modid}: write failed ({target_path}): {exc}"
                log_warning(f"[MergeExt→Assets] {mod_error}")
                total_warnings += 1
                had_errors = True
                error_details.append(mod_error)
                progress = idx / total_modids
                yield {"progress": progress, "log": None, "error": False}
                continue

            # 2026-08-02 修正: pending 不寫到 assets/{modid}/lang/en_us.json
            # 來源已在 待翻譯/{XX_extracted}/{modid}/lang/en_us.json,
            # Stage 2 不重複寫到 assets/(會污染 minecraft 認得的位置)。
            # LM 翻譯完成後,user 再跑一次 merge,Stage 1 會讀 zh_tw.json
            # 並寫到 assets/{modid}/lang/zh_tw.json。
            if pending and session is not None:
                _safe_session_log(
                    session, f"  → {modid}: {len(pending)} pending 在 待翻譯/,等 LM 翻"
                )

            if session is not None and mod_added_count > 0:
                _safe_session_log(
                    session, f"  ✓ {modid}: +{mod_added_count} 個 key 進 assets/"
                )

            progress = idx / total_modids
            yield {
                "progress": progress,
                "log": None,
                "error": False,
            }

        log_info(
            f"[MergeExt→Assets] 完成: {total_modids} 個 modid,"
            f" {total_added} 個 key 並入,"
            f" {total_files_written} 檔寫入,"
            f" {total_warnings} 個 warning"
        )
        if session is not None:
            _safe_session_log(
                session, f"[MergeExt→Assets] 完成: {total_added} 個 key 已並入 assets/"
            )
        normalized = normalize_pending_extracted_wrappers(
            lang_output_dir,
            folder_names=pending_folder_names or ("待翻譯", "待翻譯整理需翻譯"),
        )
        if normalized and session is not None:
            _safe_session_log(
                session, f"[MergeExt→Assets] 已整理 {normalized} 個 pending 語言檔"
            )
        # 2026-08-04: per-mod cleanup 已在 loop 內處理,不再需要 batch cleanup
        yield {
            "progress": 1.0,
            "log": None,
            "error": had_errors,
            "message": "; ".join(error_details) if error_details else None,
        }

    except Exception as exc:  # noqa: BLE001 - 失敗已記錄，不中斷批次流程
        tb = traceback.format_exc()
        log_warning(f"[MergeExt→Assets] 錯誤: {exc!r}\n{tb}")
        if session is not None:
            _safe_session_log(session, f"[MergeExt→Assets] 錯誤: {exc!r}")
        yield {"progress": 1.0, "log": None, "error": True}
