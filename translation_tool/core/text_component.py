"""Minecraft 文字元件（Component JSON）：只取出玩家看得到的文字，並原樣換回去。

元件裡的跳頁目標、動作、翻譯鍵、選擇器與樣式改了就會失效，所以換回譯文時只取代那幾段
字串在原始 JSON 裡的位置，其餘字元（欄位順序、空白、跳脫寫法）完全不動。
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from json.decoder import scanstring
from typing import Any

_COMPONENT_FIELDS = frozenset(
    {
        "text",
        "translate",
        "with",
        "extra",
        "score",
        "selector",
        "keybind",
        "nbt",
        "interpret",
        "color",
        "bold",
        "italic",
        "underlined",
        "strikethrough",
        "obfuscated",
        "clickEvent",
        "hoverEvent",
        "click_event",
        "hover_event",
    }
)
_HOVER_FIELDS = ("hoverEvent", "hover_event")
_WS = re.compile(r"[ \t\r\n]*")
_SCALAR = re.compile(r"[^,\]}\s]+")


@dataclass(frozen=True)
class ComponentText:
    """元件裡的一段可見文字；``start``／``end`` 是含引號的原始位置。"""

    path: str
    text: str
    start: int
    end: int


class _DuplicateKeyError(ValueError):
    """同一個物件有重複的鍵，無法確定遊戲採用哪一個。"""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _DuplicateKeyError
    return result


def _load(raw: str) -> Any:
    """解析元件；不是 JSON、鍵重複或巢狀過深時回傳 None。"""
    try:
        return json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        return None


def looks_like_component(raw: str) -> bool:
    """文字是否為 Minecraft Component JSON；看起來像 JSON 的一般說明不算。"""
    candidate = raw.strip()
    if not candidate.startswith(("{", "[")):
        return False
    try:
        value = json.loads(candidate)
    except (ValueError, RecursionError):
        return False
    if isinstance(value, dict):
        return not _COMPONENT_FIELDS.isdisjoint(value)
    return isinstance(value, list) and any(
        isinstance(item, (dict, list)) for item in value
    )


def _visible_paths(value: Any, path: str = "") -> Iterator[tuple[str, str]]:
    """依序列出可見文字的路徑與內容：text／fallback、with／extra 與 show_text 提示。"""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _visible_paths(child, f"{path}[{index}]")
    elif isinstance(value, dict):
        prefix = f"{path}." if path else ""
        for key, child in value.items():
            if key in ("text", "fallback") and isinstance(child, str):
                yield prefix + key, child
            elif key in ("with", "extra") and isinstance(child, list):
                yield from _visible_paths(child, prefix + key)
            elif (
                key in _HOVER_FIELDS
                and isinstance(child, dict)
                and child.get("action") == "show_text"
            ):
                for name in ("contents", "value"):
                    if name in child:
                        yield from _visible_paths(child[name], f"{prefix}{key}.{name}")


def _string_spans(raw: str) -> dict[str, tuple[int, int]]:
    """每個字串值的路徑與含引號的位置；``raw`` 必須已確認是合法 JSON。"""
    spans: dict[str, tuple[int, int]] = {}

    def skip(at: int) -> int:
        match = _WS.match(raw, at)
        return match.end() if match else at

    def read(at: int, path: str) -> int:
        at = skip(at)
        if raw[at] == '"':
            _value, end = scanstring(raw, at + 1)
            spans[path] = (at, end)
            return skip(end)
        if raw[at] not in "[{":
            match = _SCALAR.match(raw, at)
            return skip(match.end() if match else at + 1)
        is_object = raw[at] == "{"
        at, index = skip(at + 1), 0
        while raw[at] not in "]}":
            child = f"{path}[{index}]"
            if is_object:
                key, at = scanstring(raw, at + 1)
                child = f"{path}.{key}" if path else key
                at = skip(at) + 1
            at = read(at, child)
            index += 1
            if raw[at] == ",":
                at = skip(at + 1)
        return skip(at + 1)

    read(0, "")
    return spans


def component_texts(raw: str) -> list[ComponentText] | None:
    """元件裡所有可見文字；無法確定能原樣寫回時回傳 None。"""
    value = _load(raw)
    if not isinstance(value, (dict, list)):
        return None
    spans = _string_spans(raw)
    return [
        ComponentText(path, text, *spans[path]) for path, text in _visible_paths(value)
    ]


def replace_component_texts(raw: str, texts: Mapping[str, str]) -> str | None:
    """把指定路徑的可見文字換成譯文；有任何路徑不存在或其他節點改變時回傳 None。"""
    found = {item.path: item for item in component_texts(raw) or ()}
    if not found or not texts.keys() <= found.keys():
        return None
    result = raw
    for item in sorted(
        (found[path] for path in texts), key=lambda i: i.start, reverse=True
    ):
        encoded = json.dumps(texts[item.path], ensure_ascii=False)
        result = result[: item.start] + encoded + result[item.end :]
    return result if component_structure(result) == component_structure(raw) else None


def component_structure(raw: str) -> str | None:
    """元件去掉可見文字後的結構，供比對譯文有沒有改到其他節點；不是元件時回傳 None。"""
    items = component_texts(raw)
    if items is None or not looks_like_component(raw):
        return None
    masked = raw
    for item in sorted(items, key=lambda i: i.start, reverse=True):
        masked = masked[: item.start] + '""' + masked[item.end :]
    return json.dumps(json.loads(masked), ensure_ascii=False)


def component_lines(text: str) -> list[str]:
    """多行文字裡本身就是文字元件的各行（FTB Quests 語系檔的說明會混用兩種行）。"""
    if '"' not in text or ("{" not in text and "[" not in text):
        return []
    return [line for line in text.splitlines() if looks_like_component(line)]


__all__ = [
    "ComponentText",
    "component_lines",
    "component_structure",
    "component_texts",
    "looks_like_component",
    "replace_component_texts",
]
