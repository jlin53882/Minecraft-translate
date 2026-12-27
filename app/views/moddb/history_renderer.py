"""History and per-source provenance rows for the Mod DB entry editor."""

from __future__ import annotations

import flet as ft

from app.services_impl.moddb_service import format_taipei_time
from app.services_impl.moddb_source_service import (
    REVIEW_BADGE_LABELS,
    source_catalog_for,
    source_label,
    source_tone,
)
from app.ui import kit
from app.ui.design import C
from app.views.moddb.history_dialog import open_history
from app.views.moddb.history_events import action_label
from app.views.moddb.text_compare import text_control


def render_history(panel, *, catalog=None) -> None:
    detail = panel.detail
    if detail is None:
        return
    catalog = catalog or source_catalog_for(panel.db())
    controls = [_history_event(panel, event, catalog) for event in detail.history]
    if detail.translations:
        controls.append(kit.section_label("各來源譯文"))
        controls.extend(
            _translation_row(row, catalog, detail.history)
            for row in detail.translations
        )
    panel.history_col.controls = [
        *(controls or [kit.hint_text("還沒有異動記錄")]),
        ft.Row(
            [
                kit.button(
                    "查看完整歷史",
                    "ghost",
                    size="sm",
                    icon=ft.Icons.MANAGE_SEARCH,
                    on_click=lambda _e: open_history(panel),
                )
            ]
        ),
    ]


def _history_event(panel, event, catalog) -> ft.Control:
    action = action_label(event.action)
    controls: list[ft.Control] = [
        ft.Row(
            [
                ft.Text(
                    f"{action}"
                    + (
                        f"・{source_label(event.source_id, catalog)}"
                        if event.action
                        in (
                            "quality_repair",
                            "quality_repair_review",
                            "revert",
                            "review_unmark",
                        )
                        and event.source_id is not None
                        else ""
                    )
                    + f"・{event.actor or '—'}",
                    size=11.5,
                    color=C.MUTED,
                ),
                ft.Text(format_taipei_time(event.at), size=11, color=C.DIM),
            ],
            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
            wrap=True,
        ),
    ]
    old, new = event.old_zh_tw or "", event.new_zh_tw or ""
    if old:
        controls.extend(
            [
                _labeled_text("原譯：", old, new, size=12.5, color=C.MUTED),
                _labeled_text("新譯：", new, old, size=12.5, color=C.TEXT),
            ]
        )
    else:
        controls.append(_labeled_text("譯文：", new, None, size=12.5, color=C.TEXT))
    _append_history_details(controls, panel, event)
    return ft.Column(
        controls,
        spacing=3,
        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
    )


def _labeled_text(label, text, base, *, size, color) -> ft.Control:
    """前綴放在文字片段之外的一行譯文；有 ``base`` 時標出字元差異，沒有時只標不可見字元。"""
    body = text_control(text, base, size=size, color=color)
    body.expand = True
    return ft.Row(
        [ft.Text(label, size=size, color=color), body],
        spacing=0,
        vertical_alignment=ft.CrossAxisAlignment.START,
    )


def _append_history_details(controls, panel, event) -> None:
    if event.note:
        controls.append(ft.Text(event.note, size=11, color=C.DIM))
    if event.prev_manual is not None:
        controls.append(
            ft.Text(
                f"取代前人工譯文：{event.prev_manual}",
                size=11,
                color=C.DIM,
                selectable=True,
            )
        )
    if event.action in (
        "manual",
        "review",
        "review_unmark",
        "quality_repair",
        "quality_repair_review",
    ):
        controls.append(
            kit.button(
                "還原這次修復"
                if event.action in ("quality_repair", "quality_repair_review")
                else "還原這次更新",
                "ghost",
                size="sm",
                on_click=lambda _e, history_id=event.id: panel._revert(history_id),
            )
        )
    elif event.action == "batch_replace":
        controls.append(
            kit.button(
                "整批還原這次取代",
                "ghost",
                size="sm",
                on_click=lambda _e, batch=event.batch: panel._revert_batch(batch),
            )
        )


def _translation_row(row, catalog, history) -> ft.Control:
    repaired_action = next(
        (
            event
            for event in history
            if event.source_id == row.source
            and event.new_revision == row.revision
            and event.action in ("quality_repair", "quality_repair_review")
        ),
        None,
    )
    provenance = (
        "AI 機翻修復・人工確認"
        if repaired_action and repaired_action.action == "quality_repair_review"
        else "AI 機翻修復"
        if repaired_action
        else None
    )
    return ft.Column(
        [
            ft.Row(
                [
                    kit.chip(
                        source_label(row.source, catalog), source_tone(row.source)
                    ),
                    *(
                        [
                            kit.chip(
                                badge,
                                "em" if row.review_status == "reviewed" else "gold",
                            )
                        ]
                        if (badge := REVIEW_BADGE_LABELS.get(row.review_status or ""))
                        else []
                    ),
                    *([kit.chip(provenance, "dia")] if provenance else []),
                    ft.Text(
                        f"首次 {format_taipei_time(row.created_at)} · "
                        f"更新 {format_taipei_time(row.updated_at)}",
                        size=10.5,
                        color=C.DIM,
                    ),
                ],
                spacing=8,
                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                wrap=True,
            ),
            text_control(row.zh_tw or "", size=12, show_diff=False),
        ],
        spacing=4,
        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
    )
