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


def provided_lang_values(
    pack_root: Path, namespaces: Collection[str], resource_pack: Path | None = None
) -> dict[tuple[str, str], str]:
    """模組包實際會載入的 ``zh_tw``：``(命名空間, 鍵值)`` → 值，資源包優先於模組 jar。

    ``resource_pack`` 是要一起部署的資源包，讀不到時拋出例外；優先序比它低的資源包不列入，
    只有它們提供的鍵由呼叫端寫入譯文，停用那些資源包後才不會變回原文。未指定時改用
    ``options.txt`` 啟用的資源包。其他壓縮檔讀不到時視為沒有提供，呼叫端會自行寫入譯文。jar 內嵌的 jar 不展開。
    """
    wanted = set(namespaces)
    out: dict[tuple[str, str], str] = {}
    mods = pack_root / "mods"
    for jar in sorted(mods.glob("*.jar")) if mods.is_dir() else ():
        out.update(_optional_lang_values(jar, wanted))
    enabled = list(enabled_resource_packs(pack_root))
    if resource_pack is not None:
        out.update(_lang_values(resource_pack, wanted))
        enabled = _packs_above(enabled, resource_pack.name)
    for path in enabled:
        out.update(_optional_lang_values(path, wanted))
    return out


def _packs_above(enabled: list[Path], name: str) -> list[Path]:
    """優先序高於 ``name`` 的已啟用資源包；``name`` 尚未啟用時，視為之後會放在最上層。"""
    names = [path.name for path in enabled]
    return enabled[names.index(name) + 1 :] if name in names else []


def overridden_keys(
    pack_root: Path, namespaces: Collection[str], resource_pack: Path
) -> list[str]:
    """``resource_pack`` 尚未啟用時，已啟用的資源包中文字不同的鍵（``命名空間:鍵``）。

    這些鍵顯示哪個文字取決於使用者之後把資源包放在哪個位置。
    """
    enabled = list(enabled_resource_packs(pack_root))
    if resource_pack.name in {path.name for path in enabled}:
        return []
    wanted = set(namespaces)
    own = _lang_values(resource_pack, wanted)
    return sorted(
        {
            ":".join(key)
            for path in enabled
            for key, value in _optional_lang_values(path, wanted).items()
            if key in own and own[key] != value
        }
    )


class ReplacedText(NamedTuple):
    """部署後不再採用某個已啟用資源包的文字：鍵（``命名空間:鍵``）、現在與部署後的文字。"""

    key: str
    before: str
    after: str


def replaced_pack_texts(
    pack_root: Path, overlay: Path, resource_pack: Path | None = None
) -> dict[str, tuple[ReplacedText, ...]]:
    """部署會蓋掉哪些已啟用資源包現在採用的文字：資源包檔名 → 逐鍵差異。

    無法從檔案分辨那是準備停用的舊翻譯包，還是玩家刻意保留的自訂包，所以全部列出，
    由使用者決定。KubeJS 已經蓋過的鍵不算；``resource_pack`` 還沒啟用時視為放在最上層。
    """
    enabled = list(enabled_resource_packs(pack_root))
    deployed = list(enabled)
    own_name = ""
    if resource_pack is not None:
        own_name = resource_pack.name
        deployed = [resource_pack if p.name == own_name else p for p in enabled]
        if resource_pack not in deployed:
            deployed.append(resource_pack)
    kubejs = _optional_lang_values(pack_root / "kubejs", None)
    written = _optional_lang_values(overlay / "kubejs", None)
    adopted = {
        key: value for path in deployed for key, value in _pack_values(path).items()
    }
    # overlay 以整個檔案取代同一命名空間的 zh_tw.json
    replaced_files = {namespace for namespace, _key in written}
    adopted.update((k, v) for k, v in kubejs.items() if k[0] not in replaced_files)
    adopted.update(written)
    current = {
        key: (path.name, value)
        for path in enabled
        for key, value in _pack_values(path).items()
    }
    out: dict[str, list[ReplacedText]] = {}
    for key, (name, before) in sorted(current.items()):
        after = adopted.get(key, "")
        if before and name != own_name and key not in kubejs and after != before:
            out.setdefault(name, []).append(ReplacedText(":".join(key), before, after))
    return {name: tuple(texts) for name, texts in out.items()}


def _pack_values(path: Path) -> dict[tuple[str, str], str]:
    return _optional_lang_values(path, None)


def provided_digest(
    values: dict[tuple[str, str], str], namespaces: Collection[str]
) -> str:
    """指定命名空間會載入的繁中內容雜湊，用來確認部署時的模組與資源包和輸出時相同。"""
    digest = hashlib.sha256()
    for (namespace, key), text in sorted(values.items()):
        if namespace in namespaces:
            digest.update(json.dumps([namespace, key, text]).encode("ascii"))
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
    source: Path, namespaces: set[str] | None
) -> dict[tuple[str, str], str]:
    try:
        return _lang_values(source, namespaces)
    except (OSError, ValueError) as exc:
        logger.warning("無法讀取語系檔來源，視為沒有提供譯文：%s（%s）", source, exc)
        return {}


def _lang_values(
    source: Path, namespaces: set[str] | None
) -> dict[tuple[str, str], str]:
    """讀取一個資料夾、資源包 ZIP 或 jar 的 ``assets/<namespace>/lang/zh_tw.json``。

    ``namespaces`` 為 None 時讀取全部命名空間。
    """
    out: dict[tuple[str, str], str] = {}
    if source.is_dir():
        if namespaces is None:
            found = source.glob("assets/*/lang/zh_tw.json")
            namespaces = {path.parts[-3] for path in found}
        for namespace in namespaces:
            path = source / "assets" / namespace / "lang" / "zh_tw.json"
            if path.is_file():
                _add_lang(out, namespace, path.read_bytes())
        return out
    try:
        with zipfile.ZipFile(source) as archive:
            names = set(archive.namelist())
            if namespaces is None:
                parts = (name.split("/") for name in names)
                namespaces = {
                    part[1]
                    for part in parts
                    if len(part) == 4
                    and (part[0], *part[2:]) == ("assets", "lang", "zh_tw.json")
                }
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
