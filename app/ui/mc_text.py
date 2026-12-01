"""app/ui/mc_text.py：Minecraft 格式碼轉成 Flet 的文字片段，給樣式預覽用。

純函式、不依賴 Page。預設只認 ``§``（資源包描述）；``ampersand=True`` 時也認 ``&``
（FTB Quests 等欄位）。支援顏色碼 0-9 a-f、粗體 l、斜體 o、底線 n、刪除線 m、重設 r；
隨機字 k 沒有視覺效果，只把格式碼拿掉。格式碼的解析規則由
``translation_tool.core.minecraft_format`` 決定。
"""

from __future__ import annotations

import flet as ft

from app.services_impl.minecraft_format_service import styled_runs

# 顏色碼 → 顯示色（取自 Minecraft 官方色票）
MC_COLORS = {
    "0": "#000000",
    "1": "#0000AA",
    "2": "#00AA00",
    "3": "#00AAAA",
    "4": "#AA0000",
    "5": "#AA00AA",
    "6": "#FFAA00",
    "7": "#AAAAAA",
    "8": "#555555",
    "9": "#5555FF",
    "a": "#55FF55",
    "b": "#55FFFF",
    "c": "#FF5555",
    "d": "#FF55FF",
    "e": "#FFFF55",
    "f": "#FFFFFF",
}


def parse_mc_text(text: str, *, ampersand: bool = False) -> list[dict]:
    """把含格式碼的字串切成 ``[{"text", "color", "bold", "italic", "underline", "strike"}]``。

    顏色碼會重設格式（跟遊戲行為一致）；``r`` 重設全部。未知的碼原樣保留（不吃掉字元）。
    """
    return [
        {
            "text": run.text,
            "color": MC_COLORS.get(run.style.color),
            "bold": run.style.bold,
            "italic": run.style.italic,
            "underline": run.style.underline,
            "strike": run.style.strikethrough,
        }
        for run in styled_runs(text, ampersand=ampersand)
    ]


def _decoration(segment: dict) -> ft.TextDecoration | None:
    """底線與刪除線可以同時套用。"""
    if segment["underline"] and segment["strike"]:
        return ft.TextDecoration.UNDERLINE | ft.TextDecoration.LINE_THROUGH
    if segment["underline"]:
        return ft.TextDecoration.UNDERLINE
    return ft.TextDecoration.LINE_THROUGH if segment["strike"] else None


def mc_text_spans(
    text: str,
    default_color: str | None = None,
    size: float = 13,
    *,
    ampersand: bool = False,
) -> list[ft.TextSpan]:
    """``parse_mc_text`` 的結果轉成 ``ft.TextSpan`` 列表。"""
    spans = []
    for seg in parse_mc_text(text, ampersand=ampersand):
        color = seg["color"] or default_color
        spans.append(
            ft.TextSpan(
                seg["text"],
                style=ft.TextStyle(
                    size=size,
                    color=color,
                    weight=ft.FontWeight.BOLD if seg["bold"] else None,
                    italic=seg["italic"],
                    decoration=_decoration(seg),
                    # 不指定時用佈景主題的線色，淺色預覽底上會看不見
                    decoration_color=color,
                ),
            )
        )
    return spans
