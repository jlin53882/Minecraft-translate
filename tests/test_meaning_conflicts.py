"""數字、單位與方向衝突檢查：抓得到明確錯誤，合法的改寫與換算不誤報。"""

from __future__ import annotations

import pytest

from translation_tool.core.meaning_conflicts import meaning_conflicts


@pytest.mark.parametrize(
    ("source", "translated", "found"),
    [
        ("Restores 8 hunger", "恢復 4 點飢餓值", "數字不同"),
        ("Holds 1,000 mB", "容納 100 mB", "數字不同"),
        ("Costs 2.5 mana", "消耗 25 點魔力", "數字不同"),
        ("Needs 3 lenses and 5 gears", "需要 3 片透鏡和 6 個齒輪", "數字不同"),
        ("Grants 20 hearts", "給予 20 點生命值（10 顆心）", "生命值換算不同"),
        (
            "Restores 8 hunger, but only below 50% health",
            "恢復 4 點飢餓值，但只在生命值低於 50% 時有效",
            "數字不同",
        ),
        ("Lasts 5 seconds within 3 blocks", "持續 3 秒，範圍 5 格", "單位互換"),
        ("§aEnabled§r: left side only", "§a已啟用§r：只限右側", "方向相反"),
        ("Right-click to open", "左鍵點擊以開啟", "方向相反"),
        ("Slows nearby mobs", "加速附近的生物", "方向相反"),
        ("Speeds up smelting", "減慢熔煉", "方向相反"),
        ("Faces north", "面向南方", "方向相反"),
        ("Maximum range", "最小範圍", "方向相反"),
        ("Auto output: disabled", "自動輸出：啟用", "方向相反"),
        ("Enables particles", "停用粒子效果", "方向相反"),
        ("Turns off particles", "啟用粒子效果", "方向相反"),
        ("A cart has .2% chance to derail", "礦車有 2% 的機率脫軌", "數字不同"),
        ("Reduces damage by 15%", "減少 150% 的傷害", "數字不同"),
        (
            "Heals 50%  max health, up to 8 hunger",
            "恢復 50% 最大生命值，最多 4 點飢餓",
            "數字不同",
        ),
        ("Drops 3-5 gems", "掉落 3～8 顆寶石", "範圍不同"),
        ("Stores 5M FE", "儲存 5 萬 FE", "量級不同"),
        ("Stores 2 million RF", "儲存 2 億 RF", "量級不同"),
        ("Lasts 200 ticks", "持續 200 秒", "單位不同"),
        ("Lasts 5 seconds", "持續 5 分鐘", "單位不同"),
        ("Range: 5 chunks", "範圍：5 格", "單位不同"),
    ],
)
def test_clear_conflicts_are_reported(source, translated, found) -> None:
    issues = meaning_conflicts(source, translated)

    assert issues
    assert found in "；".join(issues)


@pytest.mark.parametrize(
    ("source", "translated"),
    [
        # 寫法不同、數值相同
        ("Holds 10,000 mB", "容納 1 萬 mB"),
        # 量級由範圍或列舉共用
        ("Stores 10k-50k RF", "儲存 1～5 萬 RF"),
        ("Uses 100k-200k RF", "消耗 10 到 20 萬 RF"),
        ("Stores 10k/20k/40k FE", "儲存 1、2、4 萬 FE"),
        ("Stores 1000B FE", "儲存 1 萬億 FE"),
        # 範圍的兩端一起換算或改寫
        ("Reduces cost by 10-30%", "花費降為 70～90%"),
        ("Increases speed by 50-75%", "速度提升為 1.5～1.75 倍"),
        ("Drops 1-2 stacks of stone", "掉落 64～128 個石頭"),
        ("Slots 0-8 are the hotbar", "第 1～9 格是快捷欄"),
        # 啟用「略過」、停用後改寫成啟用防護
        ("Enable to skip the intro", "設為 true 會關閉片頭"),
        ("Enable this to remove vanilla recipes", "此選項會停用原版配方"),
        ("Disables all sounds", "開啟靜音模式"),
        ("Disables fall damage", "啟用摔落保護"),
        ("Disables whitelist mode", "啟用黑名單模式"),
        ("Disables ender pearls", "啟用時封鎖終界珍珠"),
        # 同一句另有百分比
        ("0.25 chance to drop, 10% with luck", "25% 機率掉落，幸運時 10%"),
        ("Heals 10% max health, up to 8", "恢復 10% 最大生命值，最多 4 顆心"),
        ("Radius of 2 chunks", "半徑 2 格區塊"),
        ("Tier 2 blocks chunk loading", "等級 2 區塊載入會被阻擋"),
        ("Stores 2.1 Billion", "儲存 21 億"),
        ("64K Storage", "64K 儲存元件"),
        ("Needs two gears and 4 rods", "需要 2 個齒輪和四根桿子"),
        ("Has 7 and a half hearts", "有 7 顆半的心"),
        ("Usa 15.000 volts", "使用 15000 伏特"),
        (".2% chance, 0.35 per tick", "機率 0.2%，每tick0.35"),
        ("Uses .45 rounds, 3 per shot", "使用 .45 子彈，每次 3 發"),
        ("Holds 1,000,000 Source", "容納一百萬魔源，匯聚 12 格內的產出"),
        ("Up to 2.14B mB per operation", "每次最多 21.47 億 mB"),
        ("Drops 3-5 gems", "掉落 3 到 5 顆寶石"),
        ("1-32: distance", "距離為 1 至 32，33 代表關閉"),
        ("Stores 5M FE", "儲存 500 萬 FE"),
        ("Lasts 1-2 minutes", "持續 60～120 秒"),
        # 換算
        ("Below 50% max health you gain 8 armor", "生命值低於一半時獲得 8 點護甲"),
        ("Reduces damage by 15%", "傷害降為 85%"),
        ("Lasts 200 ticks", "持續 10 秒"),
        ("Lasts 120 seconds", "持續 2 分鐘"),
        ("Holds 1000 mB", "容納 1 桶"),
        ("Deals 10 hearts of damage", "造成 20 點傷害（10 顆心）"),
        ("Holds 2048 items", "可容納 32 組物品"),
        ("1.2x accuracy", "命中率增加 20%"),
        ("Runs at 25 mph", "時速 40 公里"),
        ("Hotter than 5,400 degrees", "超過攝氏 3000 度"),
        # 反面說法
        ("Light level below 10", "亮度不大於 9"),
        ("At least 50% full", "填充程度不低於 50%"),
        ("Enter a number less than %s", "請輸入不大於 %s 的數字"),
        ("Increases the breaking speed", "減少破壞所需的時間"),
        # 不是內容數字
        ("Uses %1$s of %2$s", "%2$s 中的 %1$s"),
        ("&4Danger&r in 1.21.1", "1.21.1 的 &4危險&r"),
        ("AE2 needs 4 channels", "AE2 需要 4 個頻道"),
        ("[Page 3](book://a/12)", "[第 3 頁](book://a/12)"),
        ("Mix 3 dust with 5 water", "用 5 份水混合 3 份粉末"),
        # 量詞後的「半」、毫秒、能源單位前綴、幾成
        ("Reach: 1.5 blocks", "觸及距離：1 格半"),
        ("Lasts 2.5 seconds", "持續 2 秒半"),
        ("Restores 1.5 hearts", "恢復 1 顆半的心"),
        ("Restores 3.5 hearts", "恢復 3 顆半心"),
        ("0.5s cooldown", "冷卻時間 500 毫秒"),
        ("Generates 1 kFE/t", "每刻產生 1000 FE"),
        ("Stores 2000 RF", "儲存 2 kRF"),
        ("10% chance", "有 1 成機率"),
        ("adding 2 000 RF/t", "增加 2000 RF/t"),
        ("50%% chance", "有 5 成機率"),
        ("Lasts 2 weeks", "持續 14 天"),
        ("Cooldown: 0.5 s", "冷卻時間：500 毫秒"),
        ("Cooldown: 1m", "冷卻時間：60 秒"),
        ("Cooldown: 90 s", "冷卻時間：1.5 分鐘"),
        ("Lasts 10 ticks", "持續 500 毫秒"),
        ("Generates 20 FE/t", "每秒產生 400 FE"),
        ("Generates 400 FE/s", "產生 20 FE/t"),
        ("Heals 2 hit points", "恢復 1 顆心"),
        ("Lasts 1 hr", "持續 60 分鐘"),
        ("Lasts 2 hrs", "持續 120 mins"),
        ("Cooldown: 90 seconds", "冷卻：1.5 min"),
        ("Takes 30 secs", "需要 600 ticks"),
        ("Lasts 1 month", "持續 30 天"),
        ("Lasts 1 year", "持續 12 個月"),
        ("Lasts 1 year", "持續 365 天"),
        ("Radius of 2 chunks", "半徑 32 格"),
        ("Holds 10000 FE", "可儲存10kFE能量"),
        # 方向
        ("5 uses left", "剩下 5 次，右側顯示"),
        ("Left-click or right-click", "右鍵或左鍵"),
        ("Slows falling speed", "降低下落速度"),
        ("Prevents slowness, faster walking", "加快行走"),
        ("Only works when enabled", "停用時無效"),
        ("Not disabled by redstone", "紅石不會停用"),
        ("Move left", "向左移動"),
        ("Enable to disable particles", "啟用後停用粒子效果"),
        ("Disables the warning", "關閉警告"),
        ("Enables doors to close automatically", "門會自動關閉"),
        ("Enable particles", "不要關閉粒子效果"),
        ("Disables particles when the GUI is open", "開啟介面時粒子效果失效"),
        # 量級或單位有別的讀法：不判斷
        ("Stores 1-2M FE", "儲存 100～200 萬 FE"),
        ("Stores 1-2 million FE", "儲存 100～200 萬 FE"),
        ("Consumes 100000 FE every 5m", "每 5 分鐘消耗 10 萬 FE"),
        ("Stores 2M FE, 100,000 per tick", "儲存兩百萬 FE，每刻 10 萬"),
        ("Lasts 5 seconds, stacks up to 5 times", "疊至 5 時，持續 5s"),
        ("Lasts 5 seconds after 3 hits", "命中 3 次後持續 5s"),
        ("Drop chance: 0-0.25, with luck 10%", "掉落機率：0～25%，幸運時 10%"),
        ("Produces 240K FE/min", "每秒產生 4K FE"),
        ("Produces 100K FE/t", "每秒產生 200 萬 FE"),
        ("Cooldown: 0 ticks", "冷卻時間：0 秒"),
        # 開關的是預防或防護功能
        ("Enable fire spread prevention", "停用火焰蔓延"),
        ("Enable mob griefing prevention", "停用生物破壞"),
        ("Disables item drops on death", "啟用死亡保留物品模式"),
        ("Disable player collisions", "啟用玩家互相穿越模式"),
        ("Drops 0-2 stacks of stone", "掉落 0～128 個石頭"),
        ("0-100% chance", "機率 0～1"),
        ("Default 10% (range: 0-100%)", "預設 0.1（範圍 0 至 100%）"),
        ("Enable PvP protection", "停用玩家對戰"),
        ("Disable mob griefing", "啟用防生物破壞"),
        # 只少寫、只多寫或還沒翻譯：沒有把握，不回報
        ("Has 3 slots", "有欄位"),
        ("Has slots", "有 3 個欄位"),
        ("Restores 8 hunger", "Restores 8 hunger"),
        ("", "譯文"),
    ],
)
def test_legitimate_wording_is_not_reported(source, translated) -> None:
    assert meaning_conflicts(source, translated) == []


def test_long_text_is_checked_in_linear_time() -> None:
    source = "Costs 5 mana. " * 4000
    translated = "消耗 5 點魔力。" * 4000

    assert meaning_conflicts(source, translated) == []
    assert meaning_conflicts(source + "Lasts 8 turns", translated + "持續 4 回合")

    # 全部數字都不同、數字後面有大量空白：不做兩兩比對，也不反覆回溯
    many = " ".join(f"{n} mana" for n in range(1000, 5000))
    assert meaning_conflicts(many, many.replace(" mana", "7 點")) == []
    assert meaning_conflicts("Costs 5 %" + "0" * 20000 + "!", "花費 5") == []
    assert meaning_conflicts("1 heart 2" + " " * 40000, "2 顆心") == []
    assert meaning_conflicts("a." * 40000 + " 5 mana", "5 點魔力") == []


@pytest.mark.parametrize("digits", ["9" * 4500, "9" * 400 + ".5"])
def test_absurdly_long_number_is_skipped(digits) -> None:
    assert meaning_conflicts("Restores 8 hunger", f"恢復 {digits} 點") == []
    assert meaning_conflicts("Restores 8 hearts", f"恢復 {digits} 顆心") == []
    assert meaning_conflicts(f"Restores {digits} hearts", "恢復 8 顆心") == []
    # 其他數字仍照常判斷
    assert meaning_conflicts("Uses 8 mana", f"{digits}，消耗 4 點魔力")


@pytest.mark.parametrize("suffix", ["MİLLİON", "thouſand", "\u212a"])
def test_unusual_letters_after_a_number_do_not_break_the_check(suffix) -> None:
    assert isinstance(meaning_conflicts(f"Stores 2 {suffix} FE", "儲存 5 FE"), list)
    assert isinstance(meaning_conflicts("Stores 5 FE", f"儲存 2 {suffix} FE"), list)
