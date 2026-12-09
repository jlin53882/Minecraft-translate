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

# 同一參數在原文、譯文、預覽都用同一顏色；另附編號文字，不只靠顏色辨識
_ARG_COLORS = (C.EM, C.DIA, C.ENCH, C.GOLD)
SIMULATION_NOTICE = "模擬參數，非遊戲實際傳入值；語意是否對應仍需人工判斷。"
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
        self._values: dict[int, str | int | float | bool] = {}
        self._built_for: FormatDiagnosticsResult | None = None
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

    def update(self, result: FormatDiagnosticsResult) -> None:
        """記下最新的診斷結果；收合時不建立任何內容。"""
        self._result = result
        contract = result.printf_contract
        self.control.visible = contract is not None and contract.status != "none"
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
        self._built_for = result
        indexes = sorted(
            {item.index for item in contract.source.references}
            | {item.index for item in contract.target.references}
        )
        self._values = {
            index: self._carried_value(contract, index) for index in indexes
        }
        self.body.controls = [
            self._status_line(result, contract),
            *self._grade_lines(result),
            kit.section_label("參數對應"),
            *(self._argument_row(contract, index) for index in indexes),
            self._order_line("原文順序", contract.source),
            self._order_line("譯文順序", contract.target),
            kit.section_label("模擬預覽"),
            ft.Text(SIMULATION_NOTICE, size=11.5, color=C.DIM),
            ft.Row(
                [self._value_field(contract, index) for index in indexes],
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
        for item in (*contract.source.references, *contract.target.references):
            if item.index == index:
                return default_sample_value(item.conversion, index)
        return f"參數 {index}"

    @staticmethod
    def _status_line(
        result: FormatDiagnosticsResult, contract: PrintfContract
    ) -> ft.Text:
        hard = contract.status == "mismatch" or any(
            item.category == "placeholder" and item.identifier.startswith("%")
            for item in result.diagnostics
        )
        text = _STATUS_TEXT.get(contract.status, "")
        if hard and contract.status != "mismatch":
            text = "百分號或參數 token 不一致（硬錯誤）"
        color = C.RED if hard else (C.GOLD if contract.status == "uncertain" else C.EM)
        return ft.Text(text, size=12.5, weight=ft.FontWeight.W_500, color=color)

    @staticmethod
    def _grade_lines(result: FormatDiagnosticsResult) -> list[ft.Control]:
        lines: list[ft.Control] = [
            ft.Text(f"硬錯誤：{item.summary}", size=12, color=C.RED)
            for item in result.diagnostics
            if item.category == "placeholder" and item.identifier.startswith("%")
        ]
        lines += [
            ft.Text(f"{item.label}：{item.message}", size=12, color=C.GOLD)
            for item in result.advisory_items
            if item.category.startswith("argument")
            or item.category == "format_uncertain"
        ]
        return lines

    @staticmethod
    def _tokens(parsed: PrintfParse, index: int) -> str:
        found = [item.token for item in parsed.references if item.index == index]
        return "、".join(found) if found else "（無）"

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
                    f"（{sum(c for (i, _s), c in contract.source.counts.items() if i == index)} 次）"
                    f" → 譯文 {self._tokens(contract.target, index)}"
                    f"（{sum(c for (i, _s), c in contract.target.counts.items() if i == index)} 次）",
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

    @staticmethod
    def _order_line(label: str, parsed: PrintfParse) -> ft.Text:
        spans = [ft.TextSpan(f"{label}：", ft.TextStyle(color=C.MUTED))]
        for item in parsed.references:
            spans.append(
                ft.TextSpan(
                    f"[{item.index}]{item.token} ",
                    ft.TextStyle(color=_color(item.index), weight=ft.FontWeight.W_600),
                )
            )
        if not parsed.references:
            spans.append(ft.TextSpan("（無參數）", ft.TextStyle(color=C.DIM)))
        return ft.Text(spans=spans, size=12.5, selectable=True)

    def _value_field(self, contract: PrintfContract, index: int) -> ft.TextField:
        sample = self._default(contract, index)

        def changed(event) -> None:
            self._values[index] = _parse_value(str(event.control.value or ""), sample)
            self._render_preview()
            page = getattr(event, "page", None)
            if page is not None:
                page.update()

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
                control.value = f"{text}\n（無法模擬：{preview.reason}）"
                control.color = C.MUTED
            else:
                control.value = preview.text
                control.color = C.TEXT


__all__ = ["SIMULATION_NOTICE", "PrintfMappingPanel"]
