"""官方術語與 glossary 共用的文字正規化、詞界匹配與前綴索引工具。"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from functools import lru_cache

from translation_tool.utils.cache_registry import register_cache

_TERM_SEPARATOR_RE = re.compile(r"[-_]+")
_TERM_WHITESPACE_RE = re.compile(r"\s+")
# 連結的括號：``[``、``]``，或 ``](目標)``。反斜線跳脫的字元，以及行內程式碼裡單獨的
# 方括號（按鍵說明的 `` `]` ``）不是連結的一部分，整組略過。目標不含空白，可含最多兩層
# 成對括號（例如 Wiki 的 ``Item_(mod)``）。
_LINK_BRACKET_RE = re.compile(
    r"\\.|`[\[\]]+`|\[|\](?:\(((?:[^()\s]|\((?:[^()\s]|\([^()\s]*\))*\))*)\))?"
)


def _link_target_matches(text: str) -> Iterator[re.Match[str]]:
    """逐一取出完整 ``[文字](目標)`` 的結尾；沒有對應左方括號或目標不含冒號的不算。"""
    opened = 0
    for match in _LINK_BRACKET_RE.finditer(text):
        if match.group(0) == "[":
            opened += 1
        elif opened and match.group(0)[0] == "]":
            opened -= 1
            if ":" in (match.group(1) or ""):
                yield match


def link_targets(text: str) -> list[str]:
    """依序取出 ``[文字](目標)`` 裡含冒號的目標（頁面、物品、網址）；顏色碼等不算。"""
    return [match.group(1) for match in _link_target_matches(text)]


def drop_link_targets(text: str) -> str:
    """移除 :func:`link_targets` 會取出的目標，保留方括號與其他文字。"""
    parts: list[str] = []
    end = 0
    for match in _link_target_matches(text):
        parts.append(text[end : match.start() + 1])
        end = match.end()
    return "".join([*parts, text[end:]])


@lru_cache(maxsize=200_000)
def _normalize_term_str(value: str, casefold: bool) -> str:
    """快取單一字串的術語正規化結果；同一批候選會反覆比對相同術語。"""
    normalized = _TERM_SEPARATOR_RE.sub(" ", value.strip())
    normalized = _TERM_WHITESPACE_RE.sub(" ", normalized)
    return normalized.casefold() if casefold else normalized


def clear_term_normalize_cache() -> None:
    """清除術語正規化的 lru_cache。"""
    _normalize_term_str.cache_clear()


def term_normalize_cache_info():
    """回傳術語正規化 lru_cache 的統計（hits／misses／maxsize／currsize），供觀測用。"""
    return _normalize_term_str.cache_info()


register_cache("utils.text_matching.normalize_term", clear_term_normalize_cache)


def normalize_term_text(value: str, *, casefold: bool = False) -> str:
    """正規化 Minecraft 識別字與英文術語常用的分隔符。"""
    if not isinstance(value, str):
        return ""
    return _normalize_term_str(value, casefold)


def contains_term(source: str, term: str) -> bool:
    """以不分大小寫且遵守詞界的方式判斷來源是否包含術語。"""
    if not isinstance(source, str) or not isinstance(term, str):
        return False
    return _contains_normalized_term(
        normalize_term_text(source, casefold=True),
        normalize_term_text(term, casefold=True),
    )


def contains_target_term(translated: str, target: str) -> bool:
    """判斷譯文是否用了術語的目標詞。

    中文字之間沒有空格，套用詞界會把「橡木橋」判成沒有「橡木」；目標含非 ASCII 文字時
    只看有沒有出現，純 ASCII 的目標（例如縮寫）才遵守詞界。
    """
    if not isinstance(translated, str) or not isinstance(target, str):
        return False
    if target.isascii():
        return contains_term(translated, target)
    normalized = normalize_term_text(target, casefold=True)
    return normalized in normalize_term_text(translated, casefold=True)


def _contains_normalized_term(normalized_source: str, normalized_term: str) -> bool:
    """比對已 casefold 正規化的來源與術語，詞界規則與 ``contains_term`` 相同。"""
    if not normalized_source or not normalized_term:
        return False
    # 前綴索引的候選多數只是前三個字相同；C 層的子字串檢查先排除，免得為每個候選
    # 都做詞界判斷（候選數 × 來源數是術語比對的主要成本）。
    if normalized_term not in normalized_source:
        return False

    starts_with_word = _is_word_char(normalized_term[0])
    ends_with_word = _is_word_char(normalized_term[-1])
    start = 0
    while True:
        index = normalized_source.find(normalized_term, start)
        if index < 0:
            return False
        before = normalized_source[index - 1] if index else ""
        after_index = index + len(normalized_term)
        after = (
            normalized_source[after_index]
            if after_index < len(normalized_source)
            else ""
        )
        if (not starts_with_word or not _is_word_char(before)) and (
            not ends_with_word or not _is_word_char(after)
        ):
            return True
        start = index + 1


def term_canonical_key(term: str) -> str:
    """正規化術語來源以建立穩定比對 key，同時保留顯示文字。"""
    return normalize_term_text(term, casefold=True)


def build_term_prefix_index(
    terms: Sequence[str],
) -> dict[str, tuple[tuple[str, str], ...]]:
    """預先建立術語前綴索引，供多筆來源重用。"""
    normalized_terms: dict[str, list[str]] = {}
    for term in terms:
        if not isinstance(term, str):
            continue
        normalized = term_canonical_key(term)
        if normalized:
            normalized_terms.setdefault(normalized, []).append(term)
    prefix_index: dict[str, list[tuple[str, str]]] = {}
    for normalized, originals in normalized_terms.items():
        prefix_index.setdefault(normalized[:3], []).extend(
            (original, normalized) for original in originals
        )
    return {prefix: tuple(entries) for prefix, entries in prefix_index.items()}


def matching_terms(
    sources: tuple[str, ...],
    terms: tuple[str, ...],
    *,
    prefix_index: Mapping[str, Sequence[tuple[str, str]]] | None = None,
) -> set[str]:
    """使用前綴索引找出至少出現在一個來源中的術語，並以詞界檢查確認結果。"""
    if prefix_index is None:
        prefix_index = build_term_prefix_index(terms)
    if not prefix_index:
        return set()

    matched: set[str] = set()
    for source in sources:
        if not isinstance(source, str):
            continue
        normalized_source = normalize_term_text(source, casefold=True)
        prefixes = {
            normalized_source[index : index + size]
            for size in (1, 2, 3)
            for index in range(len(normalized_source) - size + 1)
        }
        for prefix in prefixes:
            for original, normalized in prefix_index.get(prefix, ()):
                if original in matched:
                    continue
                if _contains_normalized_term(normalized_source, normalized):
                    matched.add(original)
    return matched


def _is_word_char(char: str) -> bool:
    return bool(char) and (char.isalnum() or char == "_")


__all__ = [
    "contains_target_term",
    "contains_term",
    "matching_terms",
    "normalize_term_text",
    "term_canonical_key",
]
