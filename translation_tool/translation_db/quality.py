"""Translation format quality and compatibility adapters for storage and UI."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from translation_tool.core.format_diagnostics import (
    analyze_format_diagnostics,
    format_identifier_label,
    format_kind_policy,
    has_format_structure_marks,
)
from translation_tool.core.format_tokens import (
    FormatDialect,
    format_token_spans,
    format_tokens,
    token_category,
)
from translation_tool.core.guide_format import guide_issues
from translation_tool.translation_db.check_source import UNCERTAIN_SOURCE_STATUSES
from translation_tool.translation_db.models import (
    QUALITY_ADVISORY_STATUSES,
    QUALITY_TOKEN_CATEGORIES,
    QualityFilter,
    QualityIssueDelta,
)
from translation_tool.utils.species_names import (
    is_potential_species_name,
    is_species_candidate,
)


def _token_counts_for_kind(text: str, kind: str | None) -> Counter[str]:
    counts = format_tokens(text)
    if format_kind_policy(kind).newline_policy == "soft":
        counts.pop("\n", None)
    return counts


def _token_issues_from_counts(wanted: Counter[str], actual: Counter[str]) -> list[str]:
    """Compatibility adapter for callers that already computed token counts."""
    issues: list[str] = []
    for token in sorted(set(wanted) | set(actual)):
        delta = actual[token] - wanted[token]
        if delta:
            name = format_identifier_label(token, token_category(token))
            issues.append(
                f"{'多了' if delta > 0 else '少了'} {abs(delta)} 個「{name}」"
            )
    return issues


def token_issues(source: str, translated: str) -> list[str]:
    """Legacy token-only entry point backed by the common scanner."""
    return token_issues_for_kind(source, translated, kind="lang")


# token 類診斷（AI 重試檢查的範圍）；標記與色碼由最終寫入檢查（``translation_issues``）負責
_TOKEN_ISSUE_CATEGORIES = frozenset(
    {"placeholder", "minecraft", "patchouli", "newline", "other"}
)


def token_issues_for_kind(
    source: str,
    translated: str,
    *,
    kind: str | None = None,
    dialect: FormatDialect = "compatible",
) -> list[str]:
    """AI 重試判定用的 token 問題（受保護 token 與 printf 參數契約）。

    直接取自共用的 ``analyze_format_diagnostics``：reset 碼、參數換序的放寬與參數契約的
    硬錯誤和最終寫入檢查完全相同，不另外維護一套規則。
    """
    result = analyze_format_diagnostics(
        source or "", translated or "", kind=kind or "lang", dialect=dialect
    )
    return [
        item.legacy_message
        for item in result.diagnostics
        if item.category in _TOKEN_ISSUE_CATEGORIES
    ]


def guide_structure_issues(
    source: str, translated: str, *, kind: str | None
) -> list[str]:
    """Return Guide/Markdown hard-structure differences for structured kinds."""
    if not format_kind_policy(kind).has_structured_marks or not source:
        return []
    return guide_issues(source, translated or "")


def repair_input_issues(
    source: str, previous_translation: str
) -> tuple[bool, tuple[str, ...], bool]:
    """Legacy token-only repair gate."""
    return repair_input_issues_for_kind(source, previous_translation, kind="lang")


def repair_input_issues_for_kind(
    source: str, previous_translation: str, *, kind: str | None = None
) -> tuple[bool, tuple[str, ...], bool]:
    """Return repair eligibility, hard issues, and mixed-newline status."""
    # 修復預覽、套用 CAS 與 ModDB 品質篩選必須共用同一套格式診斷。
    # 舊版只呼叫 format_tokens，會漏掉 FTB Quests 的 ``&2``／``&l`` 色碼與
    # KubeJS 的自訂標記，造成資料庫可篩出條目，但修復預覽把它們當成正常譯文。
    policy = format_kind_policy(kind)
    result = analyze_format_diagnostics(
        source,
        previous_translation,
        kind=kind or "lang",
        repair=True,
    )
    newline_mismatch = dict(result.source_counts).get("\n", 0) != dict(
        result.target_counts
    ).get("\n", 0)
    # 只有真換行（identifier ``\n``）屬於可略過的換行差異；字面 ``\\n``（兩個字元）
    # 是必須原樣保留的 token，缺少時仍是硬性問題，與 ``repair_input_issues_from_counts`` 一致。
    hard_issues = tuple(
        issue.legacy_message
        for issue in result.diagnostics
        if not (issue.category == "newline" and issue.identifier == "\n")
    ) + tuple(result.extra_guide_issues)

    # Hard-newline formats keep the old behaviour: a newline-only mismatch is a
    # candidate that the caller may deliberately skip or include.  Guide and
    # Patchouli use soft newlines, so reflow alone is not a repair candidate.
    eligible = bool(hard_issues) or (
        newline_mismatch and policy.newline_policy == "hard"
    )
    return eligible, hard_issues, bool(newline_mismatch and hard_issues)


def repair_input_issues_from_counts(
    wanted: Counter[str], previous: Counter[str]
) -> tuple[bool, tuple[str, ...], bool]:
    """``repair_input_issues`` for callers that already counted tokens.

    只有數量可看，無法判斷 reset 是否可放寬，一律照數量比對。
    """
    newline_mismatch = wanted["\n"] != previous["\n"]
    wanted.pop("\n", None)
    previous.pop("\n", None)
    hard_issues = tuple(_token_issues_from_counts(wanted, previous))
    return (
        newline_mismatch or bool(hard_issues),
        hard_issues,
        bool(newline_mismatch and hard_issues),
    )


def repair_output_issues(source: str, translated: str) -> list[str]:
    """Legacy repair-output gate that allows actual newline count changes."""
    return repair_output_issues_for_kind(source, translated, kind="lang")


def _result_messages(result, source: str) -> list[str]:
    return [*result.legacy_messages, *_extra_guide_issues(result, source)]


def _extra_guide_issues(result, source: str) -> tuple[str, ...]:
    """Guide 硬結構訊息（分析結果已算好）；原文為空時與舊行為一致，不檢查結構。"""
    return result.extra_guide_issues if source else ()


def repair_output_issues_for_kind(
    source: str,
    translated: str,
    *,
    kind: str | None = None,
    allow_actual_newlines: bool = True,
    dialect: FormatDialect = "compatible",
) -> list[str]:
    """Validate repair output with an explicit actual-newline policy."""
    result = analyze_format_diagnostics(
        source, translated, kind=kind or "lang", repair=True, dialect=dialect
    )
    return [
        issue.legacy_message
        for issue in result.diagnostics
        if not (
            allow_actual_newlines
            and issue.category == "newline"
            and issue.identifier == "\n"
        )
    ] + list(_extra_guide_issues(result, source))


def translation_issues(
    source: str,
    translated: str,
    *,
    kind: str | None = None,
    repair: bool = False,
    dialect: FormatDialect = "compatible",
) -> list[str]:
    """Return common format and Guide structure diagnostics as stable messages."""
    if repair:
        return repair_output_issues_for_kind(
            source,
            translated,
            kind=kind,
            allow_actual_newlines=True,
            dialect=dialect,
        )
    result = analyze_format_diagnostics(
        source, translated, kind=kind or "lang", dialect=dialect
    )
    return _result_messages(result, source)


# 原文與譯文都沒有這些字元時不可能有格式差異，整批比對時略過完整分析以省時間
# （§ 色碼、% 格式符號、{ 與 $ 佔位符／巨集、< 標記、& 色碼、字面或實際換行）。
_FORMAT_HINT_RE = re.compile(r"[§%{$<&\\\n]")


def format_mismatches(
    sources: Mapping[str, Any],
    translations: Mapping[str, Any],
    *,
    kind: str | None = "lang",
) -> dict[str, list[str]]:
    """兩份「key → 文字」資料中，共同的 key 裡譯文與原文特殊字元不一致的條目。

    只比對雙方都是字串、原文非空且譯文不是空白的值；回傳 ``{key: [差異說明]}``。
    語系檔檢查（QC 頁）與語系合併的輸出驗證共用，規則與 ``translation_issues`` 相同。
    """
    found: dict[str, list[str]] = {}
    for key, source in sources.items():
        translated = translations.get(key)
        if not isinstance(source, str) or not isinstance(translated, str):
            continue
        if not source or not translated.strip():
            continue
        if not (_FORMAT_HINT_RE.search(source) or _FORMAT_HINT_RE.search(translated)):
            continue
        issues = translation_issues(source, translated, kind=kind)
        if issues:
            found[key] = issues
    return found


def _diagnostic_map(result):
    return {
        (issue.category, issue.identifier, issue.direction): (abs(issue.delta), issue)
        for issue in result.diagnostics
    }


def _token_issue_deltas_from_results(
    before_result, after_result
) -> tuple[QualityIssueDelta, ...]:
    before = _diagnostic_map(before_result)
    after = _diagnostic_map(after_result)
    deltas: list[QualityIssueDelta] = []
    for key in sorted(set(before) | set(after)):
        old_count, old_issue = before.get(key, (0, None))
        new_count, new_issue = after.get(key, (0, None))
        if old_count == new_count:
            continue
        selected = new_issue or old_issue
        assert selected is not None
        deltas.append(
            QualityIssueDelta(
                selected.identifier,
                selected.direction,
                old_count,
                new_count,
                category=selected.category,
                identifier=selected.identifier,
                display=selected.display_token,
            )
        )
    return tuple(deltas)


_RESET_HINT_RE = re.compile(r"[§&][rR]")


def _token_text_without_marks(text: str, kind: str) -> bool:
    """一般 token 分析器的類型，且文字沒有格式符號、自訂標記、色碼或尖括號。

    譯文的尖括號欄位（``<關閉>``）會影響標記比對，即使不是 ASCII 標記也不能略過分析。
    """
    text = text or ""
    return (
        format_kind_policy(kind).analyzer_name == "token"
        and "<" not in text
        and not has_format_structure_marks(text)
    )


def format_quality_comparison(
    source: str,
    before: str,
    after: str,
    *,
    kind: str | None = None,
) -> tuple[list[str], list[str], tuple[QualityIssueDelta, ...]]:
    """Compare batch quality through the common kind-aware diagnostics contract.

    一般 token 分析器的類型裡，譯文沒有任何格式符號、自訂標記或色碼時，分析結果只取決於
    原文：取代前後都沒有時兩次結果相同只算一次，原文也沒有時一定沒有問題，不必分析。
    原文含 reset 碼時例外：能否放寬 reset 要看譯文內容，兩邊都得分析。
    """
    kind = kind or "lang"
    plain = _token_text_without_marks(before, kind) and _token_text_without_marks(
        after, kind
    )
    if plain and not has_format_structure_marks(source or ""):
        return [], [], ()
    before_result = analyze_format_diagnostics(source, before, kind=kind)
    reuse = plain and not _RESET_HINT_RE.search(source or "")
    after_result = (
        before_result if reuse else analyze_format_diagnostics(source, after, kind=kind)
    )
    return (
        _result_messages(before_result, source),
        _result_messages(after_result, source),
        _token_issue_deltas_from_results(before_result, after_result),
    )


def token_quality_comparison(
    source: str,
    before: str,
    after: str,
    *,
    kind: str | None = None,
) -> tuple[list[str], list[str], tuple[QualityIssueDelta, ...]]:
    """Legacy name for :func:`format_quality_comparison`."""
    return format_quality_comparison(source, before, after, kind=kind)


def whitespace_note(text: str) -> str:
    """Describe leading/trailing whitespace without modifying stored text."""
    if not text or text == text.strip():
        return ""
    return "譯文前後有空白或換行，儲存時會原樣保留"


def quality_state(
    source: str, translated: str, *, kind: str | None = None
) -> tuple[str, tuple[str, ...], str]:
    """Return status, diagnostics and whitespace warning for one effective value."""
    if not source:
        return "unknown_source", (), whitespace_note(translated)
    if not translated:
        return "missing_translation", (), ""
    issues = tuple(translation_issues(source, translated, kind=kind))
    note = whitespace_note(translated)
    if issues:
        return "mismatch", issues, note
    return ("whitespace" if note else "consistent"), issues, note


# 一個具體的格式問題：(類別, 方向, 識別)；指南結構問題是 ("guide", "missing", 說明)
IssueKey = tuple[str, str, str]


# 一個具體的參數提示：(類別, 說明)；說明只由兩側的格式符號決定，可當作識別
AdvisoryKey = tuple[str, str]


def _printf_advisory_items(result) -> dict[AdvisoryKey, str]:
    """參數相關的具體提示（與 ``_printf_advisory_categories`` 同一組類別），不計算 reset 提示。"""
    items: dict[AdvisoryKey, str] = {}
    if result.added_literal_percent:
        note = f"譯文多了 {result.added_literal_percent} 個字面百分號「%%」"
        items[("literal_percent", note)] = note
    contract = result.printf_contract
    if contract is None:
        return items
    notes = [("argument_count", change.message) for change in contract.count_changes]
    if contract.reordered:
        notes.append(("argument_order", contract.order_note))
    # 逐一參數：兩個原文只有部分參數相同時，共同的那一個仍是共同提示
    notes += [
        ("argument_conversion", f"參數 {index} 的格式由 %d 改為 %s")
        for index in sorted(contract.conversions)
    ]
    if contract.has_uncertainty:
        notes.append(("format_uncertain", contract.uncertain_note))
    for category, note in notes:
        items[(category, note)] = note
    return items


@dataclass(frozen=True)
class _CountedIssue:
    """一個具體問題的數量與說明；``tail`` 為 None 時說明與數量無關（結構說明、參數缺漏）。"""

    count: int
    head: str
    tail: str | None = None

    def message(self, count: int) -> str:
        return self.head if self.tail is None else f"{self.head}{count}{self.tail}"


def _counted(item) -> _CountedIssue:
    if item.note is not None:
        # 結構說明（尖括號欄位、開闔順序）本身寫出兩側數量，數量差仍要保留供兩個依據對照
        return _CountedIssue(max(1, abs(item.delta)), item.note)
    action = "少了" if item.direction == "missing" else "多了"
    return _CountedIssue(abs(item.delta), f"{action} ", f" 個「{item.display_token}」")


def _format_issue_side(
    source: str, translated: str, kind: str | None
) -> tuple[dict[IssueKey, _CountedIssue], dict[AdvisoryKey, str]]:
    """一個比對依據的具體問題（識別 → 數量與說明）與具體參數提示。

    與 ``format_flag_statuses`` 判斷「不一致」的條件相同：沒有格式結構標記時參數差異只是提示。
    """
    if not source or not translated:
        return {}, {}
    policy = format_kind_policy(kind)
    marked = policy.has_structured_marks or (
        has_format_structure_marks(source) or has_format_structure_marks(translated)
    )
    if not marked and "%" not in source and "%" not in translated:
        return {}, {}
    result = analyze_format_diagnostics(source, translated, kind=kind or "lang")
    issues: dict[IssueKey, _CountedIssue] = {}
    if marked:
        arguments = _printf_argument_issues(result)
        for item in result.diagnostics:
            if arguments and _is_argument_diagnostic(item, result.printf_contract):
                continue  # 改以參數契約的具體參數識別（見 ``_printf_argument_issues``）
            issues[(item.category, item.direction, item.identifier)] = _counted(item)
        issues.update(
            (key, _CountedIssue(1, message)) for key, message in arguments.items()
        )
        for issue in result.extra_guide_issues:
            issues.setdefault(("guide", "missing", issue), _CountedIssue(1, issue))
    return issues, _printf_advisory_items(result)


def _is_argument_diagnostic(item, contract) -> bool:
    """以參數 token（``%s``、``%1$s``…，不含字面 ``%%``）為識別的診斷。"""
    if item.category != "placeholder" or contract is None:
        return False
    return any(
        item.identifier == reference.token
        for parsed in (contract.source, contract.target)
        for reference in parsed.references
    )


def _printf_argument_issues(result) -> dict[IssueKey, str]:
    """缺少或多出的參數，以解析後的編號與格式為識別（``%s`` 與 ``%1$s`` 是同一個參數）。

    只在兩側編號都確定、契約確實有缺少或多出的參數時使用；否則回傳空字典，
    沿用診斷的原始 token 識別（兩個原文寫法不同時保守列為來源間差異）。
    """
    contract = result.printf_contract
    if contract is None or not (
        contract.source.determined and contract.target.determined
    ):
        return {}
    found: dict[IssueKey, str] = {}
    # 譯文完全沒有引用的參數只以編號識別：兩個原文對它的格式描述不同（%s／%d）仍是同一個缺漏
    used = {item.index for item in contract.target.references if item.exact}
    for direction, groups in (("missing", contract.missing), ("extra", contract.extra)):
        action = "少了" if direction == "missing" else "多了"
        for group in groups:
            if group.index is None:
                return {}
            if direction == "missing" and group.index not in used:
                key = ("placeholder", direction, f"%{group.index}$")
                found[key] = f"少了參數 {group.index}"
                continue
            found[("placeholder", direction, group.identifier)] = (
                f"{action}{group.label}"
            )
    return found


def _split_counted(
    stored: dict[IssueKey, _CountedIssue], checked: dict[IssueKey, _CountedIssue]
) -> tuple[dict[IssueKey, str], dict[IssueKey, str], dict[IssueKey, str]]:
    """同一個問題兩邊數量不同時，較小的數量是共同部分，差額屬於數量較多的一邊。

    例如外語原文少了 2 個 §a、推定英文少了 1 個：共同「少了 1 個」，外語原文單邊多出 1 個。
    """
    shared: dict[IssueKey, str] = {}
    sides: tuple[dict[IssueKey, str], dict[IssueKey, str]] = ({}, {})
    for side, (own, other) in enumerate(((stored, checked), (checked, stored))):
        for key, issue in own.items():
            common = min(issue.count, other[key].count) if key in other else 0
            if common and side == 0:
                shared[key] = issue.message(common)
            if issue.count > common:
                sides[side][key] = issue.message(issue.count - common)
            elif side == 1 and common and issue.message(1) != other[key].message(1):
                # 同一個結構問題、兩邊的說明不同（例如欄位數量）：共同部分用外語原文的說明，
                # 推定英文的說明列為來源間差異
                sides[side][key] = issue.message(common)
    return shared, sides[0], sides[1]


# 可以互相替代的色碼：同一種寫法（§ 或 &）的 16 色，類別與格式檢查的診斷相同
_COLOR_CODE_CLASSES = {"minecraft": "§", "color": "&"}
_COLOR_CODE_CHARS = frozenset("0123456789abcdef")


def _color_code_class(key: IssueKey) -> str | None:
    category, _direction, identifier = key
    prefix = _COLOR_CODE_CLASSES.get(category)
    if (
        prefix is None
        or len(identifier) != 2
        or identifier[0] != prefix
        or identifier[1].lower() not in _COLOR_CODE_CHARS
    ):
        return None
    return category


def _color_code_balance(side: dict[IssueKey, _CountedIssue], category: str) -> int:
    """一個比對依據下，譯文同類色碼比原文多（正）或少（負）的淨數量。"""
    return sum(
        issue.count if key[1] == "extra" else -issue.count
        for key, issue in side.items()
        if _color_code_class(key) == category
    )


def _shared_color_omissions(
    stored: dict[IssueKey, _CountedIssue], checked: dict[IssueKey, _CountedIssue]
) -> tuple[
    dict[IssueKey, _CountedIssue], dict[IssueKey, _CountedIssue], dict[IssueKey, str]
]:
    """兩份原文色碼不同、譯文卻連色碼本身都少了：列為共同問題。

    外語原文 ``§bEnergia``、推定英文 ``§aEnergy``、譯文 ``能量``：兩邊指出的具體色碼不同，
    但兩邊的色碼數量都比譯文多。只在兩邊的同類色碼（§ 或 &，不含粗體、重設等格式碼）
    淨數量都少於原文時成立，數量取兩邊較小者，再扣掉已經是共同具體問題的部分；不推定
    哪一個色碼才正確。計入的單邊「少了」項目會從兩邊扣掉，避免同一個缺漏重複列出。
    回傳扣除後的兩邊問題與新增的共同問題。
    """
    stored, checked = dict(stored), dict(checked)
    shared: dict[IssueKey, str] = {}
    categories = {_color_code_class(key) for key in stored} & {
        _color_code_class(key) for key in checked
    }
    for category in sorted(categories - {None}):
        missing = sorted(
            key
            for key in stored.keys() | checked.keys()
            if key[1] == "missing" and _color_code_class(key) == category
        )
        common = {
            key: min(stored[key].count, checked[key].count)
            for key in missing
            if key in stored and key in checked
        }
        count = min(
            -_color_code_balance(stored, category),
            -_color_code_balance(checked, category),
        ) - sum(common.values())
        if count <= 0:
            continue
        removed: tuple[list[str], list[str]] = ([], [])
        for side, names in zip((stored, checked), removed, strict=True):
            remaining = count
            for key in missing:
                if key not in side or not remaining:
                    continue
                take = min(side[key].count - common.get(key, 0), remaining)
                if take <= 0:
                    continue
                remaining -= take
                names.append(key[2])
                left = side[key].count - take
                if left:
                    side[key] = replace(side[key], count=left)
                else:
                    del side[key]
        prefix = _COLOR_CODE_CLASSES[category]
        shared[(category, "missing", f"{prefix}色碼")] = (
            f"少了 {count} 個「{prefix}」色碼（兩份原文的色碼不同："
            f"外語原文 {'、'.join(removed[0])}，推定英文 {'、'.join(removed[1])}）"
        )
    return stored, checked, shared


def _split(stored: dict, checked: dict) -> tuple[dict, dict, dict]:
    """兩邊都有、只有儲存原文、只有推定英文的項目。"""
    return (
        {k: v for k, v in stored.items() if k in checked},
        {k: v for k, v in stored.items() if k not in checked},
        {k: v for k, v in checked.items() if k not in stored},
    )


@dataclass(frozen=True)
class SourcePairComparison:
    """譯文分別與儲存的外語原文、推定英文原文比對的結果（見 ``check_source``）。

    兩個依據都指出的同一個具體問題才算譯文的錯誤（``shared``）；只有一邊指出的問題通常是
    外語原文本身與英文不同（版本、段落、自行調整的格式），列為「來源間有差異」提示，
    不宣稱任一邊一致。參數提示同理：兩邊都有同一個具體提示（類別與說明相同）才是該提示，
    只有一邊有也算來源間差異。
    """

    shared: dict[IssueKey, str] = field(default_factory=dict)
    stored_only: dict[IssueKey, str] = field(default_factory=dict)
    checked_only: dict[IssueKey, str] = field(default_factory=dict)
    shared_advisory_items: dict[AdvisoryKey, str] = field(default_factory=dict)
    stored_only_advisories: dict[AdvisoryKey, str] = field(default_factory=dict)
    checked_only_advisories: dict[AdvisoryKey, str] = field(default_factory=dict)

    @property
    def shared_advisories(self) -> frozenset[str]:
        """兩邊都有的提示類別。"""
        return frozenset(category for category, _note in self.shared_advisory_items)

    @property
    def diverges(self) -> bool:
        return bool(
            self.stored_only
            or self.checked_only
            or self.stored_only_advisories
            or self.checked_only_advisories
        )

    def statuses(self) -> frozenset[str]:
        """品質旗標的格式狀態（與 ``format_flag_statuses`` 對單一原文的結果同類）。

        「一致」只在兩份原文都沒有指出任何特殊字元問題時成立；沒有共同問題但兩邊結果不同時
        只有「來源間有差異」，不算一致，批次審核與「特殊字元相符」篩選不會納入。
        """
        found = set(self.shared_advisories)
        if self.shared:
            found.add("mismatch")
        elif not self.diverges:
            found.add("consistent")
        if self.diverges:
            found.add("source_divergence")
        return frozenset(found)


def compare_source_pair(
    stored: str, checked: str, translated: str, *, kind: str | None = None
) -> SourcePairComparison | None:
    """以兩個比對依據檢查譯文；任一邊或譯文為空時回傳 None（沒有格式狀態）。"""
    if not stored or not checked or not translated:
        return None
    stored_issues, stored_advisories = _format_issue_side(stored, translated, kind)
    checked_issues, checked_advisories = _format_issue_side(checked, translated, kind)
    stored_issues, checked_issues, color_omissions = _shared_color_omissions(
        stored_issues, checked_issues
    )
    shared, stored_only, checked_only = _split_counted(stored_issues, checked_issues)
    shared.update(color_omissions)
    advisories = _split(stored_advisories, checked_advisories)
    return SourcePairComparison(
        shared=shared,
        stored_only=stored_only,
        checked_only=checked_only,
        shared_advisory_items=advisories[0],
        stored_only_advisories=advisories[1],
        checked_only_advisories=advisories[2],
    )


def _color_group(key: IssueKey) -> str:
    """同類色碼合併列出時的識別（見 ``_shared_color_omissions``）。"""
    return f"{_COLOR_CODE_CLASSES.get(_color_code_class(key) or '', '')}色碼"


def issues_for_keys(result, keys: Collection[IssueKey]) -> list:
    """把雙依據比對的問題識別對回單一原文診斷的項目（畫面標示位置用）。

    參數問題以編號識別（``%s`` 與 ``%1$s`` 都是參數 1），診斷則保留原始 token，要經由
    參數契約換算。
    """
    indexes = {
        (direction, int(found[1]))
        for category, direction, identifier in keys
        if category == "placeholder" and (found := re.match(r"%(\d+)\$", identifier))
    }
    contract = result.printf_contract
    references = (
        [*contract.source.references, *contract.target.references] if contract else []
    )
    return [
        item
        for item in result.issues
        if (key := (item.category, item.direction, item.identifier)) in keys
        # 兩份原文色碼不同而共同少了色碼（見 ``_shared_color_omissions``）
        or (_color_code_class(key), item.direction, _color_group(key)) in keys
        or (
            _is_argument_diagnostic(item, contract)
            and any(
                reference.token == item.identifier
                and (item.direction, reference.index) in indexes
                for reference in references
            )
        )
    ]


def pair_quality_state(
    stored: str, checked: str, translated: str, *, kind: str | None = None
) -> tuple[str, tuple[str, ...], str]:
    """``quality_state`` 的雙依據版本：只有兩邊都指出的問題才算不一致。"""
    if not stored:
        return "unknown_source", (), whitespace_note(translated)
    if not translated:
        return "missing_translation", (), ""
    pair = compare_source_pair(stored, checked, translated, kind=kind)
    issues = tuple(pair.shared.values()) if pair is not None else ()
    note = whitespace_note(translated)
    if issues:
        return "mismatch", issues, note
    if pair is not None and pair.diverges:
        # 沒有共同問題、但兩份原文的結果不同：不宣稱一致（清單列顯示來源差異提示）
        return "source_divergence", issues, note
    return ("whitespace" if note else "consistent"), issues, note


def _matches_source_pair(
    stored: str,
    checked: str,
    translated: str,
    criteria: QualityFilter,
    status: str,
    kind: str | None,
) -> bool:
    """以兩個比對依據判斷格式狀態（``matches_quality`` 對推定英文條目的分支）。"""
    pair = compare_source_pair(stored, checked, translated, kind=kind)
    if pair is None:
        return False
    if status == "source_divergence":
        return pair.diverges
    if status == "consistent":
        return "consistent" in pair.statuses()
    if status in QUALITY_ADVISORY_STATUSES:
        return status in pair.shared_advisories
    direction, category = criteria.direction, criteria.token_category
    if direction not in {"all", "missing", "extra"}:
        raise ValueError(f"未知 token 不一致方向：{direction}")
    if category not in QUALITY_TOKEN_CATEGORIES:
        raise ValueError(f"未知 token 類別：{category}")
    return any(
        (direction == "all" or issue_direction == direction)
        and (category == "all" or issue_category == category)
        for issue_category, issue_direction, _identifier in pair.shared
    )


def printf_advisory_categories(
    source: str, translated: str, *, kind: str | None = None
) -> frozenset[str]:
    """參數相關的非阻擋提示類別（次數變動、順序調換、無法可靠解析、格式改為 %s、
    新增字面百分號），一次分析取得全部。

    沒有 ``%`` 時直接回傳空集合，不做完整分析。
    """
    if not source or not translated or ("%" not in source and "%" not in translated):
        return frozenset()
    result = analyze_format_diagnostics(source, translated, kind=kind or "lang")
    return _printf_advisory_categories(result)


def _printf_advisory_categories(result) -> frozenset[str]:
    """參數相關的提示類別（與 ``advisory_items`` 中 reset 以外的類別相同），不計算 reset 提示。"""
    categories = {"literal_percent"} if result.added_literal_percent else set()
    contract = result.printf_contract
    if contract is None:
        return frozenset(categories)
    if contract.conversions:
        categories.add("argument_conversion")
    if contract.count_changes:
        categories.add("argument_count")
    if contract.reordered:
        categories.add("argument_order")
    if contract.has_uncertainty:
        categories.add("format_uncertain")
    return frozenset(categories & set(QUALITY_ADVISORY_STATUSES))


def format_flag_statuses(
    source: str, translated: str, *, kind: str | None = None
) -> frozenset[str]:
    """品質旗標重算用：``mismatch`` 或 ``consistent``，加上參數提示類別，一次分析取得。

    與 ``matches_quality`` 對這些狀態的判斷相同（含沒有任何格式標記時的快速路徑），
    只是不必為每個狀態各分析一次。
    """
    if not source or not translated:
        return frozenset()
    policy = format_kind_policy(kind)
    marked = policy.has_structured_marks or (
        has_format_structure_marks(source) or has_format_structure_marks(translated)
    )
    if not marked and "%" not in source and "%" not in translated:
        return frozenset({"consistent"})
    result = analyze_format_diagnostics(source, translated, kind=kind or "lang")
    mismatch = marked and bool(result.diagnostics or result.guide_issues)
    advisories = _printf_advisory_categories(result)
    return frozenset({"mismatch" if mismatch else "consistent", *advisories})


def has_printf_advisory(
    source: str, translated: str, category: str, *, kind: str | None = None
) -> bool:
    return category in printf_advisory_categories(source, translated, kind=kind)


# 推定英文條目以雙依據判斷的格式狀態
_PAIRED_STATUSES = frozenset(
    {"consistent", "mismatch", "source_divergence", *QUALITY_ADVISORY_STATUSES}
)


def matches_quality(
    source: str,
    translated: str,
    criteria: QualityFilter,
    key: str = "",
    *,
    kind: str | None = None,
    check_source: str | None = None,
    source_status: str | None = None,
) -> bool:
    """Match one quality filter while keeping the fast paths for large scans.

    ``check_source`` 是外語來源條目的推定英文原文（見 ``check_source``）。與 ``source`` 不同時，
    格式狀態（不一致／一致、參數提示、來源間差異）改用兩個依據一起判斷
    （``compare_source_pair``）；其他狀態仍以儲存的原文 ``source`` 判斷。
    ``source_status`` 是條目的來源狀態，``foreign_source`` 篩選依它判斷。
    """
    if not criteria.active:
        return True
    status = "mismatch" if criteria.status == "all" else criteria.status
    if status == "foreign_source":
        return source_status in UNCERTAIN_SOURCE_STATUSES
    paired = check_source is not None and check_source != source
    if status == "source_divergence" and not paired:
        return False
    if paired and status in _PAIRED_STATUSES:
        return _matches_source_pair(
            source, check_source, translated, criteria, status, kind
        )
    if status == "species_name":
        return bool(source) and is_species_candidate(key, source)
    if status == "species_format":
        return bool(source) and is_potential_species_name(source)
    if status == "unknown_source":
        return not source
    if status == "missing_translation":
        return bool(source) and not translated
    if status == "whitespace":
        return bool(translated) and bool(whitespace_note(translated))
    if status in QUALITY_ADVISORY_STATUSES:
        return has_printf_advisory(source, translated, status, kind=kind)
    if status not in {"consistent", "mismatch"} or not source or not translated:
        return False

    policy = format_kind_policy(kind)
    if not policy.has_structured_marks and not (
        has_format_structure_marks(source) or has_format_structure_marks(translated)
    ):
        return status == "consistent"

    if status == "consistent":
        return not translation_issues(source, translated, kind=kind)

    result = analyze_format_diagnostics(source, translated, kind=kind or "lang")
    structure_issues = result.guide_issues
    direction = criteria.direction
    if direction not in {"all", "missing", "extra"}:
        raise ValueError(f"未知 token 不一致方向：{direction}")
    category = criteria.token_category
    if category not in QUALITY_TOKEN_CATEGORIES:
        raise ValueError(f"未知 token 類別：{category}")
    if structure_issues and category in {"all", "guide"}:
        # Guide structure diagnostics do not have a separate FormatDiagnostic
        # direction.  They describe missing/invalid structure, so they belong
        # to the "少了 token" side when the user narrows the direction.
        if category == "guide":
            return direction in {"all", "missing"}
        if direction in {"all", "missing"}:
            return True

    def selected(direction_name: str) -> bool:
        return any(
            issue.direction == direction_name
            and (category == "all" or issue.category == category)
            for issue in result.diagnostics
        )

    return (direction in {"all", "missing"} and selected("missing")) or (
        direction in {"all", "extra"} and selected("extra")
    )


__all__ = [
    "format_mismatches",
    "format_quality_comparison",
    "format_token_spans",
    "format_tokens",
    "guide_structure_issues",
    "issues_for_keys",
    "matches_quality",
    "quality_state",
    "repair_input_issues",
    "repair_input_issues_for_kind",
    "repair_input_issues_from_counts",
    "repair_output_issues",
    "repair_output_issues_for_kind",
    "token_category",
    "token_issues",
    "token_issues_for_kind",
    "token_quality_comparison",
    "translation_issues",
    "whitespace_note",
]
