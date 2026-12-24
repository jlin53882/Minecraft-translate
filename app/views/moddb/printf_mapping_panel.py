"""校對畫面的 printf 參數對應與模擬預覽（附在共用的格式差異檢視器下方）。

所有資料直接取自共用診斷結果的 ``printf_contract``：這裡不掃描全文、不計算參數編號。
只在使用者展開時才建立內容；修改模擬值只重畫預覽，不重新分析格式、不修改譯文、
審核狀態，也不發起 AI 請求。
"""

from __future__ import annotations

from collections.abc import Callable

import flet as ft

from app.services_impl.moddb_format_diff_service import (
    FormatDiagnosticsResult,
    PrintfContract,
    PrintfParse,
    default_sample_value,
    simulate_printf,
)
from app.ui import design, kit
from app.ui.design import C
from app.ui.update_scope import update_regions

# 同一參數在原文、譯文、預覽都用同一顏色；另附編號文字，不只靠顏色辨識
_ARG_COLORS = (C.EM, C.DIA, C.ENCH, C.GOLD)
SIMULATION_NOTICE = "模擬參數，非遊戲實際傳入值；語意是否對應仍需人工判斷。"
# 逐一列出對應列與模擬值輸入框的參數上限（其餘以預設值模擬）
MAX_ARGUMENT_ROWS = 40
# 引用順序逐一上色的上限；展開後完整順序改以單一可選取文字顯示（不建數千個 span）
MAX_ORDER_SPANS = 60
# 硬錯誤與提示逐行列出的上限；其餘展開後合併成單一可選取文字
MAX_GRADE_LINES = 12
# 模擬預覽顯示的字元上限（完整文字在上方的原文／譯文欄位）
MAX_PREVIEW_CHARS = 4000
_STATUS_TEXT = {
    "equivalent": "參數契約一致",
    "mismatch": "參數契約不一致（硬錯誤）",
    "uncertain": "含無法可靠解析的格式寫法，未核對參數",
}


def _color(index: int) -> str:
    return _ARG_COLORS[(index - 1) % len(_ARG_COLORS)]


def _parse_value(raw: str, sample: str | float | bool) -> str | int | float | bool:
    """把輸入框文字轉成與預設模擬值同型別的值；轉不了就保留文字（預覽會顯示原 token）。"""
    if isinstance(sample, bool):
        return raw.strip().lower() in {"true", "1", "是"}
    if isinstance(sample, int):
        try:
            return int(raw)
        except ValueError:
            return raw
    if isinstance(sample, float):
        try:
            return float(raw)
        except ValueError:
            return raw
    return raw


class PrintfMappingPanel:
    """顯示兩側參數編號、格式描述、引用次數與順序，並以模擬值預覽顯示結果。"""

    def __init__(self, on_change: Callable[[], None] | None = None) -> None:
        self._on_change = on_change
        self._result: FormatDiagnosticsResult | None = None
        self._compared_with = ""
        self._values: dict[int, str | int | float | bool] = {}
        self._built_for: FormatDiagnosticsResult | None = None
        # 已展開的區塊（「order:原文」「grades」）；換到另一筆結果時清空
        self._expanded: set[str] = set()
        self.row = kit.SwitchRow(
            "顯示參數對應與模擬預覽",
            "以模擬值代入參數，比對原文與譯文的顯示結果",
            False,
            on_change=lambda _e: self._toggle(),
            divider=False,
        )
        self.body = ft.Column([], spacing=6)
        self.box = ft.Container(
            self.body,
            padding=12,
            bgcolor=C.PANEL2,
            border_radius=design.RADIUS_CONTROL,
            border=ft.Border.all(1, C.LINE),
            visible=False,
        )
        self.source_preview = ft.Text("", size=13, selectable=True, color=C.TEXT)
        self.target_preview = ft.Text("", size=13, selectable=True, color=C.TEXT)
        self.control = ft.Column([self.row, self.box], spacing=6, visible=False)

    @property
    def contract(self) -> PrintfContract | None:
        return None if self._result is None else self._result.printf_contract

    def update(
        self, result: FormatDiagnosticsResult, *, compared_with: str = ""
    ) -> None:
        """記下最新的診斷結果；收合時不建立任何內容。

        ``compared_with``：條目有兩份原文時，這裡只比對其中一份，填該原文的名稱；差異只列為
        單一原文的比對結果，不稱為硬錯誤（整體結論由檢視器上方的摘要顯示）。
        """
        self._compared_with = compared_with
        self._result = result
        contract = result.printf_contract
        # 只有 ``%n``／``%%`` 的文字也要能看模擬預覽（換行、字面百分號與它們的硬錯誤）
        self.control.visible = contract is not None and (
            contract.status != "none"
            or bool(contract.source.literals or contract.target.literals)
        )
        self.box.visible = self.control.visible and bool(self.row.value)
        if self.box.visible:
            self._build()

    def _toggle(self) -> None:
        self.box.visible = bool(self.row.value) and self.control.visible
        if self.box.visible:
            self._build()
        if self._on_change is not None:
            self._on_change()

    # ---------- 內容 ----------

    def _carried_value(
        self, contract: PrintfContract, index: int
    ) -> str | int | float | bool:
        """同一編號、型別相同時沿用使用者輸入的模擬值；型別改變（``%s`` → ``%d``）時換成新預設值。"""
        default = self._default(contract, index)
        previous = self._values.get(index)
        return previous if type(previous) is type(default) else default

    def _build(self) -> None:
        result, contract = self._result, self.contract
        if result is None or contract is None or self._built_for is result:
            return
        if self._built_for is not None and (
            self._built_for.source_text != result.source_text
            or self._built_for.target_text != result.target_text
        ):
            self._expanded.clear()
        if self._built_for is not None and (
            self._built_for.source_text != result.source_text
        ):
            # 原文不同就是換了條目：上一條目的模擬輸入不沿用（同一條目改譯文時才保留）
            self._values = {}
        self._built_for = result
        indexes = sorted(contract.source.by_index.keys() | contract.target.by_index)
        self._values = {
            index: self._carried_value(contract, index) for index in indexes
        }
        # 參數很多時只逐一列出前 MAX_ARGUMENT_ROWS 個（每個都要建對應列與輸入框）
        listed = indexes[:MAX_ARGUMENT_ROWS]
        hidden = len(indexes) - len(listed)
        self.body.controls = [
            self._status_line(result, contract),
            *self._grade_lines(result, expanded="grades" in self._expanded),
            kit.section_label("參數對應"),
            *(self._argument_row(contract, index) for index in listed),
            *(
                [
                    ft.Text(
                        f"另有 {hidden} 個參數未逐一列出，模擬預覽使用預設值",
                        size=11.5,
                        color=C.DIM,
                    )
                ]
                if hidden
                else []
            ),
            self._order_line("原文順序", contract.source),
            self._order_line("譯文順序", contract.target),
            kit.section_label("模擬預覽"),
            ft.Text(SIMULATION_NOTICE, size=11.5, color=C.DIM),
            ft.Row(
                [self._value_field(contract, index) for index in listed],
                wrap=True,
                spacing=8,
            ),
            kit.section_label("原文"),
            self.source_preview,
            kit.section_label("譯文"),
            self.target_preview,
        ]
        self._render_preview()

    @staticmethod
    def _default(contract: PrintfContract, index: int) -> str | int | float | bool:
        # 兩側所有引用都能用的模擬值（``%1$s (%1$d)`` 給整數，不受引用順序影響）
        conversions = {
            item.conversion
            for parsed in (contract.source, contract.target)
            for item in parsed.by_index.get(index, ())
        }
        return default_sample_value(conversions, index)

    def _status_line(
        self, result: FormatDiagnosticsResult, contract: PrintfContract
    ) -> ft.Text:
        hard = contract.status == "mismatch" or any(
            item.category == "placeholder" and item.identifier.startswith("%")
            for item in result.diagnostics
        )
        text = _STATUS_TEXT.get(contract.status, "")
        if hard and contract.status != "mismatch":
            text = "百分號或參數 token 不一致（硬錯誤）"
        color = C.RED if hard else (C.GOLD if contract.status == "uncertain" else C.EM)
        if self._compared_with:
            text = (
                f"只和「{self._compared_with}」比對：{text.replace('（硬錯誤）', '')}"
            )
            color = C.GOLD if hard else color
        return ft.Text(text, size=12.5, weight=ft.FontWeight.W_500, color=color)

    def _grade_lines(
        self, result: FormatDiagnosticsResult, *, expanded: bool
    ) -> list[ft.Control]:
        """硬錯誤與參數提示：前 MAX_GRADE_LINES 項逐行上色，其餘可展開成單一文字。"""
        heading, tone = (
            (f"與「{self._compared_with}」的差異", C.GOLD)
            if self._compared_with
            else ("硬錯誤", C.RED)
        )
        entries = [
            (f"{heading}：{item.summary}", tone)
            for item in result.diagnostics
            if item.category == "placeholder" and item.identifier.startswith("%")
        ]
        entries += [
            (f"{item.label}：{item.message}", C.GOLD)
            for item in result.advisory_items
            if item.category.startswith("argument")
            or item.category == "format_uncertain"
        ]
        lines: list[ft.Control] = [
            ft.Text(text, size=12, color=color, selectable=True)
            for text, color in entries[:MAX_GRADE_LINES]
        ]
        rest = entries[MAX_GRADE_LINES:]
        if rest:
            if expanded:
                lines.append(
                    ft.Text(
                        "\n".join(text for text, _color in rest),
                        size=12,
                        color=C.MUTED,
                        selectable=True,
                    )
                )
            lines.append(self._expand_button("grades", len(rest), "項", expanded))
        return lines

    def _expand_button(
        self, key: str, hidden: int, unit: str, expanded: bool
    ) -> ft.Control:
        label = "收合" if expanded else f"顯示其餘 {hidden:,} {unit}"
        return ft.TextButton(label, on_click=lambda _e: self._toggle_section(key))

    def _toggle_section(self, key: str) -> None:
        """展開／收合截斷的區塊：只重建這個面板，不重新分析格式。"""
        self._expanded ^= {key}
        self._built_for = None
        self._build()
        update_regions(self.body)

    @staticmethod
    def _tokens(parsed: PrintfParse, index: int) -> str:
        found = parsed.by_index.get(index, ())
        return "、".join(item.token for item in found) if found else "（無）"

    def _argument_row(self, contract: PrintfContract, index: int) -> ft.Control:
        source_specs = sorted(contract.source.specs.get(index, ()))
        target_specs = sorted(contract.target.specs.get(index, ()))
        same = source_specs == target_specs
        return ft.Row(
            [
                kit.chip(f"參數 {index}", "neutral", dot=True),
                ft.Container(
                    width=10, height=10, border_radius=5, bgcolor=_color(index)
                ),
                ft.Text(
                    f"原文 {self._tokens(contract.source, index)}"
                    f"（{len(contract.source.by_index.get(index, ()))} 次）"
                    f" → 譯文 {self._tokens(contract.target, index)}"
                    f"（{len(contract.target.by_index.get(index, ()))} 次）",
                    size=12.5,
                    color=C.TEXT if same else C.RED,
                    selectable=True,
                ),
                ft.Text(
                    "格式："
                    + ("、".join(f"%{s}" for s in source_specs) or "（無）")
                    + (
                        ""
                        if same
                        else " ≠ "
                        + ("、".join(f"%{s}" for s in target_specs) or "（無）")
                    ),
                    size=12,
                    color=C.MUTED if same else C.RED,
                ),
            ],
            spacing=8,
            wrap=True,
        )

    def _order_line(self, label: str, parsed: PrintfParse) -> ft.Control:
        """引用順序：前 MAX_ORDER_SPANS 個逐一上色；其餘展開後以單一可選取文字顯示。"""
        spans = [ft.TextSpan(f"{label}：", ft.TextStyle(color=C.MUTED))]
        references = parsed.references
        for item in references[:MAX_ORDER_SPANS]:
            spans.append(
                ft.TextSpan(
                    f"[{item.canonical[1:].split('$')[0]}]{item.token} ",
                    ft.TextStyle(color=_color(item.index), weight=ft.FontWeight.W_600),
                )
            )
        if not references:
            spans.append(ft.TextSpan("（無參數）", ft.TextStyle(color=C.DIM)))
        line = ft.Text(spans=spans, size=12.5, selectable=True)
        rest = references[MAX_ORDER_SPANS:]
        if not rest:
            return line
        key = f"order:{label}"
        expanded = key in self._expanded
        controls: list[ft.Control] = [line]
        if expanded:
            controls.append(
                ft.Text(
                    " ".join(
                        f"[{item.canonical[1:].split('$')[0]}]{item.token}"
                        for item in rest
                    ),
                    size=12,
                    color=C.MUTED,
                    selectable=True,
                )
            )
        controls.append(self._expand_button(key, len(rest), "個引用", expanded))
        return ft.Column(controls, spacing=2)

    def _value_field(self, contract: PrintfContract, index: int) -> ft.TextField:
        sample = self._default(contract, index)

        def changed(event) -> None:
            self._values[index] = _parse_value(str(event.control.value or ""), sample)
            self._render_preview()
            # 面板常位在隔離的編輯卡或對話框內，page.update() 走不到；直接更新預覽
            update_regions(self.source_preview, self.target_preview)

        return kit.text_field(
            f"參數 {index}",
            value=str(self._values[index]),
            width=150,
            on_change=changed,
        )

    def _render_preview(self) -> None:
        result, contract = self._result, self.contract
        if result is None or contract is None:
            return
        for control, text, parsed in (
            (self.source_preview, result.source_text, contract.source),
            (self.target_preview, result.target_text, contract.target),
        ):
            preview = simulate_printf(text, parsed, self._values)
            if preview.text is None:
                control.value = f"{_clip(text)}\n（無法模擬：{preview.reason}）"
                control.color = C.MUTED
            else:
                control.value = _clip(preview.text)
                control.color = C.TEXT


def _clip(text: str) -> str:
    """超過 MAX_PREVIEW_CHARS 的預覽只顯示開頭，並明示已截斷。"""
    if len(text) <= MAX_PREVIEW_CHARS:
        return text
    return (
        text[:MAX_PREVIEW_CHARS]
        + f"…\n（預覽已截斷：共 {len(text):,} 字，只顯示前 {MAX_PREVIEW_CHARS:,} 字）"
    )


__all__ = [
    "MAX_ARGUMENT_ROWS",
    "MAX_GRADE_LINES",
    "MAX_ORDER_SPANS",
    "MAX_PREVIEW_CHARS",
    "SIMULATION_NOTICE",
    "PrintfMappingPanel",
]
