"""以真正的 ``java.util.Formatter`` 對照 Python 格式解析器（開發用，正式流程不需要 JDK）。

每個案例比對兩件事：

1. 結果類別：Python 依 ``scan_text(..., "java")``、``parse_printf`` 與 ``java_format.runtime_error``
   預測「正常輸出」或「哪一個例外類別」，必須與 Java 相同。
2. 編號解析：正常輸出的案例，把每個參數引用改寫成 Python 解析出的明確編號與正規化的
   格式描述（``%s %<s`` → ``%1$s %1$s``、``%,+d`` → ``%+,d``），Java 的輸出必須與原格式相同。

案例由固定 seed 產生；``JAVA_ORACLE_PROFILE=full`` 時跑完整數量（專用 CI job），一般 pytest
跑精簡數量。找不到 JDK 時略過，但 ``REQUIRE_JAVA_ORACLE=1``（專用 CI job）時改為失敗。
"""

from __future__ import annotations

import os
import random
import string

import pytest

from tools.java_format_validator.oracle_client import FormatOracle, OracleArg, find_jdk
from translation_tool.core.format_tokens import scan_text
from translation_tool.core.java_format import (
    DATE_TIME_SUFFIXES,
    accepted_arg_types,
    runtime_error,
)
from translation_tool.core.printf_contract import parse_printf

SEED = 20261210
FULL = os.environ.get("JAVA_ORACLE_PROFILE") == "full"
CASE_COUNT = 12_000 if FULL else 1_500

_ARG_TYPES = ("S", "I", "L", "BI", "D", "BD", "C", "B", "T")


@pytest.fixture(scope="module")
def oracle(tmp_path_factory):
    jdk = find_jdk()
    if jdk is None:
        if os.environ.get("REQUIRE_JAVA_ORACLE") == "1":
            pytest.fail("REQUIRE_JAVA_ORACLE=1，但找不到 JDK（javac）")
        pytest.skip("找不到 JDK（javac）；Java 對照測試由專用 CI job 執行")
    return FormatOracle(jdk, tmp_path_factory.mktemp("java-oracle"))


# ---------- 案例產生 ----------


def _random_spec(rng: random.Random) -> str:
    index = rng.choices(
        ["", "1$", "2$", "3$", "<", "0$", "1$<"], [50, 12, 10, 6, 10, 2, 2]
    )[0]
    flags = "".join(rng.sample("-#+ 0,(", rng.choice([0, 0, 0, 1, 1, 2, 3])))
    if rng.random() < 0.03:
        flags += flags[:1]  # 重複旗標
    width = rng.choices(["", "1", "5", "12"], [60, 10, 20, 10])[0]
    precision = rng.choices(["", ".0", ".2", ".3"], [65, 10, 15, 10])[0]
    roll = rng.random()
    if roll < 0.72:
        conversion = rng.choice("sSbBhHcCdoxXeEfgGaA")
    elif roll < 0.84:
        conversion = rng.choice("tT") + rng.choice(
            sorted(DATE_TIME_SUFFIXES) + ["q", "J"]
        )
    elif roll < 0.92:
        conversion = rng.choice("%n")
    else:
        conversion = rng.choice(string.ascii_letters + ".")
    return f"%{index}{flags}{width}{precision}{conversion}"


# 各 conversion 在一般參數下合法的旗標（產生「大多合法」的案例，讓編號改寫的比對有足夠樣本）
_VALID_FLAGS = {
    **dict.fromkeys("sSbBhHcCtT", "-"),
    "d": "-+ 0,(",
    "o": "-#0",
    "x": "-#0",
    "X": "-#0",
    "e": "-#+ 0(",
    "E": "-#+ 0(",
    "f": "-#+ 0,(",
    "g": "-+ 0,(",
    "G": "-+ 0,(",
    "a": "-#+ 0",
    "A": "-#+ 0",
}


def _valid_spec(rng: random.Random) -> str:
    """大多合法的描述：旗標取自該 conversion 接受的集合，避開互斥組合。"""
    conversion = rng.choice("sSbBhHcCdoxXeEfgGaAtT%n")
    index = rng.choices(["", "1$", "2$", "3$", "<"], [50, 15, 12, 8, 15])[0]
    if conversion in "%n":
        return (
            "%"
            + ("-5" if conversion == "%" and rng.random() < 0.3 else "")
            + conversion
        )
    if conversion in "tT":
        conversion += rng.choice(sorted(DATE_TIME_SUFFIXES))
    pool = _VALID_FLAGS[conversion[0]]
    flags = "".join(rng.sample(pool, min(len(pool), rng.choice([0, 0, 1, 1, 2]))))
    if "+" in flags and " " in flags:
        flags = flags.replace(" ", "")
    if "-" in flags and "0" in flags:
        flags = flags.replace("0", "")
    width = rng.choice(["", "", "3", "7"]) or ("6" if {"-", "0"} & set(flags) else "")
    precision = ""
    if conversion[0] in "sSbBhHeEfgGaA" and rng.random() < 0.4:
        precision = rng.choice([".0", ".2", ".3"])
    return f"%{index}{flags}{width}{precision}{conversion}"


def _random_format(rng: random.Random) -> str:
    pieces = []
    valid = rng.random() < 0.5
    for _ in range(rng.randint(1, 4)):
        pieces.append(rng.choice(["", " ", "a", "[", "x=", "中", ", "]))
        pieces.append(_valid_spec(rng) if valid else _random_spec(rng))
    pieces.append(rng.choice(["", ".", " end", "%"[:0]]))
    return "".join(pieces)


def _value(arg_type: str, index: int) -> OracleArg:
    return {
        "S": OracleArg("S", f"v{index}"),
        "I": OracleArg("I", 65 + index),
        "L": OracleArg("L", 1_700_000_000_000 + index * 3_600_000_000),
        "BI": OracleArg("BI", 10**20 + index),
        "D": OracleArg("D", 1.25 + index),
        "BD": OracleArg("BD", f"12.5{index}"),
        "C": OracleArg("C", 65 + index),
        "B": OracleArg("B", index % 2 == 0),
        "T": OracleArg("T", 1_700_000_000 + index * 3_456_789),
        "N": OracleArg("N"),
    }[arg_type]


def _choose_args(rng: random.Random, fmt: str) -> list[OracleArg]:
    """依 Python 解析出的編號，為每個參數挑一個所有引用都接受的型別（偶爾刻意挑錯）。"""
    parsed = parse_printf(fmt, "java")
    items = {item.start: item for item in scan_text(fmt, "java").percent}
    wanted: dict[int, set[str] | None] = {}
    for reference in parsed.references:
        spec = items[reference.start].spec
        accepted = set(accepted_arg_types(spec)) if spec is not None else set()
        for index in reference.candidates:
            current = wanted.get(index)
            wanted[index] = accepted if current is None else current & accepted
    count = max(wanted, default=0)
    if count and rng.random() < 0.05:
        count -= 1  # 少給一個參數
    args = []
    for index in range(1, count + 1):
        options = wanted.get(index) or set()
        if options and rng.random() > 0.08:
            arg_type = rng.choice(sorted(options))
        else:
            arg_type = rng.choice(_ARG_TYPES + ("N",))
        args.append(_value(arg_type, index))
    return args


# ---------- Python 端的預測 ----------


def _predict(fmt: str, args: list[OracleArg]) -> str:
    """回傳 ``OK`` 或 Java 會拋出的例外類別名稱。"""
    items = scan_text(fmt, "java").percent
    for item in items:  # Java 先解析整個格式字串：第一個不合法的描述就拋出
        if item.role == "malformed":
            assert item.spec is not None
            return item.spec.error or "UnknownFormatConversionException"
    references = {item.start: item for item in parse_printf(fmt, "java").references}
    for item in items:
        if item.role != "argument":
            continue
        reference = references[item.start]
        if not reference.candidates or reference.index > len(args):
            return "MissingFormatArgumentException"
        arg = args[reference.index - 1]
        code_point = arg.value if arg.kind == "I" else None
        error = runtime_error(item.spec, arg.kind, code_point)
        if error:
            return error
    return "OK"


def _explicit_rewrite(fmt: str) -> str:
    """把每個參數引用改寫成明確編號與正規化的格式描述。"""
    references = {item.start: item for item in parse_printf(fmt, "java").references}
    pieces, position = [], 0
    for start in sorted(references):
        reference = references[start]
        pieces += [fmt[position:start], f"%{reference.index}${reference.spec}"]
        position = reference.end
    pieces.append(fmt[position:])
    return "".join(pieces)


def _generated_cases() -> list[tuple[str, list[OracleArg]]]:
    rng = random.Random(SEED)
    seen: set[tuple[str, tuple[str, ...]]] = set()
    cases: list[tuple[str, list[OracleArg]]] = []
    while len(cases) < CASE_COUNT:
        fmt = _random_format(rng)
        args = _choose_args(rng, fmt)
        key = (fmt, tuple(arg.encode() for arg in args))
        if key in seen:
            continue
        seen.add(key)
        cases.append((fmt, args))
    return cases


# 已知邊界的固定案例（含官方文件的例子與先前審查找到的寫法）
_FIXED = [
    ("%s %<s", ["S"]),
    ("%2$s %<s %s", ["S", "S"]),
    ("%2$s %s %<s %% %n %d", ["S", "I"]),
    ("%s %% %n %<s", ["S"]),
    ("%1$<s %s", ["S", "S"]),
    ("%<s", ["S"]),
    ("%% %<s", ["S"]),
    ("%0$s", ["S"]),
    ("%1$n|%1$%|%-5%|%5%", ["S"]),
    ("%+,d|%,+d|%(,d|%,(d", ["I", "I", "I", "I"]),
    ("%.02f|%.2f", ["D", "D"]),
    ("%+x|% o|%(x", ["BI", "BI", "BI"]),
    ("%+x", ["I"]),
    ("%#s", ["S"]),
    ("%c", ["I"]),
    ("%1$tY-%1$tm-%1$td %<tH", ["T"]),
    (
        "%5.2f%% de chance de um %s extra por grau abaixo de %d°C (x%5.2f)",
        ["D", "S", "I", "D"],
    ),
    ("50% de chance: %1$s %2$d", ["S", "I"]),
    ("%-#5o|%010a|%.0a|%,g", ["I", "D", "D", "D"]),
    # java 方言是純格式器語法：網址、巨集、色碼與手冊範例都不會遮住其中的 %
    ("https://example.com/my%20file", ["D"]),
    ("https://example.com/my%20file", ["S"]),
    ("https://example.com/%20", ["S"]),
    ("https://example.com/%E4%B8%AD", ["D", "S", "D"]),
    ("https://example.com/%E4%B8%AD", ["S"]),
    ("$(l:a%sb)x %d", ["S", "I"]),
    ("$(item)%s$(/l)", ["S"]),
    ("§a%s §r", ["S"]),
    ("Use `%s` to print", ["S"]),
    ("%١$s", ["S"]),
    ("%١$s %s", ["S", "S"]),
    ("100% done", ["I"]),
    ("100%", []),
    ("50%% off %s", ["S"]),
]


def _fixed_cases() -> list[tuple[str, list[OracleArg]]]:
    return [
        (fmt, [_value(kind, number) for number, kind in enumerate(kinds, start=1)])
        for fmt, kinds in _FIXED
    ]


def _coverage(fmt: str) -> set[str]:
    """成功案例涵蓋的 conversion 與編號模式（``conv:s``、``mode:relative``）。"""
    found: set[str] = set()
    for item in scan_text(fmt, "java").percent:
        if item.spec is None or not item.spec.conversion:
            continue
        found.add(f"conv:{item.spec.conversion[0]}")
        found.add(f"mode:{item.spec.index_mode}")
    return found


# 成功輸出的案例必須涵蓋的 conversion 與編號模式（避免對照測試只驗證到例外）
_REQUIRED_COVERAGE = {f"conv:{c}" for c in "sSbBhHcCdoxXeEfgGaAtT%n"} | {
    f"mode:{m}" for m in ("ordinary", "explicit", "relative", "none")
}


def test_python_parser_matches_java_formatter(oracle):
    cases = _fixed_cases() + _generated_cases()
    results = oracle.run(cases)
    mismatches = []
    compared = 0
    covered: set[str] = set()
    rewrites: list[tuple[int, tuple[str, list[OracleArg]]]] = []
    for number, ((fmt, args), result) in enumerate(zip(cases, results, strict=True)):
        if result.status == "SKIP":
            continue
        compared += 1
        actual = "OK" if result.ok else result.exception
        predicted = _predict(fmt, args)
        if actual != predicted:
            mismatches.append((fmt, [a.encode() for a in args], predicted, actual))
        elif result.ok:
            covered |= _coverage(fmt)
            rewrites.append((number, (_explicit_rewrite(fmt), args)))
    rewritten = oracle.run([case for _number, case in rewrites])
    rewrite_ok = 0
    for (number, (fmt, _args)), result in zip(rewrites, rewritten, strict=True):
        original = results[number]
        if result.ok and result.output == original.output:
            rewrite_ok += 1
        else:
            mismatches.append(
                (
                    cases[number][0],
                    fmt,
                    original.output,
                    result.output or result.exception,
                )
            )
    print(
        f"Java oracle（{oracle.jdk.version}）：{len(cases)} 個格式案例、實際比對 {compared} 個"
        f"（成功輸出 {len(rewrites)} 個）、明確編號改寫 {rewrite_ok} 個相同；"
        f"不一致 {len(mismatches)}"
    )
    assert not mismatches, mismatches[:20]
    # 對照必須真的執行：SKIP 不算比對，成功輸出與改寫要有足夠數量並涵蓋所有 conversion
    assert compared >= len(cases) * 0.95, (compared, len(cases))
    assert len(rewrites) >= len(cases) * 0.2, (len(rewrites), len(cases))
    assert rewrite_ok == len(rewrites)
    assert _REQUIRED_COVERAGE <= covered, sorted(_REQUIRED_COVERAGE - covered)
