"""完整歷史視窗的內容：一筆歷史的卡片，以及回復預覽。只組畫面，不讀資料庫。"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

import flet as ft

from app.services_impl.moddb_history_service import (
    AFTER,
    BEFORE,
    HistoryEvent,
    HistoryRestorePreview,
    SourceState,
)
from app.services_impl.moddb_service import SRC_MANUAL, format_taipei_time
from app.services_impl.moddb_source_service import (
    REVIEW_BADGE_LABELS,
    source_label,
    source_tone,
)
from app.ui import design, kit
from app.ui.design import C
from app.views.moddb.text_compare import text_control

ACTION_LABELS = {
    "manual": "手動儲存（未審核）",
    "adopt": "沿用目前譯文",
    "review": "人工審核",
    "review_unmark": "解除人工審核",
    "review_migrate": "審核遷移",
    "review_clear": "審核標記退回（人工已修改）",
    "smart_review_apply": "智慧校對套用",
    "revert": "還原",
    "batch_replace": "批次取代",
    "batch_revert": "批次還原",
    "ai_retranslate": "AI 重翻",
    "quality_repair": "特殊字元修復",
    "quality_repair_review": "AI 機翻修復・人工確認",
}
_ARCHIVE_REASONS = {
    "retention": "超出保留筆數",
    "entry_deleted": "條目被刪除",
    "variant_deleted": "其他原文被刪除",
}


@dataclass(frozen=True)
class EventActions:
    """``restore`` 收到紀錄與 ``before``／``after``；``to_editor`` 收到要帶入的譯文。"""

    restore: Callable[[HistoryEvent, str], None]
    to_editor: Callable[[str], None]


def action_label(action: str) -> str:
    return ACTION_LABELS.get(action, "其他異動")


def _status_label(status: str | None, source: int | None = None) -> str:
    if not status and source == SRC_MANUAL:
        status = "legacy_unknown"  # 人工譯文沒有標記時，系統視為舊版已審核
    if status == "unreviewed":
        return "未審核"
    return REVIEW_BADGE_LABELS.get(status or "", "") or "沒有審核狀態"


def _line(label: str, text: str, base: str | None = None) -> ft.Control:
    body = text_control(text, base, size=12.5, color=C.TEXT)
    body.expand = True
    return ft.Row(
        [ft.Text(label, size=12, color=C.MUTED), body],
        spacing=0,
        vertical_alignment=ft.CrossAxisAlignment.START,
    )


def _header(event: HistoryEvent, catalog) -> ft.Control:
    raw = event.raw
    tags = [
        kit.chip(source_label(event.source, catalog), source_tone(event.source))
        if event.source is not None
        else kit.chip("來源沒有紀錄", "gold")
    ]
    if event.is_variant:
        tags.append(kit.chip("其他原文", "dia"))
    if event.origin:
        tags.append(kit.chip(f"原條目：{event.origin[-1]}", "gold"))
    if event.archived_at:
        reason = _ARCHIVE_REASONS.get(event.archive_reason, "原因不明")
        when = format_taipei_time(event.archived_at)
        tags.append(kit.chip(f"{when} 封存：{reason}", "neutral"))
    if event.copies > 1:
        tags.append(
            kit.chip(
                f"{event.copies} 份相同紀錄",
                "neutral",
                tooltip="同一次操作的副本，例如合併條目時複製的；勾選「逐份顯示」可以分開看",
            )
        )
    return ft.Row(
        [
            ft.Text(
                f"{action_label(raw['action'])}・{raw['actor'] or '—'}",
                size=12.5,
                color=C.TEXT,
            ),
            ft.Text(format_taipei_time(raw["at"]), size=11.5, color=C.DIM),
            *tags,
        ],
        spacing=8,
        run_spacing=4,
        wrap=True,
    )


def _review_states(event: HistoryEvent) -> list[tuple[str | None, str | None]]:
    """操作前後的（審核狀態, 校驗者）；其他原文的歷史用不同的欄位名稱。"""
    old = "old" if event.is_variant else "prev"
    return [
        (event.raw[f"{side}_review_status"], event.raw[f"{side}_checker"])
        for side in (old, "new")
    ]


def _details(event: HistoryEvent) -> list[ft.Control]:
    raw = event.raw
    lines = []
    if event.is_variant:
        lines.append(_line("其他原文：", raw.get("variant_en_us") or ""))
    old, new = raw["old_zh_tw"] or "", raw["new_zh_tw"] or ""
    if old:
        lines.append(_line("原譯：", old, new))
    lines.append(_line("新譯：", new, old or None))
    old_state, new_state = _review_states(event)
    if old_state != new_state:
        lines.append(
            kit.hint_text(
                f"審核：{_review_text(*old_state)}，改為 {_review_text(*new_state)}"
            )
        )
    lines.append(kit.hint_text(f"批次 {raw['batch']}"))
    if raw.get("note"):  # 其他原文的歷史沒有備註欄位
        lines.append(kit.hint_text(raw["note"]))
    return lines


def _review_text(status: str | None, checker: str | None) -> str:
    if status is None and checker is None:
        return "沒有紀錄"
    detail = "校驗者沒有紀錄" if checker is None else checker
    return _status_label(status) + (f"（{detail}）" if detail else "")


def _raw_view(event: HistoryEvent) -> ft.Control:
    text = json.dumps(
        {"資料表": event.table, **event.raw}, ensure_ascii=False, indent=2
    )
    return ft.ExpansionTile(
        title=ft.Text("原始紀錄", size=12, color=C.MUTED),
        controls=[kit.mono_text(text, size=11, selectable=True)],
        expanded=False,
        dense=True,
    )


def _event_buttons(event: HistoryEvent, actions: EventActions) -> list[ft.Control]:
    buttons, problems = [], []
    if not event.view_only:
        for side, label in ((BEFORE, "回到操作前…"), (AFTER, "回到操作後…")):
            problem = event.restore_problem(side)
            if problem:
                problems.append(f"不能{label.rstrip('…')}：{problem}")
                continue
            buttons.append(
                kit.button(
                    label,
                    "secondary",
                    size="sm",
                    on_click=lambda _e, side=side: actions.restore(event, side),
                )
            )
    else:
        problems.append(event.view_only)
    if not event.is_variant:
        for text, label in (
            (event.raw["old_zh_tw"], "把原譯帶入編輯器"),
            (event.raw["new_zh_tw"], "把新譯帶入編輯器"),
        ):
            if text:
                buttons.append(
                    kit.button(
                        label,
                        "ghost",
                        size="sm",
                        tooltip="只填入輸入框；儲存後是未審核的人工譯文",
                        on_click=lambda _e, text=text: actions.to_editor(text),
                    )
                )
    controls: list[ft.Control] = [
        kit.hint_text(problem) for problem in dict.fromkeys(problems)
    ]
    if buttons:
        controls.append(ft.Row(buttons, spacing=8, wrap=True))
    return controls


def _panel(controls: list[ft.Control]) -> ft.Container:
    return ft.Container(
        ft.Column(
            controls,
            spacing=5,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        ),
        padding=12,
        border=ft.Border.all(1, C.LINE),
        border_radius=design.RADIUS_CARD,
    )


def event_card(event: HistoryEvent, catalog, actions: EventActions) -> ft.Control:
    """一筆歷史：操作、來源、前後差異、不能回復的原因與可用的動作。"""
    return _panel(
        [
            _header(event, catalog),
            *_details(event),
            *_event_buttons(event, actions),
            _raw_view(event),
        ]
    )


def _state_lines(
    title: str, state: SourceState, other: SourceState, source: int
) -> list:
    if not state.exists:
        return [ft.Text(f"{title}：沒有這個來源", size=12.5, color=C.TEXT)]
    base = other.zh_tw if other.exists else None
    return [
        _line(f"{title}：", state.zh_tw, base),
        kit.hint_text(
            f"審核：{_status_label(state.review_status, source)}"
            + (f"（{state.checker}）" if state.checker else "")
        ),
    ]


def _effective_text(effective, catalog) -> str:
    if effective is None:
        return "沒有生效譯文"
    return (
        f"{effective.zh_tw}（{source_label(effective.source, catalog)}，"
        f"{_status_label(effective.review_status, effective.source)}）"
    )


def _outcome(preview: HistoryRestorePreview) -> str:
    before, after = preview.effective_before, preview.effective_after
    if before == after:
        return "生效譯文不會改變：目前由其他來源生效，或內容相同。"
    if after is None:
        return "回復後這個條目沒有生效譯文。"
    if after.source != preview.source:
        return "回復後改由其他來源接替生效。"
    return "回復後由這個來源生效。"


def restore_preview(preview: HistoryRestorePreview, catalog) -> ft.Control:
    """回復前要確認的內容。"""
    side = "操作前" if preview.side == BEFORE else "操作後"
    controls: list[ft.Control] = [
        ft.Text(
            f"把「{source_label(preview.source, catalog)}」回到這次{side}的內容",
            size=14,
            color=C.TEXT,
        ),
        _line("目前原文：", preview.event.entry.en_us or "（原文未知）"),
        *_state_lines("目前", preview.current, preview.target, preview.source),
        *_state_lines("回復成", preview.target, preview.current, preview.source),
        kit.section_label("生效譯文"),
        kit.hint_text(f"目前：{_effective_text(preview.effective_before, catalog)}"),
        kit.hint_text(f"回復後：{_effective_text(preview.effective_after, catalog)}"),
        kit.hint_text(_outcome(preview)),
    ]
    if not preview.target.exists:
        controls.append(kit.hint_text("紀錄證明當時沒有這個來源，回復會刪除它的譯文。"))
    if preview.problem:
        controls.append(kit.hint_text(preview.problem, error=True))
    else:
        controls.append(
            kit.hint_text(
                "只改這一個來源；其他來源、其他版本與其他原文都不動。"
                "回復會新增一筆歷史，原本的紀錄都保留。"
            )
        )
    return _panel(controls)


__all__ = [
    "ACTION_LABELS",
    "EventActions",
    "action_label",
    "event_card",
    "restore_preview",
]
