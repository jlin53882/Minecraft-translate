"""Translation format quality and compatibility adapters for storage and UI."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping
from typing import Any

from translation_tool.core.format_diagnostics import (
    analyze_format_diagnostics,
    format_identifier_label,
    format_kind_policy,
    guide_literal_diagnostics,
    has_format_structure_marks,
    printf_contract_diagnostics,
    printf_contract_for_kind,
    relaxed_positional_identifiers,
    relaxed_reset_identifiers,
)
from translation_tool.core.format_tokens import (
    format_token_spans,
    format_tokens,
    token_category,
)
from translation_tool.core.guide_format import guide_issues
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


def token_issues_for_kind(
    source: str, translated: str, *, kind: str | None = None
) -> list[str]:
    """Validate protected tokens while applying the kind newline policy.

    reset 碼與 printf 參數換序的放寬規則與 ``analyze_format_diagnostics`` 相同，
    AI 重試判定（``lm_format_retry``）與最終寫入檢查才不會互相矛盾。
    """
    source, translated = source or "", translated or ""
    wanted = _token_counts_for_kind(source, kind)
    actual = _token_counts_for_kind(translated, kind)
    differing = {t for t in {*wanted, *actual} if wanted[t] != actual[t]}
    contract = printf_contract_for_kind(source, translated, kind)
    relaxed = relaxed_reset_identifiers(source, translated, differing, kind=kind)
    if contract is not None:
        relaxed |= relaxed_positional_identifiers(
            source, translated, differing, contract, kind=kind
        )
    for token in relaxed:
        wanted.pop(token, None)
        actual.pop(token, None)
    issues = _token_issues_from_counts(wanted, actual)
    if contract is not None:
        # token 數量相同、參數編號或型別卻對不上（``%s %d`` → ``%d %s``）也要重試
        issues += [
            item.legacy_message
            for item in printf_contract_diagnostics(
                contract, source, translated, differing - relaxed
            )
        ]
    # 手冊範例的 token 數量與執行期參數分開比對（合計相同也要回報）
    issues += [
        item.legacy_message
        for item in guide_literal_diagnostics(
            source, translated, kind, differing - relaxed
        )
    ]
    return issues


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
) -> list[str]:
    """Validate repair output with an explicit actual-newline policy."""
    result = analyze_format_diagnostics(
        source, translated, kind=kind or "lang", repair=True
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
) -> list[str]:
    """Return common format and Guide structure diagnostics as stable messages."""
    if repair:
        return repair_output_issues_for_kind(
            source,
            translated,
            kind=kind,
            allow_actual_newlines=True,
        )
    result = analyze_format_diagnostics(source, translated, kind=kind or "lang")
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


def printf_advisory_categories(
    source: str, translated: str, *, kind: str | None = None
) -> frozenset[str]:
    """參數相關的非阻擋提示類別（次數變動、順序調換、無法可靠解析），一次分析取得全部。

    沒有 ``%`` 時直接回傳空集合，不做完整分析。
    """
    if not source or not translated or ("%" not in source and "%" not in translated):
        return frozenset()
    result = analyze_format_diagnostics(source, translated, kind=kind or "lang")
    return _contract_advisory_categories(result.printf_contract)


def _contract_advisory_categories(contract) -> frozenset[str]:
    """參數契約的提示類別（與 ``advisory_items`` 的參數部分相同），不計算 reset 提示。"""
    if contract is None:
        return frozenset()
    categories = set()
    if contract.count_changes:
        categories.add("argument_count")
    if contract.reordered:
        categories.add("argument_order")
    if contract.status == "uncertain":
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
    advisories = _contract_advisory_categories(result.printf_contract)
    return frozenset({"mismatch" if mismatch else "consistent", *advisories})


def has_printf_advisory(
    source: str, translated: str, category: str, *, kind: str | None = None
) -> bool:
    return category in printf_advisory_categories(source, translated, kind=kind)


def matches_quality(
    source: str,
    translated: str,
    criteria: QualityFilter,
    key: str = "",
    *,
    kind: str | None = None,
) -> bool:
    """Match one quality filter while keeping the fast paths for large scans."""
    if not criteria.active:
        return True
    status = "mismatch" if criteria.status == "all" else criteria.status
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
