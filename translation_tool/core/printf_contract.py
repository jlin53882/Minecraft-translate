"""printf 參數契約：文字引用了哪些參數、用什麼格式、依什麼順序，以及原文與譯文是否等價。

語系檔的 printf 格式符號在遊戲端依「參數編號 → 傳入值」顯示。譯文可以為了語序改寫
編號（``%s %s`` → ``%2$s %1$s``），但每個參數的編號與格式描述（旗標、寬度、精度、
conversion）必須與原文相同。這裡把兩側解析成有序的 :class:`PrintfReference`，
供格式診斷（硬錯誤）、非阻擋提示、品質旗標與校對畫面的參數預覽共用。

支援範圍是 Java ``Formatter`` 的子集：``%[編號$][旗標][寬度][.精度]conversion``，
conversion 為 ``s d f x X e E g G c b``。Minecraft 原生的 translatable 文字只支援
``%s``、``%n$s`` 與 ``%%``；其他寫法能否在遊戲中顯示取決於模組使用的格式器，這裡只
比較契約，不保證能執行。``%S``、``%n``、``%tY``、相對參照 ``%<s``、空白旗標
（``% d``）、編號 0、超長編號、非 ASCII 數字等寫法無法可靠解析：出現時不判定等價，
維持逐一比對 token 的既有保護。
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext
from functools import cached_property
from typing import Literal

from translation_tool.core.format_tokens import (
    LITERAL_PERCENT,
    PRINTF_SPEC,
    format_token_spans,
    java_accepts_spec,
    mask_url_percent_escapes,
    percentage_prose_at,
)

# printf 格式符號（含旗標、寬度與精度）；字面百分號 ``%%`` 不是參數
PRINTF_ARG_RE = re.compile(PRINTF_SPEC)
# 支援範圍外、但形狀像 Java Formatter 的寫法。這裡的 ``\d`` 刻意涵蓋非 ASCII 數字
# （編號、寬度、精度都算）；寬度不以 ASCII 0 開頭，避免一長串 0 反覆回溯。
# - 一般寫法：``%S``、``%n``、``%tY``、相對參照 ``%<s``、``-`` 沒有寬度、不支援的 conversion
# - 空白旗標：Java 對數值 conversion 接受 ``% d``（消耗一個參數）。一般文字的「50% de」
#   因此也算無法可靠解析：不放寬、不產生新的硬錯誤，只維持既有的 token 比對。
_UNSUPPORTED_FORMAT_RE = re.compile(
    r"%(?:\d+\$)?[-#+0,(<]*(?:[1-9]\d*|(?![0-9])\d+)?(?:\.\d+)?[tT]?[A-Za-z]"
    r"|%(?:\d+\$)?[-#+0,(<]* [-#+ 0,(<]*(?:[1-9]\d*|(?![0-9])\d+)?(?:\.\d+)?"
    r"[deEfgGaAoxX]"
)
# 參數編號上限：超過就視為無法解析（避免超長數字轉換失敗或被當成合法編號）
_MAX_ARGUMENT_INDEX_DIGITS = 4

ContractStatus = Literal["none", "equivalent", "mismatch", "uncertain"]


@dataclass(frozen=True)
class PrintfReference:
    """一次參數引用：編號、格式描述（不含編號）與原始 token 位置。"""

    index: int
    spec: str
    token: str
    start: int
    end: int

    @property
    def descriptor(self) -> tuple[int, str]:
        return self.index, self.spec

    @property
    def canonical(self) -> str:
        """與寫法無關的識別（``%s``、``%1$s`` 在第 1 個參數時都是 ``%1$s``）。"""
        return f"%{self.index}${self.spec}"

    @property
    def conversion(self) -> str:
        return self.spec[-1]


@dataclass(frozen=True)
class PrintfParse:
    """一段文字的解析結果；``reliable`` 為 False 時 ``references`` 只是辨識得出的部分。

    ``unmistakable`` 表示文字含有明確的格式寫法、只是不在支援範圍（``%S``、``%n``、
    ``%tY``、``%<s``、帶編號的不支援 conversion、非 ASCII 數字編號）；只有「50% de」
    這類可能是一般百分比文字的寫法時為 False。
    """

    references: tuple[PrintfReference, ...]
    reliable: bool
    unmistakable: bool = False
    # 解析時採用的字面百分號 ``(token, start, end)``；預覽只換這些位置，不重新掃描全文
    literals: tuple[tuple[str, int, int], ...] = ()

    @cached_property
    def counts(self) -> Counter[tuple[int, str]]:
        return Counter(item.descriptor for item in self.references)

    @cached_property
    def by_index(self) -> dict[int, tuple[PrintfReference, ...]]:
        """依參數編號分組的引用（保留出現順序）；長文字也只分組一次。"""
        found: dict[int, list[PrintfReference]] = {}
        for item in self.references:
            found.setdefault(item.index, []).append(item)
        return {index: tuple(items) for index, items in found.items()}

    @cached_property
    def specs(self) -> dict[int, frozenset[str]]:
        """每個參數編號用到的格式集合（同一參數可用不同格式顯示，例如 ``%1$d (%1$05d)``）。"""
        found: dict[int, set[str]] = {}
        for index, spec in self.counts:
            found.setdefault(index, set()).add(spec)
        return {index: frozenset(items) for index, items in found.items()}


# 明確的格式寫法（不會是一般百分比文字）：大寫字串、換行、日期時間、相對參照、帶編號，
# 以及後面不接英數字的其他 Java conversion（``%o``、``%h``）；「50%HP」「%C3」不算
_UNMISTAKABLE_RE = re.compile(
    r"%<|%\d+\$"
    r"|%[-#+0,(]*(?:[1-9]\d*)?(?:\.\d+)?"
    r"(?:[tT][A-Za-z]|[Sn]|[oaAhHBC](?![A-Za-z0-9]))"
    # 空白旗標帶寬度或精度、後面不接英數字（``[% 5d]``）；「50% de」「50% e 30%」不算
    r"|% [-#+ 0,(]*(?:[1-9]\d*(?:\.\d+)?|\.\d+)[deEfgGaAoxX](?![A-Za-z0-9])"
)
_LITERAL_PERCENT_RE = re.compile(LITERAL_PERCENT)


def parse_printf(
    text: str, spans: Iterable[tuple[str, int, int]] | None = None
) -> PrintfParse:
    """依共用 token 掃描結果解析參數引用。

    ``spans`` 是同一段文字已掃描好的 ``(token, start, end)``（格式診斷傳入分析器的結果，
    避免重複掃描）；省略時自行呼叫 ``format_token_spans``。

    - ``%%`` 與 Patchouli 巨集已被掃描器整段消耗，``%%s`` 的後半與巨集內文字不是參數。
    - 未編號的符號依出現順序編號，明確編號不推進順序計數（與 Java Formatter、
      Minecraft 相同）。
    - 格式描述保留旗標、寬度、精度與 conversion，不忽略大小寫。
    """
    text = text or ""
    scan = mask_url_percent_escapes(text)  # 網址的 %20、%C3 不算格式寫法
    references: list[PrintfReference] = []
    literals: list[tuple[str, int, int]] = []
    reliable = True
    unmistakable = False
    sequential = 0
    position = 0

    def check_gap(start: int, end: int | None = None) -> None:
        nonlocal reliable, unmistakable
        gap = (start, len(text) if end is None else end)
        for found in _UNSUPPORTED_FORMAT_RE.finditer(scan, *gap):
            if percentage_prose_at(scan, found.start()):
                continue  # 掃描器已判定為百分比文字（``100%+damage``）
            reliable = False
            if not unmistakable and _UNMISTAKABLE_RE.search(scan, *gap):
                unmistakable = True
            return

    for token, start, end in format_token_spans(text) if spans is None else spans:
        check_gap(position, start)
        position = end
        match = PRINTF_ARG_RE.fullmatch(token)
        if match is None:
            if _LITERAL_PERCENT_RE.fullmatch(token):
                literals.append((token, start, end))
            elif token.startswith("%"):
                reliable = False  # 非 ASCII 數字編號等不透明 token
                unmistakable = True
            continue
        explicit = match.group(1)
        if explicit:
            if len(explicit) > _MAX_ARGUMENT_INDEX_DIGITS or int(explicit) < 1:
                reliable = False
                unmistakable = True
                continue
            index = int(explicit)
            spec = token[len(explicit) + 2 :]
        else:
            sequential += 1
            index = sequential
            spec = token[1:]
        references.append(PrintfReference(index, spec, token, start, end))
    check_gap(position)
    return PrintfParse(tuple(references), reliable, unmistakable, tuple(literals))


def printf_arguments(text: str) -> Counter[tuple[int, str]] | None:
    """文字引用的「(參數編號, 格式) → 次數」；無法可靠解析時回傳 ``None``。"""
    parsed = parse_printf(text)
    return parsed.counts if parsed.reliable else None


@dataclass(frozen=True)
class CountChange:
    """同一參數、同一格式描述的引用次數變動（非阻擋）。"""

    index: int
    spec: str
    source_count: int
    target_count: int

    @property
    def message(self) -> str:
        return (
            f"參數 {self.index}（%{self.spec}）的引用次數不同："
            f"原文 {self.source_count} 次、譯文 {self.target_count} 次"
        )


@dataclass(frozen=True)
class PrintfContract:
    """原文與譯文的參數契約比較。"""

    source: PrintfParse
    target: PrintfParse

    @cached_property
    def status(self) -> ContractStatus:
        has_references = bool(self.source.references or self.target.references)
        if not (self.source.reliable and self.target.reliable):
            # 只有「50% de」這類可能是一般文字的寫法、又沒有任何參數時不提示
            unmistakable = self.source.unmistakable or self.target.unmistakable
            return "uncertain" if has_references or unmistakable else "none"
        if not has_references:
            return "none"
        return "equivalent" if self.source.specs == self.target.specs else "mismatch"

    @property
    def equivalent(self) -> bool:
        return self.status == "equivalent"

    @cached_property
    def count_changes(self) -> tuple[CountChange, ...]:
        """契約等價時，各格式描述的引用次數變動。"""
        if not self.equivalent:
            return ()
        before, after = self.source.counts, self.target.counts
        return tuple(
            CountChange(index, spec, before[(index, spec)], after[(index, spec)])
            for index, spec in sorted(set(before) | set(after))
            if before[(index, spec)] != after[(index, spec)]
        )

    @cached_property
    def reordered(self) -> bool:
        """契約等價、次數也相同，但實際引用順序改變（例如 ``%s %d`` → ``%2$d %1$s``）。

        次數不同時序列長度不同，無法直接比較順序，一律回傳 False。
        """
        if not self.equivalent or self.count_changes:
            return False
        return [item.descriptor for item in self.source.references] != [
            item.descriptor for item in self.target.references
        ]

    @cached_property
    def missing(self) -> tuple[tuple[tuple[int, str], int], ...]:
        """契約不同時，原文有、譯文完全沒有的格式描述與原文次數。"""
        return self._only_in(self.source, self.target)

    @cached_property
    def extra(self) -> tuple[tuple[tuple[int, str], int], ...]:
        """契約不同時，譯文有、原文完全沒有的格式描述與譯文次數。"""
        return self._only_in(self.target, self.source)

    def _only_in(
        self, side: PrintfParse, other: PrintfParse
    ) -> tuple[tuple[tuple[int, str], int], ...]:
        if self.status != "mismatch":
            return ()
        return tuple(
            (descriptor, count)
            for descriptor, count in sorted(side.counts.items())
            if descriptor not in other.counts
        )

    @property
    def order_note(self) -> str:
        if not self.reordered:
            return ""
        before = " ".join(item.canonical for item in self.source.references)
        after = " ".join(item.canonical for item in self.target.references)
        return f"參數引用順序與原文不同（原文 {before}；譯文 {after}），請確認語意對應"

    @property
    def uncertain_note(self) -> str:
        if self.status != "uncertain":
            return ""
        return "含無法可靠解析的格式寫法（例如 %S、%n、% d、%<s），參數編號與順序未核對"


def compare_printf_contract(
    source: str,
    translated: str,
    *,
    source_spans: Iterable[tuple[str, int, int]] | None = None,
    target_spans: Iterable[tuple[str, int, int]] | None = None,
) -> PrintfContract:
    return PrintfContract(
        parse_printf(source, source_spans), parse_printf(translated, target_spans)
    )


# ---------- 校對畫面用的模擬預覽（不執行任何文字，只做有限的格式化） ----------

_PREVIEW_SPEC = re.compile(r"([-#+0,(]*)([0-9]*)(?:\.([0-9]+))?([sdfxXeEgGcb])")
# 預覽的寬度與精度上限：來自語系檔的數字可能很大，超過就不模擬、顯示原 token
_PREVIEW_MAX_WIDTH = 200


def _preview_dimension(digits: str | None) -> int | None:
    """寬度或精度的數值；超過預覽上限（位數過多時在轉整數前就擋下）回傳 None。"""
    digits = digits or "0"
    if len(digits) > len(str(_PREVIEW_MAX_WIDTH)):
        return None
    value = int(digits)
    return value if value <= _PREVIEW_MAX_WIDTH else None


def default_sample_value(conversions: Iterable[str], index: int) -> str | int | float:
    """同一參數所有 conversion 都能用的模擬值（傳入單一 conversion 字串亦可）。

    有整數格式時用整數 42（``%s``、``%b``、``%c`` 也接受）；有浮點數格式時用 12.34；
    只有 ``%c`` 時用 "A"；只有 ``%b`` 時用 true；其餘用字串「參數 N」。
    整數與浮點數格式同時出現時沒有 Java 能接受的值，取整數（預覽會說明無法模擬）。
    """
    found = set(conversions)
    if found & set("dxX"):
        return 42
    if found & set("feEgG"):
        return 12.34
    if "c" in found:
        return "A"
    if found and found <= {"b"}:
        return True
    return f"參數 {index}"


def _character(value: str | float | bool) -> str:
    """``%c``：整數是 Unicode 碼位（Java 的行為），字串必須是單一字元。"""
    if isinstance(value, str):
        if len(value) != 1:
            raise ValueError("%c 需要單一字元")
        return value
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("%c 只接受字元或整數碼位")
    if 0xD800 <= value <= 0xDFFF:
        # 單獨的代理碼位不是完整字元（Java 拋 IllegalFormatCodePointException），也無法傳給介面
        raise ValueError("%c 不接受代理碼位")
    return chr(value)  # 超出碼位範圍時 chr 拋 ValueError／OverflowError


def _format_text(
    conversion: str,
    value: str | float | bool,
    flags: str,
    width: str,
    precision: str | None,
) -> str:
    """字串類 conversion（``s``、``b``、``c``）：依寬度對齊、精度截斷。"""
    if conversion == "b":
        # Java：Boolean 依其值，其他非 null 值（包含數字 0）一律是 true
        text = ("true" if value else "false") if isinstance(value, bool) else "true"
    elif conversion == "c":
        text = _character(value)
    else:
        text = str(value).lower() if isinstance(value, bool) else str(value)
    if precision is not None:
        text = _java_prefix(text, int(precision))  # Java 對 %s、%b 先截斷再補寬度
    return _pad(text, width, flags)


def _java_length(text: str) -> int:
    """Java 字串長度（UTF-16 code unit；表情符號等補充平面字元算 2）。"""
    return len(text) + sum(1 for ch in text if ord(ch) > 0xFFFF)


def _java_prefix(text: str, units: int) -> str:
    """Java ``substring(0, units)``；會把補充平面字元切成半個時不模擬（ValueError）。"""
    taken = 0
    for position, ch in enumerate(text):
        size = 2 if ord(ch) > 0xFFFF else 1
        if taken + size > units:
            if taken < units:
                raise ValueError("精度會切開補充平面字元")
            return text[:position]
        taken += size
    return text


def _pad(text: str, width: str, flags: str) -> str:
    """Java 的寬度規則（依 UTF-16 長度）：``-`` 靠左；``0`` 在正負號之後補 0（補位不加千分位）。"""
    missing = int(width or 0) - _java_length(text)
    if missing <= 0:
        return text
    if "-" in flags:
        return text + " " * missing
    if "0" in flags:
        sign = text[:1] if text[:1] in "+-" else ""
        return sign + "0" * missing + text[len(sign) :]
    return " " * missing + text


def _format_integer(conversion: str, value: str | float | bool, flags: str) -> str:
    """``d x X``：只接受整數；``x`` 對負數以 Java Integer（32 位元）或 Long（64 位元）補數顯示。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("整數格式只接受整數（Java 不接受浮點數或字串）")
    if conversion == "d":
        text = format(value, ",d" if "," in flags else "d")
        return f"+{text}" if "+" in flags and value >= 0 else text
    for bits in (32, 64):
        if -(2 ** (bits - 1)) <= value < 2 ** (bits - 1):
            return format(value % (2**bits), conversion)
    raise ValueError("超出 Long 範圍")


def _format_decimal(
    conversion: str, value: str | float | bool, flags: str, precision: str | None
) -> str:
    """``f e E``：只接受浮點數；Java 以 HALF_UP 進位、指數至少兩位數。"""
    if not isinstance(value, float):
        raise TypeError("浮點數格式只接受浮點數（Java 不接受 Integer 或字串）")
    number = Decimal(repr(value))
    if not number.is_finite():
        raise ValueError("無限大或 NaN 不模擬")
    digits = int(precision) if precision is not None else 6
    with localcontext() as context:
        context.rounding = ROUND_HALF_UP
        if conversion == "f":
            text = format(number, f"{',' if ',' in flags else ''}.{digits}f")
        elif number.is_zero():
            mantissa = "0." + "0" * digits if digits else "0"
            text = f"{'-' if number.is_signed() else ''}{mantissa}e+00"
        else:
            text = format(number, f".{digits}e")
            text = re.sub(r"e([+-])(\d)$", r"e\g<1>0\2", text)
    if conversion == "E":
        text = text.upper()
    return f"+{text}" if "+" in flags and not text.startswith("-") else text


def _java_accepts(
    flags: str, width: str, precision: str | None, conversion: str
) -> bool:
    """Java 接受、且預覽實作得出來的寫法（``#``、``(`` 旗標與 ``%g`` 不模擬）。"""
    if "#" in flags or "(" in flags or conversion in "gG":
        return False
    return java_accepts_spec(flags, width or None, precision, conversion)


def _format_one(spec: str, value: str | float | bool) -> str | None:
    """依 Java Formatter 規則模擬一個 printf 參數；不支援、型別不符或超出上限時回傳 None。"""
    match = _PREVIEW_SPEC.fullmatch(spec)
    if match is None:
        return None
    flags, width, precision, conversion = match.groups()
    if _preview_dimension(width) is None or _preview_dimension(precision) is None:
        return None
    if not _java_accepts(flags, width, precision, conversion):
        return None
    try:
        if conversion in "sSbc":
            return _format_text(conversion, value, flags, width, precision)
        if conversion in "dxX":
            return _pad(_format_integer(conversion, value, flags), width, flags)
        return _pad(_format_decimal(conversion, value, flags, precision), width, flags)
    except (TypeError, ValueError, OverflowError):
        return None  # 型別不符、碼位超出範圍、inf／nan


@dataclass(frozen=True)
class PrintfPreview:
    """模擬參數代入後的顯示文字；``text`` 為 None 時 ``reason`` 說明無法模擬的原因。"""

    text: str | None
    reason: str = ""


def simulate_printf(
    text: str, parsed: PrintfParse, values: Mapping[int, str | int | float | bool]
) -> PrintfPreview:
    """把模擬值代入 ``parsed`` 的參數引用（``parsed`` 必須來自同一段 ``text``）。

    只替換已解析的參數與字面百分號，其他文字原樣保留；不使用 eval，也不執行文字內容。
    """
    if not parsed.reliable:
        return PrintfPreview(None, "含無法可靠解析的格式寫法，不模擬")
    pieces: list[str] = []
    position = 0
    references = {item.start: item for item in parsed.references}
    # 只換解析時採用的位置（手冊行內程式碼等被排除的範例文字原樣保留）
    spans = sorted(
        [(item.token, item.start, item.end) for item in parsed.references]
        + list(parsed.literals),
        key=lambda span: span[1],
    )
    for token, start, end in spans:
        reference = references.get(start)
        if reference is not None:
            value = values.get(reference.index)
            if value is None:
                conversions = {
                    item.conversion for item in parsed.by_index[reference.index]
                }
                value = default_sample_value(conversions, reference.index)
            rendered = _format_one(reference.spec, value)
            if rendered is None:
                return PrintfPreview(None, f"{token} 的格式無法模擬")
            pieces += [text[position:start], rendered]
            position = end
        elif _LITERAL_PERCENT_RE.fullmatch(token):
            width = re.sub(r"^%(?:[0-9]+\$)?|%$", "", token)
            if _preview_dimension(width.lstrip("-")) is None:
                return PrintfPreview(None, f"{token} 的寬度過大，不模擬")
            align = "<" if width.startswith("-") else ">"
            pieces += [text[position:start], format("%", f"{align}{width.lstrip('-')}")]
            position = end
    pieces.append(text[position:])
    return PrintfPreview("".join(pieces))


__all__ = [
    "PRINTF_ARG_RE",
    "ContractStatus",
    "CountChange",
    "PrintfContract",
    "PrintfParse",
    "PrintfPreview",
    "PrintfReference",
    "compare_printf_contract",
    "default_sample_value",
    "parse_printf",
    "printf_arguments",
    "simulate_printf",
]
