"""Low-level token scanning for translation format contracts.

This module owns the format-token grammar used by the diagnostics layer and
the database quality filters.  It deliberately has no database dependency so
the core diagnostics can be imported by storage, services, and UI code without
creating a core-to-database dependency cycle.
"""

from __future__ import annotations

import re
from collections import Counter

# printf 格式符號：可選的參數編號、旗標、寬度與精度（``%5.2f``、``%1$-10s``）。
# - 只收 ASCII 數字（Java Formatter 不接受其他數字）。
# - 寬度不以 0 開頭，``0`` 一律算旗標，避免一長串 0 在旗標與寬度之間反覆回溯。
# - ``-``（靠左）旗標必須搭配寬度（Java 的規定），「80%-complete」不會被當成 ``%-c``。
# - 不收空白旗標，避免把「50% de」這類一般文字誤認為 ``% d``；含這類寫法的文字由
#   ``printf_contract`` 判定為無法可靠解析、不放寬。
PRINTF_SPEC = (
    r"%(?:([0-9]+)\$)?"
    r"(?:[#+0,(]*-[-#+0,(]*[1-9][0-9]*|[#+0,(]*(?:[1-9][0-9]*)?)"
    r"(?:\.[0-9]+)?([sdfxXeEgGcb])"
)
# 字面百分號：``%%``、帶編號的 ``%1$%`` 與帶寬度的 ``%5%``／``%-5%``
# （不消耗參數，但顯示的 % 仍須逐一保留）
# 帶寬度的寫法前面不能是數字：「10%-20%」是百分比範圍，不是 ``%-20%``
LITERAL_PERCENT = r"%(?:[0-9]+\$)?%|(?<![0-9])%(?:[0-9]+\$)?-?[1-9][0-9]*%"
# 非 ASCII 數字編號（``%١$s``、``%١$%``）：不是可解析的參數，但仍當成不透明 token
# 逐一比對，譯文拿掉或改寫時照樣回報
_OPAQUE_NUMBERED = r"%\d+\$[sdfxXeEgGcb%]"
_SCAN_RE = re.compile(
    r"§[0-9a-fk-orA-FK-OR]|"
    + LITERAL_PERCENT
    + "|"
    + PRINTF_SPEC
    + "|"
    + _OPAQUE_NUMBERED
    + r"|\$\(|\{\d*\}|\\n|\n"
)
_TOOLTIP_PREFIX = "$(t:"
_TOOLTIP_TOKEN = "$(t:…)"


def macro_end(text: str, start: int) -> int | None:
    depth = 1
    for i in range(start, len(text)):
        char = text[i]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return i + 1
    first = text.find(")", start)
    return None if first < 0 else first + 1


def _normalize_token(raw: str) -> str:
    token = raw.replace("\r", "")
    return _TOOLTIP_TOKEN if token.startswith(_TOOLTIP_PREFIX) else token


def _iter_token_spans(text: str):
    text = text or ""
    pos = 0
    while True:
        match = _SCAN_RE.search(text, pos)
        if match is None:
            return
        if match.group(0) == "$(":
            end = macro_end(text, match.end())
            if end is None:
                pos = match.end()
                continue
            yield text[match.start() : end], match.start(), end
            pos = end
        else:
            yield match.group(0), match.start(), match.end()
            pos = match.end()


def format_token_spans(text: str) -> tuple[tuple[str, int, int], ...]:
    """Return normalized format tokens with source offsets."""
    return tuple(
        (_normalize_token(raw), start, end)
        for raw, start, end in _iter_token_spans(text)
    )


def format_tokens(text: str) -> Counter[str]:
    """Count placeholders, Minecraft codes, Patchouli macros and line breaks."""
    tokens: Counter[str] = Counter()
    for raw, _start, _end in _iter_token_spans(text or ""):
        tokens[_normalize_token(raw)] += 1
    return tokens


def token_category(token: str) -> str:
    """Return the stable diagnostic category for one token identifier."""
    if token.startswith("§"):
        return "minecraft"
    if token.startswith("$("):
        return "patchouli"
    if token.startswith("%") or (token.startswith("{") and token.endswith("}")):
        return "placeholder"
    if token in ("\n", "\\n"):
        return "newline"
    return "other"


__all__ = [
    "LITERAL_PERCENT",
    "PRINTF_SPEC",
    "format_token_spans",
    "format_tokens",
    "macro_end",
    "token_category",
]
