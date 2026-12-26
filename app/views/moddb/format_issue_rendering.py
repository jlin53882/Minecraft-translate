"""Shared presentation helpers for format diagnostics."""

from __future__ import annotations

from collections.abc import Iterable

import flet as ft

from app.services_impl.moddb_format_diff_service import (
    ADVISORY_LABELS,
    FormatDiagnostic,
    FormatDiagnosticsResult,
    FormatSpan,
    SourcePairComparison,
    compare_source_pair,
    diagnostic_action,
)
from app.ui.design import C


def diagnostic_tone(issue: FormatDiagnostic) -> str:
    return "red" if issue.direction == "extra" else "gold"


def diagnostic_label(issue: FormatDiagnostic) -> str:
    if issue.category == "newline" and issue.identifier == "\n":
        return f"換行數量不一致 · 原文 {issue.source_count} / 譯文 {issue.target_count}"
    action = diagnostic_action(issue)
    return f"{action} {issue.display_token} × {abs(issue.delta)}"


CHECK_SOURCE_LABEL = "推定英文原文（同 namespace 模組語言檔）"


def editor_hint_notes(
    result: FormatDiagnosticsResult | None, pair: SourcePairComparison | None = None
) -> list[str]:
    """編輯框下方提示列的格式說明：阻擋問題、可重排換行與需人工確認事項。

    ``pair`` 是外語來源條目另與推定英文比對的結果（``entry_source_pair``）：此時阻擋問題與
    參數提示只列兩個原文都指出的項目，只有一邊指出的逐項標明是哪一邊（見 ``_pair_notes``）。
    """
    if result is None:
        return []
    if pair is not None:
        return _pair_notes(result, pair)
    notes: list[str] = []
    if result.legacy_messages:
        notes.append("與原文的特殊字元不一致：" + "、".join(result.legacy_messages))
    if result.soft_newline_note:
        notes.append(result.soft_newline_note)
    if result.extra_guide_issues:
        notes.append("指南標記與原文不一致：" + "、".join(result.extra_guide_issues))
    notes.extend(f"需人工確認：{item.display}" for item in result.advisory_items)
    return notes


def entry_source_pair(entry, text: str) -> SourcePairComparison | None:
    """有推定英文原文（``EntryRow.check_source``）的條目以兩個原文比對；其餘回傳 None。"""
    check = getattr(entry, "check_source", None)
    if entry is None or check is None or not text.strip():
        return None
    return compare_source_pair(entry.en_us, check, text, kind=entry.kind)


def _pair_notes(
    result: FormatDiagnosticsResult, pair: SourcePairComparison
) -> list[str]:
    """雙原文比對的提示：共同問題照常列出，只有一邊指出的項目標明來源、不要求二次確認。"""
    notes: list[str] = []
    if pair.shared:
        notes.append(
            "與外語原文及推定英文原文的特殊字元都不一致："
            + "、".join(pair.shared.values())
        )
    elif pair.diverges:
        notes.append(
            "未發現兩份原文共同指出的問題，但兩者的比對結果不同，格式未確認完全一致："
        )
    if result.soft_newline_note:
        notes.append(result.soft_newline_note)
    notes.extend(
        f"需人工確認：{item.display}"
        for item in result.advisory_items
        if item.category in {"reset", "hidden_character"}
    )
    notes.extend(
        f"需人工確認：【{ADVISORY_LABELS[category]}】{note}"
        for (category, note) in pair.shared_advisory_items
    )
    for side, issues, advisories in (
        (
            CHECK_SOURCE_LABEL,
            pair.checked_only,
            pair.checked_only_advisories,
        ),
        ("外語原文", pair.stored_only, pair.stored_only_advisories),
    ):
        items = [
            *issues.values(),
            *(
                f"【{ADVISORY_LABELS[category]}】{note}"
                for category, note in advisories
            ),
        ]
        if items:
            notes.append(f"僅{side}指出（不需二次確認）：" + "、".join(items[:3]))
    return notes


def highlight_targets(
    issues: Iterable[FormatDiagnostic], direction: str
) -> tuple[list[FormatSpan], set[str]]:
    """一側要標示的位置與標記名稱：缺少的看原文，多出的看譯文。"""
    selected = [issue for issue in issues if issue.direction == direction]
    spans = sorted(
        (span for issue in selected for span in issue.highlight_occurrences),
        key=lambda span: (span.start, span.end),
    )
    return spans, {span.token for span in spans}


def diagnostic_spans(
    text: str,
    occurrences: Iterable[FormatSpan],
    affected_identifiers: set[str],
    *,
    highlight: bool = True,
    issue_color: str = C.RED,
    show_line_breaks: bool = False,
) -> list[ft.TextSpan]:
    """Render original text and emphasize only known diagnostic occurrences.

    缺少（金色）與多出（紅色）都加底色，長文字裡也看得出位置。
    """
    issue_background = {C.RED: C.RED_BG, C.GOLD: C.GOLD_BG}.get(issue_color)

    def visible(value: str) -> str:
        return (
            value.replace("\r\n", "\n").replace("\n", "↵\n")
            if show_line_breaks
            else value
        )

    if not highlight:
        return [ft.TextSpan(visible(text or "（無）"))]
    spans: list[ft.TextSpan] = []
    cursor = 0
    for occurrence in occurrences:
        if occurrence.start < cursor:
            continue
        if occurrence.start > cursor:
            spans.append(ft.TextSpan(visible(text[cursor : occurrence.start])))
        raw = text[occurrence.start : occurrence.end]
        affected = occurrence.token in affected_identifiers
        style = ft.TextStyle(
            color=issue_color if affected else C.TEXT,
            weight=ft.FontWeight.W_700 if affected else None,
            bgcolor=issue_background if affected else None,
        )
        spans.append(ft.TextSpan(visible(raw), style=style))
        cursor = occurrence.end
    if cursor < len(text):
        spans.append(ft.TextSpan(visible(text[cursor:])))
    return spans or [ft.TextSpan(visible(text or "（無）"))]


def quality_issue_summary(
    issues: Iterable[str],
    whitespace_note: str = "",
) -> tuple[str, ...]:
    """Normalize row/review summaries without changing persisted diagnostics."""
    values = [*issues]
    if whitespace_note:
        values.append(whitespace_note)
    return tuple(values)


__all__ = [
    "CHECK_SOURCE_LABEL",
    "diagnostic_label",
    "diagnostic_spans",
    "diagnostic_tone",
    "editor_hint_notes",
    "entry_source_pair",
    "highlight_targets",
    "quality_issue_summary",
]
