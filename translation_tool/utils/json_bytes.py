"""UTF-8 JSON 的嚴格讀取與固定格式輸出（只用標準函式庫）。

語言檔、快取與報告共用同一套規則，寫出的內容才能逐位元組比較：

- ``loads`` 只接受合法的 UTF-8 JSON；NaN、Infinity、落單的 surrogate 與過深的巢狀
  都回報 ``JSONDecodeError``，不會先讀進來、到寫檔時才失敗。遊戲可讀但不合規範的
  語言檔由呼叫端改用寬鬆解析。
- ``dumps`` 保留中文原字、縮排兩格；NaN 與 Infinity 寫成 ``null``。
"""

from __future__ import annotations

import json
import math
from json import JSONDecodeError
from typing import Any

__all__ = ["JSONDecodeError", "dumps", "loads"]


def _reject_constant(name: str) -> None:
    raise ValueError(f"不允許的數值 {name}")


def loads(data: str | bytes | bytearray) -> Any:
    """解析 UTF-8 JSON；任何不合規範的內容都是 ``JSONDecodeError``。"""
    try:
        text = data if isinstance(data, str) else bytes(data).decode("utf-8")
        value = json.loads(text, parse_constant=_reject_constant)
        if "\\ud" in text or "\\uD" in text:
            json.dumps(value, ensure_ascii=False).encode("utf-8")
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
