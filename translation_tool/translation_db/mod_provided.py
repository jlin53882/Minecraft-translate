"""哪些 KubeJS 語系鍵已經由模組本身提供繁中，不該再由整合包 overlay 覆蓋。

整合包的 KubeJS 語系檔常只有其他語系（例如只有 ``pt_br.json``），匯入時以該語系當原文。
這種檔案原本不影響繁中玩家：遊戲讀 ``zh_tw``，沒有時退回 ``en_us``。把它翻成
``kubejs/assets/<namespace>/lang/zh_tw.json`` 會蓋掉模組自己的繁中，而且譯文是從外語轉譯的
（例如葡文的 ``O``＝西，脫離英文語意後容易譯錯）。

判斷分兩步：

1. 資料庫裡同一遊戲版本、同一命名空間與鍵值的模組條目（``kind='lang'``）有繁中譯文。
2. 要一起部署的資源包（或模組包目前啟用的資源包）或 ``mods/`` 的 jar 真的含有該鍵的繁中。

兩步都成立才交給模組；只有第一步成立時沒有檔案會提供譯文，由 overlay 寫入模組譯文。
沒有模組譯文的鍵仍由 overlay 提供自己的譯文。
"""

from __future__ import annotations

import hashlib
import json
import logging
import zipfile
from collections.abc import Collection, Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from translation_tool.core.lang_merge_dict import contains_cjk
from translation_tool.utils.safe_json_loader import loads_game_json

from .schema import KIND_LANG

if TYPE_CHECKING:
    from .repository import TranslationDB

logger = logging.getLogger(__name__)
_MAX_LANG_BYTES = 64 * 1024 * 1024  # 單一語系檔解壓後的上限，防止異常壓縮檔耗盡記憶體

# 原文是這些語系時照常輸出：英文是模組包自己新增或改寫的內容，中文是模組包作者的譯文。
_OUTPUT_SOURCE_LOCALES = frozenset({"en_us", "zh_tw", "zh_cn"})


def is_foreign_source(source_locale: str | None) -> bool:
    """來源語系明確是英文與中文以外的語系；語系未知時回傳 False（照常輸出）。"""
    return bool(source_locale) and source_locale not in _OUTPUT_SOURCE_LOCALES


class ModTranslation(NamedTuple):
    """模組條目的原文與生效繁中。"""

    en_us: str
    zh_tw: str


def mod_translations(
    db: TranslationDB, version: str, namespaces: Iterable[str]
) -> dict[tuple[str, str], ModTranslation]:
    """``(命名空間, 鍵值)`` → 模組條目在 ``version`` 的繁中譯文（不含照抄英文的）。

    每個命名空間一次查詢（``idx_entry_mod``），不排序。
    """
    out: dict[tuple[str, str], ModTranslation] = {}
    for namespace in sorted(set(namespaces)):
        rows = db._q(
            "SELECT e.key, e.en_us, f.zh_tw "
            "FROM entry e JOIN effective f ON f.entry_id = e.id "
            "WHERE e.mc_version = ? AND e.mod_id = ? AND e.kind = ? "
            "AND trim(f.zh_tw) <> '' AND f.zh_tw <> e.en_us",
            (version, namespace, KIND_LANG),
        )
        out.update(
            ((namespace, row[0]), ModTranslation(row[1], row[2])) for row in rows
        )
    return out


def provides_translation(value: str | None, translation: ModTranslation) -> bool:
    """檔案裡的值是否真的是譯文：含中文，或與資料庫的譯文相同。"""
    return bool(value) and (contains_cjk(value) or value == translation.zh_tw)


class ProvidedValue(NamedTuple):
    """遊戲會載入的值；``resource_pack`` 是提供它的資源包，由模組 jar 提供時為 ``None``。"""

    text: str
    resource_pack: Path | None


def provided_lang_values(
    pack_root: Path, namespaces: Collection[str], resource_pack: Path | None = None
) -> dict[tuple[str, str], ProvidedValue]:
    """模組包實際會載入的 ``zh_tw``：``(命名空間, 鍵值)`` → 值，資源包優先於模組 jar。

    ``resource_pack`` 是要一起部署的資源包，讀不到時拋出例外；未指定時改用 ``options.txt``
    啟用的資源包。其他壓縮檔讀不到時視為沒有提供，呼叫端會自行寫入譯文。jar 內嵌的 jar 不展開。
    """
    wanted = set(namespaces)
    out: dict[tuple[str, str], ProvidedValue] = {}

    def add(values: dict[tuple[str, str], str], source: Path | None) -> None:
        out.update((key, ProvidedValue(text, source)) for key, text in values.items())

    mods = pack_root / "mods"
    for jar in sorted(mods.glob("*.jar")) if mods.is_dir() else ():
        add(_optional_lang_values(jar, wanted), None)
    enabled = list(enabled_resource_packs(pack_root))
    if resource_pack is not None:
        add(_lang_values(resource_pack, wanted), resource_pack)
        enabled = _packs_above(enabled, resource_pack.name)
    for path in enabled:
        add(_optional_lang_values(path, wanted), path)
    return out


def _packs_above(enabled: list[Path], name: str) -> list[Path]:
    """優先序高於 ``name`` 的已啟用資源包；``name`` 尚未啟用時，視為之後會放在最上層。"""
    names = [path.name for path in enabled]
    return enabled[names.index(name) + 1 :] if name in names else []


def resource_pack_hash(path: Path) -> str:
    """資源包的內容雜湊；資料夾型只計入繁中語系檔。"""
    if path.is_file():
        return hashlib.sha256(path.read_bytes()).hexdigest()
    digest = hashlib.sha256()
    for file in sorted(path.glob("assets/*/lang/zh_tw.json")):
        digest.update(file.relative_to(path).as_posix().encode("utf-8"))
        digest.update(hashlib.sha256(file.read_bytes()).digest())
    return digest.hexdigest()


def enabled_resource_packs(pack_root: Path) -> Iterator[Path]:
    """``options.txt`` 啟用的檔案型資源包，依優先序由低到高。"""
    try:
        text = (pack_root / "options.txt").read_text(encoding="utf-8")
        line = next(
            row for row in text.splitlines() if row.startswith("resourcePacks:")
        )
        names = json.loads(line.partition(":")[2])
    except (OSError, UnicodeError, ValueError, StopIteration):
        return
    for name in names if isinstance(names, list) else ():
        if isinstance(name, str) and name.startswith("file/"):
            yield pack_root / "resourcepacks" / Path(name.removeprefix("file/")).name


def _optional_lang_values(
    source: Path, namespaces: set[str]
) -> dict[tuple[str, str], str]:
    try:
        return _lang_values(source, namespaces)
    except (OSError, ValueError) as exc:
        logger.warning("無法讀取語系檔來源，視為沒有提供譯文：%s（%s）", source, exc)
        return {}


def _lang_values(source: Path, namespaces: set[str]) -> dict[tuple[str, str], str]:
    """讀取一個資料夾、資源包 ZIP 或 jar 的 ``assets/<namespace>/lang/zh_tw.json``。"""
    out: dict[tuple[str, str], str] = {}
    if source.is_dir():
        for namespace in namespaces:
            path = source / "assets" / namespace / "lang" / "zh_tw.json"
            if path.is_file():
                _add_lang(out, namespace, path.read_bytes())
        return out
    try:
        with zipfile.ZipFile(source) as archive:
            names = set(archive.namelist())
            for namespace in namespaces:
                name = f"assets/{namespace}/lang/zh_tw.json"
                if name not in names:
                    continue
                if archive.getinfo(name).file_size > _MAX_LANG_BYTES:
                    raise ValueError(f"語系檔過大：{name}")
                _add_lang(out, namespace, archive.read(name))
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError) as exc:
        raise ValueError(f"壓縮檔無法讀取：{source}（{exc}）") from exc
    return out


def _add_lang(out: dict[tuple[str, str], str], namespace: str, content: bytes) -> None:
    values = loads_game_json(content.decode("utf-8-sig"))
    if isinstance(values, dict):
        out.update(
            ((namespace, key), value)
            for key, value in values.items()
            if isinstance(value, str)
        )
