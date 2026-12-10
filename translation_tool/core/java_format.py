"""Java ``java.util.Formatter`` 格式描述的靜態解析（依 Java SE 17／21 公開規格獨立實作）。

這裡只回答「一個 ``%`` 開頭的格式描述在 Java 中是什麼」：參數編號的寫法（一般、明確、相對）、
旗標、寬度、精度、conversion（含日期時間後綴），以及不需要實際參數就能判定的語法錯誤。
參數型別才能決定的條件（例如 ``%+x`` 只接受 ``BigInteger``、``%#s`` 只接受 ``Formattable``）
以 :func:`runtime_error` 依假設的參數型別判斷，不在靜態解析時當成錯誤。

例外類別名稱與 Java 相同，供開發用的對照工具（``tools/java_format_validator``）逐案比對。
解析有資源上限：數字超過 :data:`MAX_NUMBER_DIGITS` 位時不轉成整數，直接判定為對應欄位的錯誤。
文字中的 ``%`` 是否該當成格式描述（一般百分比文字、網址編碼）不在這裡決定，見 ``format_tokens``。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Literal

# Java Formatter 的 conversion（大寫版本另外設定 UPPERCASE 旗標）
GENERAL_CONVERSIONS = frozenset("bBhHsS")
CHARACTER_CONVERSIONS = frozenset("cC")
INTEGRAL_CONVERSIONS = frozenset("doxX")
FLOAT_CONVERSIONS = frozenset("eEfgGaA")
# 日期時間後綴（``%tY``、``%TB``）
DATE_TIME_SUFFIXES = frozenset("HIklMSLNpzZsQBbhAaCYyjmdeRTrDFc")
ARGUMENT_CONVERSIONS = (
    GENERAL_CONVERSIONS
    | CHARACTER_CONVERSIONS
    | INTEGRAL_CONVERSIONS
    | FLOAT_CONVERSIONS
    | frozenset("tT")
)
FLAG_CHARACTERS = "-#+ 0,(<"
# 正規化後的旗標順序（Java 以位元集合儲存旗標，排列順序不影響輸出）
_CANONICAL_FLAG_ORDER = "-#+ 0,("
# 編號、寬度、精度的位數上限：超過不轉換成整數（Integer.MAX_VALUE 是 10 位數）
MAX_NUMBER_DIGITS = 10
_INT_MAX = 2**31 - 1

# Java 的格式描述文法：%[編號$][旗標][寬度][.精度][t|T]conversion（數字只收 ASCII）
_SPEC_RE = re.compile(
    r"%(?:([0-9]+)\$)?([-#+ 0,(<]*)([0-9]+)?(?:\.([0-9]+))?([tT])?([A-Za-z%])?"
)

IndexMode = Literal["ordinary", "explicit", "relative", "none"]
# 參數型別代碼，與對照工具的協定相同
ArgType = Literal["S", "I", "L", "BI", "D", "BD", "C", "B", "N", "T"]


@dataclass(frozen=True, slots=True)
class JavaSpec:
    """一個格式描述的解析結果。

    ``conversion`` 對日期時間是兩個字元（``tY``、``TB``），字面百分號是 ``%``，換行是 ``n``；
    文法不完整（``%`` 後面不是合法的描述）時是空字串。``error`` 是不需要參數就能判定的
    Java 例外類別名稱，合法時為 None。``flags`` 已依固定順序排列，不含相對參照的 ``<``。
    """

    raw: str
    start: int
    end: int
    index_mode: IndexMode
    explicit_index: int | None
    flags: str
    width: int | None
    precision: int | None
    conversion: str
    error: str | None = None
    duplicate_flags: bool = False

    @property
    def consumes_argument(self) -> bool:
        """是否引用參數（``%%``、``%n`` 與文法不完整的寫法不引用）。"""
        return self.index_mode != "none"

    @property
    def is_date_time(self) -> bool:
        return len(self.conversion) == 2

    @property
    def base_conversion(self) -> str:
        """不分大小寫的 conversion 類別字元（``S`` → ``s``、``TB`` → ``t``）。"""
        if self.is_date_time:
            return "t"
        return self.conversion.lower() if self.conversion else ""

    @property
    def descriptor(self) -> str:
        """與編號寫法無關的格式描述（旗標、寬度、精度、conversion），供參數契約比對。"""
        width = "" if self.width is None else str(self.width)
        precision = "" if self.precision is None else f".{self.precision}"
        return f"{self.flags}{width}{precision}{self.conversion}"


def _parse_number(digits: str | None) -> tuple[int | None, bool]:
    """回傳 (數值, 是否溢位)；超過位數上限時不轉換。"""
    if digits is None:
        return None, False
    if len(digits) > MAX_NUMBER_DIGITS:
        return None, True
    value = int(digits)
    return value, value > _INT_MAX


def _canonical_flags(flags: str) -> str:
    present = set(flags)
    return "".join(flag for flag in _CANONICAL_FLAG_ORDER if flag in present)


def parse_java_spec(text: str, start: int) -> JavaSpec:
    """解析 ``text[start]``（必須是 ``%``）開始的格式描述。

    文法不完整時回傳 ``conversion == ""`` 的結果，``end`` 只涵蓋 ``%`` 本身，``error`` 是
    ``UnknownFormatConversionException``（Java 對結尾的 ``%``、``%.s`` 的行為）。``%t`` 後面沒有
    後綴字元時 ``conversion`` 是 ``t``（或 ``T``），``error`` 依 Java 的檢查順序決定。
    """
    match = _SPEC_RE.match(text, start)
    assert match is not None  # 開頭一定是 %
    # 解析只看比對到的這段文字：同樣的寫法（大量重複的 ``%s``、``%%``）共用一次解析，
    # 只換位置
    template = _parse_spec_text(match.group(0))
    if start == 0:
        return template
    return replace(template, start=start, end=template.end + start)


@lru_cache(maxsize=4096)
def _parse_spec_text(text: str) -> JavaSpec:
    """解析位於 ``text`` 開頭的格式描述（``text`` 是 ``_SPEC_RE`` 比對到的整段）。"""
    start = 0
    match = _SPEC_RE.match(text)
    assert match is not None
    index_digits, raw_flags, width_digits, precision_digits, prefix, conversion = (
        match.groups()
    )
    # ``%t`` 後面沒有後綴字元：Java 檢查完編號與重複旗標後回報未知 conversion（不檢查精度）；
    # 後綴是 ``%`` 時照日期時間描述檢查（精度錯誤優先於後綴錯誤）
    missing_suffix = bool(prefix) and conversion is None
    if missing_suffix:
        conversion = ""
    elif conversion is None:
        return JavaSpec(
            raw=text[start : start + 1],
            start=start,
            end=start + 1,
            index_mode="none",
            explicit_index=None,
            flags="",
            width=None,
            precision=None,
            conversion="",
            error="UnknownFormatConversionException",
        )
    end = match.end() if conversion else match.end(5)
    raw = text[start:end]
    explicit, index_overflow = _parse_number(index_digits)
    width, width_overflow = _parse_number(width_digits)
    precision, precision_overflow = _parse_number(precision_digits)
    duplicate = len(set(raw_flags)) != len(raw_flags)
    # Java 依「編號 → 重複旗標 → 寬度 → 精度」的順序回報第一個錯誤
    checks = (
        (
            index_digits is not None and (index_overflow or explicit == 0),
            "IllegalFormatArgumentIndexException",
        ),
        (duplicate, "DuplicateFormatFlagsException"),
        (width_overflow, "IllegalFormatWidthException"),
        (precision_overflow, "IllegalFormatPrecisionException"),
    )
    error = next((name for failed, name in checks if failed), None)
    full_conversion = prefix + conversion if prefix else conversion
    mode = _index_mode(conversion, raw_flags, index_digits)
    spec = JavaSpec(
        raw=raw,
        start=start,
        end=end,
        index_mode=mode,
        explicit_index=explicit if mode == "explicit" else None,
        flags=_canonical_flags(raw_flags.replace("<", "")),
        width=width,
        precision=precision,
        conversion=full_conversion,
        duplicate_flags=duplicate,
    )
    if error is None and missing_suffix:
        error = "UnknownFormatConversionException"
    if error is None:
        error = _static_error(spec, raw_flags, prefix, conversion)
    if error is not None:
        return _with_error(spec, error)
    return spec


def _index_mode(conversion: str, raw_flags: str, index_digits: str | None) -> IndexMode:
    """``%%``／``%n`` 不消耗參數；``<`` 旗標優先於明確編號（``%1$<s`` 是相對參照）。"""
    if conversion in ("%", "n"):
        return "none"
    if "<" in raw_flags:
        return "relative"
    return "explicit" if index_digits is not None else "ordinary"


def _with_error(spec: JavaSpec, error: str) -> JavaSpec:
    return JavaSpec(
        raw=spec.raw,
        start=spec.start,
        end=spec.end,
        index_mode=spec.index_mode,
        explicit_index=spec.explicit_index,
        flags=spec.flags,
        width=spec.width,
        precision=spec.precision,
        conversion=spec.conversion,
        error=error,
        duplicate_flags=spec.duplicate_flags,
    )


def _static_error(
    spec: JavaSpec, raw_flags: str, prefix: str | None, conversion: str
) -> str | None:
    """不需要參數就能判定的錯誤（依 Java Formatter 對各類 conversion 的檢查順序）。"""
    flags = set(raw_flags)
    if prefix:
        return _date_time_error(spec, flags, conversion)
    if conversion in "tT" or (
        conversion not in ARGUMENT_CONVERSIONS and conversion not in "%n"
    ):
        return "UnknownFormatConversionException"  # 未知 conversion 或缺少日期時間後綴
    if conversion in GENERAL_CONVERSIONS:
        if conversion in "bBhH" and "#" in flags:
            return "FormatFlagsConversionMismatchException"
        return _missing_width(spec, flags) or _bad_flags(flags, "+ 0,(")
    if conversion in CHARACTER_CONVERSIONS:
        if spec.precision is not None:
            return "IllegalFormatPrecisionException"
        return _bad_flags(flags, "#+ 0,(") or _missing_width(spec, flags)
    if conversion in INTEGRAL_CONVERSIONS or conversion in FLOAT_CONVERSIONS:
        return _numeric_error(spec, flags, conversion)
    return _text_error(spec, flags, conversion)


def _date_time_error(spec: JavaSpec, flags: set[str], suffix: str) -> str | None:
    """``%tY`` 這類日期時間描述：不接受精度、後綴必須合法、只接受 ``-`` 旗標。"""
    if spec.precision is not None:
        return "IllegalFormatPrecisionException"
    if suffix not in DATE_TIME_SUFFIXES:
        return "UnknownFormatConversionException"
    return _bad_flags(flags, "#+ 0,(") or _missing_width(spec, flags)


def _text_error(spec: JavaSpec, flags: set[str], conversion: str) -> str | None:
    """不消耗參數的 ``%%`` 與 ``%n``：都不接受精度；``%%`` 只接受 ``-``，``%n`` 不接受寬度與旗標。"""
    if spec.precision is not None:
        return "IllegalFormatPrecisionException"
    if conversion == "%":
        if flags - {"-"}:
            return "IllegalFormatFlagsException"
        return _missing_width(spec, flags)
    if spec.width is not None:
        return "IllegalFormatWidthException"
    return "IllegalFormatFlagsException" if flags else None


def _bad_flags(flags: set[str], bad: str) -> str | None:
    return "FormatFlagsConversionMismatchException" if flags & set(bad) else None


def _missing_width(spec: JavaSpec, flags: set[str]) -> str | None:
    if spec.width is None and "-" in flags:
        return "MissingFormatWidthException"
    return None


def _numeric_error(spec: JavaSpec, flags: set[str], conversion: str) -> str | None:
    """整數與浮點數：``-``／``0`` 需要寬度、互斥旗標，以及各 conversion 不接受的旗標與精度。"""
    if spec.width is None and ({"-", "0"} & flags):
        return "MissingFormatWidthException"
    if {"+", " "} <= flags or {"-", "0"} <= flags:
        return "IllegalFormatFlagsException"
    if conversion in INTEGRAL_CONVERSIONS:
        if spec.precision is not None:
            return "IllegalFormatPrecisionException"
        return _bad_flags(flags, "#" if conversion == "d" else ",")
    bad = {"a": "(,", "e": ",", "g": "#"}.get(conversion.lower(), "")
    return _bad_flags(flags, bad)


# 各類 conversion 接受的參數型別（null 一律接受，印出 "null"）
_TYPES_BY_CATEGORY: dict[str, frozenset[str]] = {
    "general": frozenset({"S", "I", "L", "BI", "D", "BD", "C", "B", "N", "T"}),
    "c": frozenset({"C", "I", "N"}),
    "integral": frozenset({"I", "L", "BI", "N"}),
    "float": frozenset({"D", "BD", "N"}),
    "t": frozenset({"L", "T", "N"}),
}


def argument_category(spec: JavaSpec) -> str:
    base = spec.base_conversion
    if base in "bhs":
        return "general"
    if base == "c":
        return "c"
    if base in "dox":
        return "integral"
    if base in "efga":
        return "float"
    return "t"


def runtime_error(
    spec: JavaSpec, arg_type: str, code_point: int | None = None
) -> str | None:
    """以 ``arg_type`` 型別的參數執行合法描述時 Java 是否拋例外（只在靜態合法時呼叫）。

    ``code_point`` 是 ``%c`` 收到整數時的值（超出 Unicode 範圍會拋例外）。
    """
    category = argument_category(spec)
    if arg_type not in _TYPES_BY_CATEGORY[category]:
        return "IllegalFormatConversionException"
    if arg_type == "N":
        return (
            "FormatFlagsConversionMismatchException"
            if (spec.base_conversion == "s" and "#" in spec.flags)
            else None
        )
    base = spec.base_conversion
    if base == "s" and "#" in spec.flags:
        return "FormatFlagsConversionMismatchException"  # 只有 Formattable 接受
    if base in "ox" and arg_type != "BI" and set(spec.flags) & set("+ ("):
        return "FormatFlagsConversionMismatchException"  # 只有 BigInteger 接受
    if base == "a" and arg_type == "BD":
        return "IllegalFormatConversionException"
    if (
        base == "c"
        and arg_type == "I"
        and not (code_point is not None and 0 <= code_point <= 0x10FFFF)
    ):
        return "IllegalFormatCodePointException"
    return None


def accepted_arg_types(spec: JavaSpec) -> frozenset[str]:
    """不拋例外的參數型別（不含 null）；靜態錯誤時為空集合。"""
    if spec.error is not None or not spec.consumes_argument:
        return frozenset()
    return frozenset(
        arg_type
        for arg_type in _TYPES_BY_CATEGORY[argument_category(spec)]
        if arg_type != "N" and runtime_error(spec, arg_type, 65) is None
    )


__all__ = [
    "ARGUMENT_CONVERSIONS",
    "DATE_TIME_SUFFIXES",
    "FLAG_CHARACTERS",
    "MAX_NUMBER_DIGITS",
    "JavaSpec",
    "accepted_arg_types",
    "argument_category",
    "parse_java_spec",
    "runtime_error",
]
