"""Low-level token scanning for translation format contracts.

This module owns the format-token grammar used by the diagnostics layer and
the database quality filters.  It deliberately has no database dependency so
the core diagnostics can be imported by storage, services, and UI code without
creating a core-to-database dependency cycle.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections import Counter, OrderedDict
from dataclasses import dataclass
from functools import lru_cache
from threading import Lock
from typing import Literal

from translation_tool.core.java_format import (
    ARGUMENT_CONVERSIONS,
    DATE_TIME_SUFFIXES,
    JavaSpec,
    argument_category,
    parse_java_spec,
    runtime_error,
)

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
# 網址判斷用的格式符號（只有網址內的百分號編碼判斷用到；一般掃描交給 ``_classify_percent``）
_URL_SCAN_RE = re.compile(LITERAL_PERCENT + "|" + PRINTF_SPEC)
_SPEC_PARTS_RE = re.compile(
    r"%(?:[0-9]+\$)?([-#+0,(]*)([1-9][0-9]*)?(?:\.([0-9]+))?([sdfxXeEgGcb])"
)
# Java Formatter 對各 conversion 接受的旗標（Integer／Double／String 參數），供預覽判斷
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


def java_accepts_spec(
    flags: str, width: str | None, precision: str | None, conversion: str
) -> bool:
    """Java Formatter 是否接受這組旗標、寬度、精度與 conversion（一般型別的參數）。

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


# ---------- 文字中的 ``%``：哪些是格式寫法（共用 Java 解析器 ``java_format``） ----------

# 格式方言：compatible（預設，來源未知時的保守規則）、java（確定使用 Java Formatter）、
# minecraft（原生 translatable 文字，只認 ``%s``、``%n$s`` 與 ``%%``）
# 掃描方言：
# - compatible（預設）：混合文件的掃描政策。來源不確定的模組文字可能夾雜網址、Patchouli 巨集與
#   一般百分比文字，網址內的百分號編碼不是格式符號、巨集整段是一個 token，模糊寫法另外標示。
# - java：字串確定直接交給 ``java.util.Formatter``，依純格式器語法掃描每個 ``%``；網址、巨集等
#   外層格式不會遮住其中的 ``%``（``https://example.com/my%20file`` 的 ``%20f`` 是浮點參數）。
# - minecraft：Minecraft 原生 translatable 的格式（語系載入後）：``%s``、``%n$s``、``%%``；
#   不模擬各版本載入語系檔時的預處理。外層格式同樣不遮住 ``%``。
FormatDialect = Literal["compatible", "java", "minecraft"]
# 一個 ``%`` 寫法的角色：參數引用、字面百分號、換行（``%n``）、明確但不合法的格式寫法、
# 無法解析的寫法（非 ASCII 數字編號）、可能是參數也可能是一般文字的寫法，以及形狀像格式
# 但 Java 不接受、也常見於一般文字的未編號寫法（``%,x``、``%(b``：不保護，只提示）
PercentRole = Literal[
    "argument", "literal", "newline", "malformed", "opaque", "ambiguous", "invalid"
]


@dataclass(frozen=True, slots=True)
class PercentItem:
    """文字中的一個 ``%`` 寫法與它的角色；``ambiguous``、``invalid`` 以外都是受保護的 token。"""

    role: PercentRole
    raw: str
    start: int
    end: int
    spec: JavaSpec | None = None

    @property
    def protected(self) -> bool:
        return self.role not in ("ambiguous", "invalid")


# 舊版就支援的 conversion：未編號時沿用既有的判斷規則（百分比文字、一般型別的旗標）
_CORE_CONVERSIONS = frozenset("sdfxXeEgGcb")
# 判斷「一般寫法」時代表各類 conversion 的參數型別
_TYPICAL_ARG = {"general": "S", "c": "C", "integral": "I", "float": "D", "t": "T"}
# 非 ASCII 數字編號（``%١$s``、``%١$%``）：Java 不接受，但明顯是格式寫法，當成不透明 token
_OPAQUE_NUMBERED_RE = re.compile(r"%(\d+)\$[A-Za-z%]")
# 只有編號、後面不是合法 conversion 的寫法（``%1$``、``%1$.``）
_INDEX_STUB_RE = re.compile(r"%[0-9]+\$")


def _plain_accepts(spec: JavaSpec) -> bool:
    """一般型別的參數（字串、整數、浮點數、字元、日期）可以使用這個寫法。"""
    typical = _TYPICAL_ARG[argument_category(spec)]
    return runtime_error(spec, typical, 65) is None


def _word_boundary(text: str, end: int) -> bool:
    """``end`` 後面不是 ASCII 英數字（``%S`` 不是「50%Speed」的一部分）。"""
    return end >= len(text) or not (text[end].isascii() and text[end].isalnum())


def _after_digit(text: str, position: int) -> bool:
    return position > 0 and text[position - 1].isdigit()


def _explicit_invalid(text: str, spec: JavaSpec) -> bool:
    """未編號、Java 不接受、形狀明顯是格式寫法（``%,x``、``%.3c``、``%0d``）。

    這類寫法不當成受保護的 token（「50%(base chance)」之類的文字也長得很像），只讓參數契約
    提示「原文含 Java 不接受的格式寫法」並停用預覽。

    conversion 必須是 Java 認得的字母（``%K`` 這類自訂寫法不算），而且不接在數字後、
    後面也不接英數字：「80%-complete」「50%(base」「100%」仍是一般文字。
    """
    conversion = spec.conversion
    known = conversion[:1] in ARGUMENT_CONVERSIONS or conversion in ("%", "n")
    if len(conversion) == 2:
        known = conversion[1] in DATE_TIME_SUFFIXES
    return (
        known
        and len(spec.raw) > 2
        and not _after_digit(text, spec.start)
        and _word_boundary(text, spec.end)
    )


def _percentage_prose(text: str, spec: JavaSpec) -> bool:
    """緊接在數字後、未編號且只帶旗標、後面還接著英數字的寫法是百分比文字。

    ``100%+damage`` 的 ``%+d`` 後面接著 ``amage``，是文字；``Build 0%05d`` 的 ``%05d``
    帶寬度，``0%02d秒`` 後面接中文單位，都仍是參數。
    """
    start = spec.start
    return (
        start > 0
        and text[start - 1].isdigit()
        and bool(spec.flags)
        and spec.width is None
        and spec.precision is None
        and not _word_boundary(text, spec.end)
    )


def _classify_percent(
    scan: str, position: int, dialect: FormatDialect
) -> PercentItem | None:
    """``scan[position]`` 的 ``%``：回傳它的角色，一般文字回傳 None。

    - java：每個 ``%`` 都是格式寫法，Java 不接受的寫法是 malformed（非 ASCII 數字編號
      ``%١$s`` 也是：Java 拋 UnknownFormatConversionException）。
    - minecraft：只有 ``%s``、``%n$s`` 是參數、``%%`` 是字面百分號；其他每個 ``%`` 都是
      malformed（見 ``_classify_minecraft``）。
    - compatible：
      - 帶編號（``%1$S``）或相對參照（``%<s``）的寫法一定是格式寫法；不合法時是 malformed。
      - 空白旗標（``% d``）：後面不接英數字、且帶寬度精度或不接在數字後時是參數，否則可能是
        「50% de」這類一般文字（ambiguous）。
      - 舊版支援的 conversion（``s d f x X e E g G c b``）：一般型別的參數能用、且不是百分比
        文字（``100%+damage``）時是參數。
      - 其他 conversion（``%S``、``%o``、``%tY``）：後面不接英數字時才是格式寫法，
        「50%Speed」「5%off」仍是一般文字；``%n`` 只有接在數字後又接英數字時是文字。
    """
    if dialect == "minecraft":
        return _classify_minecraft(scan, position)
    opaque = _OPAQUE_NUMBERED_RE.match(scan, position)
    if opaque is not None and not opaque.group(1).isascii():
        raw = scan[position : opaque.end()]
        if dialect == "java":
            # 整段仍是一個受保護的 token；例外類別取自 Java 的解析（``%`` 後不是合法描述）
            spec = parse_java_spec(scan, position)
            return PercentItem("malformed", raw, position, opaque.end(), spec)
        return PercentItem("opaque", raw, position, opaque.end())
    spec = parse_java_spec(scan, position)
    indexed = spec.index_mode in ("explicit", "relative") or "$" in spec.raw
    if not spec.conversion:
        return _classify_incomplete(scan, spec, dialect)
    if spec.error is not None:
        if dialect == "java" or indexed:
            return _item("malformed", spec)
        return _item("invalid", spec) if _explicit_invalid(scan, spec) else None
    if spec.conversion in ("%", "n"):
        return _classify_directive(scan, spec, strict=dialect == "java" or indexed)
    if dialect == "java" or indexed:
        return _item("argument", spec)
    return _classify_compatible_argument(scan, spec)


def _item(role: PercentRole, spec: JavaSpec) -> PercentItem:
    return PercentItem(role, spec.raw, spec.start, spec.end, spec)


def _classify_incomplete(
    scan: str, spec: JavaSpec, dialect: FormatDialect
) -> PercentItem | None:
    """``%`` 後面不是完整的格式描述（結尾的 ``%``、``%1$``、``%q``）。

    java 方言一律是 malformed；compatible 只有帶編號的殘缺寫法是 malformed，其餘是一般文字。
    """
    if dialect == "java":
        return _item("malformed", spec)
    stub = _INDEX_STUB_RE.match(scan, spec.start)
    if stub is not None and dialect == "compatible":
        return PercentItem("malformed", stub.group(0), spec.start, stub.end(), spec)
    return None


def _classify_directive(
    scan: str, spec: JavaSpec, *, strict: bool
) -> PercentItem | None:
    """不消耗參數的 ``%%``（含帶寬度的 ``%5%``）與 ``%n``。

    ``strict``（java 方言或帶編號）時一律是格式寫法；compatible 時「10%-20%」是百分比範圍，
    不是 ``%-20%``；「100%nice」這種接在數字後又接英數字的 ``%n`` 是一般文字。
    """
    after_digit = _after_digit(scan, spec.start)
    if spec.conversion == "%":
        if not strict and spec.width is not None and after_digit:
            return None
        return _item("literal", spec)
    if strict or not (after_digit and not _word_boundary(scan, spec.end)):
        return _item("newline", spec)
    return None


def _classify_compatible_argument(scan: str, spec: JavaSpec) -> PercentItem | None:
    """compatible 方言中未編號、Java 接受的參數寫法：是參數、模糊寫法或一般文字。"""
    boundary = _word_boundary(scan, spec.end)
    if not _plain_accepts(spec):
        # ``%+x``（只接受 BigInteger）、``%#s``（只接受 Formattable）：單獨出現時仍是格式寫法，
        # 接在數字後或後面接英數字時多半是一般文字（「50%(base」）
        alone = boundary and not _after_digit(scan, spec.start)
        return _item("argument", spec) if alone and " " not in spec.flags else None
    if " " in spec.flags:
        # 「% d /」「[% 5d]」單獨出現時是參數；接在英數字後（「50% d」、「%1$s% e」的
        # 百分比）或後面接英數字（「% de」）時可能是一般文字，是模糊寫法
        sized = spec.width is not None or spec.precision is not None
        previous = scan[spec.start - 1 : spec.start]
        alone = boundary and (sized or not previous.isalnum())
        return _item("argument" if alone else "ambiguous", spec)
    if spec.conversion in _CORE_CONVERSIONS:
        return None if _percentage_prose(scan, spec) else _item("argument", spec)
    return _item("argument", spec) if boundary else None


# Minecraft 原生 translatable 的格式樣式（``TranslatableContents``）：編號只收 ASCII 數字
_MINECRAFT_FORMAT_RE = re.compile(r"%(?:([0-9]+)\$)?([A-Za-z%]|$)")


def _classify_minecraft(scan: str, position: int) -> PercentItem:
    """Minecraft 原生 translatable（語系載入後）：每個 ``%`` 都是格式寫法。

    只有 ``%s``、``%n$s``（n ≥ 1）是參數、``%%`` 是字面百分號（``%1$%`` 不是）。其他字母（``%d``、``%n``）
    是不支援的格式；不成格式的 ``%``（``%5d``、``%<s``、``50% de``）會讓整個翻譯格式失效，
    兩者都是 malformed。不模擬各版本載入語系檔時的預處理。
    """
    spec = parse_java_spec(scan, position)
    native = _MINECRAFT_FORMAT_RE.match(scan, position)
    if native is None:
        raw = spec.raw if spec.conversion else "%"
        return PercentItem("malformed", raw, position, position + len(raw), spec)
    raw, conversion = native.group(0), native.group(2)
    if raw == "%%":  # 帶編號的 ``%1$%`` 不是字面百分號
        return PercentItem("literal", raw, position, native.end(), spec)
    index = native.group(1)
    if conversion == "s" and (index is None or int(index) > 0):
        return PercentItem("argument", raw, position, native.end(), spec)
    return PercentItem("malformed", raw, position, native.end(), spec)


_TOOLTIP_PREFIX = "$(t:"
_TOOLTIP_TOKEN = "$(t:…)"


def macro_end(text: str, start: int) -> int | None:
    """``text[start - 1]`` 的 ``(`` 開始的巨集結尾：配對的 ``)`` 之後；沒有配對時取第一個 ``)``。"""
    if start <= 0 or text[start - 1] != "(":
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
    pairs, closes = _paren_index(text)
    close = pairs.get(start - 1)
    if close is not None:
        return close + 1
    slot = bisect_left(closes, start)
    return closes[slot] + 1 if slot < len(closes) else None


@lru_cache(maxsize=2)
def _paren_index(text: str) -> tuple[dict[int, int], list[int]]:
    """整段文字的括號配對（``(`` 位置 → ``)`` 位置）與所有 ``)`` 的位置。

    每個巨集共用同一次掃描，大量沒有閉合的 ``$(`` 也是線性時間。
    """
    pairs: dict[int, int] = {}
    closes: list[int] = []
    stack: list[int] = []
    for match in _PAREN_RE.finditer(text):
        position = match.start()
        if match.group(0) == "(":
            stack.append(position)
        else:
            closes.append(position)
            if stack:
                pairs[stack.pop()] = position
    return pairs, closes


_PAREN_RE = re.compile(r"[()]")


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
    ranges = _UTF8_FOLLOW.get(byte)
    if ranges is None:
        return None
    end = position + 3
    for low, high in ranges:
        part = _URL_ESCAPE_RE.match(text, end, limit)
        if part is None or not low <= int(text[end + 1 : end + 3], 16) <= high:
            return None
        end += 3
    return end


def _utf8_follow_ranges() -> dict[int, tuple[tuple[int, int], ...]]:
    """合法 UTF-8 每個開頭位元組之後各位元組的範圍（RFC 3629，排除過長編碼與 surrogate）。"""
    tail = (0x80, 0xBF)
    table: dict[int, tuple[tuple[int, int], ...]] = {}
    for byte in range(0xC2, 0xE0):
        table[byte] = (tail,)
    for byte in range(0xE0, 0xF0):
        second = {0xE0: (0xA0, 0xBF), 0xED: (0x80, 0x9F)}.get(byte, tail)
        table[byte] = (second, tail)
    for byte in range(0xF0, 0xF5):
        second = {0xF0: (0x90, 0xBF), 0xF4: (0x80, 0x8F)}.get(byte, tail)
        table[byte] = (second, tail, tail)
    return table


_UTF8_FOLLOW = _utf8_follow_ranges()


# 只有 conversion 字母的格式寫法（``%d``、``%E``）
_BARE_CONVERSION_RE = re.compile(r"%[sdfxXeEgGcb]")


def _url_format_token_end(text: str, position: int, limit: int) -> int | None:
    """網址內 ``position`` 的百分號：是編碼位元組時回傳 None，否則回傳下一個要看的位置。

    - 帶編號的格式寫法以完整 token 為準（``%1$s``、``%1$5%``），用掉的字元不再另外判斷。
    - 寬度剛好是兩位十六進位數字的 ``%NN%``，結尾後面接英數字或 ``%`` 時，前段是編碼位元組
      （``%25%20``、``%20%1$s``）；接 ``/``、``?`` 等分隔字元或網址結尾時才是字面百分號
      （``%10%/guide``）。
    """
    token = _URL_SCAN_RE.match(text, position, limit)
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


# 非 ``%`` 的 token：Minecraft 格式碼、Patchouli 巨集、``{0}`` 佔位符、字面與實際換行
_TOKEN_START_RE = re.compile(r"§[0-9a-fk-orA-FK-OR]|%|\$\(|\{\d*\}|\\n|\n")


@dataclass(frozen=True, slots=True)
class TextScan:
    """一段文字的掃描結果：受保護的 token（含位置）與所有 ``%`` 寫法（含 ambiguous）。"""

    tokens: tuple[tuple[str, int, int], ...]
    percent: tuple[PercentItem, ...]


# 掃描結果快取的上限：筆數與估計記憶體兩者都要符合。估計值是原文長度加上每個 token／
# ``%`` 寫法的固定成本（含位置、解析結果的物件），只用來決定何時淘汰，不是精確量測
_SCAN_CACHE_ENTRIES = 8192
_SCAN_CACHE_BYTES = 32 * 1024 * 1024
_SCAN_ITEM_BYTES = 480


class _ScanCache:
    """以筆數與估計記憶體為上限的 LRU 快取（多執行緒共用，以鎖保護）。

    一般條目很短，快取筆數多；密集的長文字解析結果佔用大，只保留少數幾筆，大量不同的
    長文字或高密度條目不會長期佔住記憶體。超過總上限的單筆結果不快取。
    """

    def __init__(self, entries: int, budget: int) -> None:
        self._entries = entries
        self._budget = budget
        self._data: OrderedDict[tuple[str, str], tuple[TextScan, int]] = OrderedDict()
        self._used = 0
        self._lock = Lock()

    def get(self, key: tuple[str, str]) -> TextScan | None:
        with self._lock:
            found = self._data.get(key)
            if found is None:
                return None
            self._data.move_to_end(key)
            return found[0]

    def put(self, key: tuple[str, str], scan: TextScan) -> None:
        cost = 2 * len(key[0]) + _SCAN_ITEM_BYTES * (
            len(scan.tokens) + len(scan.percent)
        )
        if cost > self._budget:
            return
        with self._lock:
            old = self._data.pop(key, None)
            if old is not None:
                self._used -= old[1]
            self._data[key] = (scan, cost)
            self._used += cost
            while self._used > self._budget or len(self._data) > self._entries:
                _key, (_scan, dropped) = self._data.popitem(last=False)
                self._used -= dropped

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._used = 0

    def stats(self) -> tuple[int, int]:
        """目前的筆數與估計記憶體。"""
        with self._lock:
            return len(self._data), self._used


_SCAN_CACHE = _ScanCache(_SCAN_CACHE_ENTRIES, _SCAN_CACHE_BYTES)


def scan_text(text: str, dialect: FormatDialect = "compatible") -> TextScan:
    """掃描一次文字（相同文字與方言重複呼叫時沿用快取結果）。

    格式診斷、參數契約與品質旗標都從這裡取得 token，不各自重新掃描。
    """
    key = (text or "", dialect)
    found = _SCAN_CACHE.get(key)
    if found is None:
        found = _scan_text(key[0], dialect)
        _SCAN_CACHE.put(key, found)
    return found


scan_text.cache_clear = _SCAN_CACHE.clear  # type: ignore[attr-defined]


def _scan_text(text: str, dialect: FormatDialect) -> TextScan:
    """實際的掃描（不經快取）。

    只有 compatible 方言遮罩網址內的百分號編碼、讓巨集整段蓋住其中的 ``%``；java 與
    minecraft 方言的字串直接交給格式器，``%`` 的意義不受網址或巨集影響（巨集仍記成 token，
    但繼續掃描其中的 ``%``）。
    """
    text = text or ""
    if not text:
        return TextScan((), ())
    mixed = dialect == "compatible"
    scan = mask_url_percent_escapes(text) if mixed else text
    tokens: list[tuple[str, int, int]] = []
    percent: list[PercentItem] = []
    position = 0
    while True:
        match = _TOKEN_START_RE.search(scan, position)
        if match is None:
            break
        start, found = match.start(), match.group(0)
        if found == "%":
            item = _classify_percent(scan, start, dialect)
            if item is None:
                position = start + 1
                continue
            if item.raw != text[item.start : item.end]:
                item = PercentItem(
                    item.role,
                    text[item.start : item.end],
                    item.start,
                    item.end,
                    item.spec,
                )
            percent.append(item)
            if item.protected:
                tokens.append((_normalize_token(item.raw), item.start, item.end))
            position = item.end
        elif found == "$(":
            end = macro_end(text, match.end())
            if end is None:
                position = match.end()
                continue
            tokens.append((_normalize_token(text[start:end]), start, end))
            position = end if mixed else match.end()
        else:
            tokens.append((_normalize_token(found), start, match.end()))
            position = match.end()
    return TextScan(tuple(tokens), tuple(percent))


def format_token_spans(
    text: str, dialect: FormatDialect = "compatible"
) -> tuple[tuple[str, int, int], ...]:
    """Return normalized format tokens with source offsets."""
    return scan_text(text or "", dialect).tokens


def format_tokens(text: str, dialect: FormatDialect = "compatible") -> Counter[str]:
    """Count placeholders, Minecraft codes, Patchouli macros and line breaks."""
    return Counter(
        token for token, _start, _end in scan_text(text or "", dialect).tokens
    )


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
    "FormatDialect",
    "PercentItem",
    "PercentRole",
    "TextScan",
    "format_token_spans",
    "format_tokens",
    "java_accepts_spec",
    "macro_end",
    "mask_url_percent_escapes",
    "scan_text",
    "token_category",
]
