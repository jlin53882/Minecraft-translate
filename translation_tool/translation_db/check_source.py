"""格式檢查的比對原文：依條目來源語系決定以哪段文字為準。

整合包的 KubeJS 語言檔常沒有可用的 ``en_us``，選中的來源是 ``pt_br`` 等外語；這些條目
``entry.en_us`` 存的就是外語原文。格式檢查拿外語原文比對，會把外語翻譯者自行調整的格式
（``%d`` 改 ``%s``、多寫 ``%%``）當成譯文的錯誤，自動修復也會以外語為原文重翻。

來源狀態（``source_status_sql``）：

- ``english``：來源紀錄一致指出英文（``en_us``、``en_*``）。
- ``assumed``：不依語系選擇來源的種類（模組 jar 語言檔、指南、任務 SNBT 等），沿用
  「原文是英文」的假設。
- ``inferred``：外語來源的 KubeJS 語言條目，同 namespace、同版本、同 key 的模組語言檔
  有非空白英文原文；格式檢查改以該英文為準（推定：無法證明整合包載入的就是這個版本）。
- ``foreign``：明確的外語來源，沒有可用的英文對照；格式檢查仍比對外語原文並提示來源不確定。
- ``unknown``：依語系選擇來源的種類（KubeJS／FTB 任務語言檔）的來源紀錄語系不明，或多個來源
  紀錄的語系不一致；KubeJS 語言條目完全沒有來源紀錄也是。FTB 任務語言條目沒有來源紀錄時是
  記錄來源前的舊資料，沿用 ``assumed``。

自動修復只處理 ``english`` 與 ``assumed``（``TRUSTED_SOURCE_STATUSES``）：其他狀態的原文
不是可信的英文，以它重翻會讓結果退化。條目身分、快取、``SAME_AS_SOURCE`` 仍以儲存的原文為準。

查詢都走既有索引：來源紀錄用 ``idx_entry_origin_locale``（``entry_id, source_locale``）聚合，
不使用 ``COUNT(DISTINCT …)``；英文對照用 ``entry`` 的唯一鍵（``kind, mc_version, mod_id, key``）。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from typing import Literal

from translation_tool.translation_db.schema import (
    KIND_FTB_QUEST_LANG,
    KIND_KUBEJS_LANG,
    KIND_LANG,
)

SourceStatus = Literal["english", "assumed", "inferred", "foreign", "unknown"]

# 依語系選擇來源檔案的種類：只有這些種類的來源紀錄帶語系，沒有紀錄或語系不明時視為不明
LOCALE_SELECTED_KINDS: tuple[str, ...] = (KIND_KUBEJS_LANG, KIND_FTB_QUEST_LANG)
# 可信的英文原文：自動修復只處理這些
TRUSTED_SOURCE_STATUSES: frozenset[str] = frozenset({"english", "assumed"})
# 格式檢查的比對依據不確定（「原文語系不確定」提示）
UNCERTAIN_SOURCE_STATUSES: frozenset[str] = frozenset({"foreign", "unknown"})
SOURCE_STATUS_LABELS: dict[str, str] = {
    "english": "英文原文",
    "assumed": "原文（視為英文）",
    "inferred": "推定英文原文（同 namespace 模組語言檔）",
    "foreign": "外語原文（沒有英文對照）",
    "unknown": "原文語系不明",
}

# 與 Python ``str.strip()`` 相同的空白字元（含全形空白）：英文對照只有空白時視為沒有
_BLANK = (
    "char("
    + ", ".join(str(code) for code in range(0x3001) if chr(code).isspace())
    + ")"
)


def _kind_list(kinds: tuple[str, ...]) -> str:
    return "(" + ", ".join(f"'{kind}'" for kind in kinds) + ")"


def _namespace_sql(alias: str) -> str:
    """KubeJS 條目 ``mod_id``（``namespace@整合包@雜湊``）的 namespace。"""
    return f"substr({alias}.mod_id, 1, instr({alias}.mod_id, '@') - 1)"


def sibling_text_sql(alias: str) -> str:
    """同 namespace、同版本、同 key 的模組語言檔英文原文（沒有或只有空白時為 NULL）。

    只對 ``namespace@…`` 形狀的 KubeJS 語言條目查詢；以唯一鍵等值查詢，每列最多一次索引查找。
    """
    return (
        f"(SELECT s.en_us FROM entry s WHERE {alias}.kind='{KIND_KUBEJS_LANG}' "
        f"AND instr({alias}.mod_id, '@') > 1 AND s.kind='{KIND_LANG}' "
        f"AND s.mc_version={alias}.mc_version AND s.mod_id={_namespace_sql(alias)} "
        f"AND s.key={alias}.key AND trim(s.en_us, {_BLANK}) <> '')"
    )


def _origin_locale_case(alias: str, foreign: str) -> str:
    """來源紀錄的語系判斷；``foreign`` 是唯一外語語系時的結果運算式。"""
    return (
        "(SELECT CASE "
        f"WHEN COUNT(*) = 0 AND {alias}.kind <> '{KIND_KUBEJS_LANG}' THEN 'assumed' "
        "WHEN COUNT(*) = 0 OR COUNT(eo.source_locale) < COUNT(*) "
        "OR MIN(eo.source_locale) <> MAX(eo.source_locale) THEN 'unknown' "
        "WHEN MIN(eo.source_locale) = 'en_us' "
        "OR MIN(eo.source_locale) LIKE 'en\\_%' ESCAPE '\\' THEN 'english' "
        f"ELSE {foreign} END "
        f"FROM entry_origin eo WHERE eo.entry_id={alias}.id)"
    )


def source_status_sql(alias: str) -> str:
    """條目的來源狀態（``SourceStatus``）。"""
    selected = _kind_list(LOCALE_SELECTED_KINDS)
    foreign = (
        f"CASE WHEN {sibling_text_sql(alias)} IS NOT NULL "
        "THEN 'inferred' ELSE 'foreign' END"
    )
    return (
        f"(CASE WHEN {alias}.kind NOT IN {selected} THEN 'assumed' "
        f"ELSE {_origin_locale_case(alias, foreign)} END)"
    )


def check_text_sql(alias: str) -> str:
    """格式檢查的比對原文：``inferred`` 時是英文對照，其餘是儲存的原文。"""
    foreign_only = _origin_locale_case(alias, "'foreign'")
    return (
        f"(CASE WHEN {alias}.kind='{KIND_KUBEJS_LANG}' AND {alias}.en_us <> '' "
        f"AND instr({alias}.mod_id, '@') > 1 AND {foreign_only}='foreign' "
        f"THEN COALESCE({sibling_text_sql(alias)}, {alias}.en_us) "
        f"ELSE {alias}.en_us END)"
    )


# 一次查詢的條目編號數（json_each 參數，不受 SQLite 變數上限影響）
_LOOKUP_CHUNK = 5000


def check_sources_for_entries(
    conn: sqlite3.Connection, rows: Iterable[tuple[int, str]]
) -> dict[int, tuple[str, str]]:
    """``(條目編號, 種類)`` → ``{條目編號: (比對原文, 來源狀態)}``。

    只查依語系選擇來源的種類；其他條目不在結果中，呼叫端沿用儲存的原文與 ``assumed``。
    與 ``check_text_sql``／``source_status_sql`` 是同一份 SQL，逐列判斷與品質旗標一致。
    """
    ids = sorted(
        {int(entry_id) for entry_id, kind in rows if kind in LOCALE_SELECTED_KINDS}
    )
    found: dict[int, tuple[str, str]] = {}
    for start in range(0, len(ids), _LOOKUP_CHUNK):
        part = json.dumps(ids[start : start + _LOOKUP_CHUNK])
        for entry_id, text, status in conn.execute(
            f"SELECT e.id, {check_text_sql('e')}, {source_status_sql('e')} "
            "FROM entry e WHERE e.id IN (SELECT value FROM json_each(?))",
            (part,),
        ):
            found[int(entry_id)] = (text, status)
    return found


def trusted_source_sql(alias: str, source_locales: bool = True) -> str:
    """儲存的原文是可信英文（自動修復的前提）。

    ``source_locales=False``（唯讀開啟、還沒有來源語系欄位的舊資料庫）時無法確認語系，
    依語系選擇原文的種類一律不算可信。
    """
    if not source_locales:
        return f"{alias}.kind NOT IN {_kind_list(LOCALE_SELECTED_KINDS)}"
    return f"{source_status_sql(alias)} IN ('english', 'assumed')"


__all__ = [
    "LOCALE_SELECTED_KINDS",
    "SOURCE_STATUS_LABELS",
    "TRUSTED_SOURCE_STATUSES",
    "UNCERTAIN_SOURCE_STATUSES",
    "SourceStatus",
    "check_sources_for_entries",
    "check_text_sql",
    "sibling_text_sql",
    "source_status_sql",
    "trusted_source_sql",
]
