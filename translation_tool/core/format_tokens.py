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
# 未編號、帶寬度的寫法前面不能是數字（含全形等非 ASCII 數字）：「10%-20%」「１０%-20%」
# 是百分比範圍，不是 ``%-20%``；寬度本身只收 ASCII 數字；帶編號的 ``%1$5%`` 照常辨識
LITERAL_PERCENT = (
    r"%(?:[0-9]+\$)?%"
    r"|%[0-9]+\$-?[1-9][0-9]*%"
    r"|(?<!\d)%-?[1-9][0-9]*%"
)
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
_PRINTF_RE = re.compile(PRINTF_SPEC)
# Java Formatter 對各 conversion 接受的旗標（Integer／Double／String 參數）。
# 不接受的組合（``%(b``、``%+s``、``%,x``）Java 會拋例外，也多半是一般文字
# （「50%(base chance)」），不當成格式符號。
JAVA_FLAGS_BY_CONVERSION = {
    "s": "-",
    "b": "-",
    "c": "-",
    "d": "-+0,(",
    "x": "-#0",
    "X": "-#0",
    "f": "-#+0,(",
    "e": "-#+0(",
    "E": "-#+0(",
    "g": "-+0,(",
    "G": "-+0,(",
}
_SPEC_PARTS_RE = re.compile(
    r"%(?:[0-9]+\$)?([-#+0,(]*)([1-9][0-9]*)?(?:\.([0-9]+))?([sdfxXeEgGcb])"
)


def java_accepts_spec(
    flags: str, width: str | None, precision: str | None, conversion: str
) -> bool:
    """Java Formatter 是否接受這組旗標、寬度、精度與 conversion。

    旗標必須屬於該 conversion、不可重複；``-`` 與 ``0`` 需要寬度且不能同時出現；
    ``d x X c`` 不接受精度。
    """
    allowed = JAVA_FLAGS_BY_CONVERSION.get(conversion)
    if allowed is None or len(set(flags)) != len(flags):
        return False
    if any(flag not in allowed for flag in flags):
        return False
    if ("-" in flags or "0" in flags) and not width:
        return False
    if "-" in flags and "0" in flags:
        return False
    return precision is None or conversion not in "dxXc"


def _java_accepts_token(token: str) -> bool:
    match = _SPEC_PARTS_RE.fullmatch(token)
    return match is not None and java_accepts_spec(*match.groups())


def _percentage_prose(text: str, start: int, token: str) -> bool:
    """緊接在數字後、未編號且只帶旗標、後面還接著英文字母或數字的寫法是百分比文字。

    ``100%+damage`` 的 ``%+d`` 後面接著 ``amage``，是文字；``Build 0%05d`` 的 ``%05d``
    在結尾（或後面是空白、標點、非 ASCII 字元）時仍是參數。與字面百分號的規則一致（「10%-20%」
    不是 ``%-20%``）；帶編號的 ``%1$+d`` 照常辨識。
    """
    if start == 0 or not text[start - 1].isdigit() or "$" in token:
        return False
    end = start + len(token)
    if end >= len(text) or not (text[end].isascii() and text[end].isalnum()):
        # 後面接中文單位（「0%02d秒」）時仍是補零的參數
        return False
    match = _SPEC_PARTS_RE.fullmatch(token)
    # 只有旗標、沒有寬度與精度（``%+d``、``%,d``）才可能是文字；``1%02dA`` 的 ``%02d``
    # 帶寬度，是補零的參數
    return (
        match is not None
        and bool(match.group(1))
        and match.group(2) is None
        and match.group(3) is None
    )


def percentage_prose_at(text: str, start: int) -> bool:
    """``text[start]`` 開始的 ``%`` 寫法是否被掃描器當成百分比文字（``100%+damage``）。

    參數契約檢查無法解析的寫法時用它略過掃描器已判定為文字的部分。
    """
    match = _PRINTF_RE.match(text, start)
    return match is not None and _percentage_prose(text, start, match.group(0))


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


# 網址與其中的百分號編碼位元組（``%20``、``%C3``）：不是格式符號
_URL_RE = re.compile(r"(?:\b[a-zA-Z][a-zA-Z0-9+.-]*://|\bwww\.)[^\s<>\"']+")
_URL_ESCAPE_RE = re.compile(r"%[0-9A-Fa-f]{2}")
# 網址內仍以格式符號為準的寫法：帶編號的參數（``%10$s``）
_INDEXED_FORMAT_RE = re.compile(r"%[0-9]+\$")


# 網址內優先於百分號編碼的格式寫法：``%%`` 與帶寬度的 ``%5%``（後面不是兩位十六進位數字）
_URL_FORMAT_FIRST_RE = re.compile(r"%%|%-?[1-9][0-9]*%")


def mask_url_percent_escapes(text: str) -> str:
    """把網址內的百分號編碼位元組換成等長的非格式字元，位置不變。

    ``https://example.org/mod%20files`` 的 ``%20f`` 不是 float 參數；網址外的
    ``%20f`` 仍是寬度 20 的格式符號。網址內依序判斷每個百分號：帶編號的參數
    （``%10$s``）與完整的字面百分號（``%%``、``%5%``）優先，用掉的百分號不再當成
    編碼位元組的開頭；其餘後面接兩位十六進位數字的才遮罩（``%25%20`` 是兩個編碼位元組）。
    """
    if "%" not in text or ("://" not in text and "www." not in text):
        return text
    chars: list[str] | None = None
    for url in _URL_RE.finditer(text):
        position = text.find("%", url.start(), url.end())
        while 0 <= position < url.end():
            sequence_end = _utf8_escape_end(text, position, url.end())
            if sequence_end is not None:
                # 完整的 UTF-8 編碼位元組序列（``%E4%B8%AD``）：開頭的 ``%E`` 不是參數
                if chars is None:
                    chars = list(text)
                for byte_start in range(position, sequence_end, 3):
                    chars[byte_start] = "\0"
                position = text.find("%", sequence_end, url.end())
                continue
            consumed = _url_format_token_end(text, position, url.end())
            if consumed is None:
                if chars is None:
                    chars = list(text)
                chars[position] = "\0"
                consumed = position + 3
            position = text.find("%", consumed, url.end())
    return text if chars is None else "".join(chars)


def _utf8_escape_end(text: str, position: int, limit: int) -> int | None:
    """``position`` 開始是完整的多位元組 UTF-8 百分號編碼時回傳結尾，否則回傳 None。"""
    lead = _URL_ESCAPE_RE.match(text, position, limit)
    if lead is None:
        return None
    byte = int(text[position + 1 : position + 3], 16)
    if 0xC2 <= byte <= 0xDF:
        follow = 1
    elif 0xE0 <= byte <= 0xEF:
        follow = 2
    elif 0xF0 <= byte <= 0xF4:
        follow = 3
    else:
        return None
    end = position + 3
    for _ in range(follow):
        part = _URL_ESCAPE_RE.match(text, end, limit)
        if part is None or not 0x80 <= int(text[end + 1 : end + 3], 16) <= 0xBF:
            return None
        end += 3
    return end


# 只有 conversion 字母的格式寫法（``%d``、``%E``）
_BARE_CONVERSION_RE = re.compile(r"%[sdfxXeEgGcb]")


def _url_format_token_end(text: str, position: int, limit: int) -> int | None:
    """網址內 ``position`` 的百分號：是編碼位元組時回傳 None，否則回傳下一個要看的位置。

    - 帶編號的格式寫法以完整 token 為準（``%1$s``、``%1$5%``），用掉的字元不再另外判斷。
    - 寬度剛好是兩位十六進位數字的 ``%NN%``，結尾後面接英數字或 ``%`` 時，前段是編碼位元組
      （``%25%20``、``%20%1$s``）；接 ``/``、``?`` 等分隔字元或網址結尾時才是字面百分號
      （``%10%/guide``）。
    """
    token = _SCAN_RE.match(text, position, limit)
    if token and (
        _INDEXED_FORMAT_RE.match(token.group(0))
        or _BARE_CONVERSION_RE.fullmatch(token.group(0))
    ):
        # 帶編號的格式寫法，以及 ``%d0``、``%E3`` 這類同時是 conversion 與編碼位元組的寫法：
        # 無法確定是編碼位元組，照既有規則當格式 token 比對（譯文拿掉 %d 仍會回報）
        return token.end()
    literal = _URL_FORMAT_FIRST_RE.match(text, position, limit)
    if literal and not _ambiguous_url_literal(text, literal, limit):
        return literal.end()
    if _URL_ESCAPE_RE.match(text, position, limit):
        return None
    return literal.end() if literal else position + 1


def _ambiguous_url_literal(text: str, literal: re.Match[str], limit: int) -> bool:
    """``%NN%`` 是否該讀成「編碼位元組 + 下一段」：寬度是兩位十六進位數字且後面還接著內容。"""
    width = literal.group(0)[1:-1]
    if not _URL_ESCAPE_RE.fullmatch("%" + width):
        return False
    following = text[literal.end() : literal.end() + 1] if literal.end() < limit else ""
    return following.isalnum() or following == "%"


def _iter_token_spans(text: str):
    text = text or ""
    scan = mask_url_percent_escapes(text)
    pos = 0
    while True:
        match = _SCAN_RE.search(scan, pos)
        if match is None:
            return
        if match.group(0) == "$(":
            end = macro_end(text, match.end())
            if end is None:
                pos = match.end()
                continue
            yield text[match.start() : end], match.start(), end
            pos = end
        elif _PRINTF_RE.fullmatch(match.group(0)) and (
            not _java_accepts_token(match.group(0))
            or _percentage_prose(scan, match.start(), match.group(0))
        ):
            # Java 不接受的旗標組合、或接在數字後的百分比文字：當成一般文字
            pos = match.start() + 1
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
    "JAVA_FLAGS_BY_CONVERSION",
    "LITERAL_PERCENT",
    "PRINTF_SPEC",
    "format_token_spans",
    "format_tokens",
    "java_accepts_spec",
    "macro_end",
    "mask_url_percent_escapes",
    "percentage_prose_at",
    "token_category",
]
