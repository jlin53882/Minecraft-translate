"""格式解析與參數契約的性質測試（Hypothesis）。

``HYPOTHESIS_PROFILE=full`` 時每個性質跑 2,000 個案例（專用 CI job），預設跑 150 個。
兩個 profile 都使用 ``derandomize``（固定 seed），失敗時 Hypothesis 會印出縮小後的最小案例；
找到的反例要加成 ``@example`` 留作回歸案例。
"""

from __future__ import annotations

import os
import time

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from translation_tool.core.format_diagnostics import analyze_format_diagnostics
from translation_tool.core.format_tokens import scan_text
from translation_tool.core.printf_contract import compare_printf_contract, parse_printf

settings.register_profile(
    "ci",
    max_examples=150,
    derandomize=True,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.register_profile(
    "full",
    max_examples=2_000,
    derandomize=True,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))

# ---------- 策略 ----------

_CONVERSIONS = list("sSbBhHcdoxXeEfgGaA") + ["tY", "tm", "td", "TB", "tH"]
_TEXT = st.sampled_from(
    [
        "",
        " ",
        "a",
        "Hello ",
        "中文",
        "：",
        "50% de ",
        "5% off ",
        "100%",
        "\n",
        "x=",
        "%%",
    ]
)


@st.composite
def java_spec(draw, *, explicit: bool | None = None):
    """一個合法、一般型別可用的描述（未編號或明確編號）。"""
    conversion = draw(st.sampled_from(_CONVERSIONS))
    use_index = draw(st.booleans()) if explicit is None else explicit
    index = f"{draw(st.integers(1, 4))}$" if use_index else ""
    width = draw(st.sampled_from(["", "", "5"]))
    precision = ""
    if conversion[0] in "sSbBhHeEfgGaA":
        precision = draw(st.sampled_from(["", "", ".2"]))
    flags = ""
    if conversion[0] in "dfeEgG" and width:
        flags = draw(st.sampled_from(["", "-", "0", "+", ","]))
        if flags == "," and conversion[0] in "eE":
            flags = ""
    return f"%{index}{flags}{width}{precision}{conversion}"


@st.composite
def format_text(draw, *, explicit: bool | None = False, max_specs: int = 5):
    pieces = []
    for _ in range(draw(st.integers(1, max_specs))):
        pieces.append(draw(_TEXT))
        pieces.append(draw(java_spec(explicit=explicit)))
    pieces.append(draw(_TEXT))
    return "".join(pieces)


def _explicit(text: str) -> str:
    """把每個參數引用改寫成明確編號（不改格式描述）。"""
    parsed = parse_printf(text)
    pieces, position = [], 0
    for reference in parsed.references:
        pieces += [text[position : reference.start], reference.canonical]
        position = reference.end
    pieces.append(text[position:])
    return "".join(pieces)


# ---------- 性質 ----------


@given(st.text(max_size=200))
@example("%")
@example("%1$")
@example("%<s%<<s%0$s%%%n")
@example("`" * 50 + "%s" + "](" * 50)
def test_scanner_spans_are_ordered_and_map_back_to_text(text):
    items = scan_text(text).percent
    position = 0
    for item in items:
        assert position <= item.start < item.end <= len(text)
        assert text[item.start : item.end] == item.raw
        position = item.end
    tokens = scan_text(text).tokens
    assert [start for _token, start, _end in tokens] == sorted(
        start for _token, start, _end in tokens
    )


@given(st.text(max_size=200))
@example("50% de chance %s")
@example("<b><i>x</i></b> /give <a>")
def test_identical_text_never_has_hard_errors(text):
    for kind in ("lang", "kubejs_lang", "patchouli"):
        result = analyze_format_diagnostics(text, text, kind=kind)
        assert not result.diagnostics, (kind, result.diagnostics)


@given(format_text())
@example("%s %d")
@example("%5.2f%% de chance de um %s extra por grau abaixo de %d°C")
def test_explicit_rewrite_keeps_the_contract(text):
    parsed = parse_printf(text)
    if not parsed.determined or not parsed.references:
        return  # 含模糊寫法時改寫本身可能改變解讀；沒有參數時沒有契約可比
    rewritten = _explicit(text)
    contract = compare_printf_contract(text, rewritten)
    assert contract.equivalent, (text, rewritten)
    assert not analyze_format_diagnostics(text, rewritten).diagnostics


@given(format_text(), st.data())
def test_dropping_a_unique_descriptor_is_a_hard_error(text, data):
    parsed = parse_printf(text)
    if not parsed.determined or not parsed.references:
        return
    target = data.draw(st.sampled_from(parsed.references))
    if parsed.counts[target.descriptor] != 1:
        return  # 只少一次引用是次數變動，不是硬錯誤
    rewritten = _explicit(text)
    canonical = target.canonical
    mutated = rewritten.replace(canonical, "", 1)
    result = analyze_format_diagnostics(text, mutated)
    assert result.has_issues, (text, mutated)


@given(format_text(explicit=True, max_specs=4), st.data())
def test_swapping_different_descriptors_is_caught_even_with_equal_tokens(text, data):
    parsed = parse_printf(text)
    references = [item for item in parsed.references if item.exact]
    if len(references) < 2:
        return
    first, second = data.draw(st.permutations(references))[:2]
    if first.spec == second.spec or first.index == second.index:
        return
    # 交換兩個引用的格式描述、保留編號：token 種類可能完全相同，但參數型別錯置
    swapped = list(text)
    pieces = sorted(
        [(first, second.spec), (second, first.spec)], key=lambda p: -p[0].start
    )
    for reference, spec in pieces:
        swapped[reference.start : reference.end] = f"%{reference.index}${spec}"
    mutated = "".join(swapped)
    after = parse_printf(mutated)
    if after.specs == parsed.specs:
        return  # 同一參數本來就有兩種描述，交換後契約不變
    assert analyze_format_diagnostics(text, mutated).has_issues, (text, mutated)


@given(format_text(), st.sampled_from(["%%", "%n"]), st.integers(0, 10))
def test_non_consuming_tokens_do_not_shift_ordinary_indexes(text, directive, slot):
    items = scan_text(text).percent
    gaps = [0] + [item.end for item in items]  # 只插在格式寫法之間，不切開寫法
    position = gaps[min(slot, len(gaps) - 1)]
    inserted = text[:position] + directive + text[position:]
    shift = len(directive)
    before_roles = [(item.start, item.role) for item in items]
    after_roles = [
        (item.start - shift if item.start > position else item.start, item.role)
        for item in scan_text(inserted).percent
        if item.start != position
    ]
    if before_roles != after_roles:
        return  # 插入改變了相鄰寫法的判讀（「%oa」→「%o%%a」），不在這個性質的範圍
    before, after = parse_printf(text), parse_printf(inserted)
    assert before.counts == after.counts, (text, inserted)


@given(format_text(explicit=True, max_specs=3))
def test_repeating_a_reference_is_only_a_count_advisory(text):
    parsed = parse_printf(text)
    if not parsed.determined or not parsed.references:
        return
    first = parsed.references[0]
    mutated = text + " " + text[first.start : first.end]
    result = analyze_format_diagnostics(text, mutated)
    assert not result.diagnostics, (text, mutated)
    assert result.has_advisory("argument_count")


@given(format_text(explicit=True, max_specs=3))
def test_code_spans_in_guides_do_not_consume_arguments(text):
    guide = f"Use `{text}` here: %s"
    parsed = analyze_format_diagnostics(guide, guide, kind="patchouli").printf_contract
    assert parsed is not None
    assert [item.token for item in parsed.source.references] == ["%s"]


def _elapsed(text: str) -> float:
    """三次中最快的一次（避開 GC 與排程雜訊）；每次清掉掃描快取。"""
    timings = []
    for _ in range(3):
        scan_text.cache_clear()
        start = time.perf_counter()
        analyze_format_diagnostics(text, text[::-1])
        timings.append(time.perf_counter() - start)
    return min(timings)


def test_scan_cost_grows_linearly():
    """10 倍長度的輸入花費不超過 30 倍時間（排除超線性回溯）。"""
    for unit in (
        "%s %d ",
        " d% s%",  # 反轉後是一連串「% d」模糊寫法
        "50% de %1$s ",
        "`%s` ](x%20) ",
        "%" * 7,
        "<a|b> /give <x>\n",
    ):
        small = _elapsed(unit * 300)
        large = _elapsed(unit * 3000)
        assert large < max(small, 0.002) * 30, (unit, small, large)


# ---------- 整體關聯檢查：獨立的窮舉參考模型 ----------

# 角色已知的片段（以空白分隔，不會彼此組成新的格式寫法）：(片段, 寫法, 明確編號, 格式描述)
_PIECES = [
    ("%s", "ordinary", 0, "s"),
    ("%d", "ordinary", 0, "d"),
    ("%1$s", "explicit", 1, "s"),
    ("%2$s", "explicit", 2, "s"),
    ("%3$s", "explicit", 3, "s"),
    ("%1$d", "explicit", 1, "d"),
    ("%2$d", "explicit", 2, "d"),
    ("%<s", "relative", 0, "s"),
    ("%<d", "relative", 0, "d"),
    ("%%", "directive", 0, ""),
    ("%n", "directive", 0, ""),
    ("50% de", "ambiguous", 0, " d"),
]


def _reference_interpretations(pieces):
    """窮舉每個模糊寫法「是參數／是文字」的所有組合（2^k），依 Java 規則算出每種解讀。"""
    ambiguous = [i for i, piece in enumerate(pieces) if piece[1] == "ambiguous"]
    found = set()
    for mask in range(2 ** len(ambiguous)):
        consumed = {
            position for bit, position in enumerate(ambiguous) if mask >> bit & 1
        }
        ordinary = last = 0
        required, optional = set(), set()
        for position, (_raw, mode, explicit, spec) in enumerate(pieces):
            if mode == "directive":
                continue  # %%、%n 不消耗參數，也不改變前一個引用
            if mode == "ambiguous":
                if position in consumed:
                    ordinary += 1
                    last = ordinary
                    optional.add((last, spec))
                continue
            if mode == "ordinary":
                ordinary += 1
                last = ordinary
            elif mode == "explicit":
                last = explicit
            if last:  # 沒有前一個引用的相對參照：Java 拋例外，不列入
                required.add((last, spec))
        found.add((frozenset(required), frozenset(optional)))
    return found


def _reference_determined(pieces) -> bool:
    """編號全部確定：沒有模糊寫法，每個相對參照前面都有參數。"""
    previous = False
    for _raw, mode, _explicit, _spec in pieces:
        if mode == "ambiguous":
            return False
        if mode == "relative" and not previous:
            return False
        if mode in {"ordinary", "explicit"}:
            previous = True
    return True


def _reference_converted(source, target, required):
    """產品政策：兩側編號都確定時，原文只以 %d、譯文只以 %s 引用的參數視為相容（另列提示）。"""
    if not (_reference_determined(source) and _reference_determined(target)):
        return required
    ((target_required, _),) = _reference_interpretations(target)

    def specs(items):
        found = {}
        for index, spec in items:
            found.setdefault(index, set()).add(spec)
        return found

    source_specs, target_specs = specs(required), specs(target_required)
    converted = {
        index
        for index, items in source_specs.items()
        if items == {"d"} and target_specs.get(index) == {"s"}
    }
    return frozenset(
        (index, "s" if index in converted else spec) for index, spec in required
    )


def _reference_consistent(source, target) -> bool:
    return any(
        (rs := _reference_converted(source, target, rs0)) <= rt | ot and rt <= rs | os
        for rs0, os in _reference_interpretations(source)
        for rt, ot in _reference_interpretations(target)
    )


_PIECE_LIST = st.lists(st.sampled_from(_PIECES), min_size=1, max_size=6).filter(
    lambda pieces: sum(piece[1] == "ambiguous" for piece in pieces) <= 3
)


@given(_PIECE_LIST, _PIECE_LIST)
@example(
    [_PIECES[11], _PIECES[0], _PIECES[1]], [_PIECES[3], _PIECES[6]]
)  # 50% de %s %d → %2$s %2$d
@example([_PIECES[11], _PIECES[0]], [_PIECES[3]])  # 50% de %s → %2$s：可能，不報錯
@example([_PIECES[11], _PIECES[0], _PIECES[7]], [_PIECES[2], _PIECES[3]])
# 「50% de %<s」：「% d」是文字時 %<s 沒有前一個參數，與原文的 %<s 相同，不能是硬錯誤
@example([_PIECES[7]], [_PIECES[11], _PIECES[7]])
# 純 %d 改為純 %s：相容（提示）；反向、同一參數另有 %d、模糊寫法時不放寬
@example([_PIECES[1]], [_PIECES[0]])
@example([_PIECES[0]], [_PIECES[1]])
@example([_PIECES[5], _PIECES[2]], [_PIECES[2]])
@example([_PIECES[11], _PIECES[1]], [_PIECES[0]])
def test_whole_contract_matches_exhaustive_reference(source_pieces, target_pieces):
    """參考模型有一致的解讀時不能是硬錯誤；沒有時（在列舉上限內）必須是硬錯誤。"""
    source = " ".join(piece[0] for piece in source_pieces)
    target = " ".join(piece[0] for piece in target_pieces)
    for text, pieces in ((source, source_pieces), (target, target_pieces)):
        # 片段的角色與掃描結果一致（參考模型的前提）
        assert len(parse_printf(text).ambiguous) == sum(
            piece[1] == "ambiguous" for piece in pieces
        )
    contract = compare_printf_contract(source, target)
    if _reference_consistent(source_pieces, target_pieces):
        assert contract.status != "mismatch", (source, target)
        assert not contract.inconsistent
    else:
        assert contract.status == "mismatch", (source, target)
        assert analyze_format_diagnostics(source, target, kind="lang").has_issues
