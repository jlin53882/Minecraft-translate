"""FTB Quests 的 JSON5 檔案：讀取語系檔，並以一般 JSON 寫回。

較新的 FTB Quests 把任務與語系存成 JSON5。語系檔（``lang/<locale>/*.json5``）是「鍵 → 字串或
字串清單」，轉成與 SNBT 相同的 ``Compound`` 後，掃描與回寫就共用 SNBT 的規則。寫回一般 JSON
（JSON5 的子集），不保留註解。任務本體的 JSON5 只用來判斷裡面有沒有文字，不回寫。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

import ftb_snbt_lib as snbt
from ftb_snbt_lib.tag import Compound
from ftb_snbt_lib.tag import List as SnbtList

JSON5_SUFFIX = ".json5"
_STRING = r'"(?:[^"\\]|\\.)*"'
_COMMENT = re.compile(rf"({_STRING})|//[^\r\n]*|/\*.*?\*/", re.DOTALL)
_JSON5_ONLY = re.compile(
    rf"({_STRING})|,(?=\s*[}}\]])|([A-Za-z_$][\w$]*)(?=\s*:)", re.DOTALL
)
_TEXT_FIELDS = ("title", "subtitle", "description")


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    values = dict(pairs)
    if len(values) != len(pairs):
        counts = Counter(key for key, _value in pairs)
        repeated = sorted(key for key, count in counts.items() if count > 1)
        raise ValueError(f"重複的鍵：{'、'.join(repeated)}")
    return values


def parse_json5(text: str) -> Any:
    """解析 FTB Quests 寫出的 JSON5：註解、結尾逗號與沒有引號的鍵；其他寫法與重複的鍵丟出 ``ValueError``。"""
    without_comments = _COMMENT.sub(lambda m: m[1] or " ", text.removeprefix("\ufeff"))
    return json.loads(
        _JSON5_ONLY.sub(
            lambda m: m[1] or (f'"{m[2]}"' if m[2] else ""), without_comments
        ),
        object_pairs_hook=_unique_keys,
    )


def read_json5_lang(path: str | Path) -> Compound:
    """讀取語系檔；值不是字串或字串清單時丟出 ``ValueError``，避免寫回時遺失內容。"""
    root = parse_json5(Path(path).read_text(encoding="utf-8"))
    if not isinstance(root, dict):
        raise ValueError(f"JSON5 語系檔的根節點不是物件：{path}")  # noqa: TRY004
    values: dict[str, Any] = {}
    for key, value in root.items():
        if isinstance(value, str):
            values[key] = snbt.String(value)
        elif isinstance(value, list) and all(isinstance(line, str) for line in value):
            values[key] = SnbtList([snbt.String(line) for line in value])
        else:
            raise ValueError(f"JSON5 語系檔的值不是文字：{path}: {key}")
    return Compound(values)


def write_json5_lang(path: str | Path, root: Compound) -> None:
    """以一般 JSON 寫出語系檔。"""
    values = {
        str(key): [str(line) for line in value]
        if isinstance(value, SnbtList)
        else str(value)
        for key, value in root.items()
    }
    Path(path).write_text(
        json.dumps(values, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def fill_missing_json5_lang(path: str | Path, english: str | Path) -> None:
    """把 ``path`` 缺少的鍵以英文補齊，並照英文檔的順序排列；既有內容優先，獨有的鍵排在最後。"""
    existing = read_json5_lang(path)
    template = read_json5_lang(english)
    write_json5_lang(path, Compound({**template, **existing}))


def _has_text(field: Any) -> bool:
    if isinstance(field, str):
        return bool(field.strip())
    if isinstance(field, list):
        return any(_has_text(part) for part in field)
    return isinstance(field, dict) and (
        _has_text(field.get("text")) or _has_text(field.get("extra"))
    )


def has_inline_text(value: Any) -> bool:
    """任務本體裡是否直接寫了標題或說明（而不是放在語系檔）。"""
    if isinstance(value, dict):
        return any(_has_text(value.get(name)) for name in _TEXT_FIELDS) or any(
            has_inline_text(child) for child in value.values()
        )
    return isinstance(value, list) and any(has_inline_text(child) for child in value)
