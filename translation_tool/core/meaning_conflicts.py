"""translation_tool/core/meaning_conflicts.py 模組。

用途：不呼叫模型，找出譯文與英文原文**明顯相反或數量不同**的地方（8 點變成 4 點、左側變成右側）。

只回報有把握的衝突：譯文只是少寫數字、改用國字、換算單位或改寫成反面說法時都不算，
因為回報的項目會被重送或保留原文，誤報的代價比漏報高。回傳空清單不代表譯文正確。
"""

from __future__ import annotations

import re
from collections import Counter
from fractions import Fraction

# 不是內容數字的部分：程式碼、連結目標、手冊巨集、網址、標籤、格式碼、色碼、資源 ID、版本號
_NOISE = re.compile(
    r"`[^`]*`|\]\([^)]*\)|\$\([^)]*\)|https?://\S+|</?[^<>\n]{1,80}>"
    r"|(?<!\d)% [a-zA-Z]|%(?:\d{1,3}\$)?[-#+0,(]{0,5}\d{0,6}(?:\.\d{1,6})?[a-zA-Z]|\{[^{}\n]{0,60}\}"
    r"|[§&][0-9a-fk-orA-FK-OR]|#[0-9A-Fa-f]{6}\b|(?<![A-Za-z0-9_.-])[a-z0-9_.-]+:[a-z0-9_./-]+|\\n"
    r"|\bv?\d+(?:\.\d+){2,}\b|(?i:\b(?:version|minecraft|mc|java|forge)\s*v?\d+(?:\.\d+)+)"
)
_SPACED_THOUSANDS = re.compile(r"(?<=\d)[ \u00a0\u202f](?=000\b)")  # 2 000 RF
# 前後緊接字母、底線或另一個數字的（AE2、1/4、3-5、Y-64）是名稱、分數或範圍，不比對
_NUMBER = re.compile(
    r"(?<![A-Za-z0-9_.,#/\-−–^])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(\s+and\s+a\s+half\b|\s*(?:[千萬億京]|百萬|thousand\b|million\b|billion\b)"
    r"|[kKMGTB](?![A-Za-z])|\s?[kKMGT](?=(?:FE|RF|EU|AE|J|W)(?![A-Za-z])))?(?![\d_^]|[.,/:\-]\d|[A-Za-z]+\d)",
    re.IGNORECASE,
)
# 省略 0 的百分比（.2%）；只認後面接 % 的，``.45`` 口徑之類的名稱不動
_LEADING_POINT = re.compile(r"(?<![A-Za-z0-9_.,#/\-–^])(\.\d{1,6})(?=\s?[%％])")
# 只用來確認「這個數字有出現」：名稱、範圍與分數裡的也算，避免把沒讀懂的寫法當成漏掉
_ANY_NUMBER = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?")
_CHINESE_COMPOUND = re.compile(r"[零一二三四五六七八九兩十百千萬億]{2,20}")
_CHINESE_DIGITS = "零一二三四五六七八九"
_CHINESE_PLACES = {"十": 10, "百": 100, "千": 1000}
# 大數字可以只寫前幾位（2.14B 寫成 21.47 億），相差不到 0.5% 不算錯
_ROUNDED_FROM = 10_000
_ROUNDED_WITHIN = 200
# 量詞後面的「半」：1 格半、2 秒半、1 顆半的心
_HALF_AFTER_UNIT = re.compile(r"\s{0,2}[\u4e00-\u9fff]{0,2}半")
# 更長的數字與更多項的差異不是正常譯文，也會讓解析與兩兩比對變慢，直接不判斷
_MAX_DIGITS = 18
_MAX_DIFFERENCES = 20
_SCALE = {
    "k": 10**3,
    "千": 10**3,
    "thousand": 10**3,
    "萬": 10**4,
    "m": 10**6,
    "百萬": 10**6,
    "million": 10**6,
    "億": 10**8,
    "g": 10**9,
    "b": 10**9,
    "billion": 10**9,
    "t": 10**12,
    "京": 10**16,
}
_ENGLISH_NUMBERS = {
    word: Fraction(value)
    for value, word in enumerate(
        [
            "zero",
            "one",
            "two",
            "three",
            "four",
            "five",
            "six",
            "seven",
            "eight",
            "nine",
            "ten",
            "eleven",
            "twelve",
        ]
    )
} | {
    "once": Fraction(1),
    "single": Fraction(1),
    "twice": Fraction(2),
    "double": Fraction(2),
    "doubles": Fraction(2),
    "doubled": Fraction(2),
    "triple": Fraction(3),
    "half": Fraction(1, 2),
    "sixteen": Fraction(16),
    "twenty": Fraction(20),
    "thirty": Fraction(30),
    "hundred": Fraction(100),
}
_CHINESE_NUMBERS = {c: Fraction(i) for i, c in enumerate("零一二三四五六七八九十")} | {
    "兩": Fraction(2),
    "雙": Fraction(2),
    "半": Fraction(1, 2),
}
# 非英文原文，以及會依譯文語言換算的英制單位與溫度：數字本來就會不同
_NOT_COMPARABLE = re.compile(
    r"[\u0370-\u1fff\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]|[àáâãäçèêëìíîïñòóôõöùúûü]"
    r"|\b(?:feet|foot|ft|mph|miles?|inch(?:es)?|pounds?|lbs?|yards?|ounces?|gallons?"
    r"|degrees?|graus|fahrenheit)\b|°F",
    re.IGNORECASE,
)
# 時間單位互換的倍數：毫秒、刻、秒、分、時、天（遊戲與現實）、週、月、年兩兩相除
_TIME_UNITS = (
    *(1, 50, 1000, 60_000, 1_200_000, 3_600_000),
    *(86_400_000, 604_800_000, 2_592_000_000, 31_536_000_000),
)
_TIME_RATIOS = frozenset(
    Fraction(long, short)
    for long in _TIME_UNITS
    for short in _TIME_UNITS
    if long > short
) | {7, 12}
# 英文的時間單位，含縮寫（90 secs、1 hr、0.5 s）與速率（FE/t、FE/s）
_ENGLISH_TIME = (
    r"(?<![A-Za-z])(?:(?:milli)?seconds?|(?:tick|sec|min(?:ute)?|hr|hour|day|week|month|year)s?"
    r"|(?:(?<=\d)|(?<=\d\s)|(?<=/)|(?<=/\s))(?:ms|[tsmhd]))(?![A-Za-z])"
)
# (原文單位, 譯文單位, 合法的換算倍數)
_CONVERSIONS = tuple(
    (re.compile(source, re.IGNORECASE), re.compile(target), frozenset(ratios))
    for source, target, ratios in (
        (
            _ENGLISH_TIME,
            rf"秒|分|時|天|日|刻|週|周|月|年|{_ENGLISH_TIME}",
            _TIME_RATIOS,
        ),
        (
            r"(?:hearts?|health|hp|hit ?points?|damage)\b",
            r"心|生命|血|傷",
            (2,),
        ),
        (r"\bchunks?\b", r"格|方塊", (16,)),
        (r"%|\bpercent|\bx\b|\dx\b|times\b", r"倍|%|％|成|折", (10, 100)),
        (
            r"buckets?\b|mb\b|ingots?\b|blocks?\b|stacks?\b|items?\b",
            r"桶|mB|組|錠|塊",
            (9, 64, 81, 144, 1000),
        ),
    )
)
# 「50% max health」是比例，不是可以換成顆數的生命值
_RELATIVE_HEALTH = re.compile(
    r"%\s{0,5}(?:(?:of|its|their|your|the|max|maximum|total|full|current|base)\s{1,5}){0,4}"
    r"(?:hearts?|health|hp|hit ?points?|damage)\b",
    re.IGNORECASE,
)
# k、M、G 或千、百萬這類前綴寫在哪個單位前面變化太多，差 1000 的次方一律當成換算
_PREFIX_RATIOS = frozenset(1000**power for power in range(1, 7))
_COMPARISON = re.compile(r"不|以上|以下|超過|低於|高於|至少|未滿")


def _strip_noise(text: str) -> str:
    return _LEADING_POINT.sub(r"0\1", _SPACED_THOUSANDS.sub("", _NOISE.sub(" ", text)))


def _chinese_value(word: str) -> Fraction:
    """國字數字的值（一百萬、二十五、兩千三百）。"""
    total = section = digit = 0
    for char in word:
        if char in _CHINESE_PLACES:
            section += (digit or 1) * _CHINESE_PLACES[char]
            digit = 0
        elif char == "萬":
            total += (section + digit) * 10**4
            section = digit = 0
        elif char == "億":
            total = (total + section + digit) * 10**8
            section = digit = 0
        else:
            digit = 2 if char == "兩" else _CHINESE_DIGITS.index(char)
    return Fraction(total + section + digit)


def _mentioned(text: str) -> set[Fraction]:
    """文字裡出現過的所有數字，不論寫法。"""
    values = {
        Fraction(word.replace(",", ""))
        for word in _ANY_NUMBER.findall(text)
        if len(word) <= _MAX_DIGITS
    }
    return values | {_chinese_value(w) for w in _CHINESE_COMPOUND.findall(text)}


def _numbers(text: str) -> list[tuple[frozenset[Fraction], int, int]]:
    """內容數字：``(可能的數值, 起點, 終點)``；``64K`` 同時接受 64 與 64000。"""
    found = []
    for match in _NUMBER.finditer(text):
        if len(match[1]) > _MAX_DIGITS:
            continue
        value = Fraction(match[1].replace(",", ""))
        suffix = (match[2] or "").strip().lower()
        if suffix.endswith("half"):
            values = {value, value + Fraction(1, 2)}  # 可寫成 7.5 或「7 顆半」
        elif (
            suffix in _SCALE
        ):  # 不分大小寫比對會收到 MİLLİON 這類字母變體，查不到就不換算
            values = {value, value * _SCALE[suffix]}
        else:
            values = {value}
        if re.fullmatch(r"\d{1,3}\.\d{3}", match[1]):
            values.add(value * 1000)  # 有些語言用句點當千分位（15.000）
        if _HALF_AFTER_UNIT.match(text, match.end()):
            values.add(value + Fraction(1, 2))
        found.append((frozenset(values), match.start(), match.end(1)))
    return found


def _english_number_words(text: str) -> set[Fraction]:
    words = re.findall(r"[a-z]+", text.lower())
    return {_ENGLISH_NUMBERS[word] for word in words if word in _ENGLISH_NUMBERS}


def _allowed_ratios(source: str, target: str) -> frozenset[int]:
    """兩邊的單位之間合法的換算倍數。"""
    source = _RELATIVE_HEALTH.sub("% ", source)
    if (
        "%" in source
        and re.search(r"[%％]", target)
        and not re.search(r"[倍成折]", target)
    ):
        source = source.replace("%", " ")  # 兩邊都是百分比，沒有換算
    return _PREFIX_RATIOS.union(
        *(
            ratios
            for unit, target_unit, ratios in _CONVERSIONS
            if unit.search(source) and target_unit.search(target)
        )
    )


_HEALTH_WORD = re.compile(r"\b(?:health|hp|hit ?points?|damage)\b", re.IGNORECASE)


def _has_number(text: str, value: Fraction, after: str) -> bool:
    """文字裡有這個數字，而且後面緊接 ``after``。"""
    number = re.escape(_shown(value))
    return re.search(rf"(?<![\d.]){number}(?![.,]?\d){after}", text) is not None


def _percent_as_decimal(
    source: str, target: str, wanted: Fraction, actual: Fraction
) -> bool:
    """0.25 寫成 25%，或 25% 寫成 0.25；同一句另有百分比（幸運時 10%）也算換算。"""
    if wanted <= 1 and actual == wanted * 100:
        decimal, percent = (source, wanted), (target, actual)
    elif actual <= 1 and wanted == actual * 100:
        decimal, percent = (target, actual), (source, wanted)
    else:
        return False
    return _has_number(*percent, r"\s?[%％]") and not _has_number(*decimal, r"\s?[%％]")


def _converted(
    source: str,
    target: str,
    ratios: frozenset[int],
    wanted: Fraction,
    actual: Fraction,
) -> bool:
    """譯文的數字是原文換單位、換成倍率或換成反面說法得到的。"""
    if not wanted or not actual:
        return False
    if _percent_as_decimal(source, target, wanted, actual):
        return True
    if (
        wanted == actual * 2
        and _HEALTH_WORD.search(source)
        and _has_number(target, actual, r"\s?[顆個格]?\s?[愛紅]?心")
    ):
        return True
    if max(wanted / actual, actual / wanted) in ratios:
        return True
    if (
        min(wanted, actual) >= _ROUNDED_FROM
        and abs(wanted - actual) * _ROUNDED_WITHIN <= actual
    ):
        return True
    if "%" in source + target or "倍" in target:
        relative = {wanted * 100 - 100, 100 - wanted * 100, 100 - wanted}
        relative |= {1 + wanted / 100, wanted + 1, wanted - 1, wanted + 100}
        if actual in relative:
            return True
    # 「低於 10」寫成「不大於 9」
    return abs(wanted - actual) == 1 and _COMPARISON.search(target) is not None


def _changed_numbers(source: str, target: str) -> str | None:
    """原文的數字在譯文裡換成了別的數字；只少寫或只多寫都不算。"""
    wanted, actual = _numbers(source), _numbers(target)
    if not wanted or not actual:
        return None
    # 同一個數字可能有幾種讀法（64K 是 64 或 64000），任一種對得上或能換算就不算衝突
    in_source = set().union(*(item[0] for item in wanted)) | _english_number_words(
        source
    )
    in_source |= _mentioned(source)
    in_target = set().union(*(item[0] for item in actual)) | _mentioned(target)
    in_target |= {_CHINESE_NUMBERS[c] for c in target if c in _CHINESE_NUMBERS}
    missing = {item[0] for item in wanted if not item[0] & in_target}
    extra = {item[0] for item in actual if not item[0] & in_source}
    if max(len(missing), len(extra)) > _MAX_DIFFERENCES:
        return None
    ratios = _allowed_ratios(source, target)
    pairs = [
        (m, x)
        for m in missing
        for x in extra
        if any(_converted(source, target, ratios, a, b) for a in m for b in x)
    ]
    lost = missing - {m for m, _ in pairs}
    new = extra - {x for _, x in pairs}
    if not lost or len(lost) != len(new):
        return None
    before, after = ({min(values) for values in side} for side in (lost, new))
    return f"數字不同：原文是 {_listed(before)}，譯文寫成 {_listed(after)}"


def _listed(values: set[Fraction]) -> str:
    return "、".join(_shown(value) for value in sorted(values))


def _shown(value: Fraction) -> str:
    return str(int(value)) if value.denominator == 1 else str(float(value))


_SOURCE_HEALTH = re.compile(
    r"(?<![\d.,/])(\d{1,12}(?:\.\d{1,6})?)\s{0,3}(?:extra |full |additional |max |bonus )?"
    r"(half[- ])?(hearts?|health|hp|hit points?|damage)\b",
    re.IGNORECASE,
)
_TARGET_HEARTS = re.compile(
    r"(?<![\d.,/])(\d{1,12}(?:\.\d{1,6})?)\s{0,3}(?:顆|個|格)?\s{0,3}(半)?(?:愛心|紅心|心)(?![情智靈臟])"
)


def _changed_hearts(source: str, target: str) -> str | None:
    """一顆心是兩點生命值：``20 hearts`` 不能寫成「20 點生命值（10 顆心）」。"""
    points: set[Fraction] = set()
    has_hearts = False
    for amount, half, unit in _SOURCE_HEALTH.findall(source):
        hearts = unit.lower().startswith("heart")
        has_hearts = has_hearts or hearts
        points.add(Fraction(amount) * (2 if hearts and not half else 1))
    if not has_hearts:
        return None
    known = {value for item in _numbers(source) for value in item[0]}
    known |= _english_number_words(source)
    for match in _TARGET_HEARTS.finditer(target):
        amount = Fraction(match[1])
        # 「3 顆半心」可以是 3 個半顆，也可以是 3.5 顆
        allowed = {amount, amount * 2 + 1} if match[2] else {amount * 2}
        if amount not in known and not allowed & points:
            return f"生命值換算不同：原文是 {_listed(points)} 點，譯文寫成 {match[0]}"
    return None


_UNITS = {
    "秒": (
        re.compile(r"[\s-]*(?:seconds?|secs?|s)\b", re.IGNORECASE),
        re.compile(r"\s*秒"),
    ),
    "分鐘": (
        re.compile(r"[\s-]*(?:minutes?|mins?)\b", re.IGNORECASE),
        re.compile(r"\s*分"),
    ),
    "格": (
        re.compile(r"[\s-]*blocks?\b", re.IGNORECASE),
        re.compile(r"\s*(?:格|個?方塊)"),
    ),
    "%": (re.compile(r"\s*%"), re.compile(r"\s*[%％]")),
}


def _swapped_units(source: str, target: str) -> str | None:
    """數字都在，但互換了單位（``5 seconds within 3 blocks`` 寫成 3 秒、5 格）。"""
    wanted, actual = _numbers(source), _numbers(target)
    if len(wanted) < 2 or Counter(i[0] for i in wanted) != Counter(
        i[0] for i in actual
    ):
        return None
    swapped = []
    for name, (source_unit, target_unit) in _UNITS.items():
        before = sorted(
            min(v) for v, _, end in wanted if source_unit.match(source, end)
        )
        after = sorted(min(v) for v, _, end in actual if target_unit.match(target, end))
        if len(before) == len(after) and before != after:
            swapped.append(name)
    return f"數字的單位互換：{'、'.join(swapped)}" if len(swapped) >= 2 else None


_RANGE = re.compile(
    r"(?<![A-Za-z0-9_.,#/\-–^+*])(\d{1,6}(?:\.\d{1,6})?)\s?(?:-|–|—|~|～|至|到|to)\s?"
    r"(\d{1,6}(?:\.\d{1,6})?)(?![\d_^]|[.,/:\-–]\d|[A-Za-z]{0,20}\d)",
    re.IGNORECASE,
)


_SCALE_AFTER = re.compile(
    r"\s{0,3}(?:[億萬KMGB](?![A-Za-z])|百萬|(?:million|billion|thousand)\b)",
    re.IGNORECASE,
)


def _changed_range(source: str, target: str) -> str | None:
    """兩邊各只有一個範圍，只有一個端點不同（``3-5`` 寫成 3～8）。

    兩個端點都不同時多半是換算或改寫（降低 10-30%＝降為 70～90%），不判斷。範圍後面帶量級（``1-2M``、100～200 萬）時，量級可能由兩端共用，不判斷。
    """
    if any(
        _SCALE_AFTER.match(text, found.end())
        for text in (source, target)
        for found in _RANGE.finditer(text)
    ):
        return None
    ranges = [_RANGE.findall(text) for text in (source, target)]
    if any(len(found) != 1 for found in ranges):
        return None
    before, after = (tuple(map(Fraction, found[0])) for found in ranges)
    if before[0] >= before[1] or after[0] >= after[1]:
        return None
    if (before[0] == after[0]) == (before[1] == after[1]):
        return None
    if set(after) <= _mentioned(source) or set(before) <= _mentioned(target):
        return None
    if before[0] == 0 and max(before[1] / after[1], after[1] / before[1]) % 1 == 0:
        return None  # 起點是零時換算只會改變終點（0-2 組＝0～128 個）
    ratios = _allowed_ratios(source, target)
    if any(
        a != b and _converted(source, target, ratios, a, b)
        for a, b in zip(before, after, strict=True)
    ):
        return None
    shown = ["～".join(map(_shown, pair)) for pair in (before, after)]
    return f"範圍不同：原文是 {shown[0]}，譯文寫成 {shown[1]}"


_SCALED = re.compile(
    r"(?<![A-Za-z0-9_.,#/\-–^])(\d{1,12}(?:,\d{3}){0,5}(?:\.\d{1,6})?)\s{0,3}"
    r"(億|萬(?!億)|百萬|(?i:million|billion|thousand)\b|[kKMGB](?![A-Za-z]))"
)  # 小寫 m、g、b 可能是分鐘、公克或位元，不當成量級


_LIST_MARK = r"\s?(?:[-–—~～/、,，或到至和]|\b(?:to|or|and)\b)\s?"
_SHARED_SCALE = re.compile(
    rf"\d{_LIST_MARK}\d[\d.,]{{0,20}}\s?(?:[億萬kKMGB]|百萬|(?i:million|billion|thousand)\b)"
    rf"|\d\s?(?:[億萬kKMGB]|百萬|(?i:million|billion|thousand)){_LIST_MARK}\d"
)


def _changed_scale(source: str, target: str) -> str | None:
    """兩邊各只有一個帶量級的數字，量級卻不同（``5M`` 寫成 5 萬）。

    量級由範圍或列舉的多個數字共用時（10k-50k、1～5 萬）不判斷。
    """
    if _SHARED_SCALE.search(source) or _SHARED_SCALE.search(target):
        return None
    found = [
        [
            Fraction(number.replace(",", "")) * _SCALE[unit.lower()]
            for number, unit in _SCALED.findall(text)
            if unit.lower() in _SCALE
        ]
        for text in (source, target)
    ]
    if any(len(values) != 1 or not values[0] for values in found):
        return None
    before, after = found[0][0], found[1][0]
    ratio = max(before / after, after / before)
    if ratio in _allowed_ratios(source, target) or (ratio - 1) * _ROUNDED_WITHIN <= 1:
        return None
    if after in _mentioned(source) or before in _mentioned(target):
        return None  # 各自指句子裡的不同數字
    return f"量級不同：原文是 {_shown(before)}，譯文寫成 {_shown(after)}"


# (同一類, 名稱, 原文單位, 譯文單位)
_SAME_KIND_UNITS = tuple(
    (kind, name, re.compile(source, re.IGNORECASE), re.compile(target, re.IGNORECASE))
    for kind, name, source, target in (
        ("時間", "刻", r"\s?-?ticks?\b", r"\s?(?:刻|個?遊戲刻|ticks?\b)"),
        ("時間", "秒", r"\s?-?(?:seconds?|secs?)\b", r"\s?(?:秒|s\b)"),
        ("時間", "分鐘", r"\s?-?(?:minutes?|mins?)\b", r"\s?分鐘"),
        ("時間", "小時", r"\s?-?hours?\b", r"\s?個?小時"),
        ("距離", "區塊", r"\s?-?chunks?\b", r"\s?個?區塊"),
        ("距離", "格", r"\s?-?blocks?\b(?!\s+chunk)", r"\s?(?:格(?!區塊)|個?方塊)"),
    )
)


def _changed_unit(source: str, target: str) -> str | None:
    """數字全部相同，其中一個卻換成同類的另一個單位（``200 ticks`` 寫成 200 秒）。

    同一個數字出現兩次以上時，分不出誰對誰，不判斷。
    """
    wanted, actual = _numbers(source), _numbers(target)
    counts = Counter(min(i[0]) for i in wanted)
    if counts != Counter(min(i[0]) for i in actual):
        return None
    before, after = (
        {
            (min(values), unit[0]): unit[1]
            for values, _, end in numbers
            if counts[min(values)] == 1
            for unit in _SAME_KIND_UNITS
            if unit[side].match(text, end)
        }
        for text, numbers, side in ((source, wanted, 2), (target, actual, 3))
    )
    for (value, kind), name in sorted(before.items()):
        other = after.get((value, kind), name)
        if value and other != name:  # 0 換成什麼單位都一樣
            return f"單位不同：原文是 {_shown(value)} {name}，譯文寫成{other}"
    return None


_SIDE = r"(?:[- ](?:click|side|hand|mouse|button|slot)\w*| (?:shift|ctrl|alt|arm|leg|foot|panel|wall)\b)"
# (原文說法, 原文同時出現就不判斷, 譯文出現就不算衝突, 相反的譯文)
# 只收方向明確的說法。「增加／減少」「高於／低於」常合法改寫成反面（至少＝不低於），不放進來。
_OPPOSITES = tuple(
    (
        re.compile(said, re.IGNORECASE),
        re.compile(unless, re.IGNORECASE),
        re.compile(correct),
        re.compile(opposite),
    )
    for said, unless, correct, opposite in (
        (rf"\bleft{_SIDE}|\bto the left\b", r"\bright\b", "左", "右"),
        (rf"\bright{_SIDE}|\bto the right\b", r"\bleft\b", "右", "左"),
        (r"\bnorth\b", r"south", "北", "南"),
        (r"\bsouth\b", r"north", "南", "北"),
        (r"\beast\b", r"west", "東", "西(?!瓜)"),
        (r"\bwest\b", r"east", "西", "東(?!西)"),
        (
            r"\bslow(?:s|ed|er|ing|down)?\b|\bslowness\b",
            r"fast|speed|quick|accelerat|haste|swift|\bnot\b|n't|\bno\b|without|immun|resist|prevent|remov",
            "慢|緩|減|遲|降低|凍|冷|延|拖",
            "加速|加快|變快|更快|迅捷",
        ),
        (
            r"\b(?:accelerat\w+|speeds? up|speeding up|faster|hasten\w*)\b",
            r"slow|reduc|decreas|less|decelerat|\bnot\b|n't|\bno\b|without|prevent",
            "快|加速|高速|提高|提升|增|催|迅",
            "減速|變慢|更慢|緩速|減緩|減慢",
        ),
        (
            r"\benabled\b",
            r"disabl|\boff\b|\bnot\b|n't|\bno\b|unless|toggle|prevent|without|stop|only|clos|shut|when|while|if\b",
            "啟|開|允許|能|可|顯示|支援|勾選|激活|生效|作用|不|別|勿|免|無|防止|阻止|取消",
            "停用|禁用|關閉",
        ),
        # 開頭就是動作的設定說明（Enables …／Disables …）
        (
            r"^\W{0,9}(?:enables?|turns? on)\b",
            (
                r"\bdisabl|turn(?:s|ed)? off|\bnot\b|n't|\bno\b|unless|toggle|clos|shut|lock|hid|stop|when|while|if\b"
                r"|\bto\b|remov|skip|suppress|ignor|bypass|mut(?:e|ing)|silen|blacklist|peace|hardcore"
                r"|prevent|protect|prohibit|block|guard|immun|resist|anti"
            ),
            "啟|開|允許|能|可|顯示|讓|使|支援|勾選|激活|生效|不|別|勿|免|無|防止|阻止|取消",
            "停用|禁用|關閉",
        ),
        (
            r"^\W{0,9}(?:disables?|turns? off)\b",
            r"\benabl|turn(?:s|ed)? on|\bnot\b|n't|\bno\b|unless|toggle|open|when|while|if\b",
            (
                "停|禁|關|不|無|未|取消|解除|移除|隱藏|略過|防止|阻止|沒|廢|免|失效|失去|消失|別|勿"
                "|防|靜|抑制|封鎖|屏蔽|保護|保留|保險|癱瘓|黑名單|和平|穿透|穿越|穩定|後|時|會"
            ),
            "啟用|開啟",
        ),
        (
            r"\bdisabled\b",
            r"enabl|\bon\b|\bnot\b|n't|\bno\b|unless|toggle|allow|re-|only|open|when|while|if\b",
            "停|禁|關|不|無|未|失效|失去|消失|別|勿|取消|解除|移除|隱藏|略過|防止|阻止|沒",
            "啟用|開啟",
        ),
        (
            r"\b(?:max|maximum)\b",
            r"\b(?:min|minimum|least)\b",
            "最大|最高|上限|最多|最長|最遠|極限|至多|滿|最深|最快|最強|頂|極",
            "最小|最低|下限|最少|至少",
        ),
        (
            r"\bminimum\b",
            r"\b(?:max|maximum|most)\b",
            "最小|最低|下限|最少|至少|最短|最近|起碼|極小|門檻|最淺|最慢|最早",
            "最大|最高|上限|最多|至多",
        ),
    )
)


def _opposite_direction(source: str, target: str) -> str | None:
    """原文只說一個方向，譯文只出現相反的方向。"""
    for said, unless, correct, opposite in _OPPOSITES:
        found = opposite.search(target)
        if found is None or unless.search(source):
            continue
        original = said.search(source)
        if original is not None and not correct.search(opposite.sub("", target)):
            return f"方向相反：原文是 {original[0].strip()}，譯文寫成「{found[0]}」"
    return None


def can_compare(source: str, translated: str) -> bool:
    """這一對原文與譯文有沒有內容可以檢查；沒有時 ``meaning_conflicts`` 的空清單不代表通過。"""
    clean_source, clean_target = _strip_noise(source), _strip_noise(translated)
    if any(
        said.search(clean_source) and not unless.search(clean_source)
        for said, unless, _correct, _opposite in _OPPOSITES
    ):
        return True
    return _NOT_COMPARABLE.search(clean_source) is None and all(
        _numbers(text) or _RANGE.search(text) for text in (clean_source, clean_target)
    )


def meaning_conflicts(source: str, translated: str) -> list[str]:
    """譯文與英文原文有把握的數字、單位或方向衝突；沒有則回傳空清單。"""
    if not source or not translated or source == translated:
        return []
    has_digits = any(c.isdigit() for c in source) and any(
        c.isdigit() for c in translated
    )
    clean_source, clean_target = _strip_noise(source), _strip_noise(translated)
    checks = [_opposite_direction]
    if has_digits and not _NOT_COMPARABLE.search(clean_source):
        checks += [
            _changed_numbers,
            _changed_hearts,
            _swapped_units,
            _changed_range,
            _changed_scale,
            _changed_unit,
        ]
    return [found for check in checks if (found := check(clean_source, clean_target))]
