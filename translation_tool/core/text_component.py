"""Minecraft 文字元件（Component JSON）：只取出玩家看得到的文字，並原樣換回去。

元件裡的跳頁目標、動作、翻譯鍵、選擇器與樣式改了就會失效，所以換回譯文時只取代那幾段
字串在原始 JSON 裡的位置，其餘字元（欄位順序、空白、跳脫寫法）完全不動。
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping, Sequence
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
# FTB 任務欄位拆成多個條目時，鍵裡接在欄位後面、指出是哪一段的記號
COMPONENT_PATH_MARK = "@json:"
_QUEST_KIND = "ftb_quests"  # 只有任務本體的欄位會拆成片段
_KEY_ID = re.compile(r"\|id:[^|]*$")  # 條目鍵在路徑後面接的任務 ID
_PATH_TOKEN = re.compile(r"\d+|[^\d.\[\]]+")
_QUOTED_KEY = re.compile(r'("(?:[^"\\]|\\.)*")\s*:')
# 寬鬆寫法的鍵（沒有引號或用單引號）：緊接在 { 或 , 之後
_LOOSE_KEY = re.compile(r"[{,]\s*('?)(\w+)\1\s*:", re.ASCII)
# 語系鍵：以點分隔的英數片段。沒有點的單字（``Next``）分不出是文字還是鍵，當成文字保守處理
_TRANSLATION_KEY = re.compile(r"[\w:/-]+(?:\.[\w:/-]+)+", re.ASCII)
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


def _not_json(name: str) -> None:
    raise ValueError(name)


def _load(raw: str) -> Any:
    """解析元件；不是標準 JSON、鍵重複或巢狀過深時回傳 None。"""
    try:
        return json.loads(
            raw, object_pairs_hook=_unique_object, parse_constant=_not_json
        )
    except (ValueError, RecursionError):
        return None


def _mentions_component_field(raw: str) -> bool:
    """解析不了的文字裡有元件欄位，就是寫壞或巢狀過深的元件，不是一般說明。"""
    for match in _QUOTED_KEY.finditer(raw):
        try:
            if json.loads(match.group(1)) in _COMPONENT_FIELDS:
                return True
        except ValueError:
            continue
    return "{" in raw and any(
        match[2] in _COMPONENT_FIELDS for match in _LOOSE_KEY.finditer(raw)
    )


def looks_like_component(raw: str) -> bool:
    """文字是否為 Minecraft Component JSON；看起來像 JSON 的一般說明不算。

    解析不了但有元件欄位的也算：呼叫端要把它當成讀不懂的元件保留，不能當成一般文字翻譯。
    """
    candidate = raw.strip()
    if not candidate.startswith(("{", "[")):
        return False
    try:
        value = json.loads(candidate)
    except (ValueError, RecursionError):
        return _mentions_component_field(candidate)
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
    """每個字串值的路徑與含引號的位置；``raw`` 必須已確認是合法 JSON。

    鍵名本身帶有 ``.`` 或 ``[`` 時可能和別的節點同路徑，無法分辨要換哪一個，視為不支援。
    """
    spans: dict[str, tuple[int, int]] = {}

    def skip(at: int) -> int:
        match = _WS.match(raw, at)
        return match.end() if match else at

    def read(at: int, path: str) -> int:
        at = skip(at)
        if raw[at] == '"':
            value, end = scanstring(raw, at + 1)
            value.encode("utf-8")  # 只有半個 emoji 的跳脫碼無法存進資料庫
            if path in spans:
                raise _DuplicateKeyError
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
                key.encode("utf-8")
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
    try:
        spans = _string_spans(raw)
        return [
            ComponentText(path, text, *spans[path])
            for path, text in _visible_paths(value)
        ]
    except (RecursionError, UnicodeEncodeError, _DuplicateKeyError):
        return None


def has_literal_translate(raw: str) -> bool:
    """任何一層的 ``translate`` 直接寫了文字，不是語系鍵；換掉它會改到翻譯鍵。"""
    pending = [_load(raw)]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            key = value.get("translate")
            if key and not _TRANSLATION_KEY.fullmatch(str(key)):
                return True
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return False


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
    try:
        return json.dumps(json.loads(masked), ensure_ascii=False)
    except RecursionError:
        return None


def component_lines(text: str) -> list[tuple[int, str]]:
    """多行文字裡本身就是文字元件的各行：``(第幾行, 結構)``，供比對譯文。

    FTB Quests 語系檔的說明會混用兩種行，行的位置決定它在換頁標記的哪一邊。
    讀不懂結構的元件以整行原文代表，只有逐字保留才算相同。
    """
    if "{" not in text:
        return []
    return [
        (index, component_structure(line) or line)
        for index, line in enumerate(text.splitlines())
        if "{" in line and looks_like_component(line)
    ]


def _fragment_order(path: str) -> list[tuple[int, int, str]]:
    """片段在畫面上的先後：自己的文字在前，接著是子元件，編號依數值比較。"""
    return [
        (0, 0, "")
        if token in ("text", "fallback")
        else (1, int(token), "")
        if token.isdecimal()
        else (2, 0, token)
        for token in _PATH_TOKEN.findall(path)
    ]


def split_sentence_section(
    items: Sequence[Mapping[str, Any]], item_ids: Sequence[str] | None = None
) -> str:
    """同一個元件拆成多筆送出時，告訴模型哪幾筆連起來是一句話；沒有時回傳空字串。

    滑鼠提示與本文是兩段獨立的話，各自成組。每筆文字最多重複一次，長度由批次大小限制。
    不同任務不會併成一組；同一段出現兩份（新舊原文同時待譯）時無法確定哪些屬於同一句，不列。
    """
    ids = item_ids if item_ids is not None else [str(i) for i in range(len(items))]
    groups: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
    for item_id, item in zip(ids, items, strict=True):
        field, mark, path = str(item.get("path") or "").partition(COMPONENT_PATH_MARK)
        object_id = "".join(_KEY_ID.findall(path))
        path = _KEY_ID.sub("", path)
        if item.get("_kind") != _QUEST_KIND:
            continue
        if mark and "with[" not in path:  # with 是翻譯鍵的參數，不是接續的句子
            hover = next(
                (path.partition(h)[0] + h for h in _HOVER_FIELDS if h in path), ""
            )
            text = str(item.get("text") or "")
            groups.setdefault((field + object_id, hover), []).append(
                (path, str(item_id), text)
            )
    lines = []
    for parts in groups.values():
        parts.sort(key=lambda part: _fragment_order(part[0]))
        sentence = "｜".join(text for _path, _id, text in parts)
        if len(parts) > 1 and len({path for path, _id, _text in parts}) == len(parts):
            shown = "、".join(item_id for _path, item_id, _text in parts)
            lines.append(f"- id {shown}：{sentence}")
    if not lines:
        return ""
    return "\n".join(
        [
            "【同一句話拆成的片段】",
            (
                "下列各行的 id 在畫面上依序接成一段話（｜是分界，不要輸出）。"
                "請讓譯文依同樣順序接起來通順，每個 id 只回覆自己那一段。"
            ),
            *lines,
        ]
    )


__all__ = [
    "COMPONENT_PATH_MARK",
    "ComponentText",
    "component_lines",
    "component_structure",
    "component_texts",
    "has_literal_translate",
    "looks_like_component",
    "replace_component_texts",
    "split_sentence_section",
]
