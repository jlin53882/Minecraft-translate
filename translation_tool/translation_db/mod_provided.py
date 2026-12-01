"""哪些 KubeJS 語系鍵已經由模組本身提供繁中，不該再由整合包 overlay 覆蓋。

整合包的 KubeJS 語系檔常只有其他語系（例如只有 ``pt_br.json``），匯入時以該語系當原文。
這種檔案原本不影響繁中玩家：遊戲讀 ``zh_tw``，沒有時退回 ``en_us``。把它翻成
``kubejs/assets/<namespace>/lang/zh_tw.json`` 會蓋掉模組自己的繁中，而且譯文是從外語轉譯的
（例如葡文的 ``O``＝西，脫離英文語意後容易譯錯）。

判斷依據是資料庫裡同一遊戲版本、同一命名空間與鍵值的模組條目（``kind='lang'``）是否有
繁中譯文；沒有譯文的鍵仍由 overlay 提供。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from .schema import KIND_LANG

if TYPE_CHECKING:
    from .repository import TranslationDB

# 原文是這些語系時照常輸出：英文是模組包自己新增或改寫的內容，中文是模組包作者的譯文。
_OUTPUT_SOURCE_LOCALES = frozenset({"en_us", "zh_tw", "zh_cn"})


def is_foreign_source(source_locale: str | None) -> bool:
    """來源語系明確是英文與中文以外的語系；語系未知時回傳 False（照常輸出）。"""
    return bool(source_locale) and source_locale not in _OUTPUT_SOURCE_LOCALES


def mod_translated_keys(
    db: TranslationDB, version: str, namespaces: Iterable[str]
) -> set[tuple[str, str]]:
    """``(命名空間, 鍵值)``：模組條目在 ``version`` 有繁中譯文（且不是照抄英文）的鍵。

    每個命名空間一次查詢（``idx_entry_mod``），不排序。
    """
    out: set[tuple[str, str]] = set()
    for namespace in sorted(set(namespaces)):
        rows = db._q(
            "SELECT e.key FROM entry e JOIN effective f ON f.entry_id = e.id "
            "WHERE e.mc_version = ? AND e.mod_id = ? AND e.kind = ? "
            "AND trim(f.zh_tw) <> '' AND f.zh_tw <> e.en_us",
            (version, namespace, KIND_LANG),
        )
        out.update((namespace, row[0]) for row in rows)
    return out
