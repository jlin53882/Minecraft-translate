"""Minecraft 格式碼（``§``／``&``）的共用解析、樣式狀態與重設碼（reset）判定。

這個模組是格式碼語意的唯一來源：診斷、資料庫品質把關與樣式預覽都從這裡取得
「哪裡是格式碼、套用後的樣式是什麼、reset 的增減有沒有改變顯示結果」。
只讀取文字、不修改任何內容，不依賴 Flet、SQLite 或 app 層。
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, replace
from itertools import pairwise
from typing import Literal

SECTION_SIGN = "§"
AMPERSAND = "&"
COLOR_CODES = frozenset("0123456789abcdef")
RESET_CODE = "r"
_STYLE_FIELDS = {
    "k": "obfuscated",
    "l": "bold",
    "m": "strikethrough",
    "n": "underline",
    "o": "italic",
}

CodeCategory = Literal["color", "style", "reset"]

# ``§`` 大小寫都接受（遊戲行為）；``&`` 只接受小寫，避免 "Q&A" 這類文字被當成格式碼。
_SECTION_PATTERN = r"§[0-9a-fk-orA-FK-OR]"
_SECTION_RE = re.compile(_SECTION_PATTERN)
_ANY_CODE_RE = re.compile(_SECTION_PATTERN + r"|&[0-9a-fk-or]")
# 帶 query 的網址：``?a=1&b=2`` 裡的 ``&b`` 是參數分隔，不是顏色碼。
_QUERY_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\"'<>()§?]*\?[^\s\"'<>()§]*")
_QUERY_PARAMETER_RE = re.compile(r"[A-Za-z0-9_.%\[\]-]*=")

# 這些類型的文字欄位會把 ``&`` 當成格式碼；其他類型要原文本身用了 ``&`` 色碼才算。
_AMPERSAND_KINDS = frozenset(
    {"ftb_quests", "ftb_quest_lang", "kubejs_lang", "kubejs_script"}
)
# FTB 任務的每段文字各自顯示，結尾的 reset 只影響這一段，不會染到後面接上的文字。
_SELF_CONTAINED_KINDS = frozenset({"ftb_quests", "ftb_quest_lang"})


@dataclass(frozen=True)
class FormatCode:
    """文字中的一個格式碼；``start``／``end`` 為半開區間。

    ``literal`` 為 True 表示它依上下文是一般文字（跳脫或網址參數），不影響樣式。
    """

    raw: str
    prefix: str
    code: str
    category: CodeCategory
    start: int
    end: int
    literal: bool = False


@dataclass(frozen=True)
class TextStyleState:
    """某段可見文字套用的樣式；``color`` 是色碼字元，None 表示預設色。"""

    color: str | None = None
    obfuscated: bool = False
    bold: bool = False
    strikethrough: bool = False
    underline: bool = False
    italic: bool = False

    @property
    def is_default(self) -> bool:
        return self == DEFAULT_STYLE

    def apply(self, code: str) -> TextStyleState:
        """套用一個格式碼：顏色碼會清掉樣式，``r`` 清掉全部。"""
        if code == RESET_CODE:
            return DEFAULT_STYLE
        if code in COLOR_CODES:
            return TextStyleState(color=code)
        return replace(self, **{_STYLE_FIELDS[code]: True})

    @property
    def attributes(self) -> frozenset[str]:
        found = {name for name in _STYLE_FIELDS.values() if getattr(self, name)}
        if self.color is not None:
            found.add(f"color:{self.color}")
        return frozenset(found)


DEFAULT_STYLE = TextStyleState()


@dataclass(frozen=True)
class StyledRun:
    """兩個格式碼之間的一段可見文字與它套用的樣式。"""

    text: str
    start: int
    end: int
    style: TextStyleState


def _query_spans(text: str) -> list[tuple[int, int]]:
    """各個網址中 ``?`` 之後的區段。"""
    if "://" not in text:
        return []
    return [
        (match.start() + match.group(0).index("?"), match.end())
        for match in _QUERY_URL_RE.finditer(text)
    ]


def _is_literal_ampersand(text: str, start: int, queries) -> bool:
    if start and text[start - 1] == "\\":
        return True
    return any(begin < start < end for begin, end in queries) and bool(
        _QUERY_PARAMETER_RE.match(text, start + 1)
    )


def scan_format_codes(text: str, *, ampersand: bool = True) -> tuple[FormatCode, ...]:
    """依出現順序回傳格式碼；``ampersand=False`` 時只認 ``§``。未知的碼視為一般文字。"""
    text = text or ""
    if SECTION_SIGN not in text and not (ampersand and AMPERSAND in text):
        return ()
    pattern = _ANY_CODE_RE if ampersand else _SECTION_RE
    queries = _query_spans(text) if ampersand else []
    codes: list[FormatCode] = []
    for match in pattern.finditer(text):
        raw = match.group(0)
        prefix, code = raw[0], raw[1].lower()
        if code in COLOR_CODES:
            category: CodeCategory = "color"
        else:
            category = "reset" if code == RESET_CODE else "style"
        codes.append(
            FormatCode(
                raw=raw,
                prefix=prefix,
                code=code,
                category=category,
                start=match.start(),
                end=match.end(),
                literal=prefix == AMPERSAND
                and _is_literal_ampersand(text, match.start(), queries),
            )
        )
    return tuple(codes)


def _runs_from_codes(text: str, codes) -> tuple[StyledRun, ...]:
    runs: list[StyledRun] = []
    style = DEFAULT_STYLE
    position = 0
    for code in codes:
        if code.literal:
            continue
        if code.start > position:
            runs.append(
                StyledRun(text[position : code.start], position, code.start, style)
            )
        style = style.apply(code.code)
        position = code.end
    if position < len(text):
        runs.append(StyledRun(text[position:], position, len(text), style))
    return tuple(runs)


def styled_runs(text: str, *, ampersand: bool = True) -> tuple[StyledRun, ...]:
    """去掉格式碼後的可見文字片段，依序附上樣式狀態。"""
    text = text or ""
    return _runs_from_codes(text, scan_format_codes(text, ampersand=ampersand))


def ampersand_formatting(kind: str | None, source: str) -> bool:
    """這個欄位是否把 ``&`` 當格式碼。

    FTB Quests 與 KubeJS 的文字一律支援；其他類型要原文本身有顏色或樣式碼
    （前面不是英文字母，排除 "R&b" 這類寫法）才算，不能從譯文猜。
    """
    if str(kind or "lang") in _AMPERSAND_KINDS:
        return True
    source = source or ""
    return any(
        code.prefix == AMPERSAND
        and not code.literal
        and code.category != "reset"
        and not (code.start and _is_ascii_letter(source[code.start - 1]))
        for code in scan_format_codes(source)
    )


def _is_ascii_letter(char: str) -> bool:
    return char.isascii() and char.isalpha()


def _has_meaningful_text(text: str) -> bool:
    """是否含有文字或數字（空白、標點與字面 ``\\n`` 不算內容）。"""
    return any(char.isalnum() for char in text.replace("\\n", ""))


def _emptied_style_count(text: str, codes) -> int:
    """開了樣式卻在套到任何內容前就被 reset 的次數。"""
    emptied = 0
    style = DEFAULT_STYLE
    used = True
    position = 0
    for code in codes:
        if code.literal:
            continue
        used = used or _has_meaningful_text(text[position : code.start])
        if code.category == "reset" and not style.is_default and not used:
            emptied += 1
        style = style.apply(code.code)
        if code.category != "reset":
            used = False
        position = code.end
    return emptied


@dataclass(frozen=True)
class _ContentStyles:
    """可見內容（含文字或數字的片段）實際套到的樣式。"""

    has_default_text: bool
    attributes: frozenset[str]
    run_styles: Counter[TextStyleState]
    adjacencies: frozenset[tuple[TextStyleState, TextStyleState]]


def _content_styles(runs, reset_starts: list[int]) -> _ContentStyles:
    """相鄰且樣式相同、中間沒有 reset 的片段視為同一段。"""
    has_default = False
    attributes: set[str] = set()
    segments: list[tuple[TextStyleState, bool]] = []  # (樣式, 與前一段之間有 reset)
    reset_seen = False
    reset_index = 0
    for run in runs:
        while reset_index < len(reset_starts) and reset_starts[reset_index] < run.start:
            reset_seen = True
            reset_index += 1
        if not _has_meaningful_text(run.text):
            continue
        has_default = has_default or run.style.is_default
        attributes.update(run.style.attributes)
        if not segments or segments[-1][0] != run.style or reset_seen:
            segments.append((run.style, reset_seen))
        reset_seen = False
    return _ContentStyles(
        has_default_text=has_default,
        attributes=frozenset(attributes),
        run_styles=Counter(style for style, _ in segments if not style.is_default),
        adjacencies=frozenset(
            (before, after)
            for (before, _), (after, reset_between) in pairwise(segments)
            if not reset_between
            and before != after
            and not before.is_default
            and not after.is_default
        ),
    )


@dataclass(frozen=True)
class _StyleProfile:
    """一段文字的樣式摘要，供比較原文與譯文的 reset 效果。"""

    other_codes: Counter[tuple[str, str]]
    literal_resets: int
    content: _ContentStyles
    emptied_styles: int
    end_state: TextStyleState
    dangling_code: bool  # 最後一個格式碼之後沒有任何文字
    dangling_reset: bool


def _style_profile(text: str, *, ampersand: bool) -> _StyleProfile:
    codes = scan_format_codes(text, ampersand=ampersand)
    active = [code for code in codes if not code.literal]
    end_state = DEFAULT_STYLE
    for code in active:
        end_state = end_state.apply(code.code)
    dangling = bool(active) and not text[active[-1].end :].strip()
    return _StyleProfile(
        other_codes=Counter(
            (code.prefix, code.raw) for code in codes if code.category != "reset"
        ),
        literal_resets=sum(c.literal and c.category == "reset" for c in codes),
        content=_content_styles(
            _runs_from_codes(text, codes),
            [code.start for code in active if code.category == "reset"],
        ),
        emptied_styles=_emptied_style_count(text, codes),
        end_state=end_state,
        dangling_code=dangling,
        dangling_reset=dangling and active[-1].category == "reset",
    )


@dataclass(frozen=True)
class ResetAssessment:
    """reset 增減或移位對顯示結果的影響。

    ``violations`` 是可以確定改變了顯示內容的原因；``advisories`` 是只能請人確認的疑點。
    """

    violations: tuple[str, ...] = ()
    advisories: tuple[str, ...] = ()


def _content_violations(before: _StyleProfile, after: _StyleProfile) -> list[str]:
    """譯文內容的樣式確定與原文不同的情況。"""
    found: list[str] = []
    if before.other_codes != after.other_codes:
        found.append("顏色或樣式碼本身也不一致")
    if before.literal_resets != after.literal_resets:
        found.append("當成一般文字的 reset 字樣數量不同")
    source, target = before.content, after.content
    if source.has_default_text and not target.has_default_text:
        found.append("原文有未套樣式的文字，譯文整段都套用了樣式")
    if target.has_default_text and not source.has_default_text:
        found.append("原文整段套用樣式，譯文有部分失去樣式")
    if after.emptied_styles > before.emptied_styles:
        found.append("reset 緊接在格式碼後面，樣式沒有套到任何文字")
    if source.attributes - target.attributes:
        found.append("原文的某個樣式沒有套到任何譯文文字")
    return found


def _ending_findings(
    before: _StyleProfile, after: _StyleProfile, *, self_contained: bool
) -> ResetAssessment:
    """結尾樣式會不會影響後面接上的文字。"""
    source_carries = before.dangling_code and not before.end_state.is_default
    if source_carries and before.end_state != after.end_state:
        return ResetAssessment(("原文結尾刻意延續樣式，譯文結尾的樣式狀態不同",))
    if before.end_state.is_default and not after.end_state.is_default:
        message = "原文結尾沒有樣式，譯文結尾仍套用樣式"
        if self_contained:
            return ResetAssessment(advisories=(message + "，請確認 reset 沒有漏掉",))
        return ResetAssessment((message + "，後面接上的文字可能被染色",))
    if after.dangling_reset and not before.end_state.is_default and not self_contained:
        return ResetAssessment(
            advisories=("譯文結尾多了 reset，原文的樣式原本延續到結尾",)
        )
    return ResetAssessment()


def assess_reset_change(
    source: str, translated: str, *, kind: str | None, ampersand: bool
) -> ResetAssessment:
    """比較原文與譯文的樣式效果；不要求 reset 數量相同，也不做一對一配對。"""
    before = _style_profile(source or "", ampersand=ampersand)
    after = _style_profile(translated or "", ampersand=ampersand)
    ending = _ending_findings(
        before, after, self_contained=str(kind or "lang") in _SELF_CONTAINED_KINDS
    )
    advisories = list(ending.advisories)
    # 顏色或樣式碼本身已經不一致時，段落結構不同只是它的結果，不重複提示
    if before.other_codes == after.other_codes:
        if before.content.run_styles != after.content.run_styles:
            advisories.append("套用樣式的段落數量與原文不同")
        if after.content.adjacencies - before.content.adjacencies:
            advisories.append("兩種樣式直接相接、中間沒有 reset，請確認樣式沒有延伸")
    return ResetAssessment(
        (*_content_violations(before, after), *ending.violations), tuple(advisories)
    )


__all__ = [
    "AMPERSAND",
    "COLOR_CODES",
    "DEFAULT_STYLE",
    "RESET_CODE",
    "SECTION_SIGN",
    "FormatCode",
    "ResetAssessment",
    "StyledRun",
    "TextStyleState",
    "ampersand_formatting",
    "assess_reset_change",
    "scan_format_codes",
    "styled_runs",
]
