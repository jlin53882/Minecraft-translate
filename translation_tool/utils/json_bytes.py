"""UTF-8 JSON 的嚴格讀取與固定格式輸出（只用標準函式庫）。

語言檔、快取與報告共用同一套規則，寫出的內容才能逐位元組比較：

- ``loads`` 只接受合法的 UTF-8 JSON；NaN、Infinity、超出浮點範圍的數字（``1e400``）、
  落單的 surrogate（含被重複鍵蓋掉的值）與超過 ``MAX_DEPTH`` 層的巢狀都回報
  ``JSONDecodeError``，不會先讀進來、到寫檔時才失敗。遊戲可讀但不合規範的語言檔由
  呼叫端改用寬鬆解析。
- 保證是「讀得進來的值都寫得回去」：巢狀深度看讀出的值，被後面同名鍵蓋掉的內容不影響
  結果；超過 64 位元的整數保留原本的數字。
- ``dumps`` 保留中文原字、縮排兩格；NaN 與 Infinity 寫成 ``null``；浮點數用 Python 的
  寫法（``1e-05``）。
"""

from __future__ import annotations

import json
import math
from json import JSONDecodeError
from typing import Any

__all__ = ["JSONDecodeError", "dumps", "loads"]


MAX_DEPTH = 250  # 遠低於直譯器的遞迴上限，讀進來的值一定寫得回去


def _reject_constant(name: str) -> None:
    raise ValueError(f"不允許的數值 {name}")


def _finite_float(literal: str) -> float:
    value = float(literal)
    if math.isinf(value):
        raise ValueError(f"數字超出範圍 {literal[:40]}")
    return value


def _valid_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """逐一檢查鍵與值能否寫成 UTF-8；重複的鍵只留最後一個，前面的值也要檢查。"""
    json.dumps(pairs, ensure_ascii=False).encode("utf-8")
    return dict(pairs)


def _too_deep(text: str, value: Any) -> bool:
    """巢狀是否超過 ``MAX_DEPTH`` 層；括號總數不到上限時不必逐層走訪。"""
    if text.count("[") + text.count("{") <= MAX_DEPTH:
        return False
    level = [value] if isinstance(value, dict | list) else []
    for _ in range(MAX_DEPTH):
        level = [
            item
            for box in level
            for item in (box.values() if isinstance(box, dict) else box)
            if isinstance(item, dict | list)
        ]
        if not level:
            return False
    return True


def loads(data: str | bytes | bytearray) -> Any:
    """解析 UTF-8 JSON；任何不合規範的內容都是 ``JSONDecodeError``。"""
    try:
        if isinstance(data, str):
            data.encode("utf-8")  # 字串本身可能帶落單的 surrogate
            text = data
        else:
            text = bytes(data).decode("utf-8")
        surrogates = "\\ud" in text or "\\uD" in text
        value = json.loads(
            text,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
            object_pairs_hook=_valid_pairs if surrogates else None,
        )
        if surrogates:
            json.dumps(value, ensure_ascii=False).encode("utf-8")
        if _too_deep(text, value):
            raise ValueError(f"巢狀超過 {MAX_DEPTH} 層")
    except JSONDecodeError:
        raise
    except (ValueError, RecursionError) as exc:
        raise JSONDecodeError(str(exc) or "巢狀過深", "", 0) from exc
    return value


def dumps(value: Any, *, sort_keys: bool = False, newline: bool = False) -> bytes:
    """輸出縮排兩格的 UTF-8 JSON；``newline`` 會在結尾加換行。"""
    options: dict[str, Any] = {
        "ensure_ascii": False,
        "indent": 2,
        "sort_keys": sort_keys,
        "allow_nan": False,
    }
    try:
        text = json.dumps(value, **options)
    except ValueError:
        text = json.dumps(_without_nan(value), **options)
    return (text + "\n" if newline else text).encode("utf-8")


def _without_nan(value: Any) -> Any:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _without_nan(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_without_nan(item) for item in value]
    return value
