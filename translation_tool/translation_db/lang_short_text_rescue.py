"""模組資料庫掃描：把「只因為太短」而被略過、但其實要翻譯的語言檔鍵補回來。

語言檔的短字串規則（``value_skip_reasons`` 的 ``short_text``）會把 ``N``、`` and ``、``%ss``
這類值當成非文字略過；它們其實是玩家看得到的方向縮寫、拼句片段與時間格式。
這裡只處理 jar 掃描、``lang``、非 ``minecraft`` 命名空間，且原因**只有** ``short_text`` 的鍵，
用兩層證據決定要不要補回：

1. 同一個 jar、同一個語言檔群組的 zh_tw／zh_cn **頂層同鍵**有中文且與英文不同 → 補回；
   讀得到的中文都與英文相同（譯者保留原文）→ 不補回；其他情況沒有證據。
2. 沒有證據時，才看鍵名語意（方向、運算子、連接詞片段、時間格式、常用 UI 字）。

其他排除原因（語言代碼、識別字、佔位符、值形狀、skip_terms、羅馬數字、純數字等）一律不推翻，
所以補回的條目在重新掃描與資料清理時的判斷一致。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import Enum
from typing import Any

from translation_tool.core.lang_codec import parse_lang_text
from translation_tool.core.lang_merge_dict import contains_cjk
from translation_tool.core.lm_config_rules import value_skip_reasons
from translation_tool.core.text_sniffer import (
    is_placeholder_text,
    lang_non_text_reason,
    raw_english_fallback_allowed,
    value_shape_reason,
)

_EXCLUDED_NAMESPACES = frozenset({"minecraft"})
_KEY_TOKEN_SPLIT = re.compile(r"[._:\-]")

# 鍵名語意規則（封閉集合；只比對完整 token）
_DIRECTION_ABBR = {
    "north": "n",
    "south": "s",
    "east": "e",
    "west": "w",
    "up": "u",
    "down": "d",
}
_OPERATORS = frozenset({"and", "or", "not", "xor", "nor", "nand"})
# 預設短字串門檻下會被略過的連接詞；值必須帶前後空白（拼句片段）
_CONJUNCTION_FRAGMENTS = frozenset({"and", "or", "nor", "to", "at", "by"})
_DURATION_VALUE = re.compile(r"%(?:\d+\$)?s ?[smhdt]")
_DURATION_TOKENS = frozenset(
    {
        "second",
        "seconds",
        "minute",
        "minutes",
        "hour",
        "hours",
        "day",
        "days",
        "tick",
        "ticks",
        "duration",
    }
)
_UI_WORDS = frozenset(
    {"now", "all", "none", "max", "min", "top", "bottom", "low", "high"}
)


def is_duration_value(value: str) -> bool:
    """時間格式的值（``%ss``、``%1$s s``），不看前後空白。"""
    return _DURATION_VALUE.fullmatch(value.strip()) is not None


class Evidence(Enum):
    """同 jar 中文對「這個鍵要不要翻」的證據。"""

    POSITIVE = "positive"  # 有中文且與英文不同
    NEGATIVE = "negative"  # 讀得到的中文都與英文相同（保留原文）
    NONE = "none"  # 沒讀、沒有這個鍵、值無效，或只有非中文的不同值


def is_short_text_only(key: str, value: Any) -> bool:
    """值只因為短字串規則而不送翻譯，其他規則全部通過。"""
    if not isinstance(value, str):
        return False
    if value_skip_reasons(value, is_lang=True) != frozenset({"short_text"}):
        return False
    return (
        not is_placeholder_text(value)
        and lang_non_text_reason(key, value) is None
        and value_shape_reason(value) is None
        and raw_english_fallback_allowed("lang", key, value)
    )


def with_rescued_padding(
    trimmed: Mapping[str, Any], padded: Mapping[str, Any]
) -> dict[str, Any]:
    """舊版 .lang 的值：短字串補回會用到的值保留前後空白，其他維持修剪後的值。

    掃描匯入以保留空白的值判斷與補回（`` to``），合併輸出查資料庫時也要用同一個原文，
    否則只能寬鬆命中，譯文的前後空白會被改成與修剪後的原文一致。
    """
    result = dict(trimmed)
    for key, value in padded.items():
        if (
            isinstance(value, str)
            and value != result.get(key)
            and is_short_text_only(key, value)
        ):
            result[key] = value
    return result


def parse_english_lang(text: str, *, on_error: Any = None) -> dict[str, Any]:
    """舊版英文 ``.lang``：其他值照常修剪，短字串補回的值保留前後空白。

    語系合併的兩個階段都用它讀英文原文，查資料庫時與掃描匯入的原文一致。
    """
    return with_rescued_padding(
        parse_lang_text(text, on_error=on_error),
        parse_lang_text(text, keep_value_padding=True),
    )


def translation_evidence(
    key: str, english: str, translations: tuple[Mapping[str, Any] | None, ...]
) -> Evidence:
    """依各語系中文文件的頂層精確鍵判斷證據；``None`` 代表該語系沒讀到。"""
    source = english.strip()
    values: list[str] = []
    for document in translations:
        if not isinstance(document, Mapping) or key not in document:
            continue
        value = document[key]
        if isinstance(value, str) and value.strip():
            values.append(value.strip())
    if any(contains_cjk(value) and value != source for value in values):
        return Evidence.POSITIVE
    if values and all(value == source for value in values):
        return Evidence.NEGATIVE
    return Evidence.NONE


def _is_space_padded(value: str) -> bool:
    """拼句片段：前後至少一側有半形空白，且沒有 Tab、換行、全形空白等其他空白。

    模組語言檔的連接詞片段只用一般空白（`` or ``、`` to``）；其他空白多半是排版殘留，
    不當成拼句片段的證據。
    """
    core = value.strip(" ")
    return core != value and core == core.strip()


def semantic_rule(key: str, value: str) -> str | None:
    """沒有中文證據時，依鍵名語意判斷是否要翻；命中時回傳規則名稱。"""
    tokens = [token for token in _KEY_TOKEN_SPLIT.split(key.lower()) if token]
    if not tokens:
        return None
    last = tokens[-1]
    last_part = last.rsplit("_", 1)[-1]
    word = value.strip().lower()

    if _is_space_padded(value) and word in _CONJUNCTION_FRAGMENTS:
        return "conjunction_fragment"
    for direction in {last, last_part}:
        abbr = _DIRECTION_ABBR.get(direction)
        if abbr is not None and word in (abbr, direction):
            return "direction"
    if word in _OPERATORS and last == word:
        return "operator"
    if is_duration_value(value) and _DURATION_TOKENS.intersection(
        part for token in tokens for part in token.split("_")
    ):
        return "duration"
    if word in _UI_WORDS and last == word:
        return "ui_word"
    return None


def rescued_lang_values(
    *,
    mod_id: str,
    english: Mapping[str, Any] | None,
    extracted: Mapping[str, str],
    translations: tuple[Mapping[str, Any] | None, ...],
) -> dict[str, str]:
    """回傳要補回的 ``{鍵: 原始英文}``（保留前後空白）。

    ``english`` 是 jar 原始 en_us 文件（未加入書籍字面文字），``extracted`` 是已經收錄的鍵，
    ``translations`` 是同群組的 zh_tw／zh_cn 文件（沒讀到為 ``None``）。
    """
    if mod_id in _EXCLUDED_NAMESPACES or not isinstance(english, Mapping):
        return {}
    rescued: dict[str, str] = {}
    for key, value in english.items():
        if not isinstance(key, str) or key in extracted:
            continue
        if not is_short_text_only(key, value):
            continue
        evidence = translation_evidence(key, value, translations)
        if evidence is Evidence.POSITIVE or (
            evidence is Evidence.NONE and semantic_rule(key, value) is not None
        ):
            rescued[key] = value
    return rescued
