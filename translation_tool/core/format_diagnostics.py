"""Shared, immutable diagnostics for translation format contracts.

The scanner deliberately understands only formats registered in the policy
table. New formats can register a policy and analyzer strategy; no parser is
implied by registration alone. Registered formats therefore have an explicit
quality contract, while unregistered legacy database kinds use a marked
token-only compatibility policy.
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from functools import cached_property
from typing import Literal

from translation_tool.core.format_tokens import (
    FormatDialect,
    format_token_spans,
    token_category,
)
from translation_tool.core.minecraft_format import (
    ampersand_formatting,
    assess_reset_change,
)
from translation_tool.core.printf_contract import (
    PrintfContract,
    PrintfReference,
    compare_printf_contract,
    printf_arguments,
)
from translation_tool.core.text_component import component_lines, component_structure

DiagnosticDirection = Literal["missing", "extra"]
LocationConfidence = Literal["unknown", "exact"]
NewlinePolicy = Literal["hard", "soft"]

# 重設樣式的格式碼：數量可能因語序不同而合理增減，另外依顯示效果判定。
_RESET_IDENTIFIERS = frozenset({"§r", "§R", "&r"})
# 這些類別無法確定是哪一個出現位置有問題時，把全部候選位置交給畫面。
_CANDIDATE_CATEGORIES = frozenset({"color", "markup"})


@dataclass(frozen=True)
class FormatSpan:
    """A source span for one format token or structured mark."""

    token: str
    start: int
    end: int
    line: int
    column: int


AdvisoryCategory = Literal[
    "reset",
    "argument_count",
    "argument_order",
    "format_uncertain",
    "argument_conversion",
    "literal_percent",
    "hidden_character",
]
# 看不見的零寬字元（不含會影響字形連接的 ZWJ／ZWNJ）
_ZERO_WIDTH = frozenset("\u200b\u2060\ufeff\ufffd")
# 非阻擋提示的類別與畫面標籤（不影響 ``has_issues``、AI 重試與寫入檢查）
ADVISORY_LABELS: dict[str, str] = {
    "reset": "樣式重設需確認",
    "argument_count": "參數引用次數變動",
    "argument_order": "參數順序調換",
    "format_uncertain": "格式無法可靠解析",
    "argument_conversion": "參數格式改為 %s",
    "literal_percent": "新增字面百分號",
    "hidden_character": "看不見或無法顯示的字元",
}


@dataclass(frozen=True)
class FormatAdvisory:
    """一則非阻擋提示：``category`` 是穩定的機器識別，``message`` 給人看。"""

    category: AdvisoryCategory
    message: str

    @property
    def label(self) -> str:
        return ADVISORY_LABELS[self.category]

    @property
    def display(self) -> str:
        """畫面用文字：``【類別】說明``。"""
        return f"【{self.label}】{self.message}"


@dataclass(frozen=True)
class FormatDiagnostic:
    """One count-based mismatch in a format contract.

    ``identifier`` is stable and machine-readable.  ``display_token`` is the
    human-facing label and may be localized without changing batch identities.
    """

    identifier: str
    category: str
    direction: DiagnosticDirection
    source_count: int
    target_count: int
    delta: int
    location_confidence: LocationConfidence = "unknown"
    source_occurrences: tuple[FormatSpan, ...] = ()
    target_occurrences: tuple[FormatSpan, ...] = ()
    display_label: str | None = None
    # 結構問題（欄位挪到別的指令、標記開闔順序錯誤）的完整說明；設定時取代「少了／多了」的句型
    note: str | None = None

    @property
    def token(self) -> str:
        """Compatibility name used by the original token-only UI."""
        return self.identifier

    @property
    def display_token(self) -> str:
        if self.display_label is not None:
            return self.display_label
        return format_identifier_label(self.identifier, self.category)

    @property
    def legacy_message(self) -> str:
        if self.note is not None:
            return self.note
        action = "少了" if self.direction == "missing" else "多了"
        return f"{action} {abs(self.delta)} 個「{self.display_token}」"

    @property
    def highlight_occurrences(self) -> tuple[FormatSpan, ...]:
        """畫面應標示的位置：缺少的標在原文，多出的標在譯文。"""
        if self.direction == "missing":
            return self.source_occurrences
        return self.target_occurrences

    @property
    def location_note(self) -> str:
        """位置可靠程度的說明。"""
        if self.location_confidence == "exact":
            return "位置已定位"
        if self.category in _CANDIDATE_CATEGORIES and self.highlight_occurrences:
            side = "原文" if self.direction == "missing" else "譯文"
            return f"已標示{side}全部候選位置，無法確定是哪一個"
        return "位置無法可靠判定"

    @property
    def summary(self) -> str:
        if self.category == "newline" and self.identifier == "\n":
            return f"換行數量不一致：原文 {self.source_count}、譯文 {self.target_count}"
        if self.note is not None:
            return f"{self.note}（{self.location_note}）"
        action = "缺少" if self.direction == "missing" else "多出"
        return (
            f"{action} {self.display_token} × {abs(self.delta)}（{self.location_note}）"
        )


def hidden_characters(source: str, target: str) -> tuple[str, ...]:
    """譯文中原文沒有的控制字元、私用區字元與零寬字元，以 ``U+XXXX`` 表示。

    常見來源是複製其他字型專用的符號（以私用區字元代替「……」），或損壞的跳脫字元。
    原文也有的不算：模組用私用區字元當圖示。沒有原文時無從判斷，不提示。
    """
    if not source or (target.isascii() and target.isprintable()):
        return ()
    found = {
        char
        for char in target
        if (char in _ZERO_WIDTH or unicodedata.category(char) in {"Cc", "Co"})
        and char not in "\n\r\t"
        and char not in source
    }
    return tuple(f"U+{ord(char):04X}" for char in sorted(found))


@dataclass(frozen=True)
class FormatDiagnosticsResult:
    """Immutable result shared by translation, repair, DB and UI consumers."""

    source_text: str
    target_text: str
    kind: str
    source_counts: tuple[tuple[str, int], ...]
    target_counts: tuple[tuple[str, int], ...]
    source_occurrences: tuple[FormatSpan, ...]
    target_occurrences: tuple[FormatSpan, ...]
    diagnostics: tuple[FormatDiagnostic, ...]
    guide_issues: tuple[str, ...] = ()
    soft_newline_counts: tuple[int, int] | None = None
    relaxed_resets: tuple[str, ...] = ()
    # 原文與譯文的 printf 參數契約；兩側都沒有 ``%`` 時為 None
    printf_contract: PrintfContract | None = None
    # token 掃描與參數契約使用的方言（見 ``format_tokens.FormatDialect``）
    dialect: FormatDialect = "compatible"
    # 譯文在執行期參數範圍內多出的字面 ``%%`` 數量（非阻擋提示，見 ``_added_literal_percent``）
    added_literal_percent: int = 0

    @cached_property
    def advisory_items(self) -> tuple[FormatAdvisory, ...]:
        """不阻擋、但建議人工確認的疑點（第一次讀取時才計算），每項帶穩定類別。"""
        items = [FormatAdvisory("reset", note) for note in self._reset_advisories()]
        contract = self.printf_contract
        if contract is not None:
            items += [
                FormatAdvisory("argument_count", change.message)
                for change in contract.count_changes
            ]
            if contract.reordered:
                items.append(FormatAdvisory("argument_order", contract.order_note))
            if contract.conversions:
                items.append(
                    FormatAdvisory("argument_conversion", contract.conversion_note)
                )
            if contract.has_uncertainty:
                items.append(
                    FormatAdvisory("format_uncertain", contract.uncertain_note)
                )
        if self.added_literal_percent:
            items.append(
                FormatAdvisory(
                    "literal_percent",
                    f"譯文多了 {self.added_literal_percent} 個字面百分號「%%」：經過格式化時"
                    "顯示為 %；若這段文字不經格式化直接顯示，會出現兩個百分號",
                )
            )
        if hidden := hidden_characters(self.source_text, self.target_text):
            items.append(
                FormatAdvisory(
                    "hidden_character",
                    f"譯文有原文沒有的字元 {'、'.join(hidden)}：一般字型看不到或顯示成方框",
                )
            )
        return tuple(items)

    @property
    def advisories(self) -> tuple[str, ...]:
        """``advisory_items`` 的文字（相容既有呼叫端）。"""
        return tuple(item.message for item in self.advisory_items)

    def has_advisory(self, category: str) -> bool:
        return any(item.category == category for item in self.advisory_items)

    def _reset_advisories(self) -> tuple[str, ...]:
        source, target = self.source_text, self.target_text
        if not source or not target or not _has_reset_code(source, target):
            return ()
        if any(item.identifier in _RESET_IDENTIFIERS for item in self.diagnostics):
            return ()  # 已經是阻擋問題，不再重複提示
        assessment = assess_reset_change(
            source,
            target,
            kind=self.kind,
            ampersand=ampersand_formatting(self.kind, source),
        )
        # reset 數量沒變時移位一律不阻擋，連可確定改變顯示的情況也只做提示
        moved_only = not self.diagnostics and not self.relaxed_resets
        if moved_only and _reset_counts(source) == _reset_counts(target):
            return (*assessment.violations, *assessment.advisories)
        return assessment.advisories

    @property
    def issues(self) -> tuple[FormatDiagnostic, ...]:
        """Compatibility alias for the old ``FormatDiffResult.issues`` field."""
        return self.diagnostics

    @property
    def has_issues(self) -> bool:
        return bool(self.diagnostics or self.guide_issues)

    @property
    def extra_guide_issues(self) -> tuple[str, ...]:
        """Guide issues not already represented by a structured diagnostic."""
        represented = set(self.legacy_messages)
        return tuple(issue for issue in self.guide_issues if issue not in represented)

    @property
    def soft_newline_note(self) -> str:
        """可重排換行的數量說明；沒有差異時為空字串。"""
        if self.soft_newline_counts is None:
            return ""
        source_count, target_count = self.soft_newline_counts
        return f"一般段落換行可依語意重排：原文 {source_count}、譯文 {target_count}"

    @property
    def summary_lines(self) -> tuple[str, ...]:
        lines = [item.summary for item in self.diagnostics]
        lines.extend(self.extra_guide_issues)
        if self.soft_newline_note:
            lines.append(self.soft_newline_note)
        if not lines:
            lines.append("格式檢查通過。")
        lines.extend(f"需人工確認：{item.display}" for item in self.advisory_items)
        return tuple(lines)

    @property
    def legacy_messages(self) -> tuple[str, ...]:
        return tuple(item.legacy_message for item in self.diagnostics)


@dataclass(frozen=True)
class FormatAnalysis:
    """The analyzer-owned portion of a common diagnostics result."""

    source_occurrences: tuple[FormatSpan, ...]
    target_occurrences: tuple[FormatSpan, ...]
    diagnostics: tuple[FormatDiagnostic, ...]
    guide_issues: tuple[str, ...] = ()


# 分析器以 ``(原文, 譯文, 換行策略)`` 呼叫；指定非預設方言時另外傳 ``dialect=`` 關鍵字參數，
# 不支援的自訂分析器會直接失敗，不會默默改用 compatible 掃描
FormatAnalyzer = Callable[[str, str, NewlinePolicy], FormatAnalysis]
AnalyzerSpec = FormatAnalyzer | str


@dataclass(frozen=True)
class FormatKindPolicy:
    """Format behavior owned by a translation kind."""

    kind: str
    cache_type: str
    prompt_profile: str
    analyzer: AnalyzerSpec
    newline_policy: NewlinePolicy
    analyzer_name: str | None = None
    has_structured_marks: bool = False
    is_legacy_fallback: bool = False


def format_identifier_label(identifier: str, category: str) -> str:
    if category == "guide" and ":" in identifier:
        mark_kind, value = identifier.split(":", 1)
        from translation_tool.core.guide_format import describe_guide_mark

        return describe_guide_mark((mark_kind, value))
    if identifier == "\n":
        return "換行"
    if identifier == "\\n":
        return "字面 \\n"
    if identifier == "$(t:…)":
        return "提示文字 $(t:…)"
    return identifier


def _newline_positions(text: str) -> list[int]:
    positions: list[int] = []
    index = text.find("\n")
    while index != -1:
        positions.append(index)
        index = text.find("\n", index + 1)
    return positions


def _span(token: str, start: int, end: int, newlines: list[int]) -> FormatSpan:
    # ``newlines`` 為整段文字所有換行的位置（已排序）：行號與欄號用二分搜尋，
    # 長文字（手冊頁面）有數百個格式標記時，不必每個標記都重新掃描前面的全部內容。
    before = bisect_left(newlines, start)
    return FormatSpan(
        token=token,
        start=start,
        end=end,
        line=before + 1,
        column=start - (newlines[before - 1] if before else -1),
    )


def _token_occurrences(
    text: str, dialect: FormatDialect = "compatible"
) -> tuple[FormatSpan, ...]:
    newlines = _newline_positions(text)
    return tuple(
        _span(token, start, end, newlines)
        for token, start, end in format_token_spans(text, dialect)
    )


def _token_diagnostics(
    source: str,
    translated: str,
    source_occurrences: tuple[FormatSpan, ...],
    target_occurrences: tuple[FormatSpan, ...],
    *,
    newline_policy: Literal["hard", "soft"],
) -> tuple[FormatDiagnostic, ...]:
    source_counts = Counter(item.token for item in source_occurrences)
    target_counts = Counter(item.token for item in target_occurrences)
    if newline_policy == "soft":
        source_counts.pop("\n", None)
        target_counts.pop("\n", None)
    source_by_token: dict[str, list[FormatSpan]] = {}
    target_by_token: dict[str, list[FormatSpan]] = {}
    for item in source_occurrences:
        source_by_token.setdefault(item.token, []).append(item)
    for item in target_occurrences:
        target_by_token.setdefault(item.token, []).append(item)
    diagnostics: list[FormatDiagnostic] = []
    for identifier in sorted(set(source_counts) | set(target_counts)):
        delta = target_counts[identifier] - source_counts[identifier]
        if not delta:
            continue
        diagnostics.append(
            FormatDiagnostic(
                identifier=identifier,
                category=token_category(identifier),
                direction="extra" if delta > 0 else "missing",
                source_count=source_counts[identifier],
                target_count=target_counts[identifier],
                delta=delta,
                source_occurrences=tuple(source_by_token.get(identifier, ())),
                target_occurrences=tuple(target_by_token.get(identifier, ())),
            )
        )
    return tuple(diagnostics)


def _structure_diagnostics(
    source: str, translated: str, *, display_slots: bool = False
) -> tuple[FormatDiagnostic, ...]:
    """Markup tags, tag order and color codes.  Empty source has no structure to compare."""
    if not source:
        return ()
    markup = (
        _markup_tag_diagnostics(source, translated)
        if display_slots
        else _marker_diagnostics(_MARKUP_TAG_RE, "markup", source, translated)
    )
    if not markup:
        # 數量一致時另外檢查結構：欄位不能挪到別的指令，成對標記的開闔順序要正確
        markup = (
            *_slot_layout_diagnostics(source, translated, display_slots=display_slots),
            *_tag_nesting_diagnostics(source, translated),
        )
    return (*markup, *_color_code_diagnostics(source, translated))


def _analyze_token_format(
    source: str,
    translated: str,
    newline_policy: NewlinePolicy,
    *,
    dialect: FormatDialect = "compatible",
) -> FormatAnalysis:
    """一般 token 格式：自訂標記逐字比對。"""
    return _token_format_analysis(
        source, translated, newline_policy, display_slots=False, dialect=dialect
    )


def _analyze_display_slot_format(
    source: str,
    translated: str,
    newline_policy: NewlinePolicy,
    *,
    dialect: FormatDialect = "compatible",
) -> FormatAnalysis:
    """KubeJS／FTB 文字：可證明是顯示文字的尖括號欄位可以翻譯（見 ``_markup_tag_diagnostics``）。"""
    return _token_format_analysis(
        source, translated, newline_policy, display_slots=True, dialect=dialect
    )


def _token_format_analysis(
    source: str,
    translated: str,
    newline_policy: NewlinePolicy,
    *,
    display_slots: bool,
    dialect: FormatDialect = "compatible",
) -> FormatAnalysis:
    source_occurrences = _token_occurrences(source, dialect)
    target_occurrences = _token_occurrences(translated, dialect)
    return FormatAnalysis(
        source_occurrences=source_occurrences,
        target_occurrences=target_occurrences,
        diagnostics=(
            *_token_diagnostics(
                source,
                translated,
                source_occurrences,
                target_occurrences,
                newline_policy=newline_policy,
            ),
            *_structure_diagnostics(source, translated, display_slots=display_slots),
        ),
    )


# KubeJS 腳本文字可能帶有遊戲內的自訂標記（例如 <imp>、<r>、<item>）。這類標記不是
# token 分析器認得的格式，若只看一般 token，標記被丟掉、改名或翻譯也會被當成正常譯文。
_MARKUP_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9_.:-]*\s*/?>")
# Legacy "&" color codes (e.g. &2, &r) used by FTB Quests text. Only lowercase
# codes are matched so that words such as "Q&A" are not treated as codes.
_COLOR_CODE_RE = re.compile(r"&[0-9a-fk-or]")


def has_format_structure_marks(text: str) -> bool:
    """Return whether text needs the full token/markup/color diagnostics pass."""
    return bool(
        format_token_spans(text)
        or _MARKUP_TAG_RE.search(text)
        or _COLOR_CODE_RE.search(text)
        or component_lines(text)
    )


def _marker_diagnostics(
    pattern: re.Pattern[str], category: str, source: str, translated: str
) -> tuple[FormatDiagnostic, ...]:
    """依數量比對一類標記，並附上兩側的位置供畫面標示。

    只在數量不同時才建立位置；缺少（或多出）的數量剛好等於該側全部出現次數時
    位置是確定的，否則那些位置只是候選。順序與開闔配對不檢查，只比對數量。
    """
    source_matches = list(pattern.finditer(source))
    target_matches = list(pattern.finditer(translated))
    source_counts = Counter(m.group(0) for m in source_matches)
    target_counts = Counter(m.group(0) for m in target_matches)
    if source_counts == target_counts:
        return ()
    source_newlines = _newline_positions(source)
    target_newlines = _newline_positions(translated)
    diagnostics: list[FormatDiagnostic] = []
    for marker in sorted(set(source_counts) | set(target_counts)):
        delta = target_counts[marker] - source_counts[marker]
        if not delta:
            continue
        side_count = source_counts[marker] if delta < 0 else target_counts[marker]
        diagnostics.append(
            FormatDiagnostic(
                identifier=marker,
                category=category,
                direction="extra" if delta > 0 else "missing",
                source_count=source_counts[marker],
                target_count=target_counts[marker],
                delta=delta,
                location_confidence="exact" if side_count == abs(delta) else "unknown",
                source_occurrences=tuple(
                    _span(marker, m.start(), m.end(), source_newlines)
                    for m in source_matches
                    if m.group(0) == marker
                ),
                target_occurrences=tuple(
                    _span(marker, m.start(), m.end(), target_newlines)
                    for m in target_matches
                    if m.group(0) == marker
                ),
                display_label=marker,
            )
        )
    return tuple(diagnostics)


def _color_code_diagnostics(
    source: str, translated: str
) -> tuple[FormatDiagnostic, ...]:
    return _marker_diagnostics(_COLOR_CODE_RE, "color", source, translated)


def diagnostic_action(issue: FormatDiagnostic) -> str:
    """顯示用的動作詞：缺少或多出。"""
    return "缺少" if issue.direction == "missing" else "多出"


# 已知有控制意義的標記名稱（HTML 排版、遊戲自訂標記與常見的執行期佔位符），
# 無論上下文都不當成可翻譯的顯示文字
_CONTROL_TAG_NAMES = frozenset(
    {
        *("a", "b", "br", "code", "em", "font", "hr", "i", "img", "li", "ol", "p"),
        *("pre", "s", "span", "strong", "sub", "sup", "u", "ul"),
        *("color", "imp", "item", "key", "link", "player", "r", "reset", "tooltip"),
    }
)
# 指令用法行：去掉行首空白、Patchouli 巨集與短標籤後以 ``/`` 開頭（``$(c)/teach <alvo>``、
# 譯文加上的「語法：/tbsiege <start|stop>」「Usage: /give <player>」）
_COMMAND_PREFIX = r"^\s*(?:[^/<>\n:：]{1,16}[:：]\s*)?(?:\$\([^)]*\))*\s*"
_COMMAND_LINE_RE = re.compile(_COMMAND_PREFIX + "/(?!/)")  # 不含網址的 ``https://``
# 指令行的指令名稱（``/give``）：欄位要跟著所屬指令比對
# 指令行的指令與子指令（第一個尖括號欄位之前的文字，``/time set``、``/time query daytime``）
_COMMAND_NAME_RE = re.compile(_COMMAND_PREFIX + "(/(?!/)[^<]*)")
# 譯文中的一個尖括號欄位（內容可以是中文），不跨行、不含巢狀尖括號
_BRACKET_SLOT_RE = re.compile(r"<(?=[^<>\n]*[^<>\n\s])[^<>\n/][^<>\n]*>")
# 指令說明的換行：實際換行、單獨的 CR 與字面 ``\n``（只用來分行比對，不改寫文字）
_COMMAND_BREAK_RE = re.compile(r"\r\n|\r|\n|\\n")
# 一行中成對的尖括號（不論內容）；其餘的 ``<``／``>`` 是落單的括號
_ANGLE_PAIR_RE = re.compile(r"<[^<>\n]*>")
# 一行的欄位形狀：（欄位數，落單的尖括號數）
_LineShape = tuple[int, int]


def _command_lines(text: str) -> list[str]:
    """欄位與指令佈局逐行比對用的分行（各種換行寫法都算，``/give`` 與 ``/time`` 不會併成一行）。"""
    return _COMMAND_BREAK_RE.split(text)


def _tag_name(tag: str) -> str:
    return tag.strip("</>").strip()


def _display_slots(text: str, *, source_side: bool) -> list[str]:
    """``text`` 中可視為顯示文字的尖括號欄位（逐行結果攤平）。"""
    return [
        slot
        for line in _display_slot_lines(text, source_side=source_side)
        for slot in line
    ]


def _display_slot_lines(text: str, *, source_side: bool) -> list[list[str]]:
    """逐行列出可視為顯示文字的尖括號欄位（原文用標記規則，譯文用欄位規則）。

    可驗證的上下文只有兩種：整個值就是一個尖括號欄位（狀態標籤，例如 ``<Desligado>``），
    或欄位位在指令用法行（``/teach <alvo>``）。已知控制標記與成對的開闔標記一律排除。
    """
    stripped = text.strip()
    # 成對標記的名稱以標記掃描器判斷（``</widget >`` 這類寫法也算結尾標記）
    closing = {
        _tag_name(m.group(0)).lower()
        for m in _MARKUP_TAG_RE.finditer(text)
        if m.group(0).startswith("</")
    }
    lines: list[list[str]] = []
    for line in _command_lines(text):
        slots: list[str] = []
        lines.append(slots)
        command = _COMMAND_LINE_RE.match(line) is not None
        for match in _BRACKET_SLOT_RE.finditer(line):
            slot = match.group(0)
            name = _tag_name(slot).lower()
            if slot.endswith("/>") or name in _CONTROL_TAG_NAMES or name in closing:
                continue
            if command:
                slots.append(slot)
            elif slot == stripped and (not source_side or _display_word(slot)):
                # 原文的單一標籤只在像顯示用字詞時（大寫開頭，不是 ``<player>`` 這類小寫
                # 識別字、``<TargetName>``／``<ITEM_ID>`` 這類程式識別字）才算；譯文端只要
                # 保留外部尖括號
                slots.append(slot)
    return lines


# 程式識別字的特徵：小寫後接大寫（camelCase）、底線或數字
_IDENTIFIER_HINT_RE = re.compile(r"[a-z][A-Z]|[_0-9]")


def _display_word(slot: str) -> bool:
    """單一尖括號標籤 ``slot`` 看起來是顯示用字詞（``<Desligado>``、``<ON>``）。"""
    content = slot[1:-1]
    return content[:1].isupper() and _IDENTIFIER_HINT_RE.search(content) is None


def _slot_layout(
    text: str, *, source_side: bool
) -> list[tuple[str | None, _LineShape]]:
    """指令行（包含沒有欄位的）與其他有欄位的行，依序的「指令名稱、欄位形狀」。

    欄位跟著所屬指令比對：不能從 ``/give`` 挪到 ``/time``，也不能換行後交給別的指令。
    落單的尖括號也要一致：``<<label>`` 的欄位從第二個 ``<`` 算起，多出的括號不能被忽略。
    """
    layout: list[tuple[str | None, _LineShape]] = []
    for line, slots in zip(
        _command_lines(text),
        _display_slot_lines(text, source_side=source_side),
        strict=True,
    ):
        command = _COMMAND_NAME_RE.match(line)
        if slots or command:
            stray = line.count("<") + line.count(">")
            stray -= 2 * len(_ANGLE_PAIR_RE.findall(line))
            name = " ".join(command.group(1).split()) if command else None
            layout.append((name, (len(slots), stray)))
    return layout


def _slot_layouts_match(source: str, translated: str) -> bool:
    """兩側每個指令的欄位數是否一致（欄位不能挪到別的指令或別行）。"""
    return not _slot_layout_differences(source, translated, display_slots=True)


def _slot_layout_differences(
    source: str, translated: str, *, display_slots: bool
) -> list[tuple[str | None, list[_LineShape], list[_LineShape]]]:
    """逐指令列出欄位形狀不同的地方：``(指令名稱, 原文各行, 譯文各行)``。

    兩側都有的指令名稱，每次出現都依名稱比對（``/give``、``/time`` 換了行序也要跟著自己的
    指令；出現次數不同時就是不一致，不能把多出來的一行當成改名）；只有一側有的名稱
    （原文是翻譯過的指令名稱、譯文改回實際指令）依行序比對，名稱記為 None。
    ``display_slots`` 為 False（一般語系檔）時譯文欄位也用標記規則，翻譯過的欄位不算欄位。
    """
    source_layout = _slot_layout(source, source_side=True)
    target_layout = _slot_layout(translated, source_side=not display_slots)
    shared = {name for name, _ in source_layout} & {name for name, _ in target_layout}
    source_named, source_rest = _split_layout(source_layout, shared)
    target_named, target_rest = _split_layout(target_layout, shared)
    differences = [
        (name, source_named.get(name, []), target_named.get(name, []))
        for name in sorted(shared, key=lambda item: item or "")
        # 同名指令的各行可以整行換序：比較各行形狀的多重集合
        if sorted(source_named.get(name, [])) != sorted(target_named.get(name, []))
    ]
    if source_rest != target_rest:
        differences.append((None, source_rest, target_rest))
    return differences


def _slot_layout_diagnostics(
    source: str, translated: str, *, display_slots: bool
) -> tuple[FormatDiagnostic, ...]:
    """標記數量相同、但尖括號欄位被挪到別的指令或別行（``/give <x>`` → ``/time set <x>``）。

    只在有指令用法行（``/`` 開頭）時比對；每個不一致的指令回報一則結構問題，
    數量是該指令的欄位數，不捏造缺少或多出的 token。
    """
    if "<" not in source + translated or "/" not in source + translated:
        return ()
    if not any(
        _COMMAND_LINE_RE.match(line)
        for text in (source, translated)
        for line in _command_lines(text)
    ):
        return ()
    diagnostics: list[FormatDiagnostic] = []
    for name, before, after in _slot_layout_differences(
        source, translated, display_slots=display_slots
    ):
        source_slots = sum(slots for slots, _stray in before)
        target_slots = sum(slots for slots, _stray in after)
        label = f"{name} 指令" if name else "指令用法行"
        if source_slots != target_slots:
            detail = f"欄位數量不同：原文 {source_slots}、譯文 {target_slots}"
        elif len(before) != len(after):
            detail = f"出現的行數不同：原文 {len(before)} 行、譯文 {len(after)} 行"
        else:
            detail = "各行的欄位或尖括號分佈與原文不同"
        delta = target_slots - source_slots
        diagnostics.append(
            FormatDiagnostic(
                identifier=f"slot-layout:{name or ''}",
                category="markup",
                direction="extra" if delta > 0 else "missing",
                source_count=source_slots,
                target_count=target_slots,
                delta=delta,
                display_label=f"{label}的尖括號欄位",
                note=f"{label}的尖括號欄位與原文不一致（{detail}）",
            )
        )
    return tuple(diagnostics)


def _tag_nesting_diagnostics(
    source: str, translated: str
) -> tuple[FormatDiagnostic, ...]:
    """成對標記的開闔順序（``<b><i>文字</b></i>`` 的 ``</b>`` 在 ``<i>`` 關閉前出現）。

    只檢查原文中有結尾標記的名稱，且原文本身的開闔順序正確時才比對；原文已經交錯時
    不要求譯文修正。標記數量不同時由數量比對回報，這裡不重複。
    """
    if "</" not in source or "</" not in translated:
        return ()
    source_tags = list(_MARKUP_TAG_RE.finditer(source))
    paired = {
        _tag_name(m.group(0)).lower()
        for m in source_tags
        if m.group(0).startswith("</")
    }
    if not paired or _nesting_error(source_tags, paired) is not None:
        return ()
    target_tags = list(_MARKUP_TAG_RE.finditer(translated))
    found = _nesting_error(target_tags, paired)
    if found is None:
        return ()
    tag, expected = found
    newlines = _newline_positions(translated)
    reason = (
        f"{tag.group(0)} 出現時 <{expected}> 尚未關閉"
        if expected
        else f"{tag.group(0)} 前面沒有對應的開頭標記"
    )
    return (
        FormatDiagnostic(
            identifier=f"tag-order:{tag.group(0)}",
            category="markup",
            direction="extra",
            source_count=0,
            target_count=1,
            delta=1,
            location_confidence="exact",
            target_occurrences=(_span(tag.group(0), tag.start(), tag.end(), newlines),),
            display_label=f"開闔順序錯誤的 {tag.group(0)}",
            note=f"標記開闔順序錯誤：{reason}",
        ),
    )


_COMPONENT_KINDS = frozenset({"ftb_quests", "ftb_quest_lang"})


def _component_diagnostics(
    source: str, translated: str, kind: str
) -> tuple[FormatDiagnostic, ...]:
    """任務文字裡的文字元件行：JSON 必須完整，且只能翻譯可見文字。"""
    if kind not in _COMPONENT_KINDS or not (lines := component_lines(source)):
        return ()
    expected = [component_structure(line) for line in lines]
    found = [component_structure(line) for line in component_lines(translated)]
    if expected == found:
        return ()
    lost = (Counter(expected) - Counter(found)).total()
    added = (Counter(found) - Counter(expected)).total()
    missing = bool(lost) or not added  # 內容相同只是順序不同時，也算有一行不在原位
    delta = -max(lost, 1) if missing else added
    return (
        FormatDiagnostic(
            identifier="component-json",
            category="markup",
            direction="missing" if missing else "extra",
            source_count=len(lines),
            target_count=len(lines) + delta,
            delta=delta,
            display_label="文字元件 JSON",
            note="文字元件 JSON 的結構被改動（只能翻譯 text 等可見文字，"
            "跳頁目標、動作、樣式與括號引號要照原文）",
        ),
    )


def _nesting_error(
    tags: list[re.Match[str]], paired: set[str]
) -> tuple[re.Match[str], str] | None:
    """第一個開闔順序錯誤的結尾標記與當時應關閉的標記名稱（沒有開頭時為空字串）。"""
    stack: list[str] = []
    for match in tags:
        raw = match.group(0)
        if raw.endswith("/>"):
            continue
        name = _tag_name(raw).lower()
        if name not in paired:
            continue
        if not raw.startswith("</"):
            stack.append(name)
        elif not stack:
            return match, ""
        elif stack[-1] != name:
            return match, stack[-1]
        else:
            stack.pop()
    return None


def _split_layout(
    layout: list[tuple[str | None, _LineShape]], shared: set[str | None]
) -> tuple[dict[str | None, list[_LineShape]], list[_LineShape]]:
    """依名稱比對的部分（兩側都有的指令，同名指令保留出現順序）與依行序比對的部分。

    同名的多行用法（``/team join <equipe>``、``/team leave``）依出現順序逐行比對，
    欄位不能從一行挪到另一行。
    """
    named: dict[str | None, list[_LineShape]] = {}
    rest: list[_LineShape] = []
    for name, count in layout:
        if name in shared:
            named.setdefault(name, []).append(count)
        else:
            rest.append(count)
    return named, rest


def _protected_tags(text: str, slots: Counter[str]) -> Counter[str]:
    """不是顯示欄位的標記（``<br>``、``<player>``、成對標記等），必須原樣保留。"""
    return Counter(m.group(0) for m in _MARKUP_TAG_RE.finditer(text)) - slots


def _markup_tag_diagnostics(
    source: str, translated: str
) -> tuple[FormatDiagnostic, ...]:
    """自訂標記的數量差異；可證明是顯示文字的尖括號欄位可以翻譯，外部尖括號仍須保留。

    原文以 ``|`` 分隔、每個選項都是英數識別字的字面選項（``<show|set>``）是要照打的子指令，
    譯文必須原樣保留；選項本身已是在地化文字（``<показать|установить>``）時照一般欄位處理。
    """
    alternatives = tuple(
        item
        for item in _marker_diagnostics(
            _LITERAL_ALTERNATIVES_RE, "markup", source, translated
        )
        if item.direction == "missing"
    )
    return (*_display_slot_tag_diagnostics(source, translated), *alternatives)


# 每個選項都是英數識別字、以 ``|`` 分隔的字面選項（``<show|set>``、``<on | off>``）
_LITERAL_ALTERNATIVES_RE = re.compile(
    r"<\s*[A-Za-z0-9_.:-]+(?:\s*\|\s*[A-Za-z0-9_.:-]+)+\s*>"
)


def _display_slot_tag_diagnostics(
    source: str, translated: str
) -> tuple[FormatDiagnostic, ...]:
    """自訂標記的數量差異，扣除被翻譯的顯示欄位。"""
    diagnostics = _marker_diagnostics(_MARKUP_TAG_RE, "markup", source, translated)
    if not diagnostics:
        return diagnostics
    source_slots = Counter(_display_slots(source, source_side=True))
    target_slots = Counter(_display_slots(translated, source_side=False))
    # 欄位以外的標記各自比對：指令欄位不能補上其他位置遺失的受保護標記
    if _protected_tags(source, source_slots) != _protected_tags(
        translated, target_slots
    ):
        return diagnostics
    if not _slot_layouts_match(source, translated):
        return diagnostics
    # 兩側原樣保留的欄位不參與比對，只看被改寫的欄位
    kept = source_slots & target_slots
    source_slots -= kept
    target_slots -= kept
    if not any(_MARKUP_TAG_RE.fullmatch(slot) for slot in source_slots):
        return diagnostics
    if source_slots.total() != target_slots.total():
        return diagnostics  # 欄位數量不同：外部結構不一致，照常回報
    relaxable_missing = Counter(
        slot for slot in source_slots.elements() if _MARKUP_TAG_RE.fullmatch(slot)
    )
    relaxable_extra = Counter(
        slot for slot in target_slots.elements() if _MARKUP_TAG_RE.fullmatch(slot)
    )
    return tuple(
        item
        for item in diagnostics
        if not (
            (
                item.direction == "missing"
                and relaxable_missing[item.identifier] >= -item.delta
            )
            or (
                item.direction == "extra"
                and relaxable_extra[item.identifier] >= item.delta
            )
        )
    )


def _has_reset_code(source: str, translated: str) -> bool:
    return any(code in source or code in translated for code in _RESET_IDENTIFIERS)


def _reset_counts(text: str) -> tuple[int, ...]:
    return tuple(text.count(code) for code in sorted(_RESET_IDENTIFIERS))


def relaxed_reset_identifiers(
    source: str, translated: str, differing: set[str], *, kind: str | None
) -> frozenset[str]:
    """``differing`` 中數量不同、但不影響顯示結果因而不必阻擋的 reset 碼。

    ``&r`` 只有在欄位確實把 ``&`` 當格式碼時才可能放寬；原文為空時沒有可比較的
    樣式，一律維持數量比對。
    """
    candidates = differing & _RESET_IDENTIFIERS
    if not candidates or not source:
        return frozenset()
    ampersand = ampersand_formatting(kind, source)
    if not ampersand:
        candidates = candidates - {"&r"}
    if not candidates:
        return frozenset()
    assessment = assess_reset_change(source, translated, kind=kind, ampersand=ampersand)
    return frozenset() if assessment.violations else frozenset(candidates)


# ---------- printf 參數契約（解析與比較在 printf_contract；這裡轉成診斷） ----------


def _argument_tokens(contract: PrintfContract) -> frozenset[str]:
    """兩側被解析成參數引用的原始 token（``%s``、``%2$d``、``%<s``、``%tY``）。"""
    return frozenset(
        item.token
        for parsed in (contract.source, contract.target)
        for item in parsed.references
    )


def printf_contract_diagnostics(
    contract: PrintfContract,
    source: str,
    translated: str,
    remaining_identifiers: Iterable[str],
) -> tuple[FormatDiagnostic, ...]:
    """參數編號或格式描述對應不同時的硬錯誤（例如 ``%s %d`` → ``%d %s``，token 數量相同也要抓）。

    只回報所有解讀下都成立的差異（見 ``PrintfContract.missing``／``extra``）。
    ``remaining_identifiers`` 是放寬後仍不一致的 token；只略過那些 token 本身已經說明的
    參數差異，其他參數的錯誤照常列出，例如 ``%s %d %3$f`` → ``%d %s`` 同時回報缺 ``%3$f``
    與前兩個參數互換。譯文新增沒有前一個參數可指的相對參照（``%<s``）也是硬錯誤。
    """
    remaining = set(remaining_identifiers) & _argument_tokens(contract)
    explained = {
        item.descriptor
        for parsed in (contract.source, contract.target)
        for item in parsed.references
        if item.token in remaining and item.exact
    }
    source_newlines = _newline_positions(source)
    target_newlines = _newline_positions(translated)

    def spans(items: Iterable[PrintfReference], newlines) -> tuple[FormatSpan, ...]:
        return tuple(
            _span(item.token, item.start, item.end, newlines) for item in items
        )

    def grouped(parsed) -> dict[tuple[int, str], list[PrintfReference]]:
        # 依 (編號, 格式) 一次分組，長文字也不會對每個不一致描述重掃全部引用
        found: dict[tuple[int, str], list[PrintfReference]] = {}
        for item in parsed.references:
            if item.exact:
                found.setdefault(item.descriptor, []).append(item)
        return found

    source_groups = grouped(contract.source)
    target_groups = grouped(contract.target)
    diagnostics: list[FormatDiagnostic] = []
    for direction, groups in (("missing", contract.missing), ("extra", contract.extra)):
        for group in groups:
            if group.index is None:
                if group.references[0].token in remaining:
                    continue
                count = len(group.references)
                side_spans = spans(
                    group.references,
                    source_newlines if direction == "missing" else target_newlines,
                )
                source_count, target_count = (
                    (count, 0) if direction == "missing" else (0, count)
                )
                source_occurrences = side_spans if direction == "missing" else ()
                target_occurrences = side_spans if direction == "extra" else ()
            else:
                descriptor = (group.index, group.spec)
                if descriptor in explained:
                    continue
                source_count = contract.source.counts[descriptor]
                target_count = contract.target.counts[descriptor]
                source_occurrences = spans(
                    source_groups.get(descriptor, ()), source_newlines
                )
                target_occurrences = spans(
                    target_groups.get(descriptor, ()), target_newlines
                )
            diagnostics.append(
                FormatDiagnostic(
                    identifier=group.identifier,
                    category="placeholder",
                    direction=direction,
                    source_count=source_count,
                    target_count=target_count,
                    delta=target_count - source_count,
                    location_confidence="exact",
                    source_occurrences=source_occurrences,
                    target_occurrences=target_occurrences,
                    display_label=group.label,
                )
            )
    if contract.inconsistent:
        diagnostics.append(
            _inconsistent_diagnostic(contract, source_newlines, target_newlines)
        )
    diagnostics.extend(_new_unresolved_diagnostics(contract, target_newlines))
    return tuple(diagnostics)


# 「不存在一致的參數編號解讀」沒有單一出錯的參數：以固定識別碼表示，位置標示兩側全部引用
INCONSISTENT_ARGUMENTS = "%?"


def _inconsistent_diagnostic(
    contract: PrintfContract, source_newlines: list[int], target_newlines: list[int]
) -> FormatDiagnostic:
    """兩側不存在一致的參數編號解讀（見 ``PrintfContract.inconsistent``）。

    無法指出是哪一個參數出錯，不捏造編號：位置標示兩側全部參數引用，信心為 ``unknown``。
    """
    return FormatDiagnostic(
        identifier=INCONSISTENT_ARGUMENTS,
        category="placeholder",
        direction="extra",
        source_count=0,
        target_count=1,
        delta=1,
        source_occurrences=tuple(
            _span(item.token, item.start, item.end, source_newlines)
            for item in contract.source.references
        ),
        target_occurrences=tuple(
            _span(item.token, item.start, item.end, target_newlines)
            for item in contract.target.references
        ),
        display_label="參數編號解讀",
        note=contract.inconsistent_note,
    )


def _new_unresolved_diagnostics(
    contract: PrintfContract, target_newlines: list[int]
) -> tuple[FormatDiagnostic, ...]:
    """譯文新增、沒有前一個參數可指的相對參照（Java 執行時會拋例外）。"""
    if not contract.target.unresolved:
        return ()
    before = Counter(item.token for item in contract.source.unresolved)
    added = Counter(item.token for item in contract.target.unresolved) - before
    diagnostics: list[FormatDiagnostic] = []
    for token, count in sorted(added.items()):
        occurrences = tuple(
            _span(item.token, item.start, item.end, target_newlines)
            for item in contract.target.unresolved
            if item.token == token
        )
        diagnostics.append(
            FormatDiagnostic(
                identifier=token,
                category="placeholder",
                direction="extra",
                source_count=before[token],
                target_count=before[token] + count,
                delta=count,
                location_confidence="exact" if not before[token] else "unknown",
                target_occurrences=occurrences,
                display_label=f"沒有前一個參數的 {token}",
            )
        )
    return tuple(diagnostics)


def guide_literal_diagnostics(
    source: str,
    translated: str,
    kind: str | None,
    reported: Iterable[str] = (),
    *,
    dialect: FormatDialect = "compatible",
) -> tuple[FormatDiagnostic, ...]:
    """手冊範例文字（行內程式碼、連結目標）內的格式 token 數量差異。

    範例與執行期參數分開比對：譯文改寫執行期參數的同時刪掉範例中的同一個 token，
    合計數量不變，仍要回報範例的差異。``reported`` 中已回報的 token 不重複。
    只有 compatible 方言區分範例：指定 java／minecraft 時整段文字都交給格式器。
    """
    if (
        dialect != "compatible"
        or format_kind_policy(kind).analyzer_name != "guide"
        or "%" not in source + translated
    ):
        return ()
    source_literal = _markdown_literal_tokens(source)
    target_literal = _markdown_literal_tokens(translated)
    skip = set(reported)
    diagnostics: list[FormatDiagnostic] = []
    for token in sorted(set(source_literal) | set(target_literal)):
        source_count, target_count = source_literal[token], target_literal[token]
        if source_count == target_count or token in skip:
            continue
        diagnostics.append(
            FormatDiagnostic(
                identifier=token,
                category="placeholder",
                direction="missing" if target_count < source_count else "extra",
                source_count=source_count,
                target_count=target_count,
                delta=target_count - source_count,
                display_label=f"範例文字中的 {token}",
            )
        )
    return tuple(diagnostics)


def relaxed_positional_identifiers(
    source: str,
    translated: str,
    differing: set[str],
    contract: PrintfContract | None = None,
    *,
    kind: str | None = None,
    dialect: FormatDialect = "compatible",
) -> frozenset[str]:
    """``differing`` 中只是編號寫法或語序不同、參數契約完全相同的 printf 格式符號。

    譯文為了語序把 ``%s %s`` 寫成 ``%2$s %1$s``（或反過來）時，兩邊引用的參數編號
    與格式（旗標、寬度、精度、conversion）都相同，遊戲顯示的參數也相同，不算格式錯誤。
    只有既有參數的引用次數改變時也放寬，改由 ``FormatDiagnosticsResult.advisories``
    提示人工確認。字面百分號與其他類別的差異不受影響；無法可靠解析時不放寬。
    """
    if contract is None:
        contract = printf_contract_for_kind(source, translated, kind, dialect=dialect)
    if contract is None:
        return frozenset()
    candidates = frozenset(differing) & _argument_tokens(contract)
    if (
        candidates
        and dialect == "compatible"
        and format_kind_policy(kind).analyzer_name == "guide"
    ):
        # 手冊的範例文字不參與契約，數量差異不能被執行期參數的等價抵銷
        source_literal = _markdown_literal_tokens(source)
        target_literal = _markdown_literal_tokens(translated)
        candidates = frozenset(
            item for item in candidates if source_literal[item] == target_literal[item]
        )
    if not candidates:
        return frozenset()
    if contract.equivalent:
        return candidates
    # 局部不確定（「50% de」之後的 %s 編號是候選範圍）：寫法差異無法證明是錯誤，
    # 改由 format_uncertain 提示；所有解讀下都成立的缺少／新增已在契約的 missing／extra 中，
    # 不存在一致解讀時由單一的 ``INCONSISTENT_ARGUMENTS`` 硬錯誤說明，不逐一回報寫法差異
    if contract.has_ambiguity and (
        contract.status == "uncertain" or contract.inconsistent
    ):
        return candidates
    return frozenset()


def _analyze_guide_format(
    source: str,
    translated: str,
    newline_policy: NewlinePolicy,
    *,
    dialect: FormatDialect = "compatible",
) -> FormatAnalysis:
    from translation_tool.core.guide_format import (
        collect_guide_diagnostics,
        collect_guide_marks,
        guide_issues,
    )

    token_result = _analyze_token_format(
        source, translated, newline_policy, dialect=dialect
    )
    if not source:
        # 原文是空的就沒有結構可對照；只檢查一般 token（與舊的 guide_structure_issues 相同）
        return token_result
    source_marks = collect_guide_marks(source)
    target_marks = collect_guide_marks(translated)
    source_occurrences = list(token_result.source_occurrences)
    target_occurrences = list(token_result.target_occurrences)
    source_newlines = _newline_positions(source)
    target_newlines = _newline_positions(translated)
    source_occurrences.extend(
        _span(mark.identifier, mark.start, mark.end, source_newlines)
        for mark in source_marks
    )
    target_occurrences.extend(
        _span(mark.identifier, mark.start, mark.end, target_newlines)
        for mark in target_marks
    )
    source_occurrences.sort(key=lambda item: (item.start, item.end))
    target_occurrences.sort(key=lambda item: (item.start, item.end))
    guide_diagnostics = tuple(
        collect_guide_diagnostics(
            source,
            translated,
            source_marks=source_marks,
            target_marks=target_marks,
        )
    )
    return FormatAnalysis(
        source_occurrences=tuple(source_occurrences),
        target_occurrences=tuple(target_occurrences),
        diagnostics=token_result.diagnostics + guide_diagnostics,
        guide_issues=tuple(
            guide_issues(
                source,
                translated,
                source_marks=source_marks,
                target_marks=target_marks,
            )
        ),
    )


def _analyze_unimplemented_format(
    _source: str,
    _translated: str,
    _newline_policy: NewlinePolicy,
) -> FormatAnalysis:
    raise NotImplementedError("尚未提供此格式的格式分析器")


_ANALYZERS: dict[str, FormatAnalyzer] = {
    "token": _analyze_token_format,
    "guide": _analyze_guide_format,
    "unimplemented": _analyze_unimplemented_format,
}


def _resolve_analyzer(spec: AnalyzerSpec) -> tuple[FormatAnalyzer, str]:
    if isinstance(spec, str):
        try:
            return _ANALYZERS[spec], spec
        except KeyError as exc:
            raise ValueError(f"未知格式分析器：{spec}") from exc
    if not callable(spec):
        raise TypeError("格式分析器必須是已知名稱或 callable")
    return spec, getattr(spec, "__name__", "custom")


def _normalize_policy(policy: FormatKindPolicy) -> FormatKindPolicy:
    analyzer, default_name = _resolve_analyzer(policy.analyzer)
    return replace(
        policy,
        analyzer=analyzer,
        analyzer_name=policy.analyzer_name or default_name,
        has_structured_marks=policy.has_structured_marks or default_name == "guide",
    )


_POLICIES: dict[str, FormatKindPolicy] = {
    "lang": _normalize_policy(
        FormatKindPolicy(
            "lang",
            "lang",
            "lang",
            _analyze_token_format,
            "hard",
            analyzer_name="token",
        )
    ),
    "guide": _normalize_policy(
        FormatKindPolicy(
            "guide",
            "patchouli",
            "guide",
            _analyze_guide_format,
            "soft",
            analyzer_name="guide",
            has_structured_marks=True,
        )
    ),
    "patchouli": _normalize_policy(
        FormatKindPolicy(
            "patchouli",
            "patchouli",
            "patchouli",
            _analyze_guide_format,
            "soft",
            analyzer_name="guide",
            has_structured_marks=True,
        )
    ),
    # Advancement text follows the Patchouli cache route, but its format
    # contract is the token scanner and real line breaks remain significant.
    "advancement": _normalize_policy(
        FormatKindPolicy(
            "advancement",
            "patchouli",
            "advancement",
            _analyze_token_format,
            "hard",
            analyzer_name="token",
        )
    ),
    # KubeJS literals and FTB text are not ordinary lang values: they can
    # carry format tokens or hard line boundaries, so register their policy
    # explicitly instead of silently inheriting the legacy fallback.
    "kubejs_script": _normalize_policy(
        FormatKindPolicy(
            "kubejs_script",
            "kubejs",
            "kubejs",
            _analyze_display_slot_format,
            "hard",
            analyzer_name="token",
        )
    ),
    "kubejs_lang": _normalize_policy(
        FormatKindPolicy(
            "kubejs_lang",
            "kubejs",
            "kubejs",
            _analyze_display_slot_format,
            "hard",
            analyzer_name="token",
        )
    ),
    "ftb_quests": _normalize_policy(
        FormatKindPolicy(
            "ftb_quests",
            "ftbquests",
            "ftbquests",
            _analyze_display_slot_format,
            "hard",
            analyzer_name="token",
        )
    ),
    "ftb_quest_lang": _normalize_policy(
        FormatKindPolicy(
            "ftb_quest_lang",
            "ftbquests",
            "ftbquests",
            _analyze_display_slot_format,
            "hard",
            analyzer_name="token",
        )
    ),
}

_LEGACY_TOKEN_POLICY = _POLICIES["lang"]


def register_format_kind(policy: FormatKindPolicy) -> None:
    """Register a format policy and its analyzer strategy.

    New kinds provide their analyzer callable here; consumers do not need a
    kind-specific branch.  String analyzer names remain accepted only as a
    migration boundary for existing callers.
    """
    if not policy.kind or not policy.cache_type or not policy.prompt_profile:
        raise ValueError("格式 kind、cache route 與 prompt profile 不可為空")
    if policy.newline_policy not in {"hard", "soft"}:
        raise ValueError(f"未知換行策略：{policy.newline_policy}")
    _POLICIES[policy.kind] = _normalize_policy(policy)


def format_kind_policy(kind: str | None) -> FormatKindPolicy:
    """Return a registered policy or an explicit legacy token fallback.

    Older database rows can contain kinds introduced before the registry.  They
    retain the historical hard-newline token contract, but the returned policy
    marks this fallback explicitly so new kinds can be required to register an
    analyzer rather than silently inheriting one.
    """
    normalized = str(kind or "lang")
    policy = _POLICIES.get(normalized)
    if policy is not None:
        return policy
    return replace(
        _LEGACY_TOKEN_POLICY,
        kind=normalized,
        cache_type=normalized,
        is_legacy_fallback=True,
    )


def _raw_spans(occurrences: tuple[FormatSpan, ...]) -> list[tuple[str, int, int]]:
    return [(item.token, item.start, item.end) for item in occurrences]


# 手冊 Markdown 中原樣顯示的文字：行內程式碼（開闔的反引號數量相同，````%s````）與連結目標
_BACKTICK_RUN_RE = re.compile(r"`+")


def _link_target_regions(text: str) -> list[tuple[int, int]]:
    """連結目標 ``](...)`` 的範圍：目標內成對的括號與跳脫的括號不結束目標，不跨行。

    目標的結尾就是 ``](`` 的 ``(`` 配對到的 ``)``：整段只做一次括號配對，大量沒有閉合的
    ``](`` 也是線性時間。
    """
    pairs = _markdown_paren_pairs(text)
    regions: list[tuple[int, int]] = []
    start = text.find("](")
    while start >= 0:
        close = pairs.get(start + 1)
        if close is None:
            start = text.find("](", start + 2)
            continue
        regions.append((start, close + 1))
        start = text.find("](", close + 1)
    return regions


# 括號配對時要看的字元：跳脫序列（連同被跳脫的字元一起略過）、括號與換行
_MARKDOWN_PAREN_RE = re.compile(r"\\.|[()\n]", re.DOTALL)


def _markdown_paren_pairs(text: str) -> dict[int, int]:
    """同一行內 ``(`` 位置 → 配對的 ``)`` 位置；跳脫的括號不算，換行清空未配對的 ``(``。"""
    pairs: dict[int, int] = {}
    stack: list[int] = []
    for match in _MARKDOWN_PAREN_RE.finditer(text):
        char = match.group(0)
        if char == "(":
            stack.append(match.start())
        elif char == ")":
            if stack:
                pairs[stack.pop()] = match.start()
        elif char == "\n":
            stack.clear()
    return pairs


_BLANK_LINE_RE = re.compile(r"\n[ \t]*\n")


def _escaped(text: str, position: int) -> bool:
    """``text[position]`` 前面是否有奇數個反斜線（Markdown 跳脫）。"""
    count = 0
    while position - count > 0 and text[position - count - 1] == "\\":
        count += 1
    return count % 2 == 1


def _at_line_start(text: str, start: int) -> bool:
    """``text[start]`` 前面同一行只有最多三個空白（只看前四個字元，不回頭掃整行）。"""
    window = text[max(0, start - 4) : start]
    newline = window.rfind("\n")
    if newline >= 0:
        window = window[newline + 1 :]
    elif start > 3:
        return False
    return not window.strip(" ")


# 圍欄結尾那段反引號之後，同一行只能有空白
_FENCE_REST_RE = re.compile(r"[ \t]*(?:\r?\n|\Z)")


class _Fences:
    """圍欄程式碼區塊的開頭與結尾配對。

    開頭是行首三個以上的反引號；結尾是之後行首、長度不短於開頭、同一行後面只有空白的
    反引號。沒有結尾時不當成圍欄（照行內程式碼規則處理）。可以當結尾的反引號先列好，
    並記錄每個位置之後最長的結尾：找不到結尾時立即知道，找得到時掃過的範圍不會重複。
    """

    def __init__(self, text: str, runs: list[tuple[int, int]]) -> None:
        self._text = text
        self._runs = runs
        self._closers = [
            number
            for number, (start, end) in enumerate(runs)
            if end - start >= 3
            and _at_line_start(text, start)
            and _FENCE_REST_RE.match(text, end)
        ]
        longest = 0
        self._longest_after = [0] * (len(self._closers) + 1)
        for slot in range(len(self._closers) - 1, -1, -1):
            start, end = runs[self._closers[slot]]
            longest = max(longest, end - start)
            self._longest_after[slot] = longest

    def close(self, number: int) -> int | None:
        """``runs[number]`` 是圍欄的開頭時回傳結尾那段反引號的編號，否則回傳 None。"""
        start, end = self._runs[number]
        length = end - start
        if length < 3 or not _at_line_start(self._text, start):
            return None
        slot = bisect_right(self._closers, number)
        if self._longest_after[slot] < length:
            return None
        while True:
            later = self._closers[slot]
            close_start, close_end = self._runs[later]
            if close_end - close_start >= length:
                return later
            slot += 1


def _code_span_regions(text: str) -> list[tuple[int, int]]:
    """行內程式碼的範圍：開闔反引號數量相同，可以跨行但不跨空白行（段落）。

    每段反引號只看一次（依長度建索引找下一段同長度的反引號），長串沒有配對的反引號
    也是線性時間。
    """
    runs = [match.span() for match in _BACKTICK_RUN_RE.finditer(text)]
    by_length: dict[int, list[int]] = {}
    for number, (start, end) in enumerate(runs):
        by_length.setdefault(end - start, []).append(number)
    blanks = [match.start() for match in _BLANK_LINE_RE.finditer(text)]
    fences = _Fences(text, runs)
    regions: list[tuple[int, int]] = []
    number = 0
    while number < len(runs):
        start, end = runs[number]
        fence = fences.close(number)
        if fence is not None:
            # 圍欄程式碼區塊可以包含空白行，到同樣長度以上、單獨一行的反引號結束
            regions.append((start, runs[fence][1]))
            number = fence + 1
            continue
        if _escaped(text, start):
            # ``\``` 的第一個反引號是字面字元，不能開啟程式碼（結束的反引號不受跳脫影響）
            start += 1
            if start == end:
                number += 1
                continue
        same = by_length.get(end - start, ())
        following = bisect_right(same, number)
        if following < len(same):
            close = same[following]
            blank = bisect_left(blanks, end)
            if blank >= len(blanks) or blanks[blank] >= runs[close][0]:
                regions.append((start, runs[close][1]))
                number = close + 1
                continue
        number += 1
    return regions


def _markdown_literal_regions(text: str) -> list[tuple[int, int]]:
    """手冊中原樣顯示的範圍（行內程式碼與連結目標），依起點排序並合併重疊。"""
    regions = _code_span_regions(text) if "`" in text else []
    if "](" in text:
        regions += _link_target_regions(text)
    merged: list[tuple[int, int]] = []
    for start, end in sorted(regions):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


_MARKDOWN_BRACKET_RE = re.compile(r"\\.|[\[\]]", re.DOTALL)


def _markdown_link_spans(text: str) -> list[tuple[int, int]]:
    """完整 ``[文字](目標)`` 的目標範圍（不含圓括號）；只取含冒號、不含空白的目標。

    行內程式碼與跳脫的括號不算連結的括號；沒有對應左方括號的 ``](目標)`` 不算連結。
    """
    if "](" not in text:
        return []
    masked = list(text)
    for start, end in _code_span_regions(text) if "`" in text else ():
        masked[start:end] = "\0" * (end - start)
    visible = "".join(masked)
    closes = dict(_link_target_regions(visible))
    spans: list[tuple[int, int]] = []
    opened = resume = 0
    for match in _MARKDOWN_BRACKET_RE.finditer(visible):
        start, bracket = match.start(), match.group(0)
        if start < resume or len(bracket) > 1:
            continue
        if bracket == "[":
            opened += 1
            continue
        end = closes.get(start)
        resume = end or resume
        if not opened:
            continue
        opened -= 1
        target = text[start + 2 : end - 1] if end else ""
        if ":" in target and not re.search(r"\s", target):
            spans.append((start + 2, end - 1))
    return spans


def markdown_link_targets(text: str) -> list[str]:
    """依序取出 ``[文字](目標)`` 的頁面、物品與網址目標；顏色碼等沒有冒號的不算。"""
    return [text[start:end] for start, end in _markdown_link_spans(text)]


def drop_markdown_link_targets(text: str) -> str:
    """移除 :func:`markdown_link_targets` 會取出的目標，其他文字不變。"""
    parts: list[str] = []
    position = 0
    for start, end in _markdown_link_spans(text):
        parts.append(text[position:start])
        position = end
    return "".join([*parts, text[position:]])


def _mask_markdown_literals(text: str) -> str:
    """把行內程式碼與連結目標換成等長的 ``\0``，位置不變。"""
    regions = _markdown_literal_regions(text)
    if not regions:
        return text
    chars = list(text)
    for start, end in regions:
        chars[start:end] = "\0" * (end - start)
    return "".join(chars)


def _markdown_literal_tokens(text: str) -> Counter[str]:
    """位在行內程式碼或連結目標內的格式 token（手冊範例文字）。"""
    regions = _markdown_literal_regions(text)
    if not regions:
        return Counter()
    starts = [start for start, _end in regions]
    found: Counter[str] = Counter()
    for token, start, end in format_token_spans(text):
        slot = bisect_left(starts, start + 1) - 1
        if slot >= 0 and end <= regions[slot][1]:
            found[token] += 1
    return found


def runtime_printf_text(
    text: str, kind: str | None, *, dialect: FormatDialect = "compatible"
) -> str:
    """實際交給格式器的參數範圍：手冊類型把原樣顯示的範例文字換成等長空白，位置不變。

    參數契約、AI 提示詞的 printf 判定都依這個範圍，不各自判斷哪些 ``%`` 是範例。
    指定 java／minecraft 方言時字串整段交給格式器，不遮罩。
    """
    return _mask_markdown_literals(text) if _masks_examples(kind, dialect) else text


def _masks_examples(kind: str | None, dialect: FormatDialect) -> bool:
    """手冊類型在 compatible 方言下，範例文字不是交給格式器的參數。"""
    return dialect == "compatible" and format_kind_policy(kind).analyzer_name == "guide"


def printf_contract_for_kind(
    source: str,
    translated: str,
    kind: str | None,
    *,
    dialect: FormatDialect = "compatible",
) -> PrintfContract | None:
    """依類型建立兩側的參數契約；沒有 ``%`` 時回傳 None。

    手冊類型（``guide``、``patchouli`` 分析器）的行內程式碼（`` `%s` ``）與連結目標是原樣
    顯示的範例文字，不參與參數比對；它們的 token 數量仍由手冊分析器檢查（見
    ``runtime_printf_text``）。
    """
    if "%" not in source and "%" not in translated:
        return None
    if _masks_examples(kind, dialect):  # 同 ``runtime_printf_text``，兩側只查一次類型
        source = _mask_markdown_literals(source)
        translated = _mask_markdown_literals(translated)
    return compare_printf_contract(source, translated, dialect=dialect)


def _printf_contract_for(
    policy: FormatKindPolicy,
    analysis: FormatAnalysis,
    source: str,
    translated: str,
    dialect: FormatDialect = "compatible",
) -> PrintfContract | None:
    """有 ``%`` 時建立兩側的參數契約（即使 token 數量相同也要比對，``%s %d`` → ``%d %s``）。

    一般 token 分析器的出現位置就是共用掃描結果，直接沿用、不再掃描一次。
    """
    del analysis  # 參數契約與 token 分析共用同一份掃描快取（``scan_text``），不必傳遞
    if "%" not in source and "%" not in translated:
        return None
    return printf_contract_for_kind(source, translated, policy.kind, dialect=dialect)


def analyze_format_diagnostics(
    source: str,
    translated: str,
    *,
    kind: str = "lang",
    repair: bool = False,
    dialect: FormatDialect = "compatible",
) -> FormatDiagnosticsResult:
    """Analyze one translation using the registered kind policy.

    ``repair`` is part of the common contract so callers do not need separate
    token/guide gates.  Current policies share the same diagnostics for repair
    and normal validation; the flag is reserved for future repair-only rules.

    ``dialect`` 指定 token 掃描與參數契約的方言（預設 compatible）。只有確知字串直接交給
    Java Formatter 或 Minecraft 原生 translatable 時才指定；token 計數、參數契約、放寬與
    手冊範例檢查都使用同一個方言。
    """
    del repair
    source = source or ""
    translated = translated or ""
    policy = format_kind_policy(kind)
    analyzer = policy.analyzer
    if isinstance(analyzer, str):  # Defensive guard for hand-built policies.
        analyzer, _ = _resolve_analyzer(analyzer)
    if dialect == "compatible":
        analysis = analyzer(source, translated, policy.newline_policy)
    else:
        analysis = analyzer(source, translated, policy.newline_policy, dialect=dialect)
    diagnostics = analysis.diagnostics
    relaxed = relaxed_reset_identifiers(
        source,
        translated,
        {item.identifier for item in diagnostics},
        kind=policy.kind,
    )
    # 有 % 才可能有參數：即使 token 數量完全相同也要比對契約（``%s %d`` → ``%d %s``）
    contract = _printf_contract_for(policy, analysis, source, translated, dialect)
    positional = (
        relaxed_positional_identifiers(
            source,
            translated,
            {item.identifier for item in diagnostics},
            contract,
            kind=policy.kind,
            dialect=dialect,
        )
        if contract is not None
        else frozenset()
    )
    if relaxed or positional:
        diagnostics = tuple(
            item
            for item in diagnostics
            if item.identifier not in relaxed and item.identifier not in positional
        )
    added_literal_percent, diagnostics = _relax_added_literal_percent(
        contract, diagnostics
    )
    if contract is not None:
        diagnostics += printf_contract_diagnostics(
            contract, source, translated, (item.identifier for item in diagnostics)
        )
    diagnostics += guide_literal_diagnostics(
        source,
        translated,
        policy.kind,
        (item.identifier for item in diagnostics),
        dialect=dialect,
    )
    diagnostics += _component_diagnostics(source, translated, policy.kind)
    source_counts = Counter(item.token for item in analysis.source_occurrences)
    target_counts = Counter(item.token for item in analysis.target_occurrences)
    soft_newline_counts = None
    if policy.newline_policy == "soft":
        # 實際換行數量取自分析器已掃描的 token，不必再掃描一次文字
        lf_counts = (source_counts["\n"], target_counts["\n"])
        if lf_counts[0] != lf_counts[1]:
            soft_newline_counts = lf_counts
    return FormatDiagnosticsResult(
        source_text=source,
        target_text=translated,
        kind=policy.kind,
        source_counts=tuple(sorted(source_counts.items())),
        target_counts=tuple(sorted(target_counts.items())),
        source_occurrences=analysis.source_occurrences,
        target_occurrences=analysis.target_occurrences,
        diagnostics=diagnostics,
        guide_issues=analysis.guide_issues,
        soft_newline_counts=soft_newline_counts,
        relaxed_resets=tuple(sorted(relaxed)),
        printf_contract=contract,
        dialect=dialect,
        added_literal_percent=added_literal_percent,
    )


def _relax_added_literal_percent(
    contract: PrintfContract | None, diagnostics: tuple[FormatDiagnostic, ...]
) -> tuple[int, tuple[FormatDiagnostic, ...]]:
    """譯文多出的 ``%%`` 全部是執行期參數範圍內的字面百分號時，改為提示。

    回傳 (多出的數量, 移除該差異後的診斷)；不放寬時回傳 (0, 原診斷)。

    原文至少有一個參數引用（字串確實交給格式器）才放寬；``%%`` 不消耗參數，經過格式化時
    顯示一個 ``%``。token 層的差異與參數契約（執行期範圍，手冊範例已遮罩）的字面差異必須
    完全相同，範例文字中的 ``%%`` 差異照常回報。原文的 ``%%`` 被刪除仍是硬錯誤。
    """
    if (
        contract is None
        or not contract.target.literals
        or not contract.source.references
    ):
        return 0, diagnostics
    extra = [
        item
        for item in diagnostics
        if item.identifier == "%%" and item.direction == "extra"
    ]
    if len(extra) != 1:
        return 0, diagnostics
    delta = extra[0].target_count - extra[0].source_count

    def literals(parsed) -> int:
        return sum(1 for token, _start, _end in parsed.literals if token == "%%")

    runtime = literals(contract.target) - literals(contract.source)
    if delta <= 0 or runtime != delta:
        return 0, diagnostics
    return delta, tuple(item for item in diagnostics if item is not extra[0])


__all__ = [
    "ADVISORY_LABELS",
    "INCONSISTENT_ARGUMENTS",
    "AdvisoryCategory",
    "DiagnosticDirection",
    "FormatAdvisory",
    "FormatAnalysis",
    "FormatAnalyzer",
    "FormatDiagnostic",
    "FormatDiagnosticsResult",
    "FormatKindPolicy",
    "FormatSpan",
    "LocationConfidence",
    "analyze_format_diagnostics",
    "diagnostic_action",
    "format_identifier_label",
    "format_kind_policy",
    "guide_literal_diagnostics",
    "has_format_structure_marks",
    "printf_arguments",
    "printf_contract_diagnostics",
    "register_format_kind",
    "relaxed_positional_identifiers",
    "relaxed_reset_identifiers",
    "runtime_printf_text",
]
