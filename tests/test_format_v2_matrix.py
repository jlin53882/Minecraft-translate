"""格式驗證的回歸矩陣：printf（Java Formatter 語法）、局部不確定性、結構與色碼。

每列是（原文, 譯文, 預期, 必須出現的提示, 不得出現的提示, 適用的 kind）：

- ``hard``：硬錯誤（``has_issues``）。
- ``ok``：沒有硬錯誤、沒有 ``format_uncertain``，並含指定提示。
- ``uncertain``：沒有硬錯誤，但有 ``format_uncertain``（不能證明等價，也不能證明錯誤）。
- ``not_ok``：硬錯誤或 ``format_uncertain``（不擅自當成等價）。

同時核對品質篩選（「格式不一致／一致」）與逐筆診斷一致。
"""

from __future__ import annotations

import pytest

from translation_tool.core.format_diagnostics import analyze_format_diagnostics
from translation_tool.translation_db.models import QualityFilter
from translation_tool.translation_db.quality import matches_quality

HARD, OK, UNCERTAIN, NOT_OK = "hard", "ok", "uncertain", "not_ok"
LANG = ("lang",)
KUBEJS = ("kubejs_lang",)

_REAL_SOURCE = (
    "%5.2f%% de chance de um %s extra por grau abaixo de %d°C "
    "(limite do multiplicador: x%5.2f)"
)
_REAL_TARGET = (
    "溫度低於 %3$d°C 時，每低一度就有 %1$5.2f%% 的機率額外獲得一個 %2$s"
    "（倍率上限：x%4$5.2f）"
)

MATRIX = [
    # ---- printf：編號、型別、次數與順序 ----
    ("%s %d", "%d %s", HARD, (), (), LANG),
    ("%s %d", "%2$d %1$s", OK, ("argument_order",), (), LANG),
    ("%1$s %2$s", "%s %s", OK, (), ("argument_order",), LANG),
    ("%1$s %2$d", "%1$d %2$s", HARD, (), (), LANG),
    ("%s %s", "%1$s %1$s", HARD, (), (), LANG),
    ("%1$s %2$s %1$s", "%2$s %1$s", OK, ("argument_count", "argument_order"), (), LANG),
    ("%1$s %2$s", "%1$s %1$s %2$s", OK, ("argument_count",), ("argument_order",), LANG),
    ("%1$s %1$s", "%1$s", OK, ("argument_count",), (), LANG),
    ("%1$5.2f %1$5.2f", "%1$5.2f", OK, ("argument_count",), (), LANG),
    ("%1$5.2f", "%1$5.2f %1$5.3f", HARD, (), (), LANG),
    ("%5.2f", "%5.3f", HARD, (), (), LANG),
    ("%5.2f", "%f", HARD, (), (), LANG),
    (
        "%5.2f %s %d %5.2f",
        "%3$d %1$5.2f %2$s %4$5.2f",
        OK,
        ("argument_order",),
        (),
        LANG,
    ),
    ("%1$-10s", "%1$s", HARD, (), (), LANG),
    ("%,d", "%d", HARD, (), (), LANG),
    ("%05d", "%d", HARD, (), (), LANG),
    ("%+d", "%d", HARD, (), (), LANG),
    ("% d", "%d", HARD, (), (), LANG),
    ("% d / %s", "% d / %1$s", HARD, (), (), LANG),
    # ---- 完整 Java 語法：大寫、其他 conversion、%n、相對參照、日期時間 ----
    ("%S", "%s", HARD, (), (), LANG),
    ("%o", "普通翻譯文字", HARD, (), (), LANG),
    ("%a", "普通翻譯文字", HARD, (), (), LANG),
    ("%H", "普通翻譯文字", HARD, (), (), LANG),
    ("%C", "普通翻譯文字", HARD, (), (), LANG),
    ("%B", "普通翻譯文字", HARD, (), (), LANG),
    ("%1$S", "文字", HARD, (), (), LANG),
    ("a%n b", "a b", HARD, (), (), LANG),
    ("%s %<s", "%1$s %1$s", OK, (), (), LANG),
    ("%2$s %s %<s %% %n %d", "%2$s %1$s %1$s %% %n %2$d", OK, (), (), LANG),
    ("%s %% %n %<s", "%1$s %% %n %1$s", OK, (), (), LANG),
    ("%s %<s", "%s", OK, ("argument_count",), (), LANG),
    ("%s %<d", "%1$s %2$d", HARD, (), (), LANG),
    ("%1$tY-%1$tm-%1$td", "%1$td/%1$tm/%1$tY", OK, ("argument_order",), (), LANG),
    ("%tY", "%tm", HARD, (), (), LANG),
    ("%tY", "年份", HARD, (), (), LANG),
    # ---- 字面百分號與非法寫法 ----
    ("%%s %s", "%%s %1$s", OK, (), (), LANG),
    ("%%s %s", "%% %s %s", HARD, (), (), LANG),
    ("%%s %s", "%%s %2$s", HARD, (), (), LANG),
    ("%%%s", "%%%1$s", OK, (), (), LANG),
    ("50%% %s", "50% %1$s", HARD, (), (), LANG),
    ("%s", "%0$s", HARD, (), (), LANG),
    ("%<s", "%<s", UNCERTAIN, (), (), LANG),
    ("%ss", "%1$s 秒", OK, (), (), LANG),
    ("hi % s", "你好 %s", NOT_OK, (), (), LANG),
    # ---- 色碼與其他 placeholder ----
    ("&a%s&r", "&b%1$s&r", HARD, (), (), ("ftb_quests",)),
    ("§a%s§r", "§b%1$s§r", HARD, (), (), ("lang", "ftb_quests")),
    ("%s {0}", "%1$s", HARD, (), (), LANG),
    # ---- P1-A：局部不確定性 ----
    ("50% de chance: %1$s %2$d", "50% 機率：%1$d %2$s", HARD, (), (), LANG),
    # 「% d」若是參數，%s／%d 是第 2、3 個；不論哪種解讀，譯文的 %d 都不會是第 1 個參數
    ("50% de chance: %s %d", "50% 機率：%d %s", HARD, (), (), LANG),
    # 只是編號寫法不同：無法證明錯誤，也無法證明等價
    ("50% de chance: %s", "50% 機率：%1$s", UNCERTAIN, (), (), LANG),
    ("50% de chance: %s", "50% 機率：%2$s", UNCERTAIN, (), (), LANG),
    ("50% de chance: %s", "50% 機率：%s", UNCERTAIN, (), (), LANG),
    # 已確認的百分比文字不影響後面的編號
    ("5% off %s %d", "打 95 折 %2$d %1$s", OK, ("argument_order",), (), LANG),
    ("10%-20% %s", "10%-20% %1$s", OK, (), (), LANG),
    ("100%+damage %s", "100%+傷害 %1$s", OK, (), (), LANG),
    ("Build 0%05d", "建置 0%05d", OK, (), (), LANG),
    # 參數後面的百分號（真實語料，葡萄牙文「%1$s% e」是「…% 且」）：不當成 % e 參數
    (
        "Aumenta em %1$s% e sua regeneração em %2$s%, mas",
        "提高 %1$s%，回復 %2$s%。",
        UNCERTAIN,
        (),
        (),
        KUBEJS,
    ),
    # ---- P2-A：明確但舊版不支援的寫法：原樣保留沒有疑義，刪除是硬錯誤 ----
    ("Value %S", "數值 %S", OK, (), (), LANG),
    ("Line%nBreak", "第一行%n第二行", OK, (), (), LANG),
    ("Year %tY", "%tY 年", OK, (), (), LANG),
    ("Value %S", "數值", HARD, (), (), LANG),
    ("Year %tY", "年", HARD, (), (), LANG),
    ("%s and %<s", "%s 與", OK, ("argument_count",), (), LANG),
    # ---- P2-B：次數與順序同時成立 ----
    (
        "%1$s %2$s %1$s",
        "%2$s %1$s %1$s %2$s",
        OK,
        ("argument_count", "argument_order"),
        (),
        LANG,
    ),
    # ---- 真實案例與 mutation ----
    (_REAL_SOURCE, _REAL_TARGET, OK, ("argument_order",), (), LANG),
    (_REAL_SOURCE, _REAL_TARGET.replace("%1$5.2f%%", "%%"), HARD, (), (), LANG),
    (_REAL_SOURCE, _REAL_TARGET.replace("%1$5.2f", "%1$5.3f"), HARD, (), (), LANG),
    (_REAL_SOURCE, _REAL_TARGET.replace("%3$d", "%2$d"), HARD, (), (), LANG),
    (_REAL_SOURCE, _REAL_TARGET.replace("%%", "%"), HARD, (), (), LANG),
    # ---- P1-B：尖括號欄位、指令與標籤 ----
    (
        "/give <destination>\n/time set day",
        "/give\n/time set day <destination>",
        HARD,
        (),
        (),
        KUBEJS,
    ),
    (
        "/give <destination>\\n/time set day",
        "/give\\n/time set day <destination>",
        HARD,
        (),
        (),
        KUBEJS,
    ),
    (
        "/give <destination>\r\n/time set day",
        "/give\r\n/time set day <destination>",
        HARD,
        (),
        (),
        KUBEJS,
    ),
    # 合法整行換序、欄位維持在原指令
    (
        "/give <player>\n/time set day",
        "/time set day\n/give <player>",
        OK,
        (),
        (),
        KUBEJS,
    ),
    # 同名指令出現多次：欄位數各自比對
    ("/tp <a>\n/tp <a> <c>", "/tp <a> <c>\n/tp <a>", OK, (), (), KUBEJS),
    ("/tp <a>\n/tp <a> <c>", "/tp <a> <c>\n/tp <a> <c>", NOT_OK, (), (), KUBEJS),
    # 同一指令的子指令之間移動欄位
    (
        "/time set <value>\n/time add",
        "/time set\n/time add <value>",
        HARD,
        (),
        (),
        KUBEJS,
    ),
    # 譯文在指令前加上短標籤（真實語料：「語法：/tbteleport …」）仍是同一指令
    (
        "Teleports\n/tbteleport pos [entity] <x> <y> <z> [dim]",
        "傳送\n語法：/tbteleport pos [entity] <x> <y> <z> [dim]",
        OK,
        (),
        (),
        LANG + KUBEJS,
    ),
    (
        "/give <destination>\n/time set day",
        "語法：/give\n/time set day <destination>",
        HARD,
        (),
        (),
        KUBEJS,
    ),
    # 字面選項原樣保留
    ("/mode <show|set>", "/mode <show|set>", OK, (), (), KUBEJS),
    ("<Desligado>", "<關閉>", OK, (), (), KUBEJS),
    ("<Enabled>", "已啟用", HARD, (), (), KUBEJS),
    ("<br>", "<換行>", HARD, (), (), ("lang", "kubejs_lang")),
    ("<player>", "<玩家>", NOT_OK, (), (), ("lang", "kubejs_lang")),
    ("<b><i>Text</i></b>", "<b><i>文字</b></i>", HARD, (), (), ("lang", "kubejs_lang")),
    ("<b><i>Text</i></b>", "<b><i>文字</i></b>", OK, (), (), ("lang", "kubejs_lang")),
    # 程式識別字樣式的單一標籤不是顯示欄位
    ("<TargetName>", "<PlayerName>", HARD, (), (), KUBEJS),
    ("<ITEM_ID>", "<物品>", HARD, (), (), KUBEJS),
    ("<ON>", "<開>", OK, (), (), KUBEJS),
    # ---- Guide：圍欄程式碼可以包含空白行 ----
    ("```\n%s\n\n%d\n```\n%s", "```\n%s\n\n%d\n```\n%1$s", OK, (), (), ("guide",)),
    ("```\n%s\n\n%d\n```\n%s", "```\n%s\n\n%d\n```\n%d", HARD, (), (), ("guide",)),
    # ---- 網址：非法的 UTF-8 編碼（過長、surrogate）不當成編碼位元組 ----
    ("https://x/%E0%80%80", "https://x/", HARD, (), (), LANG),
    ("https://x/%ED%A0%80", "https://x/", HARD, (), (), LANG),
    ("https://x/%F0%9F%98%80", "https://x/", OK, (), (), LANG),
    # ---- 模糊寫法超過上限後的相對參照 ----
    (
        "50% de " * 16 + "%1$s 50% de %<s",
        "50% de " * 16 + "%1$s 50% de %17$s",
        UNCERTAIN,
        (),
        (),
        LANG,
    ),
]


def _cases():
    for source, target, expected, required, forbidden, kinds in MATRIX:
        for kind in kinds:
            label = f"{kind}:{source!r}->{target!r}"
            yield pytest.param(
                source, target, expected, set(required), set(forbidden), kind, id=label
            )


@pytest.mark.parametrize(
    ("source", "target", "expected", "required", "forbidden", "kind"), list(_cases())
)
def test_format_matrix(source, target, expected, required, forbidden, kind):
    result = analyze_format_diagnostics(source, target, kind=kind)
    advisories = {item.category for item in result.advisory_items}
    detail = (result.diagnostics, sorted(advisories))
    if expected == HARD:
        assert result.has_issues, detail
    elif expected == OK:
        assert not result.has_issues, detail
        assert "format_uncertain" not in advisories, detail
        assert required <= advisories, detail
        assert not (forbidden & advisories), detail
    elif expected == UNCERTAIN:
        assert not result.has_issues, detail
        assert "format_uncertain" in advisories, detail
    else:
        assert result.has_issues or "format_uncertain" in advisories, detail
    # 品質篩選與逐筆診斷一致
    mismatch = QualityFilter(status="mismatch")
    consistent = QualityFilter(status="consistent")
    assert matches_quality(source, target, mismatch, kind=kind) is result.has_issues
    assert (
        matches_quality(source, target, consistent, kind=kind) is not result.has_issues
    )
